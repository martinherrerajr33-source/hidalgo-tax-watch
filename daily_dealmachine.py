#!/usr/bin/env python3
"""
daily_dealmachine.py - turn the crawler's newest leads into a DealMachine import file.

Every morning (see .github/workflows/daily_dealmachine.yml):

  1. Find every property the overnight crawler added to input/geo_ids.csv since
     the last export (tracked by commit SHA in output/daily/state.json, so a
     skipped day is never lost - the next run picks it up).
  2. Get each lead's tax status: from input/crawl_status.csv (written by the
     crawler as it goes) or, for anything missing there, a live tax check.
     Leads that don't fit in --max-minutes are saved and done first next run.
  3. Keep delinquent only. Drop government / public owners (not callable).
  4. Fill in missing cities from neighbours in the same subdivision, then get
     zip codes from the free US Census batch geocoder.
  5. Add them, sorted by total owed (highest first), to the batch for the next
     dialing morning (leads found after 7:00am CST roll to the next weekday;
     weekends roll to Monday). Several runs a day all land in the same batch:
        output/daily/<date>_dealmachine.csv        ready to import to DealMachine
        output/daily/<date>_needs_address.csv      no city/zip found - check by hand
        output/daily/latest_dealmachine.csv        copy of the newest batch (fixed URL)

USAGE
    python daily_dealmachine.py [--since 2026-12-07T06:00:00Z] [--workers 8] [--max-minutes 240]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from hidalgo_tax_checker import HidalgoTaxChecker

CENTRAL = ZoneInfo("America/Chicago")
OUT_DIR = Path("output/daily")
STATE = OUT_DIR / "state.json"
GEO_CSV = "input/geo_ids.csv"
STATUS_CSV = Path("input/crawl_status.csv")
CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
CENSUS_BATCH = 2000

GLUED = re.compile(r"(?<=[^\n])(?=[A-Z0-9]{5}-[0-9A-Z]{2}-[0-9A-Z]{3}-[0-9A-Z]{4}-[0-9A-Z]{2},)")
PUBLIC_OWNER = re.compile(
    r"\b(UNITED STATES|STATE OF TEXAS|CITY OF|COUNTY OF|HIDALGO COUNTY|ISD\b|INDEPENDENT SCHOOL|"
    r"SCHOOL DIST|DRAINAGE DIST|IRRIGATION DIST|WATER DIST|WATER SUPPLY|HOUSING AUTHORITY|"
    r"TXDOT|DEPARTMENT OF|DEPT OF|UNIVERSITY|COLLEGE|NAVIGATION DIST)")
ENTITY = re.compile(r"\b(LLC|L L C|INC|CORP|CORPORATION|CO\b|COMPANY|LTD|LP\b|LLP|TRUST|TRUSTEE|ESTATE OF|"
                    r"CHURCH|MINISTR|BANK|PARTNERS|PARTNERSHIP|HOLDINGS|INVESTMENTS|PROPERTIES|ASSOC|"
                    r"FOUNDATION|ENTERPRISES|GROUP|VENTURES|REALTY|DEVELOPMENT)\b")
STREET_ONLY = re.compile(r"^[A-Z][A-Z .'-]*$")   # e.g. "CEDRO DR" with no house number

HEADER = ["Property Address", "City", "State", "Zip", "Owner Name", "Owner Type",
          "Total Due", "Prior Year Due", "Current Due", "Geo ID", "Date Added"]


# ---------------------------------------------------------------- git helpers
def git(*args) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def geo_csv_at(rev: str) -> dict[str, list[str]]:
    p = subprocess.run(["git", "show", f"{rev}:{GEO_CSV}"], capture_output=True, text=True, encoding="utf-8")
    text = GLUED.sub("\n", (p.stdout if p.returncode == 0 else "").replace("\r\n", "\n").lstrip("﻿"))
    rows = {}
    for r in csv.reader(text.split("\n")[1:]):
        if r and r[0].strip():
            rows[r[0].strip()] = r
    return rows


def new_leads(last_sha: str | None, since: str) -> tuple[list[dict], str | None]:
    """Leads added to geo_ids.csv after last_sha (or after `since` on the first run)."""
    rng = [f"{last_sha}..HEAD"] if last_sha else [f"--since={since}", "HEAD"]
    log = git("log", *rng, "--reverse", "--format=%H%x09%cI", "--", GEO_CSV).strip().splitlines()
    if not log:
        return [], last_sha
    commits = [l.split("\t") for l in log]
    prev = geo_csv_at(last_sha or commits[0][0] + "^")
    leads = []
    for sha, when in commits:
        cur = geo_csv_at(sha)
        day = datetime.fromisoformat(when).astimezone(CENTRAL).date().isoformat()
        for gid, f in cur.items():
            if gid not in prev:
                leads.append({"gid": gid, "owner": f[1] if len(f) > 1 else "",
                              "addr": f[2] if len(f) > 2 else "", "city": f[3] if len(f) > 3 else "",
                              "day": day})
        prev = cur
    return leads, commits[-1][0]


# ---------------------------------------------------------------- tax status
def load_status_sidecar() -> dict[str, dict]:
    if not STATUS_CSV.exists():
        return {}
    with STATUS_CSV.open(newline="", encoding="utf-8") as f:
        return {r["Geo ID"]: r for r in csv.DictReader(f)}


def live_check(todo: list[dict], workers: int, max_minutes: float) -> dict[str, dict]:
    deadline = time.time() + max_minutes * 60
    lock, out, idx = threading.Lock(), {}, {"i": 0}

    def worker():
        checker = HidalgoTaxChecker()
        while True:
            with lock:
                if idx["i"] >= len(todo) or time.time() >= deadline:
                    return
                lead = todo[idx["i"]]
                idx["i"] += 1
            rec = checker.check(lead["gid"], source_owner=lead["owner"],
                                source_address=lead["addr"], source_city=lead["city"])
            if rec.status == "error":
                continue
            with lock:
                out[lead["gid"]] = {
                    "Status": rec.status, "Total Due": f"{rec.total_amount_due:.2f}",
                    "Prior Year Due": f"{rec.prior_year_amount_due:.2f}",
                    "Current Due": f"{rec.current_amount_due:.2f}",
                    "Owner Name": rec.owner_name, "Property Address": rec.property_site_address,
                }
                if len(out) % 500 == 0:
                    print(f"  live-checked {len(out)}/{len(todo)}", flush=True)

    threads = [threading.Thread(target=worker) for _ in range(max(1, workers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


# ---------------------------------------------------------------- address fill
def subdivision_cities() -> dict[str, str]:
    """Most common city per subdivision code (first 5 chars of the Geo ID)."""
    counts: dict[str, Counter] = {}
    for gid, f in geo_csv_at("HEAD").items():
        city = (f[3] if len(f) > 3 else "").strip()
        if city:
            counts.setdefault(gid[:5], Counter())[city] += 1
    return {code: c.most_common(1)[0][0] for code, c in counts.items()}


def census_geocode(rows: list[dict]) -> None:
    """Fill Zip (and confirm City) in place via the Census batch geocoder."""
    todo = [r for r in rows if r["City"] and not r["Zip"]]
    for start in range(0, len(todo), CENSUS_BATCH):
        chunk = todo[start:start + CENSUS_BATCH]
        buf = io.StringIO()
        w = csv.writer(buf)
        for i, r in enumerate(chunk):
            w.writerow([i, r["Property Address"], r["City"], "TX", ""])
        for attempt in range(3):
            try:
                resp = requests.post(CENSUS_URL, timeout=600,
                                     files={"addressFile": ("a.csv", buf.getvalue(), "text/csv")},
                                     data={"benchmark": "Public_AR_Current"})
                resp.raise_for_status()
                break
            except requests.RequestException as exc:
                print(f"  census batch failed ({exc}), retrying")
                time.sleep(15 * (attempt + 1))
        else:
            continue
        matched = 0
        for rec in csv.reader(io.StringIO(resp.text)):
            if len(rec) < 5 or rec[2] != "Match":
                continue
            parts = [p.strip() for p in rec[4].split(",")]   # STREET, CITY, ST, ZIP
            if len(parts) >= 4 and re.fullmatch(r"\d{5}", parts[-1]):
                r = chunk[int(rec[0])]
                r["Zip"] = parts[-1]
                matched += 1
        print(f"  census: {matched}/{len(chunk)} zips found")


# ---------------------------------------------------------------- main
def owner_type(name: str) -> str:
    n = name.upper()
    if PUBLIC_OWNER.search(n):
        return "public"
    return "company" if ENTITY.search(n) else "person"


CUTOFF = dtime(7, 0)   # leads found after 7:00am CST go into the next morning's file


def batch_date(now: datetime) -> str:
    """The weekday morning this run's leads are dialed: today before 7am, else the next weekday."""
    d = now.date() if now.time() < CUTOFF else now.date() + timedelta(days=1)
    while d.weekday() >= 5:            # Sat/Sun -> Monday
        d += timedelta(days=1)
    return d.isoformat()


def merge_into(path: Path, rows: list[dict]) -> list[dict]:
    """Add rows to an existing batch file (one row per Geo ID), most owed first."""
    old = []
    if path.exists():
        with path.open(newline="", encoding="utf-8-sig") as f:
            old = list(csv.DictReader(f))
    seen = {r["Geo ID"] for r in old}
    merged = old + [r for r in rows if r["Geo ID"] not in seen]
    merged.sort(key=lambda r: -float(r["Total Due"] or 0))
    return merged


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=HEADER, lineterminator="\r\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="2026-12-07T06:00:00Z", help="first-run start (UTC)")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-minutes", type=float, default=240)
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    pending = state.get("pending", [])

    leads, head_sha = new_leads(state.get("last_sha"), args.since)
    leads = pending + [l for l in leads if l["gid"] not in {p["gid"] for p in pending}]
    print(f"{len(pending)} carried over + new = {len(leads)} leads to process")

    status = load_status_sidecar()
    todo = [l for l in leads if l["gid"] not in status]
    if todo:
        print(f"{len(todo)} leads need a live tax check")
        status.update(live_check(todo, args.workers, args.max_minutes))
    unchecked = [l for l in leads if l["gid"] not in status]

    city_by_sub = subdivision_cities()
    rows = []
    for l in leads:
        s = status.get(l["gid"])
        if not s or not s["Status"].startswith("delinquent"):
            continue
        owner = (s.get("Owner Name") or l["owner"]).strip()
        otype = owner_type(owner)
        if otype == "public":
            continue
        addr = (l["addr"] or s.get("Property Address") or "").strip()
        city = l["city"].strip() or city_by_sub.get(l["gid"][:5], "")
        rows.append({"Property Address": addr, "City": city.title(), "State": "TX", "Zip": "",
                     "Owner Name": owner, "Owner Type": otype,
                     "Total Due": s["Total Due"], "Prior Year Due": s["Prior Year Due"],
                     "Current Due": s["Current Due"], "Geo ID": l["gid"], "Date Added": l["day"]})

    census_geocode(rows)

    def good(r):
        return r["Property Address"] and not STREET_ONLY.match(r["Property Address"]) and (r["City"] or r["Zip"])

    ready = [r for r in rows if good(r)]
    needs = [r for r in rows if not good(r)]

    batch = batch_date(datetime.now(CENTRAL))
    ready_path = OUT_DIR / f"{batch}_dealmachine.csv"
    needs_path = OUT_DIR / f"{batch}_needs_address.csv"
    ready_all = merge_into(ready_path, ready)
    needs_all = merge_into(needs_path, needs)
    if ready_all or needs_all:
        write_csv(ready_path, ready_all)
        write_csv(needs_path, needs_all)
        write_csv(OUT_DIR / "latest_dealmachine.csv", ready_all)

    state = {"last_sha": head_sha, "pending": unchecked, "last_run": datetime.now(timezone.utc).isoformat(),
             "last_file": ready_path.name,
             "last_counts": {"leads": len(leads), "delinquent": len(rows), "ready": len(ready),
                             "needs_address": len(needs), "carried_over": len(unchecked),
                             "batch_total": len(ready_all)}}
    STATE.write_text(json.dumps(state, indent=1))
    print(json.dumps(state["last_counts"]))


if __name__ == "__main__":
    main()
