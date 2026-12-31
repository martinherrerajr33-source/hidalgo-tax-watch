#!/usr/bin/env python3
"""
push_stacked.py - send the stacked lead list straight to the dialer, no hand steps.

Runs after every Stacked Leads build (.github/workflows/push_stacked.yml):

  1. Reads output/stacked/latest_new.csv (best leads first).
  2. Skips anything already sent (output/stacked/pushed.json), then takes at most
     MAX_LEADS of what's left, so a big day can't burn through DealMachine credits.
  3. Skip traces each property's owners with DealMachine's address enrichment
     (POST /v1/enrichment/address, up to 250 a request). Keeps only mobile and
     VoIP numbers that aren't flagged do-not-call; landlines are dropped, the same
     rule as the hand-cleaned lists.
  4. Posts one ReadyMode lead per phone number to the lead channel's posting URL.
     ReadyMode files the channel's leads into the campaign it's tied to.
  5. Writes output/stacked/readymode_<date>.csv (what was sent, or would be) and
     output/stacked/no_phone_<date>.csv (traced, but no callable number).

Heirship leads (heirship_current.csv) are never sent.

SETTINGS (GitHub > Settings > Secrets and variables > Actions)
    secret   DEALMACHINE_API_KEY   from dealmachine.com/settings/developer
    secret   READYMODE_POST_URL    the lead channel's posting URL from ReadyMode
    variable STACKED_LIVE          "true" to really send. Anything else = dry run:
                                   files are written, nothing is sent, no credits used.
    variable STACKED_MAX_LEADS     properties per run (default 150)

USAGE
    python push_stacked.py [--max 150] [--live]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path

import requests

OUT = Path("output/stacked")
SOURCE = OUT / "latest_new.csv"
STATE = OUT / "pushed.json"
DM_URL = "https://api.v2.dealmachine.com/v1/enrichment/address"
DM_BATCH = 250
KEEP_TYPES = {"wireless", "mobile", "cell", "voip"}

# ReadyMode lead fields. Check these names against the channel's posting page in
# ReadyMode (Leads > Channels > your channel) before the first live run.
RM_FIELDS = {
    "phone": "Phone",
    "first_name": "First Name",
    "last_name": "Last Name",
    "address": "Property Address",
    "city": "City",
    "state": "State",
    "zip": "Zip",
    "why": "Why",
    "priority": "Priority",
    "tax_owed": "Tax Owed",
    "mailing": "Mailing Address",
    "geo_id": "Geo ID",
}

SENT_HEADER = ["Priority", "Why", "Owner Name", "Contact Name", "Phone", "Phone Type",
               "Property Address", "City", "State", "Zip", "Tax Owed", "Geo ID", "Status"]


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, header: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"pushed": {}, "runs": []}


def pick(rows: list[dict], state: dict, limit: int) -> list[dict]:
    todo = [r for r in rows if r.get("Geo ID") and r["Geo ID"] not in state["pushed"]
            and r.get("Property Address") and r.get("City")]
    return todo[:limit]


def callable_phones(contact: dict) -> list[dict]:
    keep = []
    for p in contact.get("phones") or []:
        num = "".join(ch for ch in str(p.get("number", "")) if ch.isdigit())[-10:]
        if len(num) != 10 or p.get("do_not_call"):
            continue
        if (p.get("type") or "").lower() not in KEEP_TYPES:
            continue
        keep.append({"number": num, "type": p.get("type", "")})
    return keep


def skip_trace(rows: list[dict], key: str) -> tuple[list[list[dict]], dict]:
    """Owner contacts for each row, in order, plus the summed credits report."""
    out: list[list[dict]] = []
    credits: dict = {}
    for start in range(0, len(rows), DM_BATCH):
        chunk = rows[start:start + DM_BATCH]
        body = {
            "data": [{"street": r["Property Address"], "city": r["City"], "state": r.get("State") or "TX",
                      **({"zip": r["Zip"]} if r.get("Zip") else {})} for r in chunk],
            "fields": ["full_name", "phones"],
            "contact_audience": "owners",
        }
        for attempt in range(3):
            resp = requests.post(DM_URL, json=body, timeout=120,
                                 headers={"Authorization": f"Bearer {key}"})
            if resp.status_code not in (429, 500, 502, 503, 504):
                break
            time.sleep(10 * (attempt + 1))
        resp.raise_for_status()
        data = resp.json()
        for item in data.get("data", []):
            out.append(item.get("contacts") or [] if item.get("matched") else [])
        for k, v in (data.get("credits") or {}).items():
            if isinstance(v, (int, float)):
                credits[k] = credits.get(k, 0) + v
    return out, credits


def lead_fields(row: dict, contact: dict, phone: str) -> dict:
    first = contact.get("first_name") or ""
    last = contact.get("last_name") or ""
    if not (first or last):
        first = contact.get("full_name") or row.get("Owner Name", "")
    vals = {"phone": phone, "first_name": first, "last_name": last,
            "address": row["Property Address"], "city": row["City"], "state": row.get("State") or "TX",
            "zip": row.get("Zip", ""), "why": row.get("Why", ""), "priority": row.get("Priority", ""),
            "tax_owed": row.get("Tax Owed", ""), "mailing": row.get("Mailing Address", ""),
            "geo_id": row["Geo ID"]}
    return {RM_FIELDS[k]: v for k, v in vals.items()}


def post_lead(url: str, fields: dict) -> bool:
    for attempt in range(3):
        try:
            resp = requests.post(url, data=fields, timeout=30)
            if resp.ok:
                return True
            if resp.status_code < 500:
                print(f"ReadyMode refused {fields.get('Phone')}: {resp.status_code} {resp.text[:200]}")
                return False
        except requests.RequestException as e:
            print(f"ReadyMode error: {e}")
        time.sleep(5 * (attempt + 1))
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=int(os.environ.get("STACKED_MAX_LEADS") or 150))
    ap.add_argument("--live", action="store_true", default=os.environ.get("STACKED_LIVE", "").lower() == "true")
    args = ap.parse_args()

    dm_key = os.environ.get("DEALMACHINE_API_KEY", "")
    rm_url = os.environ.get("READYMODE_POST_URL", "")
    rows = read_csv(SOURCE)
    state = load_state()
    todo = pick(rows, state, args.max)
    batch = rows[0].get("Date Added", "") if rows else ""
    print(f"{len(rows)} in the stacked list, {len(todo)} not sent yet (cap {args.max}).")

    if not todo:
        return 0
    if not args.live or not dm_key or not rm_url:
        missing = [n for n, v in (("DEALMACHINE_API_KEY", dm_key), ("READYMODE_POST_URL", rm_url)) if not v]
        why = "STACKED_LIVE isn't true" if not args.live else f"missing {', '.join(missing)}"
        print(f"Dry run ({why}): nothing skip traced or sent.")
        write_csv(OUT / f"readymode_{batch}_preview.csv", SENT_HEADER,
                  [{**r, "Status": "would skip trace"} for r in todo])
        return 0

    contacts, credits = skip_trace(todo, dm_key)
    sent, no_phone = [], []
    for row, people in zip(todo, contacts):
        phones = [(c, p) for c in people for p in callable_phones(c)]
        seen = set()
        ok_any = False
        for contact, p in phones:
            if p["number"] in seen:
                continue
            seen.add(p["number"])
            ok = post_lead(rm_url, lead_fields(row, contact, p["number"]))
            ok_any = ok_any or ok
            sent.append({**row, "Contact Name": contact.get("full_name", ""), "Phone": p["number"],
                         "Phone Type": p["type"], "Status": "sent" if ok else "failed"})
        if not phones:
            no_phone.append({**row, "Status": "no callable number"})
        if ok_any or not phones:
            state["pushed"][row["Geo ID"]] = {"batch": batch, "phones": len(seen)}

    state["runs"].append({"batch": batch, "properties": len(todo),
                          "leads_sent": sum(1 for s in sent if s["Status"] == "sent"),
                          "failed": sum(1 for s in sent if s["Status"] == "failed"),
                          "no_phone": len(no_phone), "credits": credits})
    state["runs"] = state["runs"][-60:]
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    for name, new in ((f"readymode_{batch}.csv", sent), (f"no_phone_{batch}.csv", no_phone)):
        write_csv(OUT / name, SENT_HEADER, read_csv(OUT / name) + new)   # several runs a day add up
    print(json.dumps(state["runs"][-1]))
    return 1 if sent and all(s["Status"] == "failed" for s in sent) else 0


if __name__ == "__main__":
    sys.exit(main())
