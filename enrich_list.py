#!/usr/bin/env python3
"""
enrich_list.py - clean up an exported delinquent list for DealMachine / the VA.

Takes a CSV with at least: Property Address, City, Owner Name, Geo ID, Status,
Total Due, Prior Year Due, Current Due, Last Checked, and:

  1. keeps delinquent rows only
  2. drops government / public owners (same rule as daily_dealmachine.py)
  3. fills missing cities from neighbours in the same subdivision
  4. gets zip codes from the free US Census batch geocoder
  5. splits rows with no usable address into a separate needs-address file
  6. sorts by total owed and splits the rest into weekday batches for the VA

OUTPUT (output/)
    list_<tag>_ready.csv            all ready rows + Batch Date column
    list_<tag>_needs_address.csv    no usable city/zip - check by hand
    list_<tag>_daily/<date>.csv     one DealMachine-ready file per dialing day

USAGE
    python enrich_list.py --input input/lists/x.csv --tag dec27 --per-day 300
"""

import argparse
import csv
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import daily_dealmachine as dd

EXTRA = ["Last Checked", "Batch Date"]


def write(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\r\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def next_weekdays(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--per-day", type=int, default=300)
    args = ap.parse_args()

    city_by_sub = dd.subdivision_cities()
    rows, seen, dropped = [], set(), Counter()
    with open(args.input, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            gid = (r.get("Geo ID") or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            if not (r.get("Status") or "").startswith("delinquent"):
                dropped["not delinquent"] += 1
                continue
            owner = (r.get("Owner Name") or "").strip()
            otype = dd.owner_type(owner)
            if otype == "public":
                dropped["government/public owner"] += 1
                continue
            city = (r.get("City") or "").strip() or city_by_sub.get(gid[:5], "")
            rows.append({
                "Property Address": (r.get("Property Address") or "").strip(),
                "City": city.title(), "State": "TX", "Zip": "",
                "Owner Name": owner, "Owner Type": otype,
                "Total Due": r.get("Total Due") or "0", "Prior Year Due": r.get("Prior Year Due") or "0",
                "Current Due": r.get("Current Due") or "0", "Geo ID": gid,
                "Date Added": "", "Last Checked": r.get("Last Checked") or "",
            })

    dd.census_geocode(rows)

    def good(r):
        return (r["Property Address"] and not dd.STREET_ONLY.match(r["Property Address"])
                and (r["City"] or r["Zip"]))

    ready = sorted((r for r in rows if good(r)), key=lambda r: -float(r["Total Due"] or 0))
    needs = sorted((r for r in rows if not good(r)), key=lambda r: -float(r["Total Due"] or 0))

    days = next_weekdays(dd.datetime.now(dd.CENTRAL).date()
                         if dd.datetime.now(dd.CENTRAL).time() < dd.CUTOFF
                         else dd.datetime.now(dd.CENTRAL).date() + timedelta(days=1),
                         max(1, -(-len(ready) // args.per_day)))
    for i, r in enumerate(ready):
        r["Batch Date"] = days[i // args.per_day]

    out = Path("output")
    write(out / f"list_{args.tag}_ready.csv", ready, dd.HEADER + EXTRA)
    write(out / f"list_{args.tag}_needs_address.csv", needs, dd.HEADER + EXTRA)
    for day in days:
        write(out / f"list_{args.tag}_daily" / f"{day}.csv",
              [r for r in ready if r["Batch Date"] == day], dd.HEADER)

    print(f"Input rows: {len(seen)} | dropped: {dict(dropped)}")
    print(f"Ready: {len(ready)} | needs address: {len(needs)} | zips found: {sum(1 for r in ready if r['Zip'])}")
    print(f"Owner types (ready): {dict(Counter(r['Owner Type'] for r in ready))}")
    print(f"Batches: {len(days)} days, {days[0]} to {days[-1]}, up to {args.per_day}/day")


if __name__ == "__main__":
    main()
