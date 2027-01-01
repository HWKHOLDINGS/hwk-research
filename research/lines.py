#!/usr/bin/env python3
"""Opening lines that claimed more than the firm's page says.
collect: opens the pages of firms whose line was turned down and keeps their plain facts in the private table.
apply:   a rewritten line is used only when the exact words it rests on are on the page it names.
This repo is public: results go to the private tables only, logs show counts only. Nothing here sends anything.
"""
import asyncio
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from site_check import look  # noqa: E402

CAMPAIGN, WORKERS, KEEP = "line_facts", 5, 2400
ABOUT = re.compile(r"about|who-we-are|our-story|our-company|history|why-", re.I)
FACT = re.compile(r"\b(since|founded|established|formed|launched|started|opened|began|celebrat\w+|years|speciali[sz]\w*|accredit\w*|certifi\w*|award\w*|member|partner|clients|customers|family|independent|iso ?\d+|cyber essentials|sectors?|based in|offices?)\b|\b(19|20)\d\d\b", re.I)
NOISE = re.compile(r"cookie|privacy|©|copyright|all rights|registered (in|office|number)|company (no|number|reg)|vat (no|number|reg)", re.I)


def plain(s):
    s = (s or "").lower().replace("\u00a0", " ")
    for a, b in (("’", "'"), ("‘", "'"), ("“", '"'), ("”", '"'), ("–", "-"), ("—", "-")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def fixes(log):
    """Newest rewritten line per firm, as {email: (row, detail)}."""
    out = {}
    for r in sorted(log, key=lambda r: r["id"]):
        try:
            d = json.loads(r["detail"])
        except ValueError:
            continue
        if isinstance(d, dict):
            out[(r.get("email") or "").lower()] = (r, d)
    return out


def sound(d):
    """Why a rewritten line can't be used, or "" when its wording is in order."""
    line, quote = str(d.get("line") or ""), plain(d.get("quote"))
    if not line.startswith("I saw ") or not line.endswith(".") or len(line.split()) >= 25:
        return "line not in the right form"
    if len(quote.split()) < 3:
        return "no words from the page"
    if not re.match(r"https?://\S+\.\S+$", str(d.get("source") or "")):
        return "no page"
    page_numbers = set(re.findall(r"\d+", quote.replace(",", "")))
    if set(re.findall(r"(?<![A-Za-z\d])\d+", line.replace(",", ""))) - page_numbers:
        return "a number in the line is not in the page's words"
    return ""


def same_site(a, b):
    if not (isinstance(a, str) and isinstance(b, str)):
        return False
    h = [urllib.parse.urlparse(x).netloc.lower().removeprefix("www.") for x in (a, b)]
    return h[0] == h[1]


def facts_of(text):
    seen, out = set(), []
    for s in re.split(r"\n|(?<=[.!?])\s+", text):
        s = re.sub(r"\s+", " ", s).strip()
        if 25 <= len(s) <= 260 and plain(s) not in seen and FACT.search(s) and not NOISE.search(s):
            seen.add(plain(s))
            out.append((len(FACT.findall(s)) + 2 * bool(re.search(r"\b(19|20)\d\d\b", s)), len(out), s))
    return [s for _, _, s in sorted(out, key=lambda x: (-x[0], x[1]))]


async def each(jobs, work):
    from playwright.async_api import async_playwright
    q = asyncio.Queue()
    for j in jobs:
        q.put_nowait(j)
    async with async_playwright() as p:
        browser = await p.chromium.launch()

        async def go():
            while not q.empty():
                ctx = await browser.new_context(locale="en-GB")
                try:
                    await asyncio.wait_for(work(ctx, q.get_nowait()), 240)
                except asyncio.TimeoutError:
                    print("one page took too long")
                finally:
                    await ctx.close()
        await asyncio.gather(*[go() for _ in range(WORKERS)])
        await browser.close()


def readable(f):
    return "error" not in f and f.get("status", 0) < 400 and len(f.get("vis", "")) > 80 and "captcha" not in f.get("url", "")


def waiting(store):
    """Contacts never written to whose line was turned down: {email: contact}, and the log rows that hold them back."""
    held = {}
    for r in store.rows(store.LOG, ("event", "eq", "draft_skipped")):
        held.setdefault((r.get("email") or "").lower(), []).append(r)
    firms = {(c.get("email") or "").lower(): c for c in store.rows(store.CONTACTS, ("status", "eq", "needs_review")) if (c.get("email") or "").lower() in held}
    return firms, held


def collect(store):
    firms, _ = waiting(store)
    have = {r["firm_key"] for r in store.rows(store.POOL, ("campaign", "eq", CAMPAIGN)) if r["status"] == "read"}
    jobs = [c for e, c in firms.items() if f"line-{c['id']}" not in have]
    count = {"read": 0, "not_read": 0}

    async def work(ctx, c):
        home = c.get("website") or ""
        home = home if home.startswith("http") else "https://" + home
        pages, got = [], await look(ctx, home)
        if readable(got):
            pages.append(got)
            links = []
            for x in got["links"]:
                if x["v"] and same_site(x["u"], got["url"]) and ABOUT.search(urllib.parse.urlparse(x["u"]).path) and x["u"].split("#")[0] not in links:
                    links.append(x["u"].split("#")[0])
            src = c.get("bespoke_source") or ""
            todo = ([src] if src.startswith("http") and same_site(src, got["url"]) else []) + links[:2]
            for u in dict.fromkeys(todo):
                if u.rstrip("/") != got["url"].rstrip("/"):
                    f = await look(ctx, u)
                    if readable(f):
                        pages.append(f)
        out, known = [], set()
        for f in pages:
            keep = [s for s in facts_of(f["vis"]) if plain(s) not in known]
            known |= {plain(s) for s in keep}
            out.append({"url": f["url"], "facts": keep})
        room = KEEP // max(len(out), 1)
        for o in out:
            n, keep = 0, []
            for s in o["facts"]:
                if n + len(s) <= room:
                    keep.append(s)
                    n += len(s)
            o["facts"] = keep
        ok = any(o["facts"] for o in out)
        count["read" if ok else "not_read"] += 1
        store.insert(store.POOL, [{"campaign": CAMPAIGN, "run_on": time.strftime("%Y-%m-%d", time.gmtime()), "firm_key": f"line-{c['id']}", "company": c["company"],
                                   "status": "read" if ok else "not_read", "data": json.dumps({"email": c["email"], "niche": c["niche"], "pages": out, "first": got.get("error") or f"{got.get('status')}, {len(got.get('vis', ''))} characters"}), "imported_at": store.now()}])
    asyncio.run(each(jobs, work))
    print("firms opened: " + ", ".join(f"{v} {k}" for k, v in count.items()))


def apply(store):
    firms, held = waiting(store)
    done = {int(m[1]) for r in store.rows(store.LOG, ("event", "eq", "line_checked")) if (m := re.match(r"line_fixed (\d+) ", r["detail"] or ""))}
    jobs = [(e, r, d) for e, (r, d) in fixes(store.rows(store.LOG, ("event", "eq", "line_fixed"))).items() if r["id"] not in done and e in firms]
    count = {"used": 0, "not_used": 0}

    async def work(ctx, job):
        email, row, d = job
        why = sound(d)
        if not why:
            f = await look(ctx, d["source"])
            why = "the page could not be read" if not readable(f) else "" if plain(d["quote"]) in plain(f["vis"].replace("\n", " ")) else "the words are not on the page"
        if not why:
            c = firms[email]
            store.update(store.CONTACTS, [("id", "eq", c["id"]), ("status", "eq", "needs_review")], {"bespoke_line": d["line"], "bespoke_source": d["source"]})
            for s in held[email]:
                if s["id"] < row["id"]:
                    store.update(store.LOG, [("id", "eq", s["id"])], {"event": "draft_skipped_fixed"})
        count["not_used" if why else "used"] += 1
        store.insert(store.LOG, [{"ts": store.now(), "event": "line_checked", "email": email, "niche": row["niche"], "detail": f"line_fixed {row['id']} | {why or 'used'}"}])
    if jobs:
        asyncio.run(each(jobs, work))
    print(f"rewritten lines: {len(jobs)} waiting, " + ", ".join(f"{v} {k}" for k, v in count.items()))


def edit_rules(store):
    """One-off: the newest private edit is made to the newest shared rules, as a new row."""
    config = "5MdXfvZBPe8RPc7J"
    d = json.loads(max(store.rows(store.LOG, ("event", "eq", "task_step_edit")), key=lambda r: r["id"])["detail"])
    now = max(store.rows(config, ("key", "eq", "task_step")), key=lambda r: r["id"])
    text = now["value"]
    for e in d["edits"]:
        if text.count(e["find"]) != 1:
            print("rules not changed: a place to edit was not found once")
            return
        text = text.replace(e["find"], e["put"])
    store.insert(config, [{"key": "task_step", "value": text, "note": d["note"]}])
    print(f"rules changed: {len(now['value'])} to {len(text)} characters")


def main():
    import store
    if not store.ready():
        return 1
    if store.run_input("edit") == "yes":
        edit_rules(store)
    if store.run_input("collect") == "yes":
        collect(store)
    apply(store)
    return 0


if __name__ == "__main__":
    sys.exit(main())
