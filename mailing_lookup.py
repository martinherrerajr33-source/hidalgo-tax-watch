#!/usr/bin/env python3
"""
mailing_lookup.py - find absentee owners among tax-delinquent parcels that have no mailing address on file.

Most delinquent parcels in input/crawl_status.csv have only one reason to sell (behind on taxes) because
the crawl never stored the owner's mailing address. This looks each one up on the county tax site, one at
a time with a pause between requests, and keeps the answers in data/mailing_lookup.json so later runs
pick up where the last one stopped.

A parcel becomes a two-reason lead (Behind on taxes + Owner lives elsewhere) when the mailing address is
out of state, outside the Valley, or a different local street, and the owner has no homestead exemption.

OUTPUT
    data/mailing_lookup.json              every lookup so far
    output/stacked/absentee_tax_ready.csv DealMachine-ready rows (not already in the stacked files)

USAGE
    python mailing_lookup.py --max-minutes 300 --delay 2.0
"""

import argparse
import csv
import inspect
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import stack_leads as s

CACHE = Path("data/mailing_lookup.json")
OUT = Path("output/stacked/absentee_tax_ready.csv")
COLS = ["Property Address", "City", "State", "Zip", "Owner Name", "Mailing Address", "Priority",
        "Reasons to Sell", "Tax Owed", "Market Value", "Notes", "Owner Lives", "Geo ID"]
HOMESTEAD = re.compile(r"\bHS\b|HOMESTEAD|HOMESTD|\bHMSTD\b|\bOV65\b|OVER 65", re.I)   # same as run_distress.py, plus over-65


def single_reason_stack():
    """stack() with the two-reason rule turned off, so one-reason parcels come back too."""
    src = inspect.getsource(s.stack).replace(
        'if len(reasons) < 2 and "Pre-foreclosure" not in reasons:', 'if len(reasons) < 1:')
    ns = dict(vars(s))
    exec(src, ns)
    return ns["stack"]


def targets():
    one = single_reason_stack()
    extra, liens = s.load_extra(), s.name_liens()
    have = set()
    for f in ("all_current.csv", "needs_address.csv", "heirship_current.csv", "latest_new.csv"):
        p = Path("output/stacked") / f
        if p.exists():
            have |= {r["Geo ID"] for r in s.read_csv(p)}
    rows = []
    for p in s.candidates():
        r = one(p, extra, liens)
        if (r and not r["_death"] and r["Reasons"] == 1 and r["Why"] == "Behind on taxes"
                and not r["Mailing Address"] and r["Geo ID"] not in have and s.addr_key(r["Property Address"])):
            rows.append(r)
    return sorted(rows, key=lambda r: -float(r["Tax Owed"]))


def is_homestead(exemptions: str) -> bool:
    return bool(HOMESTEAD.search(exemptions or ""))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-minutes", type=float, default=300)
    ap.add_argument("--delay", type=float, default=2.0, help="seconds between requests to the tax site")
    ap.add_argument("--no-lookup", action="store_true", help="only rebuild the output file")
    args = ap.parse_args()

    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    rows = targets()
    todo = [r for r in rows if r["Geo ID"] not in cache]
    print(f"{len(rows)} tax-only parcels with no mailing address; {len(rows) - len(todo)} already looked up, {len(todo)} to go")

    if not args.no_lookup and todo:
        from hidalgo_tax_checker import HidalgoTaxChecker
        checker = HidalgoTaxChecker(delay_seconds=args.delay)
        stop = time.monotonic() + args.max_minutes * 60
        done = errors = 0
        for r in todo:
            if time.monotonic() > stop:
                break
            rec = checker.check(r["Geo ID"])
            if rec.status == "error":
                errors += 1
                if errors >= 25 and errors > done:      # the site is down or turning us away: stop for today
                    print("Too many errors, stopping early")
                    break
                continue
            cache[r["Geo ID"]] = {"checked": datetime.now(timezone.utc).date().isoformat(), "status": rec.status,
                                  "owner_name": rec.owner_name, "owner_mailing": rec.owner_address,
                                  "exemptions": rec.exemptions, "total_due": rec.total_amount_due}
            done += 1
            if done % 50 == 0:
                CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
                print(f"  {done} looked up")
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
        print(f"Looked up {done} this run ({errors} errors); {len(todo) - done} left")

    sub_city = s.subdivision_cities()
    cities = set(sub_city.values()) | {"MCALLEN", "MISSION", "EDINBURG", "PHARR"}
    out, seen = [], set()
    for r in rows:
        c = cache.get(r["Geo ID"])
        if not c or c["status"] != "delinquent" or is_homestead(c["exemptions"]):
            continue
        lives = s.where_owner_lives(r["Property Address"], c["owner_mailing"])
        if not lives:
            continue
        city, z = s.mail_city_zip(r["Property Address"], c["owner_mailing"], cities)
        city = (city or r["City"] or sub_city.get(r["Geo ID"][:5], "")).title().replace("Mcallen", "McAllen")
        k = (s.addr_key(r["Property Address"]), city)
        if k in seen or not (city or z):
            continue
        seen.add(k)
        owed = float(c["total_due"] or r["Tax Owed"])
        notes = [n for n in r["Title Notes"].split("; ") if n and not n.startswith("Taxes $")]
        out.append({"Property Address": r["Property Address"], "City": city, "State": "TX", "Zip": z,
                    "Owner Name": c["owner_name"] or r["Owner Name"], "Mailing Address": c["owner_mailing"],
                    "Priority": "B", "Reasons to Sell": "Behind on taxes + Owner lives elsewhere",
                    "Tax Owed": f"{owed:.2f}", "Market Value": r["Market Value"],
                    "Notes": "; ".join([f"Taxes ${owed:,.0f} to pay off"] + notes), "Owner Lives": lives, "Geo ID": r["Geo ID"]})
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, COLS, lineterminator="\r\n")
        w.writeheader()
        w.writerows(out)
    print(f"{len(out)} absentee tax-delinquent leads in {OUT}")


if __name__ == "__main__":
    main()
