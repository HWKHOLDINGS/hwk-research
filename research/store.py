"""Private storage for the research jobs. This repo is PUBLIC: it holds code only.
Campaign settings, progress and every firm found live in private n8n data tables, read and written
through the n8n public API (no workflow executions used). Logs show counts only, never firms or clients.
"""
import datetime as dt
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("N8N_URL", "").strip().rstrip("/")
if BASE and not BASE.startswith("http"):
    BASE = "https://" + BASE
KEY = os.environ.get("N8N_API_KEY", "").strip()
POOL, REQS, STATE = "NiJbAB42sQANhkAi", "QmjR2NMwIAyIU80i", "nzTDXGDzMXdZxN7i"
LOG, CONTACTS, REJECTS = "6qQUWYLZAp8gIDVP", "LzWdUu8snBaNN86j", "ZN2PII7dI0FCF39y"
EMAILS = "VdOAoQDMfXYj5tW5"
CLIENT_LINES = "RcFXVpLMfGIfVbBK"  # client table: firm, opening line, page. No contact name, role or email is ever in it
CLIENT_FIRMS = "fl0vpEkggQJMi7sv"  # read only, for the firm's website: also holds no contact name, role or email


def _quiet(kind, err, tb, *_):
    """Run logs are public. A crash shows only the kind of error and where in our code, never its message: that can hold a
    web address, a firm's name or an email."""
    where = []
    while tb:
        where.append(f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}")
        tb = tb.tb_next
    print(f"stopped: {getattr(kind, '__name__', 'error')} {getattr(err, 'code', '')} at {' > '.join(where)}", file=sys.stderr)


sys.excepthook = _quiet
threading.excepthook = lambda a: _quiet(a.exc_type, a.exc_value, a.exc_traceback)


def run_input(name):
    """A manual run's setting, read from the event file: anything passed as an environment variable is printed in the public log."""
    try:
        with open(os.environ["GITHUB_EVENT_PATH"]) as f:
            return str((json.load(f).get("inputs") or {}).get(name) or "").strip()
    except (KeyError, OSError, ValueError):
        return ""


RUN_ID = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H%M")


def ready():
    missing = [n for n, v in (("N8N_URL", BASE), ("N8N_API_KEY", KEY)) if not v]
    if missing:
        print("missing secrets: " + ", ".join(missing))
    return not missing


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def api(method, path, body=None, query=None):
    url = f"{BASE}/api/v1/data-tables/{path}" + ("?" + urllib.parse.urlencode(query) if query else "")
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(4):
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-N8N-API-KEY": KEY, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            # A write is repeated only when the server says it refused it (429), so rows are never doubled. Setting the same values again does no harm.
            if attempt < 3 and (e.code == 429 or (method in ("GET", "PATCH") and e.code >= 500)):
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < 3 and method == "GET":
                time.sleep(5 * (attempt + 1))
                continue
            raise


def flt(*conds):
    return {"type": "and", "filters": [{"columnName": c, "condition": op, "value": v} for c, op, v in conds]}


_hide = {}


def not_for_here(table):
    """Conditions that keep clients' rows in n8n: n8n sends whole rows, names and emails included, so they are left out of the
    question itself. Who the clients are is a private setting; without it nothing is read."""
    if table == STATE:
        return []
    if not _hide:
        who = json.loads(sorted(rows(STATE, ("name", "eq", "clients")), key=lambda r: r["id"])[-1]["value"])
        _hide.update({LOG: [("niche", "neq", n) for n in who["niches"]], REQS: [("niche", "neq", n) for n in who["niches"]],
                      REJECTS: [("campaign", "neq", n) for n in who["niches"]], POOL: [("campaign", "neq", n) for n in who["pools"]],
                      CONTACTS: [("status", "neq", "moved_to_client")]})
    return _hide.get(table, [])


def rows(table, *conds):
    out, cursor = [], None
    conds = [*conds, *not_for_here(table)]
    while True:
        q = {"limit": 250}
        if conds:
            q["filter"] = json.dumps(flt(*conds))
        if cursor:
            q["cursor"] = cursor
        res = api("GET", f"{table}/rows", query=q)
        out += res.get("data", [])
        cursor = res.get("nextCursor")
        if not cursor:
            return out


def insert(table, items):
    for i in range(0, len(items), 100):
        api("POST", f"{table}/rows", {"data": items[i:i + 100], "returnType": "count"})


def update(table, conds, data):
    body = {"filter": flt(*conds), "data": data}
    try:
        api("PATCH", f"{table}/rows/update", body)
    except urllib.error.HTTPError as e:
        if e.code not in (404, 405):
            raise
        api("POST", f"{table}/rows/update", body)


_known = set()


def save(name, part, value):
    """One row per (name, part): updated when it exists, added when it does not."""
    data = {"value": value, "saved_at": now()}
    if (name, part) not in _known and not rows(STATE, ("name", "eq", name), ("part", "eq", part)):
        insert(STATE, [dict(data, name=name, part=part)])
    else:
        update(STATE, [("name", "eq", name), ("part", "eq", part)], data)
    _known.add((name, part))


def load(name):
    """Newest value saved under a name, as JSON (None when there is none)."""
    got = sorted(rows(STATE, ("name", "eq", name)), key=lambda r: r["id"])
    return json.loads(got[-1]["value"]) if got else None


def pool_keys(r):
    """Every key the research uses for the firm in one pool row."""
    try:
        d = json.loads(r.get("data") or "{}")
    except ValueError:
        d = {}
    if d.get("company_number"):
        yield str(d["company_number"])
    if d.get("charity_number"):
        yield f"cc:{d['charity_number']}"
    if d.get("osm"):
        yield "osm:" + d["osm"].split("openstreetmap.org/")[-1]
    yield str(r.get("firm_key") or "")


class Seen(dict):
    """Firms already looked at. New ones are saved under this run's id, so runs never overwrite each other."""

    def __init__(self):
        super().__init__()
        saved = rows(STATE, ("name", "eq", "seen"))
        for r in saved:
            self.update(dict.fromkeys((r["value"] or "").split("\n"), ""))
        # First run: rebuild from the whole pool. Later runs: the last 3 days, in case something else added firms.
        since = (dt.date.today() - dt.timedelta(days=3)).isoformat()
        for r in rows(POOL, *([("run_on", "gte", since)] if saved else [])):
            self.update(dict.fromkeys(pool_keys(r), ""))
        self.pop("", None)
        self.old = set() if not saved else set(self)

    def store(self):
        new = [k for k in self if k not in self.old]
        for i in range(0, len(new), 4000):
            save("seen", f"{RUN_ID}-{os.environ.get('JOB_PART', 'a')}{i // 4000}", "\n".join(new[i:i + 4000]))


def send_firms(campaign, firms):
    stamp = now()
    insert(POOL, [{"campaign": campaign, "run_on": dt.date.today().isoformat(),
                   "firm_key": str(f.get("company_number") or f.get("charity_number") or f.get("osm") or f.get("company") or ""),
                   "company": f.get("company") or "", "status": f.get("status", ""),
                   "data": json.dumps(f, separators=(",", ":"))[:9000], "imported_at": stamp} for f in firms])
