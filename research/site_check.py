#!/usr/bin/env python3
"""Opens firms' websites in a real browser and records what a visitor can really see: visible text after the page has
loaded and been scrolled, footer years, call links, forms, dead links. A fault named in a website email must be visible here.
This repo is public: results go to the private table only, logs show counts only.
"""
import asyncio
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
CAMPAIGN, WORKERS, PART = "site_check", 5, 7000

FACTS = r"""() => {
  const seen = el => { if (!el || !el.checkVisibility || !el.checkVisibility({opacityProperty: true, visibilityProperty: true})) return false;
    const r = el.getBoundingClientRect(); return r.width > 2 && r.height > 2; };
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT), vis = [], hid = [];
  let n, last = null;
  while ((n = w.nextNode())) {
    const t = clean(n.nodeValue), p = n.parentElement;
    if (!t || !p || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(p.tagName)) continue;
    const list = seen(p) ? vis : hid, b = p.closest('p,li,h1,h2,h3,h4,h5,h6,td,button,a,div') || p;
    if (b === last && list.length) list[list.length - 1] += ' ' + t; else list.push(t);
    last = b;
  }
  const links = [...document.querySelectorAll('a')].map(a => ({t: clean(a.innerText).slice(0, 50) || clean(a.getAttribute('aria-label')).slice(0, 50), h: a.getAttribute('href'), u: a.href,
    v: seen(a) || [...a.children].some(seen), sub: !!(a.parentElement && a.parentElement.querySelector('ul,.sub-menu')), pop: !!(a.getAttribute('aria-haspopup') || a.getAttribute('data-toggle') || a.getAttribute('data-bs-toggle') || a.getAttribute('role') === 'button')}));
  const forms = [...document.querySelectorAll('form')].map(f => [...f.querySelectorAll('input:not([type=hidden]):not([type=submit]),textarea,select')].filter(seen)
    .map(i => clean(i.getAttribute('placeholder') || i.getAttribute('aria-label') || i.name || i.type).slice(0, 30))).filter(x => x.length);
  const loose = [...document.querySelectorAll('input:not([type=hidden]):not([type=submit]),textarea')].filter(i => !i.closest('form') && seen(i)).length;
  return {title: document.title, vis: vis.join('\n'), hid: hid.join('\n'), links, forms, loose,
    frames: [...document.querySelectorAll('iframe')].filter(seen).map(f => (f.src || '').slice(0, 90)).slice(0, 8),
    imgs: [...document.images].filter(seen).length, broken: [...document.images].filter(i => seen(i) && i.complete && !i.naturalWidth && i.getAttribute('src')).map(i => (i.getAttribute('src') || '').slice(-60)).slice(0, 8),
    wide: document.documentElement.scrollWidth, vp: innerWidth, meta: !!document.querySelector('meta[name=viewport]')};
}"""


async def settle(page):
    try:
        await page.wait_for_load_state("networkidle", timeout=9000)
    except Exception:
        pass
    for _ in range(25):
        done = await page.evaluate("() => { scrollBy(0, innerHeight * 0.8); return scrollY + innerHeight >= document.body.scrollHeight - 5; }")
        await page.wait_for_timeout(350)
        if done:
            break
    await page.wait_for_timeout(2500)  # numbers that count up from 0 need time to finish


async def look(ctx, url):
    page = await ctx.new_page()
    try:
        r = await page.goto(url, timeout=35000, wait_until="domcontentloaded")
        await settle(page)
        f = await page.evaluate(FACTS)
        f.update(url=page.url, status=r.status if r else 0)
        return f
    except Exception as e:
        return {"error": type(e).__name__, "url": url}
    finally:
        await page.close()


def slim(f, status):
    """The facts worth keeping, short."""
    if "error" in f:
        return f
    L = f["links"]
    tel = [x for x in L if (x["h"] or "").lower().startswith("tel:")]
    host = urllib.parse.urlparse(f["url"]).netloc.replace("www.", "")
    dead = [x["t"] for x in L if x["v"] and x["t"] and (x["h"] in (None, "", "#", "#!") or (x["h"] or "").startswith("javascript:void")) and not x["sub"] and not x["pop"]]
    selfl = [x["t"] for x in L if x["v"] and x["t"] and x["u"].rstrip("/#") == f["url"].rstrip("/#") and x["h"] not in (None, "", "#") and not re.search(r"home|logo|skip", x["t"], re.I)]
    return {"url": f["url"], "status": f["status"], "title": f["title"][:120],
            "years": sorted(set(re.findall(r"(?:©|\(c\)|copyright)[^\n]{0,60}?((?:19|20)\d\d(?:\s*[-–]\s*(?:19|20)?\d\d)?)", f["vis"], re.I)))[:6],
            "copyright": re.findall(r"[^\n]*(?:©|copyright)[^\n]*", f["vis"], re.I)[:3],
            "tel": sorted({(x["t"], x["h"], x["v"]) for x in tel})[:10], "phones": sorted(set(re.findall(r"(?:\+44|0)[\d\s()]{9,14}\d", f["vis"])))[:12],
            "mail": sorted({x["h"] for x in L if (x["h"] or "").lower().startswith("mailto:")})[:6],
            "forms": f["forms"][:5], "loose": f["loose"], "frames": f["frames"], "dead": dead[:12], "self": selfl[:10], "broken_img": f["broken"], "imgs": f["imgs"],
            "bad_links": status, "wide": f["wide"], "vp": f["vp"], "meta": f["meta"], "host": host}


async def check(browser, devices, url):
    url = url if url.startswith("http") else "https://" + url
    desk = await browser.new_context(viewport={"width": 1366, "height": 900}, locale="en-GB", ignore_https_errors=True)
    mob = await browser.new_context(**devices["Pixel 7"], locale="en-GB", ignore_https_errors=True)
    out = {}
    try:
        d = await look(desk, url)
        if "error" in d and url.startswith("https://"):
            d = await look(desk, "http://" + url[8:])
        bad = []
        if "links" in d:
            host = urllib.parse.urlparse(d["url"]).netloc
            todo = {x["u"].split("#")[0]: x["t"] for x in d["links"] if x["v"] and urllib.parse.urlparse(x["u"]).netloc == host and x["u"].startswith("http")}
            for u, t in list(todo.items())[:30]:
                try:
                    r = await desk.request.get(u, timeout=12000)
                    if r.status in (404, 410) or r.status >= 500:
                        bad.append([t, u[-60:], r.status])
                except Exception:
                    pass
        out["desk"] = slim(d, bad)
        out["mob"] = slim(await look(mob, d.get("url") or url), [])
        contact = next((x["u"] for x in d.get("links", []) if re.search(r"contact|quote|enquir", (x["t"] or "") + (x["h"] or ""), re.I) and (x["u"] or "").startswith("http")
                        and urllib.parse.urlparse(x["u"]).netloc == urllib.parse.urlparse(d["url"]).netloc and x["u"].split("#")[0].rstrip("/") != d["url"].split("#")[0].rstrip("/")), None)
        if contact:
            c = slim(await look(desk, contact), [])
            out["contact"] = {k: c.get(k) for k in ("url", "status", "error", "forms", "loose", "frames", "tel")}
        out["_text"], out["_hidden"] = d.get("vis", ""), d.get("hid", "")
    finally:
        await desk.close()
        await mob.close()
    return out


SPLIT = re.compile(r"^(.*?(?:aren't on a site that wins you quotes|deserves? a site that wins you quotes)\.) (.+)$", re.S)
NO_SITE = re.compile(r"only finds a listing|couldn't find a website")
FORM = "There's no quote form on the home page."
TEL = "The phone number isn't tap-to-call."


def quote_form(d):
    real = [[x for x in f if not re.search(r"search|captcha|checkbox|bot-field|^s$|^q$", x, re.I)] for f in d.get("forms") or []]
    return any(real) or (d.get("loose") or 0) >= 1 or any(re.search(r"captcha|schedul|calendly|booking|form|tally|jotform|filesusr|survey", x, re.I) for x in d.get("frames") or [])


def seen_faults(got, text):
    """The plain faults this browser visit proves by itself, strongest first."""
    D, M = got.get("desk") or {}, got.get("mob") or {}
    if not D or not M or "error" in D or "error" in M or D.get("status", 0) >= 400 or M.get("status", 0) >= 400 or len(text) < 400:
        return []
    out, lines = [], [x for x in text.split("\n") if re.search(r"©|copyright", x, re.I)]
    years = [int(y) for x in lines for y in re.findall(r"\b((?:19|20)\d\d)\b", x)]
    if years and 1995 < max(years) <= time.gmtime().tm_year - 3:
        out.append(f"The footer still says {max(years)}.")
    if D.get("phones") and not D.get("tel") and not M.get("tel"):
        out.append(TEL)
    if not quote_form(D) and not quote_form(M):
        out.append(FORM)
    return out


def proven(claim, got, text):
    """True only when every part of the sentence is one of the known faults and this browser visit shows it."""
    faults, rest, D, M = seen_faults(got, text), claim, got.get("desk") or {}, got.get("mob") or {}
    if not faults and not text:
        return False
    flat = re.sub(r"\s+", " ", text).lower()
    tests = [
        (r"(?:the|your)?\s*(?:site(?:'s)? )?footer (?:on your site )?(?:still )?says (?:copyright )?((?:19|20)\d\d)", lambda m: f"The footer still says {m[1]}." in faults),
        (r"(?:the|your)?\s*phone numbers? (?:isn't|aren't) tap-to-call(?: on a phone)?", lambda m: TEL in faults),
        (r"(?:there's|there is|your home page has|the home page has) no quote form(?: on (?:the|your) home page)?", lambda m: FORM in faults),
        (r"the ([^.]{2,40}?) (?:link|button)(?: on your home page)? goes to a page that doesn't exist", lambda m: any(m[1].lower() in str(b[0]).lower() for b in D.get("bad_links") or [])),
        (r"(?:the|your) home page (?:still )?shows the words '([^']{4,60})'", lambda m: m[1].lower() in flat),
        (r"(?:the|your) site isn't set up for phones", lambda m: bool(M) and "error" not in M and not M.get("meta")),
    ]
    found = 0
    for pat, ok in tests:
        m = re.search(pat, rest, re.I)
        if m:
            if not ok(m):
                return False
            found += 1
            rest = rest.replace(m[0], " ", 1)
    return found > 0 and not re.sub(r"\b(?:and|the|your)\b|[^a-z0-9]", "", rest.lower())


def judge(body, got, text, status):
    """What to do with a waiting first email: (state, body, fault). Only the fault sentence is ever changed."""
    p = body.split("\n\n")
    if len(p) > 1 and NO_SITE.search(p[1]):
        return "approved", body, ""
    m = SPLIT.match(p[1]) if len(p) > 1 else None
    if not m or status != "read":
        return "held", body, ""
    if proven(m[2], got, text):
        return "approved", body, m[2]
    better = seen_faults(got, text)
    if not better:
        return "held", body, ""
    p[1] = m[1] + " " + better[0]
    return "approved", "\n\n".join(p), better[0]


def settle_email(store, key, got, text, status):
    """New website emails wait in state "checking"; this visit approves, corrects or holds them. Emails already approved are only corrected or held."""
    for r in store.rows(store.EMAILS, ("id", "eq", int(key[6:]))):
        if r.get("state") not in ("checking", "approved") or r.get("sent_at"):
            return
        state, body, fault = judge(r["body"], got, text, status)
        store.update(store.EMAILS, [("id", "eq", r["id"]), ("state", "eq", r["state"])], {"state": state, "body": body})
        day = time.strftime("%-d %b %Y", time.gmtime())
        if fault:
            store.update(store.CONTACTS, [("email", "eq", r["email"]), ("niche", "eq", r["niche"])], {"why_buy": f"Seen in a browser, {day}: {fault}"})
        what = "held, no fault could be confirmed" if state == "held" else "fault corrected" if body != r["body"] else "ok"
        store.insert(store.LOG, [{"ts": store.now(), "event": "browser_check", "email": "", "niche": r["niche"], "detail": f"hwk_emails {r['id']} | {what}"}])
        return what


def targets(store, sent_too):
    """Website first emails waiting (or, for an audit, already sent) that have no check yet."""
    have = {r["firm_key"] for r in store.rows(store.POOL, ("campaign", "eq", CAMPAIGN))}
    site = {}
    for r in store.rows(store.CONTACTS, ("niche", "like", "web_%")):
        site[(r.get("email") or "").lower()] = (r.get("website") or "").strip()
    out = []
    for state in ["checking", "approved"] + (["sent"] if sent_too else []):
        for r in store.rows(store.EMAILS, ("state", "eq", state), ("stage", "eq", 1), ("niche", "like", "web_%")):
            s = site.get((r.get("email") or "").lower(), "")
            if f"email-{r['id']}" not in have:
                out.append((f"email-{r['id']}", s if re.search(r"\w\.\w", s) else ""))
    return out


async def run(store, jobs):
    from playwright.async_api import async_playwright
    count = {"read": 0, "not_read": 0, "no_website": 0}
    q = asyncio.Queue()
    for j in jobs:
        q.put_nowait(j)
    async with async_playwright() as p:
        browser = await p.chromium.launch()

        async def work():
            while not q.empty():
                key, url = q.get_nowait()
                if not url:
                    got, status = {}, "no_website"
                else:
                    try:
                        got = await asyncio.wait_for(check(browser, p.devices, url), 240)
                    except Exception as e:
                        got = {"desk": {"error": type(e).__name__}}
                    d = got.get("desk", {})
                    status = "not_read" if "error" in d or d.get("status", 0) >= 400 or len(got.get("_text", "")) < 80 else "read"
                count[status] += 1
                text, hidden = got.pop("_text", ""), got.pop("_hidden", "")
                rows = [("facts", json.dumps(got, separators=(",", ":"))[:9000])] + [(f"text{i // PART + 1}", text[i:i + PART]) for i in range(0, min(len(text), PART * 3), PART)]
                if hidden:
                    rows.append(("hidden", hidden[:PART]))
                what = settle_email(store, key, got, text, status)
                count[what] = count.get(what, 0) + 1 if what else 0
                stamp = store.now()
                store.insert(store.POOL, [{"campaign": CAMPAIGN, "run_on": time.strftime("%Y-%m-%d", time.gmtime()), "firm_key": key, "company": part, "status": status,
                                           "data": data, "imported_at": stamp} for part, data in rows])
        await asyncio.gather(*[work() for _ in range(WORKERS)])
        await browser.close()
    print("websites opened: " + ", ".join(f"{v} {k}" for k, v in count.items() if k))


def main():
    import store
    if not store.ready():
        return 1
    jobs = targets(store, store.run_input("sent") == "yes")
    limit = int(store.run_input("limit") or 0)
    jobs = jobs[:limit] if limit else jobs
    print(f"{len(jobs)} to open")
    if jobs:
        asyncio.run(run(store, jobs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
