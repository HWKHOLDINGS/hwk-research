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


def apply(store, book):
    """Rewritten lines: from the research task (line_fixed), and corrections Chris has said yes to."""
    lock, log = clients(store), store.rows(store.LOG, ("event", "eq", "line_fixed"))
    done = {int(m[1]) for r in store.rows(store.LOG, ("event", "eq", "line_checked")) if (m := re.match(r"line_fixed (\d+) ", r["detail"] or ""))}
    held = {}
    for r in store.rows(store.LOG, ("event", "eq", "draft_skipped")) + store.rows(store.LOG, ("event", "eq", "line_rewrite")):
        held.setdefault((r.get("email") or "").lower(), []).append(r)
    ours = {(c.get("email") or "").lower(): c for st in ("needs_review", "parked_niche") for c in store.rows(store.CONTACTS, ("status", "eq", st)) if not c.get("stage")}
    theirs = {(n, (c.get("email") or "").lower()): c for n, t in lock.items() for c in store.rows(t) if unsent(c)}
    said = {r["niche"] for r in store.rows(store.LOG, ("event", "eq", "line_proposals_yes"))}
    jobs = []
    for e, (r, d) in fixes([r for r in log if not str(r.get("niche")).startswith("client_")]).items():
        if r["id"] not in done and e in ours and (e in held or d.get("line") == ours[e].get("bespoke_line")):
            jobs.append(("hwk", ours[e], r, d))
    for n in lock:
        for e, (r, d) in fixes([r for r in log if r.get("niche") == n]).items():
            # a different line for a firm already on a client's list waits for Chris's yes; proof of the line it has does not
            if r["id"] not in done and (n, e) in theirs and (n in said or d.get("line") == theirs[n, e].get("bespoke_line")):
                jobs.append((n, theirs[n, e], r, d))
    count = {"used": 0, "not_used": 0}

    def use(niche, c, d):
        table = store.CONTACTS if niche == "hwk" else lock[niche]
        store.update(table, [("id", "eq", c["id"])], {"bespoke_line": d["line"], "bespoke_source": d["source"]})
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
    used = {int(m[1]) for r in store.rows(store.LOG, ("event", "eq", "line_checked")) if (m := re.match(r"line_fixed (\d+) \| used", r["detail"] or ""))}
    for e, (r, d) in fixes([r for r in log if r["id"] in used and not str(r.get("niche")).startswith("client_")]).items():
        if e in ours and ours[e].get("bespoke_line") == d["line"] and not book.get("hwk", ours[e]):
            book.put("hwk", ours[e], "ok")
    agreed = 0
    for niche, i, line, source in proposals(store):
        c = next((c for (n, _), c in theirs.items() if n == niche and c["id"] == i), None)
        if c and c["bespoke_line"] != line:
            use(niche, c, {"line": line, "source": source})
            agreed += 1
    print(f"rewritten lines: {len(jobs)} waiting, " + ", ".join(f"{v} {k}" for k, v in count.items()) + f"; corrections agreed and used: {agreed}")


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


def clients(store):
    """Live clients whose sender waits for a proven line (private settings): {niche: table}."""
    got = max(store.rows("5MdXfvZBPe8RPc7J", ("key", "eq", "client_senders")), key=lambda r: r["id"])
    return {"client_" + c["slug"]: c["table"] for c in json.loads(got["value"]) if c.get("approve_field") == "send_ok"}


def unsent(c):
    return not c.get("stage") and str(c.get("status") or "").lower() not in ("struck", "rejected", "replied", "bounced", "opted_out", "declined", "done", "contacted")


class Book:
    """What is known about each line, in the private table. A verdict counts only for the exact words it was given for."""
    def __init__(self, store):
        self.store, self.rows, self.unsaved = store, {}, []
        for r in sorted(store.rows(store.POOL, ("campaign", "eq", "line_gate")), key=lambda r: r["id"]):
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


def reviewed(store, book):
    """Lines a person or Claude has compared with the page one by one: a private row lists their ids, once."""
    for r in store.rows(store.LOG, ("event", "eq", "line_reviewed")):
        d = json.loads(r["detail"])
        table = clients(store).get(r["niche"])
        for c in store.rows(table) if table and not d.get("done") else []:
            if c["id"] in d.get("no", []):
                book.put(r["niche"], c, "fail")
            if c["id"] in d["ids"] and not book.get(r["niche"], c):
                book.put(r["niche"], c, "ok")
        if table and not d.get("done"):
            store.update(store.LOG, [("id", "eq", r["id"])], {"detail": json.dumps(dict(d, done=True))})


def proposals(store):
    """Corrections waiting for Chris: checked against the page now, used only after a private "line_proposals_yes" row."""
    yes = store.rows(store.LOG, ("event", "eq", "line_proposals_yes"))
    said = {r["niche"] for r in yes}
    left_out = {i for r in yes for i in json.loads(r["detail"] or "{}").get("except", [])}
    checked = {r["firm_key"]: r["status"] for r in store.rows(store.POOL, ("campaign", "eq", "line_proposed"))}
    todo, ready, pages = [], [], {n: {c["id"]: c.get("bespoke_source") for c in store.rows(t)} for n, t in clients(store).items()}
    for r in store.rows(store.LOG, ("event", "eq", "line_proposed")):
        for i, line, quote, source in json.loads(r["detail"]):
            key, source = f"{r['niche']}:{i}", source or pages.get(r["niche"], {}).get(i) or ""
            if key not in checked:
                todo.append((key, {"line": line, "quote": quote, "source": source}))
            elif r["niche"] in said and i not in left_out and checked[key] == "ok":
                ready.append((r["niche"], i, line, source))
    count = {"ok": 0, "no": 0}

    async def work(ctx, job):
        key, d = job
        why = sound(d) or await on_page(ctx, d)
        count["no" if why else "ok"] += 1
        store.insert(store.POOL, [{"campaign": "line_proposed", "run_on": time.strftime("%Y-%m-%d", time.gmtime()), "firm_key": key, "company": "", "status": "no" if why else "ok", "data": why, "imported_at": store.now()}])
    if todo:
        asyncio.run(each(todo, work))
        print(f"corrections checked: {count['ok']} on the page, {count['no']} not")
    return ready


async def on_page(ctx, d):
    f = await look(ctx, d["source"])
    return "the page could not be read" if not readable(f) else "" if plain(d["quote"]) in plain(f["vis"].replace("\n", " ")) else "the words are not on the page"


def gate(store, book, limit=260):
    """Every line not yet used in an email is compared with its page. HWK: a line that fails is kept from the daily drafts
    and sent for rewriting. Clients: the sender needs send_ok, which only a proven line gets."""
    lock = clients(store)
    offered = {f"{r['niche']}:{p[0]}": p[1] for r in store.rows(store.LOG, ("event", "eq", "line_proposed")) for p in json.loads(r["detail"])}
    written = {(r.get("email") or "").lower() for r in store.rows(store.EMAILS, ("stage", "eq", 1))}
    todo = []
    for niche, table in lock.items():
        todo += [(0 if c.get("client_check") == "approved" else 2, niche, c) for c in store.rows(table) if unsent(c)]
    for status in ("needs_review", "parked_niche"):
        todo += [(1 if status == "needs_review" else 3, "hwk", c) for c in store.rows(store.CONTACTS, ("status", "eq", status))
                 if c.get("niche") in HWK and not c.get("stage") and (c.get("email") or "").lower() not in written]
    looked = sorted(todo, key=lambda x: x[0])
    todo = [x for x in looked if not book.get(x[1], x[2])]
    count = {}
    for r in store.rows(store.LOG, ("event", "eq", "draft_skipped")):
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
    known = {(r.get("email") or "").lower() for e in ("draft_skipped", "line_rewrite") for r in store.rows(store.LOG, ("event", "eq", e))}
    stopped = []
    for _, niche, c in looked:
        got, key = book.get(niche, c), (c.get("email") or "").lower()
        if got in ("", "ok") or niche == "hwk" and got == "unread" or key in known or f"{niche}:{c['id']}" in offered:
            continue
        # HWK's daily drafts compare each line with its page themselves, so there only a dated line is stopped outright
        stopped.append({"ts": store.now(), "event": "draft_skipped" if niche == "hwk" and got == "ages" else "line_rewrite", "email": c["email"], "niche": c["niche"] if niche == "hwk" else niche,
                        "detail": f"{c['company']} | " + {"ages": "line goes out of date", "unread": "page could not be read", "fail": "line not fully on the page"}[got]})
    for i in range(0, len(stopped), 50):
        store.insert(store.LOG, stopped[i:i + 50])
    print(f"lines compared: {min(len(todo), limit)} of {len(todo)}; " + ", ".join(f"{v} {k}" for k, v in count.items()))
    marks = {"yes": 0, "held": 0}
    for niche, table in lock.items():
        for c in store.rows(table):
            if not unsent(c):
                continue
            better = offered.get(f"{niche}:{c['id']}", "")  # a correction is waiting: the old line never goes out
            good = c.get("client_check") == "approved" and book.get(niche, c) == "ok" and better in ("", c.get("bespoke_line"))
            if (c.get("send_ok") or "") != ("yes" if good else ""):
                store.update(table, [("id", "eq", c["id"])], {"send_ok": "yes" if good else ""})
            if c.get("client_check") == "approved":
                marks["yes" if good else "held"] += 1
    print(f"approved client firms: {marks['yes']} can be emailed, {marks['held']} held until the line is right")


def config_edits(store):
    done = {r["detail"] for r in store.rows(store.LOG, ("event", "eq", "config_edit_done"))}
    for r in sorted(store.rows(store.LOG, ("event", "eq", "config_edit")), key=lambda r: r["id"]):
        if str(r["id"]) in done:
            continue
        d = json.loads(r["detail"])
        value = max(store.rows("5MdXfvZBPe8RPc7J", ("key", "eq", d["key"])), key=lambda x: x["id"])["value"]
        for find, put in d["edits"]:
            if value.count(find) != 1:
                raise SystemExit("a settings edit did not match exactly once")
            value = value.replace(find, put)
        if value.startswith("["):
            json.loads(value)
        store.insert("5MdXfvZBPe8RPc7J", [{"key": d["key"], "value": value, "note": d["note"]}])
        store.insert(store.LOG, [{"ts": store.now(), "event": "config_edit_done", "email": "", "niche": "ops", "detail": str(r["id"])}])
        print("settings edit saved")


def main():
    import store
    if not store.ready():
        return 1
    if store.run_input("collect") == "yes":
        collect(store)
    store.update(store.LOG, [("event", "eq", "line_failed")], {"event": "line_rewrite"})  # one-off
    store.update(store.LOG, [("event", "eq", "line_failed_fixed")], {"event": "line_rewrite_fixed"})  # one-off
    config_edits(store)  # one-off
    book = Book(store)
    reviewed(store, book)
    book.save()
    apply(store, book)
    book.save()
    gate(store, book)
    return 0


if __name__ == "__main__":
    sys.exit(main())
