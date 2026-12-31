#!/usr/bin/env python3
"""A second, different look for a published phone number, for firms where phones.py found none.
1. The firm's own site in a real browser: the finished page, its own contact, about and office pages, call and WhatsApp
   links, and the business details a site gives to search engines.
2. Still nothing: one web search (registered name and town only) for a public listing that is clearly about this firm.
One new row per firm either way; a blank one is marked so it is not looked at again. Never touches the firm itself.
This repo is public: numbers go to the private table only, logs show counts only."""
import asyncio
import collections
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import phones  # noqa: E402
import prospect  # noqa: E402
import store  # noqa: E402
from finder import fetch, root_domain  # noqa: E402
from site_check import settle  # noqa: E402

MARK = "looked twice"
DONE = "looked twice, v2"  # change it to give every blank firm one more look after this file has been improved
why = collections.Counter()  # reasons only, for the public log
MOST, WORKERS, SEARCHES = 200, 5, 60  # a run; firms over the search limit wait for the next one
GONE = ("moved_to_client", "duplicate", "client", "rejected", "held_turned_down")
WANT = re.compile(r"contact|about|office|location|find[ -]?us|where[ -]?we|get[ -]in[ -]touch|call|speak|branch", re.I)
NOT_THEIRS = re.compile(r"^(0303123|030012|030020|030033|0800111|08001111)")  # regulators, tax office and emergency lines quoted on many sites
LD = re.compile(r"""["']telephone["']\s*:\s*["']([^"']{9,30})["']""", re.I)
WA = re.compile(r"(?:wa\.me/|whatsapp\.com/send/?\?(?:[^\"'\s]*&(?:amp;)?)?phone=)\+?(\d{11,14})", re.I)

READ = r"""() => ({
  text: document.body ? document.body.innerText : '',
  hrefs: [...document.querySelectorAll('a[href]')].map(a => [a.href, (a.innerText || a.getAttribute('aria-label') || '').slice(0, 60)]),
  ld: [...document.querySelectorAll('script[type="application/ld+json"]')].map(s => s.textContent).join('\n')})"""


def ok(raw):
    d = phones.clean(raw)
    return d if d and not NOT_THEIRS.match(d) else None


def in_text(text):
    out = []
    for m in phones.TEXT.finditer(text):
        if not re.search(r"(fax|\bf)\s*[:.]?\s*$", text[max(0, m.start() - 12):m.start()], re.I):
            out.append(ok(m.group()))
    return [d for d in out if d]


def score(got):
    """[(number, weight)] shown on one finished page."""
    out = [(ok(h[4:]), 3) for h, _ in got["hrefs"] if h.lower().startswith("tel:")]
    out += [(ok(x), 3) for x in LD.findall(got["ld"])]
    out += [(ok("+" + x), 1) for h, _ in got["hrefs"] for x in WA.findall(h)]
    out += [(d, 1) for d in in_text(got["text"])]
    return [(d, w) for d, w in dict.fromkeys(out) if d]


async def read(ctx, url):
    page = await ctx.new_page()
    try:
        r = await page.goto(url, timeout=35000, wait_until="domcontentloaded")
        if r and r.status >= 400:
            why[f"site answered {r.status}"] += 1
            return None  # the site says no: leave it alone
        await settle(page)
        got = await page.evaluate(READ)
        got["url"] = page.url
        return got
    except Exception as e:
        why[f"page failed: {type(e).__name__}"] += 1
        return None
    finally:
        await page.close()


def same_firm(old, new, email, number, text):
    """A site that sends visitors on to another address is still the firm's when that address has the same name, is the one its
    email uses, or shows its company number."""
    return (old == new or old.split(".")[0] == new.split(".")[0] or new == root_domain((email or "").split("@")[-1])
            or bool(number and re.search(rf"(?<!\d){re.escape(number)}(?!\d)", text)))


async def own_site(browser, site, email="", number=""):
    """(number, page, opened?)"""
    site = site if "://" in site else "https://" + site
    ctx = await browser.new_context(viewport={"width": 1366, "height": 900}, locale="en-GB", ignore_https_errors=True)
    try:
        home = await read(ctx, site)
        if not home:
            return None, None, False
        root = root_domain(urllib.parse.urlparse(home["url"]).netloc)
        if not same_firm(root_domain(urllib.parse.urlparse(site).netloc), root, email, number, home["text"]):
            why["sent on to another site"] += 1
            return None, None, False  # sent on to somebody else's site
        points, where = collections.Counter(), {}

        def add(got):
            for d, w in score(got):
                points[d] += w + (0.5 if not d.startswith("07") else 0)
                where.setdefault(d, got["url"].split("#")[0])
        add(home)
        todo = [u.split("#")[0] for u, t in home["hrefs"] if u.startswith("http") and root_domain(urllib.parse.urlparse(u).netloc) == root
                and WANT.search(t + " " + urllib.parse.urlparse(u).path) and not re.search(r"\.(pdf|jpe?g|png|docx?)$", u, re.I)]
        todo = sorted(dict.fromkeys(todo), key=lambda u: "contact" not in u.lower())
        for u in [u for u in todo if u.rstrip("/") != home["url"].split("#")[0].rstrip("/")][:5]:
            got = await read(ctx, u)
            if got:
                add(got)
            if points and "contact" in u.lower():
                break
        if not points:
            return None, None, True
        best = max(points, key=points.get)
        return best, where[best], True
    finally:
        await ctx.close()


def plain(page):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", page))))


def on_listing(page, front, name, number, site_root):
    """The firm's number from somebody else's page about it, or None. All must hold: the page shows the firm's own web address or
    company number, the firm's full name, and exactly one number near that name which is not the listing site's own."""
    text = plain(page)
    if not (site_root and re.search(rf"(?<![\w.-]){re.escape(site_root)}(?![\w-])", page, re.I) or re.search(rf"(?<!\d){re.escape(number)}(?!\d)", text)):
        return None
    words = [w for w in re.findall(r"[a-z0-9]+", re.sub(r"\b(limited|ltd|llp|plc)\b", " ", name.lower())) if w != "and"]
    spots = [m.start() for m in re.finditer(r"\W+(?:(?:and|&)\W+)?".join(map(re.escape, words)), text, re.I)] if words else []
    if not spots:
        return None
    theirs = set(in_text(plain(front))) | {d for x in phones.TEL.findall(front) if (d := ok(x))}
    near = {d for s in spots for d in in_text(text[max(0, s - 300):s + 700])} - theirs
    everywhere = set(in_text(text)) - theirs
    return near.pop() if len(near) == 1 and near == everywhere else None


def listing(firm):
    """(number, page, searched?) for one registered company."""
    num, root = str(firm.get("company_number") or ""), root_domain(urllib.parse.urlparse(firm["website"] if "://" in firm["website"] else "https://" + firm["website"]).netloc)
    if not num:
        return None, None, True
    c = prospect.ch(f"/company/{num}")
    if not c.get("company_name"):
        return None, None, True
    people = [x.get("name", "") for x in prospect.ch(f"/company/{num}/officers", {"items_per_page": 50}).get("items", [])]
    if not prospect.may_search(c["company_name"], people):
        why["not searched: named after a person"] += 1
        return None, None, True
    if not prospect.tf_ready():
        return None, None, False
    fails = prospect._tf_fail[0]
    urls = prospect.search_api(prospect.safe_query(c["company_name"], (c.get("registered_office_address") or {}).get("locality") or ""))
    if prospect._tf_fail[0] > fails:
        return None, None, False
    why["searches"] += 1
    why["searches with a result"] += bool(urls)
    for u in urls[:5]:
        at = urllib.parse.urlparse(u)
        if root_domain(at.netloc) == root:
            why["result is their own site"] += 1
            continue
        page = fetch(u)
        why["listing pages read" if page else "listing pages that refused"] += 1
        if page:
            front = fetch(f"{at.scheme}://{at.netloc}")
            d = on_listing(page, front, c["company_name"], num, root) if front else None  # without its front page we can't tell whose number it is
            if d:
                return d, u, True
    return None, None, True


async def run(firms, count):
    from playwright.async_api import async_playwright
    q, left = asyncio.Queue(), []
    for r in firms:
        q.put_nowait(r)
    today = dt.date.today().isoformat()

    def save(r, d, source):
        store.insert(phones.PHONES, [{"email": r["email"].lower(), "company": r.get("company") or "", "company_number": r.get("company_number") or "", "niche": r.get("niche") or "",
                                      "phone": phones.pretty(d) if d else "", "source": source or DONE, "found_on": today, "status": "found" if d else "none"}])

    async with async_playwright() as p:
        browser = await p.chromium.launch()

        async def work():
            while not q.empty():
                r = q.get_nowait()
                d = where = None
                opened = False
                try:
                    d, where, opened = await asyncio.wait_for(own_site(browser, r["website"], r["email"], str(r.get("company_number") or "")), 200)
                except Exception:
                    pass
                count["site opened" if opened else "site not opened"] += 1
                if d:
                    save(r, d, where)
                    count["found on their own site"] += 1
                else:
                    left.append(r)
        await asyncio.gather(*[work() for _ in range(WORKERS)])
        await browser.close()
    for r in left[:SEARCHES]:
        try:
            d, where, done = listing(r)
        except Exception as e:  # one firm must never stop the rest
            print(f"one firm skipped: {type(e).__name__}")
            continue
        if done:
            save(r, d, where)
            count["found on a public listing" if d else "still none"] += 1
    count["waiting for the next run"] = len(firms) - count["found on their own site"] - count["found on a public listing"] - count["still none"]


def blanks():
    """Firms whose newest phone row is blank and that have not had this second look, the ones already emailed first."""
    new = {}
    for r in sorted(store.rows(phones.PHONES), key=lambda r: r["id"]):
        new[(r.get("email") or "").lower()] = r
    todo = {k for k, r in new.items() if r.get("status") == "none" and r.get("source") != DONE}
    firms = {}
    for r in store.rows(store.CONTACTS):
        k = (r.get("email") or "").lower()
        if k in todo and re.search(r"\w\.\w", r.get("website") or "") and r.get("status") not in GONE:
            firms.setdefault(k, r)
    return sorted(firms.values(), key=lambda r: (-(r.get("stage") or 0), -r["id"]))


def main():
    if not store.ready():
        return 1
    firms, count = blanks(), collections.Counter()
    print(f"{len(firms)} firms without a number to look at again")
    if firms:
        asyncio.run(run(firms[:MOST], count))
        print("second look: " + ", ".join(f"{v} {k}" for k, v in count.items() if v))
        print("why: " + ", ".join(f"{v} {k}" for k, v in why.most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
