#!/usr/bin/env python3
"""Published-email finder. Takes waiting requests from the private queue, reads each firm's home, contact,
about, team and privacy pages and collects published emails (text, mailto, Cloudflare-protected).
It never guesses an email.
"""
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAX_FIRMS = 200  # a run; the rest wait for the next one
PATHS = ["", "/contact", "/contact-us", "/contact/", "/contact-us/", "/about", "/about-us", "/team",
         "/meet-the-team", "/our-team", "/privacy-policy", "/privacy", "/terms"]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
CF_ATTR = re.compile(r'data-cfemail="([0-9a-fA-F]+)"')
CF_LINK = re.compile(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]+)")
MAILTO = re.compile(r'mailto:([^"\'?>\s]+)', re.I)
CO_NUM = re.compile(r"(?:company|registered|reg\.?)\s*(?:no\.?|number|num)?[\s:#.]*((?:SC|NI|OC|SO|NC)?\d{6,8})", re.I)
PERSONAL = re.compile(  # personal-type mailboxes: free webmail and home broadband. The account may belong to a person, not the firm.
    r"@(?:(?:gmail|googlemail|hotmail|outlook|live|msn|yahoo|ymail|rocketmail|aol|gmx|protonmail|btinternet|btconnect|btopenworld|virginmedia"
    r"|ntlworld|blueyonder|talktalk|tiscali|freeserve|lineone|supanet|fsmail|fsnet|fastmail|hushmail|tutanota|tuta|yandex|icloud)\.[a-z.]{2,6}"
    r"|(?:me|mac|sky|mail|email|zoho|plus|post|aim|inbox|usa)\.com|(?:virgin|orange|tesco|wanadoo|talk21|plusnet|onetel|madasafish)\.(?:net|com|co\.uk)"
    r"|o2\.co\.uk|uwclub\.net|proton\.me|pm\.me|(?:[\w-]+\.)?(?:force9|f9|freeuk|clara|demon)\.(?:co\.uk|com|net))$", re.I)


def personal(email):
    return bool(PERSONAL.search((email or "").strip()))


TRADE = re.compile(r"roof|paving|driveway|patio|landscap|garden|clean|build|construct|joiner|carpent|decorat|paint|plumb|heating|electric|removal|recruit|account|itsupport")
COMMON = {"limited", "company", "services", "service", "solutions", "group", "holdings", "contractors", "specialists", "london",
          "england", "home", "homes", "property", "with", "and", "the"}


def clear_match(email, company, contact=""):
    """A personal-type address is accepted when it clearly matches the business (Chris, 27 Dec 2026): the firm's name or its
    trade is in it, or it is the owner's name and fits the firm's initials. Same test as the email sender: change both together."""
    local = (email or "").strip().lower().split("@")[0]
    flat = re.sub(r"[^a-z]", "", local)
    if not company or not flat:
        return False
    if TRADE.search(flat):
        return True
    words = [w for w in re.split(r"[^a-z0-9]+", re.sub(r"\b(ltd|limited|llp|plc)\b\.?", " ", company.lower())) if w]
    if any(len(w) >= 4 and w not in COMMON and w in flat for w in words):
        return True
    lead = ""
    for w in words:
        if len(w) == 1:
            lead += w
            continue
        if not lead and len(w) <= 3:
            lead = w
        break
    parts = [p for p in re.split(r"[^a-z]+", local) if p]
    first = ((contact or "").strip().lower().split() or [""])[0]
    if len(parts) == 1 and len(first) >= 3 and flat.startswith(first) and len(flat) > len(first):
        parts = [first, flat[len(first):]]
    ini = "".join(p[0] for p in parts)
    return len(ini) >= 2 and len(lead) >= 2 and lead.startswith(ini)


def usable(email, company, contact=""):
    return not personal(email) or clear_match(email, company, contact)


BAD = ("example.com", "sentry", "wixpress", "domain.com", "email.com", "yourname", ".png", ".jpg", ".webp", ".svg", ".gif")


def cf_decode(hexstr):
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            if "html" not in (r.headers.get("Content-Type") or "html"):
                return ""
            return r.read(800_000).decode("utf-8", "replace")
    except Exception:
        return ""


def root_domain(host):
    host = (host or "").lower().split(":")[0]
    host = host[4:] if host.startswith("www.") else host
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "org", "ac", "gov", "ltd", "plc", "me", "net"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def find(page):
    found = set()
    for h in CF_ATTR.findall(page) + CF_LINK.findall(page):
        e = cf_decode(h)
        if EMAIL_RE.fullmatch(e or ""):
            found.add(("cloudflare", e.lower()))
    for m in MAILTO.findall(page):
        e = urllib.parse.unquote(html.unescape(m)).strip().lower()
        if EMAIL_RE.fullmatch(e):
            found.add(("mailto", e))
    text = html.unescape(re.sub(r"<[^>]+>", " ", page))
    for e in EMAIL_RE.findall(text):
        found.add(("text", e.lower().rstrip(".")))
    return {(k, e) for k, e in found if not any(b in e for b in BAD)}


def research(firm):
    site = (firm.get("website") or "").strip()
    out = {"held_id": firm.get("held_id"), "firm": firm.get("firm"), "website": site, "emails": [], "company_number": None, "pages_ok": 0}
    if not site:
        return out
    if not site.startswith("http"):
        site = "https://" + site
    base = urllib.parse.urlparse(site)
    origin = f"{base.scheme}://{base.netloc}"
    dom = root_domain(base.netloc)
    seen = {}
    for p in PATHS:
        url = site if p == "" else origin + p
        page = fetch(url)
        if not page:
            continue
        out["pages_ok"] += 1
        for how, e in find(page):
            if not usable(e, firm.get("firm")):
                out["personal_type_seen"] = True  # noted, never saved
            elif e not in seen:
                seen[e] = {"email": e, "url": url, "how": how, "own_domain": root_domain(e.split("@")[1]) == dom,
                           **({"clear_match": True} if personal(e) else {})}
        if not out["company_number"]:
            m = CO_NUM.search(html.unescape(re.sub(r"<[^>]+>", " ", page)))
            if m:
                out["company_number"] = m.group(1).upper()
        time.sleep(0.5)
    # Own-domain addresses first; general inboxes before personal ones only when no named person exists.
    out["emails"] = sorted(seen.values(), key=lambda x: (not x["own_domain"], x["how"] == "text"))[:6]
    return out


def hold_personal():
    """No firm may be ready with a personal-type address that does not clearly match it, whichever job saved it. Not-yet-emailed contacts found from the
    start date on are held, with their waiting first email. Earlier ones are listed privately only."""
    import store
    since, held, older = "2026-12-27", 0, 0
    for status in ("queued", "needs_review"):
        for r in store.rows(store.CONTACTS, ("status", "eq", status)):
            if usable(r.get("email"), r.get("company"), r.get("contact_name")) or r.get("sent_at") or r.get("niche") == "test":
                continue
            if str(r.get("checked_on") or "") < since:
                older += 1
                continue
            store.update(store.CONTACTS, [("id", "eq", r["id"])], {"status": "held_personal_email"})
            store.update(store.EMAILS, [("email", "eq", r["email"]), ("state", "eq", "approved")], {"state": "held"})
            store.insert(store.LOG, [{"ts": store.now(), "event": "held_personal_email", "email": "", "niche": r.get("niche") or "",
                                      "detail": f"contact {r['id']} | {r.get('company')} | address does not clearly match the business"}])
            held += 1
    print(f"personal-type addresses with no clear match: {held} contacts held, {older} from before the rule left as they are")


SHARED = {"facebook.com", "instagram.com", "linkedin.com", "checkatrade.com", "yell.com", "trustatrader.com", "mybuilder.com", "bark.com", "ratedpeople.com",
          "trustedtraders.which.co.uk", "which.co.uk", "thegazette.co.uk", "google.com", "wixsite.com", "business.site"}
FOUND_SINCE = re.compile(r"no published email|no website found|size unknown|no fact found|or email found|email not seen|email hidden", re.I)  # missing then, can be found later


def _name(s):
    return re.sub(r"\b(ltd|limited|llp|uk|the)\b|[^a-z0-9]", "", (s or "").lower())


def _num(s):
    return re.sub(r"\W", "", s or "").upper().lstrip("0")


def _site(s):
    host = re.sub(r"^(https?://)?(www\.)?", "", (s or "").strip().lower()).split("/")[0]
    return "" if not host or host in SHARED or root_domain(host) in SHARED or personal("x@" + host) else host


def turned_down(contact, rejects):
    """The turned-down row that still counts against a firm added later, or None (Chris, 31 Dec 2026: turned down means turned down).
    A row that only said something was missing (email, website, size, fact) does not count: it can be found since."""
    for r in rejects:
        same = (_num(contact.get("company_number")) and _num(contact.get("company_number")) == _num(r.get("company_number"))) \
            or (_site(contact.get("website")) and _site(contact.get("website")) == _site(r.get("domain"))) \
            or (_name(contact.get("company")) and _name(contact.get("company")) == _name(r.get("firm")))
        if not same or str(r.get("campaign") or "").startswith("client_"):
            continue
        reason = str(r.get("reason") or "")
        first = re.split(r"[;(]", reason)[0]
        if FOUND_SINCE.search(first) and "serviced office" not in reason:
            continue
        until = str(r.get("recheck_after") or "")[:10]
        if str(r.get("createdAt") or "") < str(contact.get("createdAt") or "") and (not until or until > str(contact.get("createdAt"))[:10]):
            return r
    return None


def hold_turned_down():
    """No firm that was turned down comes back by another route: not-yet-emailed contacts added from the start date on are held, with their waiting email."""
    import store
    since, held, rejects = "2027-01-01", 0, store.rows(store.REJECTS)
    for status in ("queued", "needs_review", "parked_niche"):
        for c in store.rows(store.CONTACTS, ("status", "eq", status)):
            if str(c.get("createdAt") or "") < since or c.get("sent_at") or c.get("niche") == "test":
                continue
            r = turned_down(c, rejects)
            if not r:
                continue
            store.update(store.CONTACTS, [("id", "eq", c["id"])], {"status": "held_turned_down"})
            store.update(store.EMAILS, [("email", "eq", c["email"]), ("state", "eq", "approved")], {"state": "held"})
            store.insert(store.LOG, [{"ts": store.now(), "event": "held_turned_down", "email": "", "niche": c.get("niche") or "",
                                      "detail": f"contact {c['id']} | {c.get('company')} | turned down before: {str(r.get('reason'))[:120]}"}])
            held += 1
    print(f"turned-down firms added again: {held} held")


def check_mail(store, reqs, mx_ok):
    """Mail checks asked for by a research task (queue "mx", website = the email's domain): does the domain take mail?
    No answer from the lookup = left waiting for the next run, never guessed."""
    count = {"mx_ok": 0, "no_mx": 0, "waiting": 0}
    for q in reqs:
        ok = mx_ok((q.get("website") or "").strip().lower())
        if ok is None:
            count["waiting"] += 1
            continue
        status = "mx_ok" if ok else "no_mx"
        count[status] += 1
        store.insert(store.POOL, [{
            "campaign": "finder_mx", "run_on": time.strftime("%Y-%m-%d", time.gmtime()), "firm_key": str(q.get("held_id") or ""),
            "company": q.get("firm") or "", "status": status,
            "data": json.dumps({"held_id": q.get("held_id"), "domain": q.get("website"), "mx_ok": ok}), "imported_at": store.now()}])
        store.update(store.REQS, [("id", "eq", q["id"])], {"pushed_at": store.now()})
    print("mail checks: " + ", ".join(f"{v} {k}" for k, v in count.items()))


def main():
    sys.path.insert(0, str(HERE))
    import store
    if not store.ready():
        return 1
    hold_personal()
    hold_turned_down()
    waiting = store.rows(store.REQS, ("pushed_at", "isEmpty", None))
    from prospect import mx_ok
    check_mail(store, [q for q in waiting if q.get("queue") == "mx"], mx_ok)
    reqs = [q for q in waiting if q.get("queue") != "mx"]
    hits = 0
    for q in reqs[:MAX_FIRMS]:
        r = research(q)
        ok = any(e["own_domain"] or e.get("clear_match") for e in r["emails"])
        hits += ok
        store.insert(store.POOL, [{
            "campaign": f"finder_{q.get('queue') or 'hwk'}", "run_on": time.strftime("%Y-%m-%d", time.gmtime()),
            "firm_key": str(r["held_id"]), "company": r["firm"] or "", "status": "has_email" if ok else "no_email",
            "data": json.dumps(r, separators=(",", ":"))[:9000], "imported_at": store.now()}])
        store.update(store.REQS, [("id", "eq", q["id"])], {"pushed_at": store.now()})
    print(f"{len(reqs)} requests waiting, {min(len(reqs), MAX_FIRMS)} checked, {hits} with a usable email")
    return 0


if __name__ == "__main__":
    sys.exit(main())
