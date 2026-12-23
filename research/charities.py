#!/usr/bin/env python3
"""Charity source: Charity Commission full register extract (open data, no key needed).
Keeps registered London charities with a published email and website, a small staffed-office income band
and, where known, 5 to 60 employees. Checks MX and weak-site signals.
"""
import io
import json
import re
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import store  # noqa: E402
from finder import fetch, root_domain  # noqa: E402
import prospect as P  # noqa: E402

PAGE = "https://register-of-charities.charitycommission.gov.uk/en/register/full-register-download"
BLOB = "https://ccewuksprdoneregsadata1.blob.core.windows.net/data/json/publicextract.{}.zip"
LONDON = re.compile(r"^(E|EC|N|NW|SE|SW|W|WC|BR|CR|DA|EN|HA|IG|KT|RM|SM|TW|UB)\d", re.I)
UA = {"User-Agent": "HWK-prospect/1.0 (info@hwkholdings.com)"}


def table(name):
    urls = [BLOB.format(name)]
    try:
        with urllib.request.urlopen(urllib.request.Request(PAGE, headers=UA), timeout=30) as r:
            page = r.read().decode("utf-8", "replace")
        urls = [u for u in re.findall(r'https?://[^"\']+\.zip', page) if f"publicextract.{name}.zip" in u and "/json/" in u] + urls
    except Exception:
        pass
    for u in urls:
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=300) as r:
                z = zipfile.ZipFile(io.BytesIO(r.read()))
            raw = z.read(z.namelist()[0]).decode("utf-8-sig")
            return json.loads(raw)
        except Exception as e:
            print(f"{name}: {u} failed {e}")
    return []


def first(d, *keys):
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return None


def main(limit=120, minutes=40):
    if not store.ready():
        return 1
    seen = store.Seen()
    charities = table("charity")
    print(f"charity rows: {len(charities)}")
    if not charities:
        return 1
    staff = {}
    for row in table("charity_annual_return_partb") + table("charity_annual_return_parta"):
        n = row.get("registered_charity_number")
        emp = next((v for k, v in row.items() if "employee" in k.lower() and isinstance(v, (int, float))), None)
        if n and emp is not None:
            staff[n] = max(staff.get(n, 0), emp)
    print(f"employee figures: {len(staff)}")
    t_end = time.time() + 60 * minutes
    kept, checked = [], 0
    for c in charities:
        if len(kept) >= limit or time.time() > t_end:
            break
        if c.get("linked_charity_number") not in (0, None) or str(c.get("charity_registration_status", "")).lower() != "registered":
            continue
        num = c.get("registered_charity_number")
        key = f"cc:{num}"
        email = (first(c, "charity_contact_email") or "").strip().lower()
        web = (first(c, "charity_contact_web") or "").strip()
        pc = (first(c, "charity_contact_postcode") or "").strip()
        income = first(c, "latest_income") or 0
        emp = staff.get(num)
        if key in seen or not email or not web or not LONDON.match(pc):
            continue
        if not (100_000 <= float(income) <= 5_000_000):
            continue
        if emp is not None and not (5 <= emp <= 60):
            continue
        seen[key] = P.TODAY.isoformat()
        checked += 1
        site = re.sub(r"^\W*(https?)?\W*", "", web.strip(), flags=re.I)  # 22 Dec 2026: register has typos like "http//:www.x.org.uk"
        site = "https://" + site
        try:
            home = fetch(site)
        except Exception:  # one bad URL must never stop the run
            home = None
        weak = P.weak_signals(home, site) if home else ["site did not load"]
        own = root_domain(email.split("@")[1]) == root_domain(re.sub(r"^https?://", "", site).split("/")[0])
        kept.append({
            "company": c.get("charity_name"), "charity_number": num,
            "company_number": c.get("charity_company_registration_number") or None,
            "register_url": f"https://register-of-charities.charitycommission.gov.uk/charity-search/-/charity-details/{num}",
            "website": site, "emails": [{"email": email, "url": "Charity Commission register", "how": "register"}],
            "email_own_domain": own, "mx_ok": P.mx_ok(email.split("@")[1]),
            "employees": emp, "latest_income": income, "postcode": pc,
            "weak_signals": weak,
            "suggested_offer": "website" if len(weak) >= 2 else "ai_outreach",
            "status": "precheck_pass",
        })
        time.sleep(0.2)
    store.send_firms("charities", kept)
    seen.store()
    print(f"charities: {checked} checked, {len(kept)} kept ({sum(1 for k in kept if k['suggested_offer']=='website')} website-offer)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
