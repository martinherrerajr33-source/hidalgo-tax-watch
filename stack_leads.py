#!/usr/bin/env python3
"""
stack_leads.py - stacked lead list for the high-priority dialer campaign.

Reads what Distress Watch and Tax Watch already collected, counts how many
DIFFERENT reasons to sell each property has, and writes DealMachine-ready files.

A property makes the list when it has 2+ reasons, or is in pre-foreclosure.
Reasons (each counts once, however many filings are behind it):
    Behind on taxes | Pre-foreclosure | City lien | Lawsuit on property
    Judgment or tax lien | Other lien | Bankruptcy | Divorce
    Owner lives elsewhere | one per file in input/extra_lists/

Not counted: taxes under an over-65/disabled DEFERRAL (the owner is allowed to
wait), tax suits where nothing is owed any more, mechanic's lien notes (normally
a home-improvement loan the owner chose), government land-taking suits. They still show in Title Notes.

Deceased owners / heirships go to a separate file. Companies, trusts, churches
and government owners are left out.

OUTPUT (output/stacked/)
    <date>_new.csv         leads that are new, or gained a reason, for that weekday morning
    latest_new.csv         copy of the newest of those (fixed name)
    all_current.csv        every stacked lead right now, best first
    heirship_current.csv   deceased owner / heirship leads
    needs_address.csv      stacked, but no house number or city - look up by hand
    state.json             what has already been sent, plus source freshness

Extra lists: drop any CSV with a "Property Address" (or "Address") column in
input/extra_lists/. The file name becomes the reason ("code-violations.csv").
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from daily_dealmachine import batch_date, census_geocode, owner_type

OUT = Path("output/stacked")
EXTRA = Path("input/extra_lists")
CENTRAL = ZoneInfo("America/Chicago")

REASON = {"pre_foreclosure": "Pre-foreclosure", "code_lien": "City lien", "lis_pendens": "Lawsuit on property",
          "tax_lien": "Judgment or tax lien", "judgment": "Judgment or tax lien",
          "child_support_lien": "Judgment or tax lien", "other_lien": "Other lien",
          "bankruptcy": "Bankruptcy", "divorce": "Divorce"}
WEIGHT = {"Pre-foreclosure": 40, "Behind on taxes": 25, "Lawsuit on property": 20, "City lien": 20,
          "Bankruptcy": 15, "Owner lives elsewhere": 15, "Judgment or tax lien": 12, "Divorce": 10, "Other lien": 8}
DEATH = {"heirship", "probate", "will_probate"}
ESTATE = re.compile(r"\b(ESTATE|EST OF|ET ?AL HEIRS|HEIRS|DECEASED|DEC'?D|EXE?CUTOR|EXECUTRIX)\b")
GOV_PLAINTIFF = re.compile(r"\b(STATE OF|COUNTY|CITY OF|DRAINAGE|DISTRICT|CITY|TOWN OF|ECONOMIC DEVELOPMENT)\b")
ORG = re.compile(r"\b(HOA|HOMEOWNERS?|OWNERS ASS|IGLESIA|TEMPLO|TEMPLE|MINISTERIOS?|LIVING TR|REVOCABLE|"
                 r"REV TR|FAMILY TR|TR|LLP|PLLC|BUILDERS?|HOMES|CONSTRUCTION|MANAGEMENT|MORTGAGE|FEDERAL|"
                 r"CITY|COUNTY|AUTHORITY|HABITAT|SERVICES|RENTALS?|CAPITAL|INVESTORS?)\b|\bL\.? ?L\.? ?C\b")
SUFFIX = {"STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "DRIVE": "DR", "LANE": "LN", "CIRCLE": "CIR",
          "COURT": "CT", "BOULEVARD": "BLVD", "HIGHWAY": "HWY", "PLACE": "PL", "BUSINESS": "BUS",
          "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W", "TRAIL": "TRL", "PARKWAY": "PKWY", "TERRACE": "TER"}
DROP = {"ST", "AVE", "RD", "DR", "LN", "CIR", "CT", "BLVD", "PL", "TRL", "PKWY", "TER", "N", "S", "E", "W"}
CSZ = re.compile(r"\b([A-Z]{2})\s+(\d{5})(?:-\d{4})?\s*$")

HEADER = ["Priority", "Reasons", "Why", "Property Address", "City", "State", "Zip", "Owner Name", "Mailing Address",
          "Owner Lives", "Tax Owed", "Market Value", "Title Notes", "Check Match", "Newest Filing",
          "Also In Tax List", "Geo ID", "Date Added"]


def tokens(addr: str) -> list[str]:
    a = re.sub(r"[^A-Z0-9/ ]", " ", (addr or "").upper())
    return [SUFFIX.get(t, t) for t in a.split()]


def addr_key(addr: str) -> str:
    """'817 E. Kelly Avenue' and '817 E KELLY AVE' -> the same key. Directions are kept."""
    t = tokens(addr)
    if not t or not t[0][0].isdigit():
        return ""
    return " ".join([t[0]] + [x for x in t[1:] if x not in DROP or x in "NSEW"])


def where_owner_lives(site: str, mailing: str) -> str:
    """'' = lives there / can't tell; otherwise 'Out of state', 'Outside the Valley', 'Different local address'."""
    m = CSZ.search((mailing or "").upper())
    if not m:
        return ""
    if m.group(1) != "TX":
        return "Out of state"
    if not m.group(2).startswith("785"):
        return "Outside the Valley"
    site_t, mail_t = tokens(site), tokens(mailing)
    if not site_t or not site_t[0][0].isdigit() or "BOX" in mail_t[:4] or not mail_t[0][0].isdigit():
        return ""                       # a local PO box says nothing about who lives there
    if site_t[0] == mail_t[0]:
        return ""
    # same street, slightly different number is usually a typo or a double lot
    names = {x for x in site_t[1:] if x not in DROP}
    if names & set(mail_t[1:]):
        return ""
    return "Different local address"


def mail_city_zip(site: str, mailing: str, cities: set[str]) -> tuple[str, str]:
    """If the owner gets mail at the property, the tax bill already has its city and zip."""
    m, s, t = CSZ.search((mailing or "").upper()), tokens(site), tokens(mailing)
    if not m or not s or not t or s[0] != t[0] or not s[0][0].isdigit():
        return "", ""
    if not {x for x in s[1:] if x not in DROP} & set(t[1:]):
        return "", ""
    head = mailing.upper()[:m.start()].rstrip(" ,")
    city = next((c for c in sorted(cities, key=len, reverse=True) if head.endswith(" " + c)), "")
    return city, m.group(2)


def parse_day(s: str) -> date | None:
    for f in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime((s or "")[:10], f).date()
        except ValueError:
            pass
    return None


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=HEADER, lineterminator="\r\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def load_extra() -> dict[str, dict[str, str]]:
    """address key -> {reason: city on that list}"""
    out: dict[str, dict[str, str]] = defaultdict(dict)
    for f in sorted(EXTRA.glob("*.csv")):
        reason = re.sub(r"[-_]+", " ", f.stem).strip().capitalize()
        n = 0
        for r in read_csv(f):
            r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items() if isinstance(v, (str, type(None)))}
            k = addr_key(r.get("property address") or r.get("address") or "")
            if k:
                out[k][reason] = r.get("city") or r.get("property city") or ""
                n += 1
        print(f"  extra list '{reason}': {n} addresses")
    return out


def name_key(n: str) -> tuple:
    t = re.sub(r"[^A-Z ]", " ", (n or "").upper()).split()
    return tuple(t[:3])


def name_liens() -> dict[tuple, list[dict]]:
    """Liens that follow a PERSON (IRS, judgment, child support), by exact LAST FIRST MIDDLE."""
    out = defaultdict(list)
    path = Path("data/distress/clerk_records.json")
    for r in json.loads(path.read_text(encoding="utf-8")).values():
        if r["category"] in ("tax_lien", "judgment", "child_support_lien"):
            for n in (r.get("grantee") or "").split(";"):
                k = name_key(n)
                if len(k) == 3:
                    out[k].append(r)
    return out


def candidates() -> list[dict]:
    """Distress Watch properties, plus delinquent parcels it doesn't track (they matter for extra lists)."""
    data = json.loads(Path("dashboard/distress.json").read_text(encoding="utf-8"))
    props = data["properties"]
    have = {p["geo_id"] for p in props}
    p = Path("input/crawl_status.csv")
    if p.exists():
        for r in {r["Geo ID"]: r for r in read_csv(p)}.values():
            if r["Geo ID"] not in have and r["Status"].startswith("delinquent"):
                props.append({"geo_id": r["Geo ID"], "owner": r["Owner Name"], "address": r["Property Address"],
                              "city": "", "market_value": 0, "signals": [], "deceased_people": [],
                              "tax": {"found": True, "prior_year_due": float(r["Prior Year Due"] or 0),
                                      "total_due": float(r["Total Due"] or 0), "exemptions": "", "homestead": None,
                                      "owner_mailing": "", "owner_name": r["Owner Name"], "lawsuits": []}})
    return props


def subdivision_cities() -> dict[str, str]:
    counts = defaultdict(Counter)
    for r in read_csv(Path("input/geo_ids.csv")):
        c = (r.get("City") or "").strip().upper()
        if c:
            counts[(r.get("Geo ID") or "")[:5]][c] += 1
    # only when neighbours agree - some subdivision codes span two cities
    return {k: c.most_common(1)[0][0] for k, c in counts.items()
            if c.most_common(1)[0][1] / sum(c.values()) >= 0.8}


def stack(p: dict, extra: dict, liens: dict) -> dict | None:
    tax = p.get("tax") or {}
    owner = (tax.get("owner_name") or p.get("owner") or "").strip()
    if not owner or owner_type(owner) != "person" and not ESTATE.search(owner.upper()) or ORG.search(owner.upper()):
        return None
    prior, total = float(tax.get("prior_year_due") or 0), float(tax.get("total_due") or 0)
    deferral = "DEFERRAL" in (tax.get("exemptions") or "").upper()
    reasons, notes, shaky, newest = [], [], [], None
    death = bool(ESTATE.search(owner.upper()))

    def reason(r):
        if r not in reasons:
            reasons.append(r)

    for s in p["signals"]:
        c, ref = s["category"], s.get("ref", "")
        d = parse_day(s.get("date"))
        if c != "tax_delinquent" and d and s.get("source") != "tax":
            newest = max(newest or d, d)
        if c in DEATH:
            death = True
            notes.append(f"{s['label']} {ref}: confirm heirs")
        elif c == "tax_suit":
            if prior > 0:
                notes.append(f"Tax suit {ref}")
        elif c == "tax_loan":
            notes.append(f"Property-tax loan {ref}: needs payoff")
            reason("Behind on taxes")
        elif c == "mechanics_lien":
            notes.append(f"Mechanic's lien {ref}: needs release")
        elif c == "lis_pendens" and GOV_PLAINTIFF.search(s.get("parties", "").split("→")[0]):
            notes.append(f"Government land-taking case {ref}: ask title")   # road/drainage project, not distress
        elif c in REASON:
            reason(REASON[c])
            notes.append(f"{s['label']} {ref}")
        if s.get("confidence") == "medium" and c in REASON:
            shaky.append(REASON[c])
        if s.get("deceased"):
            death = True
    if prior > 0:
        if deferral:
            notes.insert(0, f"Taxes ${total:,.0f} under deferral: due at sale")
        else:
            reason("Behind on taxes")
            notes.insert(0, f"Taxes ${total:,.0f} to pay off")
    if (k := addr_key(p.get("address"))) in extra:
        for r, city in extra[k].items():
            if not city or not p.get("city") or city.upper() == p["city"].upper():
                reason(r)
    lives = "" if tax.get("homestead") else where_owner_lives(p.get("address"), tax.get("owner_mailing"))
    if lives:
        reason("Owner lives elsewhere")
    known = {s.get("ref") for s in p["signals"]}
    for r in liens.get(name_key(owner), []):
        if r["doc_number"] not in known:
            notes.append(f"Possible (same name): {r['doc_type'].title()} {r['doc_number']}")

    if len(reasons) < 2 and "Pre-foreclosure" not in reasons:
        return None
    score = sum(WEIGHT.get(r, 20) for r in reasons) + (10 if any(n.startswith("Tax suit") for n in notes) else 0)
    solid = len([r for r in reasons if r not in shaky])
    pri = "A" if len(reasons) >= 3 or ("Pre-foreclosure" in reasons and len(reasons) >= 2) else "B"
    if pri == "A" and solid < 2:
        pri = "B"
    return {"Priority": pri, "Reasons": len(reasons),
            "Why": " + ".join(sorted(reasons, key=lambda r: -WEIGHT.get(r, 20))),
            "Property Address": (p.get("address") or "").strip(), "City": (p.get("city") or "").strip(), "State": "TX",
            "Zip": "", "Owner Name": owner, "Mailing Address": tax.get("owner_mailing") or "", "Owner Lives": lives,
            "Tax Owed": f"{total:.2f}", "Market Value": f"{float(p.get('market_value') or 0):.0f}",
            "Title Notes": "; ".join(dict.fromkeys(notes)),
            "Check Match": "Matched by name only: " + ", ".join(dict.fromkeys(shaky)) if shaky else "",
            "Newest Filing": newest.isoformat() if newest else "", "Geo ID": p["geo_id"].strip(),
            "_score": score, "_death": death}


def in_tax_lists() -> set[str]:
    out = set()
    for pat in ("output/daily/*_dealmachine.csv", "output/list_*_daily/*.csv"):
        for f in Path(".").glob(pat):
            out |= {r["Geo ID"] for r in read_csv(f)}
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-geocode", action="store_true", help="skip the Census zip lookup")
    args = ap.parse_args()
    now = datetime.now(CENTRAL)
    today = batch_date(now)      # the weekday morning these get dialed (after 7am = next weekday)
    OUT.mkdir(parents=True, exist_ok=True)
    state_path = OUT / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    sent: dict[str, dict] = state.get("sent", {})

    extra, liens, tax_list, sub_city = load_extra(), name_liens(), in_tax_lists(), subdivision_cities()
    cities = set(sub_city.values()) | {"MCALLEN", "MISSION", "EDINBURG", "PHARR"}
    rows = [r for p in candidates() if (r := stack(p, extra, liens))]
    for r in rows:
        c, z = mail_city_zip(r["Property Address"], r["Mailing Address"], cities)
        r["City"] = (c or r["City"] or sub_city.get(r["Geo ID"][:5], "")).title().replace("Mcallen", "McAllen")
        r["Zip"] = z
        r["Also In Tax List"] = "Yes" if r["Geo ID"] in tax_list else ""
        r["Date Added"] = sent.get(r["Geo ID"], {}).get("added", today)
    if not args.no_geocode:
        census_geocode([r for r in rows if addr_key(r["Property Address"])])

    # one row per property address: two parcels at one address are one phone call
    rows.sort(key=lambda r: (r["Priority"], -r["Reasons"], -r["_score"], -float(r["Tax Owed"]), r["Geo ID"]))
    seen, uniq = set(), []
    for r in rows:
        k = (addr_key(r["Property Address"]) or r["Geo ID"], r["City"])
        if k not in seen:
            seen.add(k)
            uniq.append(r)

    death = [r for r in uniq if r["_death"]]
    live = [r for r in uniq if not r["_death"]]
    ready = [r for r in live if addr_key(r["Property Address"]) and (r["City"] or r["Zip"])]
    needs = [r for r in live if r not in ready]

    def is_new(r):
        old = sent.get(r["Geo ID"])
        return not old or old["added"] == today or bool(set(r["Why"].split(" + ")) - set(old["why"].split(" + ")))

    new = [r for r in ready if is_new(r)]
    # a second run on the same day adds to that day's file instead of emptying it
    today_ids = {r["Geo ID"] for r in new}
    path = OUT / f"{today}_new.csv"
    if path.exists():
        new = [r for r in ready if r["Geo ID"] in today_ids | {x["Geo ID"] for x in read_csv(path)}]
    write_csv(path, new)
    write_csv(OUT / "latest_new.csv", new)
    write_csv(OUT / "all_current.csv", ready)
    write_csv(OUT / "heirship_current.csv", death)
    write_csv(OUT / "needs_address.csv", needs)
    for r in new:
        sent[r["Geo ID"]] = {"added": sent.get(r["Geo ID"], {}).get("added", today), "why": r["Why"]}

    ds = json.loads(Path("data/distress/state.json").read_text())
    fresh = {"clerk_through": ds.get("clerk", {}).get("certified_through"),
             "court_through": (ds.get("court", {}).get("last_run") or "")[:10]}
    stale = [f"{k.split('_')[0]} records stop at {v}" for k, v in fresh.items()
             if not v or (now.date() - date.fromisoformat(v)).days > 14]
    counts = {"new_today": len(new), "stacked_ready": len(ready), "priority_a": sum(r["Priority"] == "A" for r in ready),
              "heirship": len(death), "needs_address": len(needs)}
    state_path.write_text(json.dumps({"last_run": now.isoformat(timespec="minutes"), "batch": today, "counts": counts, "sources": fresh, "stale": stale,
                                      "sent": sent}, indent=1, sort_keys=True))
    print(json.dumps(counts))
    for s in stale:
        print(f"::warning::STALE SOURCE: {s}. New filings since then are missing from the stacked list.")


if __name__ == "__main__":
    main()
