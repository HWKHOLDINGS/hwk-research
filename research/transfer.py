#!/usr/bin/env python3
"""Moves checked records from one private list to another, once. What moves, and where, is in the private settings
("transfer"); the per-record report is saved privately too. Runs as a dry run until the settings say "go"."""
import datetime as dt
import json
import re
import sys
import urllib.request

import store

norm = lambda v: re.sub(r"[^A-Z0-9]", "", str(v or "").upper()).lstrip("0")
mail = lambda v: str(v or "").strip().lower()


def boroughs(codes):
    out = {}
    for i in range(0, len(codes), 100):
        req = urllib.request.Request("https://api.postcodes.io/postcodes", method="POST", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"postcodes": codes[i:i + 100]}).encode())
        with urllib.request.urlopen(req, timeout=60) as r:
            for x in json.loads(r.read())["result"]:
                if x["result"]:
                    out[norm(x["query"])] = (x["result"]["admin_district"], x["result"]["region"])
    return out


def main():
    if not store.ready():
        return 1
    cfg = store.load("transfer")
    if not cfg:
        print("nothing to transfer")
        return 0
    src = store.rows(cfg["from"], ("niche", "eq", cfg["niche"]), ("status", "eq", cfg["status"]))
    info = {}
    for r in store.rows(store.POOL, ("campaign", "eq", cfg["pool"])):
        try:
            d = json.loads(r.get("data") or "")
        except ValueError:
            continue
        for k in (d.get("company_number"), f"CC{d.get('charity_number')}", d.get("charity_number")):
            if k:
                info[norm(k)] = d
        for e in d.get("emails", []):
            info.setdefault(mail(e.get("email")), d)
    there = store.rows(cfg["to"])
    have = {mail(r.get("email")) for r in there} | {norm(r.get("company_number")) for r in there}
    have |= {mail(r.get("email")) for r in store.rows(cfg["suppression"])}
    have.discard("")
    pick = lambda r: info.get(norm(r.get("company_number"))) or info.get(mail(r.get("email"))) or {}
    where = boroughs(sorted({pick(r)["postcode"] for r in src if pick(r).get("postcode")}))
    report, today = [], dt.date.today().isoformat()
    go = cfg.get("go") is True
    for r in src:
        d = pick(r)
        town, region = where.get(norm(d.get("postcode")), ("", ""))
        if str(r["id"]) in cfg.get("include", {}):  # checked by hand (e.g. a retired postcode)
            town, region = cfg["include"][str(r["id"])], "London"
        n = d.get("employees")
        dup = mail(r.get("email")) in have or norm(r.get("company_number")) in have
        ok = not dup and region == "London"
        report.append([r["id"], r["company"], d.get("postcode"), town, region, n, "dup" if dup else "move" if ok else "stay"])
        if ok and go:
            store.insert(cfg["to"], [{
                "audience": "Main", "company": r["company"], "company_number": r["company_number"],
                "legal_form": "Charity" if str(r["company_number"]).startswith("CC") else "Charitable company",
                "town": f"London ({town})", "sector": "Charity", "website": r["website"],
                "headcount": f"{int(n)} employees (Charity Commission register)" if n else "not stated on the register",
                "headcount_source": r.get("headcount_source") or d.get("register_url") or "",
                "contact_name": r["contact_name"], "contact_role": r.get("contact_role") or "", "email": r["email"],
                "email_source": r["email_source"], "bespoke_line": r["bespoke_line"], "bespoke_source": r["bespoke_source"],
                "why_buy": r.get("why_buy") or "", "signal_type": r.get("signal_type") or "none", "source": "charity_register",
                "batch": cfg["batch"], "checked_on": today, "client_check": "pending", "status": "needs_client_check", "stage": 0}])
            store.update(cfg["from"], [("id", "eq", r["id"])], {"status": "moved_to_client"})
            have |= {mail(r["email"]), norm(r["company_number"])}
    store.save("transfer_report", "go" if go else "dry", json.dumps(report))
    count = lambda w: sum(x[-1] == w for x in report)
    print(f"transfer {'done' if go else 'dry run'}: {len(src)} records, {count('move')} move, {count('stay')} stay, {count('dup')} already there")
    return 0


if __name__ == "__main__":
    sys.exit(main())
