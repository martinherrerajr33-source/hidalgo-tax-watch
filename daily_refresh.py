#!/usr/bin/env python3
"""
daily_refresh.py - the nightly Tax Watch refresh.

Keeps a compact "known status" file for every tracked property
(state/known.csv.gz, saved on its own git branch between runs), re-verifies
what matters most each night, and publishes the dashboard data.

EACH RUN, IN PRIORITY ORDER
  1. every known-delinquent property not verified in the last 18h  (oldest first)
  2. properties never checked
  3. current-due properties, stalest first   <- rotates through the whole list
     over time and catches ones that turn delinquent (flagged NEW)
  4. everything else (paid up / not found), stalest first
Stops taking work at --max-minutes; unfinished rows simply keep their last
result and are first in line next time.

PUBLISHES  dashboard/data.json  - delinquent properties only (government /
public owners excluded), each with Owner Type and a NEW flag (first seen
delinquent within the last day), plus summary counts and run health.

FIRST RUN seeds the state from the data already in the repo (results.csv,
crawl_status.csv, the lead exports and the daily DealMachine files).

USAGE
    python daily_refresh.py [--workers 10] [--max-minutes 150] [--force]
"""

from __future__ import annotations

import argparse
import csv
import glob
import gzip
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from hidalgo_tax_checker import HidalgoTaxChecker

CENTRAL = ZoneInfo("America/Chicago")
STATE_DIR = Path("state")
STATE_CSV = STATE_DIR / "known.csv.gz"
META_JSON = STATE_DIR / "meta.json"
GEO_CSV = Path("input/geo_ids.csv")

COLS = ["Geo ID", "Status", "Total Due", "Prior Year Due", "Current Due", "Owner Name",
        "Property Address", "City", "Account #", "Checked At", "First Delinquent"]

GLUED = re.compile(r"(?<=[^\n])(?=[A-Z0-9]{5}-[0-9A-Z]{2}-[0-9A-Z]{3}-[0-9A-Z]{4}-[0-9A-Z]{2},)")
PUBLIC_OWNER = re.compile(
    r"\b(UNITED STATES|STATE OF TEXAS|CITY OF|COUNTY OF|HIDALGO COUNTY|ISD\b|INDEPENDENT SCHOOL|"
    r"SCHOOL DIST|DRAINAGE DIST|IRRIGATION DIST|WATER DIST|WATER SUPPLY|HOUSING AUTHORITY|"
    r"TXDOT|DEPARTMENT OF|DEPT OF|UNIVERSITY|COLLEGE|NAVIGATION DIST)")
ENTITY = re.compile(r"\b(LLC|L L C|INC|CORP|CORPORATION|CO\b|COMPANY|LTD|LP\b|LLP|TRUST|TRUSTEE|ESTATE OF|"
                    r"CHURCH|MINISTR|BANK|PARTNERS|PARTNERSHIP|HOLDINGS|INVESTMENTS|PROPERTIES|ASSOC|"
                    r"FOUNDATION|ENTERPRISES|GROUP|VENTURES|REALTY|DEVELOPMENT)\b")

CHECKPOINT_EVERY = 4000
MAX_CONSEC_ERRORS = 60


# ------------------------------------------------------------------ helpers
def owner_type(name: str) -> str:
    n = (name or "").upper()
    if PUBLIC_OWNER.search(n):
        return "public"
    return "company" if ENTITY.search(n) else "person"


def norm_status(s: str) -> str:
    return (s or "").replace("_multi_match", "").strip()


def ts(s: str) -> float:
    try:
        return datetime.fromisoformat(s).timestamp()
    except (ValueError, TypeError):
        return 0.0


def money(v) -> str:
    try:
        return f"{float(v or 0):.2f}"
    except (ValueError, TypeError):
        return "0.00"


def blank_row(gid, owner="", addr="", city=""):
    return {"Geo ID": gid, "Status": "", "Total Due": "0.00", "Prior Year Due": "0.00",
            "Current Due": "0.00", "Owner Name": owner, "Property Address": addr, "City": city,
            "Account #": "", "Checked At": "", "First Delinquent": ""}


def set_output(key: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


# ------------------------------------------------------------------ inputs
def read_geo() -> dict[str, tuple[str, str, str]]:
    text = GEO_CSV.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    text = GLUED.sub("\n", text)
    out: dict[str, tuple[str, str, str]] = {}
    for r in csv.reader(text.split("\n")[1:]):
        if r and r[0].strip() and r[0].strip() not in out:
            out[r[0].strip()] = (r[1] if len(r) > 1 else "", r[2] if len(r) > 2 else "",
                                 r[3] if len(r) > 3 else "")
    return out


def apply(rows, gid, status, total, prior, cur, owner, addr, city, acct, checked):
    """Merge one observation into the state if it's newer than what we have."""
    r = rows.get(gid)
    status = norm_status(status)
    if r is None or not status:
        return
    if r["Checked At"] and ts(checked) <= ts(r["Checked At"]):
        return
    r["Status"] = status
    r["Total Due"], r["Prior Year Due"], r["Current Due"] = money(total), money(prior), money(cur)
    r["Owner Name"] = owner or r["Owner Name"]
    r["Property Address"] = addr or r["Property Address"]
    r["City"] = city or r["City"]
    r["Account #"] = acct or r["Account #"]
    r["Checked At"] = checked


def read_csv_rows(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            yield from csv.DictReader(f)
    except FileNotFoundError:
        return


def seed_state(geo) -> dict[str, dict]:
    """Build the starting state from everything the repo already knows."""
    rows = {g: blank_row(g, *v) for g, v in geo.items()}
    n0 = 0
    for r in read_csv_rows("output/results.csv"):
        apply(rows, r.get("cad_reference", ""), r.get("status"), r.get("total_amount_due"),
              r.get("prior_year_amount_due"), r.get("current_amount_due"),
              r.get("owner_name") or r.get("source_owner"),
              r.get("property_site_address") or r.get("source_address"), r.get("source_city"),
              r.get("account_number"), r.get("checked_at", ""))
    for r in read_csv_rows("input/crawl_status.csv"):
        apply(rows, r.get("Geo ID", ""), r.get("Status"), r.get("Total Due"), r.get("Prior Year Due"),
              r.get("Current Due"), r.get("Owner Name"), r.get("Property Address"), "", "",
              r.get("Checked At", ""))
    for path in glob.glob("output/export_*_all.csv"):
        for r in read_csv_rows(path):
            apply(rows, r.get("Geo ID", ""), r.get("Status"), r.get("Total Due"), r.get("Prior Year Due"),
                  r.get("Current Due"), r.get("Owner Name"), r.get("Property Address"), r.get("City"),
                  r.get("Account #"), r.get("Checked At", ""))
    for path in glob.glob("output/daily/20*_*.csv"):          # delinquent leads already vetted
        for r in read_csv_rows(path):
            d = (r.get("Date Added") or "")[:10]
            apply(rows, r.get("Geo ID", ""), "delinquent", r.get("Total Due"), r.get("Prior Year Due"),
                  r.get("Current Due"), r.get("Owner Name"), r.get("Property Address"), r.get("City"), "",
                  f"{d}T12:00:00+00:00" if d else "")
    print(f"Seeded state: {sum(1 for r in rows.values() if r['Status'])} of {len(rows)} properties have a known status")
    return rows


def load_state(geo) -> dict[str, dict]:
    if not STATE_CSV.exists() or STATE_CSV.stat().st_size == 0:
        print("No saved state found - seeding from repo data.")
        return seed_state(geo)
    rows: dict[str, dict] = {}
    with gzip.open(STATE_CSV, "rt", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["Geo ID"] in geo:
                rows[r["Geo ID"]] = r
    added = 0
    for g, v in geo.items():                                  # new leads from the crawler
        if g not in rows:
            rows[g] = blank_row(g, *v)
            added += 1
    print(f"Loaded state: {len(rows)} properties ({added} new since last run)")
    return rows


def save_state(rows) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    tmp = STATE_CSV.with_suffix(".tmp")
    with gzip.open(tmp, "wt", newline="", encoding="utf-8", compresslevel=6) as f:
        w = csv.DictWriter(f, fieldnames=COLS, lineterminator="\n")
        w.writeheader()
        for g in sorted(rows):
            w.writerow(rows[g])
    tmp.replace(STATE_CSV)


# ------------------------------------------------------------------ the check
def build_queue(rows, now_ts, stale_hours):
    cut = now_ts - stale_hours * 3600
    b0, b1, b2, b3 = [], [], [], []
    for g, r in rows.items():
        s, t = r["Status"], ts(r["Checked At"])
        if s == "delinquent":
            if t < cut:
                b0.append((t, g))
        elif s == "":
            b1.append((0, g))
        elif s == "current_due":
            b2.append((t, g))
        else:
            b3.append((t, g))
    for b in (b0, b1, b2, b3):
        b.sort()
    return [g for _, g in b0 + b1 + b2 + b3], {"stale_delinquent": len(b0), "unchecked": len(b1),
                                                 "current_due": len(b2), "other": len(b3)}


def run_checks(rows, queue, geo, args, stats):
    deadline = time.time() + args.max_minutes * 60
    lock = threading.Lock()
    st = {"i": 0, "consec": 0, "abort": False}
    today = datetime.now(CENTRAL).date().isoformat()

    def worker():
        checker = HidalgoTaxChecker(delay_seconds=args.delay)
        while True:
            with lock:
                if st["abort"] or st["i"] >= len(queue) or time.time() >= deadline:
                    return
                gid = queue[st["i"]]
                st["i"] += 1
            owner, addr, city = geo.get(gid, ("", "", ""))
            try:
                rec = checker.check(gid, source_owner=owner, source_address=addr, source_city=city)
                bad = rec.status in ("error", "unknown")
            except Exception:
                rec, bad = None, True
            with lock:
                if bad:
                    stats["errors"] += 1
                    st["consec"] += 1
                    if st["consec"] >= MAX_CONSEC_ERRORS:
                        st["abort"] = True
                        stats["aborted"] = True
                    continue
                st["consec"] = 0
                stats["checked"] += 1
                r = rows[gid]
                new_status = norm_status(rec.status)
                old_status = r["Status"]
                if new_status == "delinquent" and old_status != "delinquent":
                    r["First Delinquent"] = today
                    stats["newly_delinquent"] += 1
                if old_status == "delinquent" and new_status != "delinquent":
                    stats["cured"] += 1
                    r["First Delinquent"] = ""
                r["Status"] = new_status
                r["Total Due"] = money(rec.total_amount_due)
                r["Prior Year Due"] = money(rec.prior_year_amount_due)
                r["Current Due"] = money(rec.current_amount_due)
                r["Owner Name"] = rec.owner_name or r["Owner Name"]
                r["Property Address"] = rec.property_site_address or r["Property Address"]
                r["Account #"] = rec.account_number or r["Account #"]
                r["Checked At"] = rec.checked_at
                if stats["checked"] % 500 == 0:
                    print(f"  checked {stats['checked']} (queue position {st['i']}/{len(queue)}, "
                          f"{stats['errors']} errors)", flush=True)
                if stats["checked"] % CHECKPOINT_EVERY == 0:
                    save_state(rows)

    threads = [threading.Thread(target=worker) for _ in range(max(1, args.workers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stats["queue_remaining"] = max(0, len(queue) - st["i"])


# ------------------------------------------------------------------ publish
def publish(rows, geo, stats, dashboard_dir: Path, started: float) -> dict:
    today = datetime.now(CENTRAL).date()
    codes: dict[str, Counter] = {}
    for g, (_, _, city) in geo.items():
        if city.strip():
            codes.setdefault(g[:5], Counter())[city.strip()] += 1
    city_by_sub = {c: cnt.most_common(1)[0][0] for c, cnt in codes.items()}

    counts = Counter(r["Status"] or "unchecked" for r in rows.values())
    props, public_ex, owed, new_count = [], 0, 0.0, 0
    ages = []
    now_ts = time.time()
    for g, r in rows.items():
        if r["Status"] != "delinquent":
            continue
        otype = owner_type(r["Owner Name"])
        if otype == "public":
            public_ex += 1
            continue
        fd = r["First Delinquent"]
        try:
            is_new = bool(fd) and (today - date.fromisoformat(fd)).days <= 1
        except ValueError:
            is_new = False
        total = float(r["Total Due"] or 0)
        owed += total
        new_count += is_new
        ages.append((now_ts - ts(r["Checked At"])) / 3600)
        props.append({
            "cad_reference": g, "account_number": r["Account #"], "owner_name": r["Owner Name"],
            "property_site_address": r["Property Address"],
            "source_city": (r["City"] or city_by_sub.get(g[:5], "")).title(),
            "status": "delinquent", "owner_type": otype,
            "total_amount_due": total, "prior_year_amount_due": float(r["Prior Year Due"] or 0),
            "current_amount_due": float(r["Current Due"] or 0),
            "checked_at": r["Checked At"], "first_delinquent": fd, "is_new": is_new,
        })
    props.sort(key=lambda p: -p["total_amount_due"])
    ages.sort()
    fresh = sum(1 for a in ages if a <= 36)
    err_rate = stats["errors"] / max(1, stats["errors"] + stats["checked"])
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "delinquent_count": len(props), "total_delinquent_amount": round(owed, 2),
            "new_count": new_count, "tracked_count": len(rows),
            "public_excluded": public_ex, "current_due_count": counts["current_due"],
            "paid_up_count": counts["paid_up"], "unchecked_count": counts["unchecked"],
            "verified_36h_pct": round(100 * fresh / len(ages), 1) if ages else 100.0,
            "oldest_delinquent_check_hours": round(ages[-1], 1) if ages else 0,
        },
        "run": {**stats, "error_rate": round(err_rate, 3),
                "minutes": round((time.time() - started) / 60, 1)},
        "properties": props,
    }
    dashboard_dir.mkdir(parents=True, exist_ok=True)
    (dashboard_dir / "data.json").write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    return payload


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--max-minutes", type=float, default=150)
    ap.add_argument("--delay", type=float, default=0.8)
    ap.add_argument("--delinquent-max-age-hours", type=float, default=18)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dashboard-dir", default="dashboard")
    args = ap.parse_args()
    started = time.time()

    meta = {}
    if META_JSON.exists():
        try:
            meta = json.loads(META_JSON.read_text())
        except ValueError:
            meta = {}
    last = ts(meta.get("last_finished_utc", ""))
    # One refresh per night cycle. A cycle starts at 10pm Central, so a midday manual
    # run never blocks the overnight one, but once tonight's run is done the other
    # triggers skip.
    now_c = datetime.now(CENTRAL)
    cycle = now_c.replace(hour=22, minute=0, second=0, microsecond=0)
    if now_c < cycle:
        cycle -= timedelta(days=1)
    if not args.force and last and last >= cycle.timestamp():
        print(f"Already refreshed this cycle (finished {(started - last) / 3600:.1f}h ago) - skipping "
              f"(use --force to override).")
        set_output("skipped", "true")
        return
    set_output("skipped", "false")

    geo = read_geo()
    rows = load_state(geo)
    queue, buckets = build_queue(rows, started, args.delinquent_max_age_hours)
    print(f"Queue: {len(queue)} total | {buckets}")

    stats = {"checked": 0, "errors": 0, "newly_delinquent": 0, "cured": 0,
             "aborted": False, "queue_total": len(queue), "queue_remaining": len(queue), **{f"q_{k}": v for k, v in buckets.items()}}
    run_checks(rows, queue, geo, args, stats)
    if stats["aborted"]:
        print("::warning::The tax site kept returning errors - stopped early. Existing data kept.")
    save_state(rows)

    payload = publish(rows, geo, stats, Path(args.dashboard_dir), started)
    META_JSON.write_text(json.dumps({
        "last_finished_utc": datetime.now(timezone.utc).isoformat(),
        "last_run": payload["run"], "summary": payload["summary"]}, indent=1))

    s = payload["summary"]
    print(f"\nDone in {payload['run']['minutes']} min: checked {stats['checked']}, errors {stats['errors']}, "
          f"newly delinquent {stats['newly_delinquent']}, cured {stats['cured']}, "
          f"left in queue {stats['queue_remaining']}")
    print(f"Dashboard: {s['delinquent_count']} delinquent (${s['total_delinquent_amount']:,.0f}), "
          f"{s['new_count']} new, {s['public_excluded']} public excluded, "
          f"{s['verified_36h_pct']}% verified in last 36h")


if __name__ == "__main__":
    main()
