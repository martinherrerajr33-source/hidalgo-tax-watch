#!/usr/bin/env python3
"""
export_leads.py - build a checked lead export for a date window.

Finds every property the overnight crawler added to input/geo_ids.csv between
--since and --until (from git history), runs a live tax check on each, and
writes two CSVs (DealMachine-friendly):

    output/export_<tag>_all.csv          every lead, delinquent first
    output/export_<tag>_delinquent.csv   status = delinquent only

Resumable: rows already checked in output/export_<tag>_all.csv are reused, so
if --max-minutes runs out just run it again. Needs a full-history checkout
(actions/checkout fetch-depth: 0).

USAGE
    python export_leads.py --since 2026-12-04T06:00:00Z --until 2026-12-07T06:00:00Z \
        --tag dec4-6 [--workers 8] [--max-minutes 300]
"""

import argparse
import csv
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from hidalgo_tax_checker import HidalgoTaxChecker

GLUED = re.compile(r"(?<=[^\n])(?=[A-Z0-9]{5}-[0-9A-Z]{2}-[0-9A-Z]{3}-[0-9A-Z]{4}-[0-9A-Z]{2},)")
CENTRAL = ZoneInfo("America/Chicago")
HEADER = ["Property Address", "City", "State", "Zip", "Owner Name", "Geo ID", "Date Added",
          "Status", "Total Due", "Prior Year Due", "Current Due", "Account #", "Checked At"]


def run_git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def show_csv(rev):
    p = subprocess.run(["git", "show", f"{rev}:input/geo_ids.csv"], capture_output=True, text=True, encoding="utf-8")
    return p.stdout if p.returncode == 0 else ""


def parse(text):
    text = GLUED.sub("\n", text.replace("\r\n", "\n").lstrip("﻿"))
    rows = {}
    for r in csv.reader(text.split("\n")[1:]):
        if r and r[0].strip():
            rows[r[0].strip()] = r
    return rows


def find_leads(since, until):
    log = run_git("log", f"--since={since}", f"--until={until}", "--reverse",
                  "--format=%H%x09%cI", "--", "input/geo_ids.csv").strip().splitlines()
    if not log:
        return []
    commits = [l.split("\t") for l in log]
    prev = parse(show_csv(commits[0][0] + "^"))
    leads = []
    for sha, when in commits:
        cur = parse(show_csv(sha))
        day = datetime.fromisoformat(when).astimezone(CENTRAL).date().isoformat()
        for gid, f in cur.items():
            if gid not in prev:
                leads.append({"gid": gid, "owner": f[1] if len(f) > 1 else "",
                              "addr": f[2] if len(f) > 2 else "", "city": f[3] if len(f) > 3 else "",
                              "day": day})
        prev = cur
    return leads


def load_done(path):
    done = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("Status") and r["Status"] != "error":
                    done[r["Geo ID"]] = r
    return done


def fnum(v):
    try:
        return float(v or 0)
    except ValueError:
        return 0.0


def write_outputs(out_dir, tag, leads, done):
    rows = [done[l["gid"]] for l in leads if l["gid"] in done]
    rows.sort(key=lambda r: (not r["Status"].startswith("delinquent"), -fnum(r["Total Due"])))
    for name, subset in (("all", rows),
                         ("delinquent", [r for r in rows if r["Status"].startswith("delinquent")])):
        p = out_dir / f"export_{tag}_{name}.csv"
        with p.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=HEADER, lineterminator="\r\n")
            w.writeheader()
            w.writerows(subset)
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", required=True)
    ap.add_argument("--until", required=True)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-minutes", type=float, default=300)
    ap.add_argument("--delay", type=float, default=0.8)
    args = ap.parse_args()

    out_dir = Path("output")
    out_dir.mkdir(exist_ok=True)
    all_path = out_dir / f"export_{args.tag}_all.csv"

    leads = find_leads(args.since, args.until)
    if not leads:
        print("No crawler commits / leads in that window.")
        sys.exit(1)
    done = load_done(all_path)
    todo = [l for l in leads if l["gid"] not in done]
    print(f"{len(leads)} leads in window | {len(done)} already checked | {len(todo)} to check")

    deadline = time.time() + args.max_minutes * 60
    lock = threading.Lock()
    state = {"i": 0, "n": 0}

    def worker():
        checker = HidalgoTaxChecker(delay_seconds=args.delay)
        while True:
            with lock:
                if state["i"] >= len(todo) or time.time() >= deadline:
                    return
                lead = todo[state["i"]]
                state["i"] += 1
            rec = checker.check(lead["gid"], source_owner=lead["owner"],
                                source_address=lead["addr"], source_city=lead["city"])
            row = {
                "Property Address": rec.property_site_address or lead["addr"],
                "City": lead["city"], "State": "TX", "Zip": "",
                "Owner Name": rec.owner_name or lead["owner"],
                "Geo ID": lead["gid"], "Date Added": lead["day"],
                "Status": rec.status,
                "Total Due": f"{rec.total_amount_due:.2f}",
                "Prior Year Due": f"{rec.prior_year_amount_due:.2f}",
                "Current Due": f"{rec.current_amount_due:.2f}",
                "Account #": rec.account_number or "", "Checked At": rec.checked_at,
            }
            with lock:
                if rec.status != "error":
                    done[lead["gid"]] = row
                state["n"] += 1
                if state["n"] % 500 == 0:
                    write_outputs(out_dir, args.tag, leads, done)
                    print(f"  checked {state['n']}/{len(todo)}", flush=True)

    threads = [threading.Thread(target=worker) for _ in range(max(1, args.workers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    rows = write_outputs(out_dir, args.tag, leads, done)
    delinq = [r for r in rows if r["Status"].startswith("delinquent")]
    remaining = len(leads) - len(rows)
    print(f"\nChecked {len(rows)}/{len(leads)} leads ({remaining} left - re-run to resume)")
    print(f"Delinquent: {len(delinq)} | total owed ${sum(fnum(r['Total Due']) for r in delinq):,.2f}")
    by = {}
    for r in rows:
        by[r["Status"]] = by.get(r["Status"], 0) + 1
    print("By status:", by)


if __name__ == "__main__":
    main()
