#!/usr/bin/env python3
"""Published phone numbers, an extra only. Reads saved firms, writes one row per firm to its own private table, and never
touches the firm itself. A firm without a number gets a blank row and is left alone. Runs free on GitHub Actions."""
import collections
import concurrent.futures
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import store  # noqa: E402
from finder import fetch  # noqa: E402

PHONES, PREVIEWS = "J0D2R2MNAXQxVxlg", "1oUcYxNoGSsPQLVb"
NICHES = ("recruitment", "it_msp", "accountancy")
PAGES = ("", "/contact", "/contact-us", "/contact/", "/contact-us/", "/about", "/about-us")
MOST = 200  # firms opened in one run
FIRST_PASS = 317  # rows up to this id for AI firms came from the first run, which could pick a branch office: looked up again
TEL = re.compile(r"""href\s*=\s*["']\s*tel:([^"']+)""", re.I)
TEXT = re.compile(r"(?<![\d.\-/])(?:\+44[\s().-]*(?:\(?0\)?)?|0044[\s().-]*|\(?0)[\s().-]*[1-9](?:[\s().-]{0,3}\d){8,9}(?![\d])")


def clean(raw):
    """A UK business number as 11 digits (10 for a few old codes), or None."""
    d = re.sub(r"\D", "", urllib.parse.unquote(html.unescape(raw)).split(";")[0].split("?")[0])
    if d.startswith("0044"):
        d = d[4:]
    elif d.startswith("44") and len(d) >= 12:
        d = d[2:]
    d = "0" + d.lstrip("0")
    if not re.fullmatch(r"0(?:1\d{8,9}|2\d{9}|3\d{9}|7[1-57-9]\d{8}|800\d{6,7}|808\d{7})", d) or len(set(d[-7:])) < 2 or d.endswith("123456"):
        return None
    return d


def pretty(d):
    if d.startswith("02"):
        return f"{d[:3]} {d[3:7]} {d[7:]}"
    if d.startswith(("03", "08")) or re.match(r"01(\d1|1\d)", d):
        return f"{d[:4]} {d[4:7]} {d[7:]}"
    return f"{d[:5]} {d[5:]}"


def numbers(page):
    body = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", page)
    out = [(clean(x), 3) for x in TEL.findall(body)]
    text = html.unescape(re.sub(r"<[^>]+>", " ", body))
    for m in TEXT.finditer(text):
        if not re.search(r"(fax|\bf)\s*[:.]?\s*$", text[max(0, m.start() - 12):m.start()], re.I):
            out.append((clean(m.group()), 1))
    return [(d, w) for d, w in out if d]


def look(site):
    """(number, page it was on) from the firm's own site, or (None, None)."""
    base = urllib.parse.urlparse(site if "://" in site else "https://" + site)
    origin = f"{base.scheme}://{base.netloc}"
    score, where = collections.Counter(), {}
    for p in PAGES:
        url = site if p == "" else origin + p
        page = fetch(url)
        for d, w in dict.fromkeys(numbers(page)) if page else ():
            score[d] += w + (0.5 if not d.startswith("07") else 0)  # an office line before a mobile
            where.setdefault(d, url)
        if score and p.startswith("/contact"):
            break
        time.sleep(0.2)
    if not score:
        return None, None
    best = max(score, key=score.get)  # a tie goes to the number shown first, normally the main office
    return pretty(best), where[best]


KEEP_DAYS = 75  # a sequence takes about 60 days from the first email, more with weekends, pauses and busy inboxes


def keep_links_live():
    """A sample site must stay online for as long as emails link to it. Firms still waiting for their first email always have
    at least KEEP_DAYS left; firms already emailed keep theirs until KEEP_DAYS after that email. Never shortens a date."""
    today = dt.datetime.now(dt.timezone.utc)
    when = lambda s: dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    need = {}
    for r in store.rows(store.EMAILS, ("niche", "like", "web_%"), ("stage", "eq", 1)):
        mail = (r.get("email") or "").lower()
        if r.get("sent_at"):
            need[mail] = (when(r["sent_at"]) + dt.timedelta(days=KEEP_DAYS),) * 2
        elif r.get("state") in ("approved", "sending"):
            need.setdefault(mail, (today + dt.timedelta(days=KEEP_DAYS), today + dt.timedelta(days=KEEP_DAYS + 15)))
    n = 0
    for p in store.rows(PREVIEWS, ("status", "eq", "live")):
        least, new = need.get((p.get("email") or "").lower(), (None, None))
        if least and new > today and (not p.get("expires_at") or when(p["expires_at"]) < least):
            store.update(PREVIEWS, [("id", "eq", p["id"])], {"expires_at": new.isoformat()})
            n += 1
    print(f"sample sites: {len(need)} firms in an email sequence, {n} kept online for longer")


def main():
    if not store.ready():
        return 1
    try:
        keep_links_live()
    except Exception as e:  # must never stop the phone numbers
        print(f"sample site dates failed: {type(e).__name__} {getattr(e, 'code', '')}")
    today = dt.date.today().isoformat()
    have = {(r.get("email") or "").lower() for r in store.rows(PHONES) if r["id"] > FIRST_PASS or str(r.get("niche", "")).startswith("web_")}  # the newest row counts
    contacts = [r for r in store.rows(store.CONTACTS) if r.get("email") and r["email"].lower() not in have]
    row = lambda r, phone, source: {"email": r["email"].lower(), "company": r.get("company") or "", "company_number": r.get("company_number") or "",
                                    "niche": r.get("niche") or "", "phone": phone or "", "source": source or "", "found_on": today, "status": "found" if phone else "none"}
    saved = {}
    for p in store.rows(PREVIEWS):  # website firms: the number was saved with their sample site
        try:
            saved[(p.get("email") or "").lower()] = json.loads(p.get("data") or "{}").get("phone") or ""
        except ValueError:
            pass
    out = []
    for r in contacts:
        if str(r.get("niche", "")).startswith("web_") and r["email"].lower() in saved:
            d = clean(saved[r["email"].lower()])
            out.append(row(r, pretty(d) if d else None, r.get("website") if d else None))
    store.insert(PHONES, out)
    todo = [r for r in contacts if r.get("niche") in NICHES and r.get("website") and r.get("status") not in ("moved_to_client", "duplicate", "client")]
    todo = sorted(todo, key=lambda r: (-(r.get("stage") or 0), -r["id"]))[:MOST]  # firms already emailed first

    def one(r):
        try:
            return row(r, *look(r["website"]))
        except Exception as e:
            print(f"one firm skipped: {type(e).__name__}")

    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        got = [x for x in ex.map(one, todo) if x]
    store.insert(PHONES, got)
    print(f"phones: website firms {len(out)} copied ({sum(x['status'] == 'found' for x in out)} with a number); "
          f"AI firms {len(got)} opened ({sum(x['status'] == 'found' for x in got)} with a number)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
