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
HWK = ("recruitment", "it_msp", "accountancy", "fire_security")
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
                job = q.get_nowait()  # taken before anything is waited for: with few jobs another worker could empty the queue meanwhile
                ctx = await browser.new_context(locale="en-GB")
                try:
                    await asyncio.wait_for(work(ctx, job), 240)
                except asyncio.TimeoutError:
                    print("one page took too long")
                finally:
                    await ctx.close()
        await asyncio.gather(*[go() for _ in range(WORKERS)])
        await browser.close()


def readable(f):
    return "error" not in f and f.get("status", 0) < 400 and len(f.get("vis", "")) > 80 and "captcha" not in f.get("url", "")


def ours_only(store, event):
    """Log rows of our own niches, asked for by name: rows about a client's firms never leave the private tables."""
    return [r for n in HWK for r in store.rows(store.LOG, ("event", "eq", event), ("niche", "eq", n))]


def waiting(store):
    """Contacts never written to whose line was turned down: {email: contact}, and the log rows that hold them back."""
    held = {}
    for r in ours_only(store, "draft_skipped"):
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


def apply(store, book):
    """Rewritten lines from the research task (line_fixed). Our own niches only."""
    log = ours_only(store, "line_fixed")
    checked = ours_only(store, "line_checked")
    done = {int(m[1]) for r in checked if (m := re.match(r"line_fixed (\d+) ", r["detail"] or ""))}
    held = {}
    for r in ours_only(store, "draft_skipped") + ours_only(store, "line_rewrite"):
        held.setdefault((r.get("email") or "").lower(), []).append(r)
    ours = {(c.get("email") or "").lower(): c for st in ("needs_review", "parked_niche") for c in store.rows(store.CONTACTS, ("status", "eq", st)) if not c.get("stage")}
    jobs = []
    for e, (r, d) in fixes(log).items():
        if r["id"] not in done and e in ours and (e in held or d.get("line") == ours[e].get("bespoke_line")):
            jobs.append(("hwk", ours[e], r, d))
    count = {"used": 0, "not_used": 0}

    def use(niche, c, d):
        store.update(store.CONTACTS, [("id", "eq", c["id"])], {"bespoke_line": d["line"], "bespoke_source": d["source"]})
        book.put(niche, c, "ok", d["line"])

    async def work(ctx, job):
        niche, c, row, d = job
        why = sound(d) or ("line goes out of date" if AGES.search(d["line"]) else "") or await on_page(ctx, d)
        if not why:
            use(niche, c, d)
            for s in held.get((c.get("email") or "").lower(), []):
                if s["id"] < row["id"]:
                    store.update(store.LOG, [("id", "eq", s["id"])], {"event": s["event"] + "_fixed"})
        count["not_used" if why else "used"] += 1
        store.insert(store.LOG, [{"ts": store.now(), "event": "line_checked", "email": row["email"], "niche": row["niche"], "detail": f"line_fixed {row['id']} | {why or 'used'}"}])
    if jobs:
        asyncio.run(each(jobs, work))
    used = {int(m[1]) for r in ours_only(store, "line_checked") if (m := re.match(r"line_fixed (\d+) \| used", r["detail"] or ""))}
    for e, (r, d) in fixes([r for r in log if r["id"] in used]).items():
        if e in ours and ours[e].get("bespoke_line") == d["line"] and not book.get("hwk", ours[e]):
            book.put("hwk", ours[e], "ok")
    print(f"rewritten lines: {len(jobs)} waiting, " + ", ".join(f"{v} {k}" for k, v in count.items()))


STOP = set("that this with from have been their which about also more than into your they were will what when where over under after before through across including includes other some made make here there them then these those between while during being".split())
MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december"
AGES = re.compile(r"\b(this (week|month|year|spring|summer|autumn|winter|season|christmas|" + MONTHS + r")|next (week|month|year)|today|tomorrow|tonight|recent(ly)?|latest|upcoming|currently|festive|christmas|santa|panto|pantomime|new year'?s?|until|deadline (of|is|for|on)|"
                  r"is (running|hosting|staging|looking|seeking|recruiting|hiring|performing|touring|holding|advertising|opening|marking|celebrating|promoting|joining)|are (running|touring|hosting|blogging|recruiting|hiring|seeking|looking|advertising))\b|\b(in|on|from|since|by)( early| mid| late)?( \d{1,2})? (" + MONTHS + r")\b(?! (19|20)\d\d)", re.I)


def words(s):
    return {w[:5] for w in re.findall(r"[a-z]{4,}", plain(s)) if w not in STOP}


def needs(line, firm):
    """What one passage of the page must hold for the line to stand: its numbers, its names, most of its words."""
    own = words(firm) | {w[:5] for w in re.findall(r"[a-z]+", plain(firm))}
    rest = re.sub(r"^I saw\s+", "", line)
    names = {plain(w).strip("'").removesuffix("'s")[:5] for w in re.findall(r"(?<![.\w])[A-Z][\w'’&-]+", rest)[0:]} - own - {"i", "the", "a", "its", "your"}
    first = re.match(r"[A-Z][\w'’&-]+", rest)
    if first and plain(first[0])[:5] in own:
        names.discard(plain(first[0])[:5])
    return set(re.findall(r"(?<![A-Za-z\d])\d+", line.replace(",", ""))), names, words(rest) - own


def backing(line, firm, text, span=1):
    """Best passage for a line, as (share of it that is there, passage). 1.0 only when every number and name is in it."""
    nums, names, want = needs(line, firm)
    blocks = [b for b in (re.sub(r"\s+", " ", x).strip() for x in text.split("\n")) if b]
    best = (0.0, "")
    for i in range(len(blocks)):
        b = " ".join(blocks[i:i + span])
        if len(b) < 15:
            continue
        p, have = plain(b), {w[:5] for w in re.findall(r"[a-z]{2,}", plain(b))}
        n = set(re.findall(r"\d+", p.replace(",", "")))
        total = 2 * len(nums) + 2 * len(names) + len(want - names)
        got = 2 * len(nums & n) + 2 * len([x for x in names if x in have or x in p]) + len((want - names) & have)
        share = got / total if total else 0
        if nums - n or any(x not in have and x not in p for x in names):
            share = min(share, 0.89)
        if share > best[0]:
            best = (round(share, 2), b[:600])
    return best


def proven(line, firm, text):
    """One short passage holds the whole claim, and it is not something the page only says will happen."""
    share, passage = backing(line, firm, text)
    return share >= 0.9 and len(passage) <= 400 and not (" will " in passage and " will " not in line)


def unsent(c):
    return not c.get("stage") and str(c.get("status") or "").lower() not in ("struck", "rejected", "replied", "bounced", "opted_out", "declined", "done", "contacted")


class Book:
    """What is known about each line, in the private table. A verdict counts only for the exact words it was given for."""
    def __init__(self, store):
        self.store, self.rows, self.unsaved = store, {}, []
        for r in sorted(store.rows(store.POOL, ("campaign", "eq", "line_gate"), ("firm_key", "like", "hwk:%")), key=lambda r: r["id"]):
            self.rows[r["firm_key"]] = (r["status"], r["data"])

    def get(self, niche, c):
        status, line = self.rows.get(f"{niche}:{c['id']}", ("", ""))
        if status == "ages" and not AGES.search(line):  # the date rule has been loosened since
            return ""
        return status if line == (c.get("bespoke_line") or "") else ""

    def put(self, niche, c, status, line=None):
        line = c.get("bespoke_line") or "" if line is None else line
        self.rows[f"{niche}:{c['id']}"] = (status, line)
        self.unsaved.append({"campaign": "line_gate", "run_on": time.strftime("%Y-%m-%d", time.gmtime()), "firm_key": f"{niche}:{c['id']}", "company": c["company"],
                             "status": status, "data": line, "imported_at": self.store.now()})
        if len(self.unsaved) >= 25:
            self.save()

    def save(self):
        rows, self.unsaved = self.unsaved, []
        for wait in (0, 20, 60):  # a row saved twice does no harm
            time.sleep(wait)
            try:
                return self.store.insert(self.store.POOL, rows) if rows else None
            except OSError:
                pass
        self.store.insert(self.store.POOL, rows)


async def on_page(ctx, d):
    f = await look(ctx, d["source"])
    return "the page could not be read" if not readable(f) else "" if plain(d["quote"]) in plain(f["vis"].replace("\n", " ")) else "the words are not on the page"


def gate(store, book, limit=260):
    """Every line of ours not yet used in an email is compared with its page. A line that fails is kept from the daily drafts
    and sent for rewriting. A client's contact table is never opened here."""
    written = {(r.get("email") or "").lower() for r in store.rows(store.EMAILS, ("stage", "eq", 1))}
    todo = []
    for status in ("needs_review", "parked_niche"):
        todo += [(1 if status == "needs_review" else 3, "hwk", c) for c in store.rows(store.CONTACTS, ("status", "eq", status))
                 if c.get("niche") in HWK and not c.get("stage") and (c.get("email") or "").lower() not in written]
    looked = sorted(todo, key=lambda x: x[0])
    todo = [x for x in looked if not book.get(x[1], x[2])]
    count = {}
    for r in ours_only(store, "draft_skipped"):
        c = next((c for _, n, c in looked if n == "hwk" and (c.get("email") or "").lower() == (r["email"] or "").lower()), None)
        if c and (r["detail"] or "").endswith("| line goes out of date") and not AGES.search(c.get("bespoke_line") or ""):
            store.update(store.LOG, [("id", "eq", r["id"])], {"event": "draft_skipped_fixed"})

    async def work(ctx, job):
        _, niche, c = job
        line = c.get("bespoke_line") or ""
        if not line.startswith("I saw "):
            got = "fail"
        elif AGES.search(line):
            got = "ages"
        else:
            f = await look(ctx, c.get("bespoke_source") or "")
            got = "unread" if not readable(f) else "ok" if proven(line, c["company"], f["vis"]) else "fail"
        count[got] = count.get(got, 0) + 1
        book.put(niche, c, got)
    if todo:
        asyncio.run(each(todo[:limit], work))
    book.save()
    # every line that failed is on the list for rewriting once, even after an interrupted run
    known = {(r.get("email") or "").lower() for e in ("draft_skipped", "line_rewrite") for r in ours_only(store, e)}
    stopped = []
    for _, niche, c in looked:
        got, key = book.get(niche, c), (c.get("email") or "").lower()
        if got in ("", "ok") or niche == "hwk" and got == "unread" or key in known:
            continue
        # HWK's daily drafts compare each line with its page themselves, so there only a dated line is stopped outright
        stopped.append({"ts": store.now(), "event": "draft_skipped" if niche == "hwk" and got == "ages" else "line_rewrite", "email": c["email"], "niche": c["niche"] if niche == "hwk" else niche,
                        "detail": f"{c['company']} | " + {"ages": "line goes out of date", "unread": "page could not be read", "fail": "line not fully on the page"}[got]})
    for i in range(0, len(stopped), 50):
        store.insert(store.LOG, stopped[i:i + 50])
    print(f"lines compared: {min(len(todo), limit)} of {len(todo)}; " + ", ".join(f"{v} {k}" for k, v in count.items()))


def client_lines(store, limit=260):
    """Clients' opening lines, from the private table that holds no contact details. This job only writes what it found there;
    a private n8n workflow decides what it means for a firm. An answer names the exact line it was given for."""
    lines = [t for t in store.rows(store.CLIENT_LINES, ("sent", "eq", "no"))]
    todo = [("new", t) for t in lines if t.get("new_line") and not t.get("new_result")]
    todo += [("line", t) for t in lines if t.get("line") and t.get("result_key") != t.get("line_key")]
    todo.sort(key=lambda x: (x[0] != "new", x[1].get("approved") != "yes"))
    count = {}

    async def work(ctx, job):
        kind, t = job
        if kind == "new":
            d = {"line": t["new_line"], "quote": t["new_quote"], "source": t["new_source"]}
            got = sound(d) or ("line goes out of date" if AGES.search(d["line"]) else "") or await on_page(ctx, d) or "ok"
            store.update(store.CLIENT_LINES, [("id", "eq", t["id"]), ("new_id", "eq", t["new_id"])], {"new_result": got, "checked_at": store.now()})
        else:
            if not t["line"].startswith("I saw "):
                got = "fail"
            elif AGES.search(t["line"]):
                got = "ages"
            else:
                f = await look(ctx, t.get("source") or "")
                got = "unread" if not readable(f) else "ok" if proven(t["line"], t["company"], f["vis"]) else "fail"
            store.update(store.CLIENT_LINES, [("id", "eq", t["id"]), ("line_key", "eq", t["line_key"])], {"result": got, "result_key": t["line_key"], "checked_at": store.now()})
        key = ("rewritten: " if kind == "new" else "") + (got if kind == "line" or got == "ok" else "not used")
        count[key] = count.get(key, 0) + 1
    if todo:
        asyncio.run(each(todo[:limit], work))
    print(f"client lines: {len(lines)} on the list, {min(len(todo), limit)} of {len(todo)} compared; " + ", ".join(f"{v} {k}" for k, v in count.items()))


FIRST = re.compile(r"\b(" + "|".join("""Adam Adrian Alan Albert Alex Alexander Alexandra Alice Alison Amanda Amy Andrea Andrew Andy Angela Ann Anna Anne Annie Anthony Arthur Barbara Barry Ben Benjamin Bernard Beth Bill Bob Brian Bruce Carl Carol Caroline Catherine Charles Charlotte Chloe Chris Christina Christine Christopher Claire Clare Clive Colin Craig Dan Daniel Darren Dave David Dean Deborah Denise Derek Diana Diane Dominic Donald Donna Dorothy Duncan Edward Eileen Elaine Eleanor Elizabeth Ellen Emily Emma Eric Fiona Frances Francis Frank Fred Gareth Gary Gavin Geoff Geoffrey George Georgina Gerald Gillian Glenn Gordon Graham Greg Guy Hannah Harriet Harry Heather Helen Henry Howard Hugh Ian Isabel Jack Jackie Jacob Jacqueline James Jamie Jan Jane Janet Jason Jean Jeff Jennifer Jenny Jeremy Jessica Jill Jim Joan Joanna Joanne Joe John Jon Jonathan Joseph Joshua Judith Julia Julian Julie Karen Kate Katherine Katie Keith Kelly Ken Kenneth Kerry Kevin Kim Laura Lauren Lee Leo Leon Lewis Liam Linda Lisa Liz Louise Lucy Luke Lynn Malcolm Marcus Margaret Maria Marie Martin Mary Matt Matthew Maureen Max Megan Melanie Michael Michelle Mike Mohammed Muhammad Nancy Naomi Natalie Nathan Neil Nicholas Nick Nicola Nicole Nigel Oliver Olivia Pamela Patricia Patrick Paul Paula Pauline Peter Phil Philip Phillip Rachel Ralph Ray Raymond Rebecca Richard Rob Robert Robin Roger Ronald Rosemary Ross Roy Russell Ruth Sally Sam Samantha Samuel Sandra Sara Sarah Scott Sean Sebastian Sharon Sheila Simon Sonia Sophie Stephanie Stephen Steve Steven Stewart Stuart Susan Suzanne Sylvia Teresa Terry Thomas Tim Timothy Tina Toby Tom Tony Tracey Tracy Trevor Valerie Vanessa Victor Vincent Virginia Walter Wayne Wendy William Yvonne Zoe Ahmed Ali Amir Anil Fatima Hassan Hussain Ibrahim Imran Khalid Omar Priya Raj Sanjay Sunil""".split()) + r")\b")
PERSON = re.compile(r"\b(mr|mrs|ms|miss|dr|prof|professor|sir|dame|lord|lady|baroness|rev|reverend|rabbi|imam|chair|chairman|chief executive|ceo|trustee|director|founder|patron|president|manager|head of)\b|\S@\S|\(?\b0\d[\d\s()]{8,}", re.I)
DOES = re.compile(r"\b(is an?|are an?|is the|are the|provides?|offers?|supports?|helps?|works? (with|to|for|across)|runs?|promotes?|represents?|advis\w+|delivers?|publish\w*|aims? to|exists? to)\b", re.I)
REFUSED = re.compile(r"just a moment|attention required|access (is )?denied|verify(ing)? (that )?you are (a )?human|are you a robot|security check|pardon our interruption|request (was )?blocked|forbidden", re.I)


def opened(f):
    """What happened when a page was opened: "ok", "refused" (the site turns automated visitors away: it is left alone) or the fault."""
    if "error" in f:
        return f["error"]
    if f.get("status") in (401, 403, 405, 406, 429) or "captcha" in f.get("url", "") or REFUSED.search((f.get("title") or "") + " " + (f.get("vis") or "")[:300] if len(f.get("vis") or "") < 1500 else f.get("title") or ""):
        return "refused"
    return "ok" if readable(f) else f"status {f['status']}" if f.get("status", 0) >= 400 else "no text on the page"


def lasting(text):
    """Sentences fit for an opening line: what the firm is or does, nothing dated and no sentence that may name a person."""
    seen, out = set(), []
    for s in re.split(r"\n|(?<=[.!?])\s+", text):
        s = re.sub(r"\s+", " ", s).strip()
        if 35 <= len(s) <= 260 and plain(s) not in seen and (DOES.search(s) or FACT.search(s)) and not (NOISE.search(s) or AGES.search(s) or PERSON.search(s) or FIRST.search(s)):
            seen.add(plain(s))
            out.append((len(FACT.findall(s)) + 2 * len(DOES.findall(s)), len(out), s))
    return [s for _, _, s in sorted(out, key=lambda x: (-x[0], x[1]))]


def open_pages(store, limit=150, again=14):
    """For a client firm without a proven line: which pages of its own site this job can open, and what they say. Research writes
    the new line from these, so it never rests on a page this job can't open. No names, roles or emails are kept."""
    site = {(f["client"], f["row_id"]): f.get("website") or "" for f in store.rows(store.CLIENT_FIRMS, ("stage", "eq", 0))}
    old, todo = time.strftime("%Y-%m-%d", time.gmtime(time.time() - again * 86400)), []
    for t in store.rows(store.CLIENT_LINES, ("sent", "eq", "no")):
        if t.get("result") == "ok" or t.get("new_line") or not (t.get("line") or t.get("result") == "person") or not site.get((t["client"], t["row_id"])):
            continue
        try:
            if json.loads(t.get("other_pages") or "{}").get("on", "") > old:
                continue
        except ValueError:
            pass
        todo.append(t)
    todo.sort(key=lambda t: (t.get("approved") != "yes", t.get("result") != "unread"))
    count = {}

    async def work(ctx, t):
        home = site[(t["client"], t["row_id"])]
        home = home if home.startswith("http") else "https://" + home
        host = urllib.parse.urlparse(home).netloc
        f, pages = await look(ctx, home), []
        if opened(f) not in ("ok", "refused"):
            other = home.replace("://" + host, "://" + (host[4:] if host.startswith("www.") else "www." + host), 1)
            f = await look(ctx, other)
        home_says = opened(f)
        if home_says == "ok":
            pages.append(f)
            links = [x["u"].split("#")[0] for x in f["links"] if x["v"] and same_site(x["u"], f["url"]) and ABOUT.search(urllib.parse.urlparse(x["u"]).path)
                     and not re.search(r"team|people|staff|trustee|board", x["u"], re.I)]
            for u in list(dict.fromkeys(links))[:2]:
                if u.rstrip("/") != f["url"].rstrip("/"):
                    g = await look(ctx, u)
                    if opened(g) == "ok":
                        pages.append(g)
        known, out = set(), []
        for g in pages:
            keep, n = [], 0
            for s in lasting(g["vis"]):
                if plain(s) not in known and n + len(s) <= 900:
                    keep.append(s)
                    n += len(s)
            known |= {plain(s) for s in keep}
            if keep:
                out.append({"url": g["url"], "says": keep})
        key = home_says if home_says in ("refused", "no text on the page") else "ok" if out else "no facts" if home_says == "ok" else "not opened"
        count[key] = count.get(key, 0) + 1
        store.update(store.CLIENT_LINES, [("id", "eq", t["id"])], {"other_pages": json.dumps({"on": time.strftime("%Y-%m-%d", time.gmtime()), "home": home_says, "pages": out}, ensure_ascii=False)})
    if todo:
        asyncio.run(each(todo[:limit], work))
    print(f"client firms without a proven line: {min(len(todo), limit)} of {len(todo)} sites opened; " + ", ".join(f"{v} {k}" for k, v in count.items()))


def main():
    import store
    if not store.ready():
        return 1
    if store.run_input("collect") == "clients":  # by hand: the clients' list only
        client_lines(store)
        open_pages(store)
        return 0
    if store.run_input("collect") == "yes":
        collect(store)
    book = Book(store)
    apply(store, book)
    book.save()
    gate(store, book)
    client_lines(store)
    open_pages(store)
    return 0


if __name__ == "__main__":
    sys.exit(main())
