#!/usr/bin/env python3
"""Prospect pre-checker. Runs free on GitHub Actions. Standard library only (settings and results: store.py).

For each active campaign:
 1. Lists ACTIVE companies from the Companies House API (SIC codes, optional location), carrying on
    from where the last run stopped and skipping firms already seen. "osm" campaigns use OpenStreetMap.
 2. Drops: not ltd/llp, under 12 months old, dormant, known virtual-office addresses.
 3. Reads active officers and recent filings (public buying signals).
 4. Finds the firm's own website (kept only if the page proves it belongs to that company), reads the
    usual pages for published emails and checks the domain takes mail.
It never guesses an email address.
"""
import base64
import collections
import concurrent.futures
import datetime as dt
import itertools
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import store  # noqa: E402
from finder import fetch, find, personal, root_domain, usable, PATHS  # noqa: E402

CH = "https://api.company-information.service.gov.uk"
KEY = os.environ.get("CH_API_KEY", "").strip()
TODAY = dt.date.today()
VIRTUAL = ("160 city road", "128 city road", "kemp house", "20-22 wenlock road", "71-75 shelton street",
           "27 old gloucester street", "85 great portland street", "86-90 paul street", "3rd floor 207 regent street",
           "167-169 great portland street", "suite 1, 7 ensign house", "c/o ")
SIGNAL_TYPES = {"AP01": "new director", "AP02": "new corporate director", "AD01": "registered office moved", "MR01": "new charge registered"}
STOP = re.compile(r"\b(limited|ltd|llp|plc|uk|the|group|holdings|services|solutions|&|and)\b", re.I)
_last = [0.0]


def ch(path, params=None):
    """Companies House GET, paced to stay well under 600 requests / 5 minutes."""
    wait = 0.6 - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    url = CH + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    auth = base64.b64encode(f"{KEY}:".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})
    waits = (5, 20, 45)  # Companies House has short outages: give it about a minute before giving up
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}
            if e.code == 429:
                time.sleep(60)
                continue
            if attempt == 3 or e.code < 500:
                raise
            time.sleep(waits[attempt])
        except Exception:
            if attempt == 3:
                raise
            time.sleep(waits[attempt])
    return {}


class _NoAuth(urllib.request.HTTPRedirectHandler):
    """The accounts file sits on another server, which refuses the Companies House key: do not pass it on."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return urllib.request.Request(newurl, headers={"Accept": "application/xhtml+xml"})


EMPLOYEES = re.compile(r'name="[^"]*AverageNumberEmployeesDuringPeriod"[^>]*>(?:\s*<[^>]+>)*\s*([\d,]+)')
_emp = collections.Counter()


def employees(number):
    """Average number of employees printed in the firm's latest filed accounts (None when not given or a scan)."""
    try:
        items = ch(f"/company/{number}/filing-history", {"category": "accounts", "items_per_page": 1}).get("items", [])
        meta = (items[0].get("links") or {}).get("document_metadata") if items else None
        if not meta:
            _emp["no file"] += 1
            return None
        auth = base64.b64encode(f"{KEY}:".encode()).decode()
        req = urllib.request.Request(meta + "/content", headers={"Authorization": f"Basic {auth}", "Accept": "application/xhtml+xml"})
        with urllib.request.build_opener(_NoAuth).open(req, timeout=30) as r:
            m = EMPLOYEES.search(r.read(8_000_000).decode("utf-8", "replace"))
        n = int(m.group(1).replace(",", "")) if m else None
        _emp["found" if n is not None else "not stated"] += 1
        return n
    except Exception as e:
        _emp[f"{type(e).__name__} {getattr(e, 'code', '')}".strip()] += 1
        return None


def mx_ok(domain):
    try:
        with urllib.request.urlopen(f"https://dns.google/resolve?name={urllib.parse.quote(domain)}&type=MX", timeout=10) as r:
            d = json.loads(r.read())
        if d.get("Status") not in (0, 3):  # the lookup itself failed: not known
            return None
        # A lone "." as the mail server means the domain takes no mail.
        return any(a.get("type") == 15 and a.get("data", "").split()[-1:] != ["."] for a in d.get("Answer", []))
    except Exception:
        return None


def addr_text(a):
    return ", ".join(str(a.get(k, "")) for k in ("care_of", "premises", "address_line_1", "address_line_2", "locality", "postal_code") if a.get(k))


def is_virtual(a):
    t = addr_text(a).lower()
    return bool(a.get("care_of")) or any(v in t for v in VIRTUAL)


def slug_candidates(name):
    core = STOP.sub(" ", name.lower())
    words = re.findall(r"[a-z0-9]+", core)
    if not words:
        return []
    joined, hyph = "".join(words), "-".join(words)
    first2 = "".join(words[:2])
    # 23 Dec 2026: also try the name without trade words (e.g. "Smith Roofing Contractors" -> smithroofing, smith-roofing)
    lean = [w for w in words if w not in ("contractors", "contracting", "company", "co", "services", "solutions")]
    bases = [joined, hyph, first2, "".join(lean), "-".join(words[:2])]
    out = []
    for base in dict.fromkeys(bases):
        if (5 if base != joined else 3) <= len(base) <= 40:
            out += [f"{base}.co.uk", f"{base}.com", f"{base}.uk"]
    return list(dict.fromkeys(out))[:12]


GENERIC = set("""roofing roofers roofer roof paving pavers driveways driveway landscaping landscapes landscape gardens garden
gardening gardeners building builders build construction contractors contracting services service london property properties
maintenance solutions group home homes uk co company limited ltd llp media films film productions production pictures tv studio
studios consulting consultancy consultants partners associates management recruitment it systems technology tech accountants
accounting""".split())
FIRE_WORDS = set("fire security secure alarm alarms protection protect safety cctv electrical electronic electronics detection surveillance access control integrated extinguisher extinguishers sprinkler sprinklers data".split())
GENERIC |= FIRE_WORDS  # without these, a directory such as "fire data" looked like every fire firm's own site (1 Jan 2027)


def core_words(name):
    return re.findall(r"[a-z0-9]+", STOP.sub(" ", name.lower().replace("&", " and ")))


def find_site(name, number, town="", directors=()):
    """Website for a Companies House firm, kept only when it clearly belongs to that company (14 Dec 2026:
    tightened after guessed sites turned out to be other businesses).
    company_number_on_site = the company number is printed on the site (best);
    name_on_site = the full trading name appears as a phrase AND it has a distinctive (non-trade) word AND the
    site says Ltd/Limited/LLP. Anything weaker is not kept (status needs_website; Claude finds the site)."""
    num = number.lstrip("0")
    words = core_words(name)
    phrase = " ".join(words)
    distinctive = [w for w in words if w not in GENERIC and len(w) > (1 if FIRE_WORDS & set(words) else 2)]  # many fire firms are two initials and a trade word
    for dom in slug_candidates(name):
        for url in (f"https://www.{dom}", f"https://{dom}"):
            page = fetch(url)
            if not page:
                continue
            if number in page or (num and len(num) >= 6 and re.search(rf"\b0*{num}\b", page)):
                return url, "company_number_on_site"
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page.lower()))
            text = re.sub(r"[^a-z0-9 ]", " ", text.replace("&", " and "))
            text = re.sub(r"\s+", " ", text)
            if distinctive and phrase and f" {phrase} " in f" {text} " and re.search(r"\b(limited|ltd|llp)\b", text):
                return url, "name_on_site"
            break
    if not may_search(name, directors):
        return None, None
    url, how = osm_site(name, town)
    if url:
        return url, how
    return search_site(name, number, town)


_nom = [0.0]


def osm_site(name, town=""):
    """Free OpenStreetMap lookup (Nominatim, max 1 request a second) for a business website, near its town
    (23 Dec 2026: was London only, wrong since research went UK-wide)."""
    core = " ".join(re.findall(r"[a-z0-9]+", STOP.sub(" ", name.lower())))
    if len(core) < 3:
        return None, None
    wait = 1.1 - (time.time() - _nom[0])
    if wait > 0:
        time.sleep(wait)
    _nom[0] = time.time()
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": core + (", " + town if town else ""), "format": "jsonv2", "extratags": 1, "limit": 3, "countrycodes": "gb"})
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "HWK-prospect/1.0 (info@hwkholdings.com)"})
        with urllib.request.urlopen(req, timeout=15) as r:
            hits = json.loads(r.read())
    except Exception:
        return None, None
    words = core_words(name)
    phrase = " ".join(words)
    if not [w for w in words if w not in GENERIC and len(w) > 2]:
        return None, None
    for h in hits:
        ex = h.get("extratags") or {}
        site = ex.get("website") or ex.get("contact:website") or ex.get("url")
        label = " ".join(core_words(h.get("name", "") or ""))
        if site and label == phrase:
            return (site if site.startswith("http") else "https://" + site), "osm_name_check_owner"
    return None, None


DIRECTORIES = ("checkatrade", "yell.", "trustatrader", "mybuilder", "ratedpeople", "facebook.", "linkedin.", "instagram.",
               "companieshouse", "company-information.service.gov.uk", "endole", "opencorporates", "bark.com", "houzz",
               "trustpilot", "google.", "yelp.", "thomsonlocal", "192.com", "cylex", "freeindex", "scoot.", "find-open",
               "/x.com", "twitter.", "tiktok.", "youtube.", "wikipedia", "gov.uk", "bing.", "duckduckgo",
               # company-data, job and professional listings: they print names and numbers of firms they do not belong to
               "pomanda", "northdata", "zoominfo", "dnb.com", "companycheck", "company-check", "globaldatabase", "rocketreach",
               "apollo.io", "crunchbase", "pitchbook", "glassdoor", "indeed.", "reed.co.uk", "totaljobs", "cv-library", "creditsafe",
               "checkcompany", "checkfree", "companiesintheuk", "bizdb", "duedil", "bloomberg", "kompass", "b2bhint", "companywall",
               "vat-search", "lawsociety", "sra.org", "legal500", "chambers.com", "reviewsolicitors", "clutch.co", "icaew", "accaglobal",
               "imdb.", "mandy.com", "fca.org", "unbiased.co", "vouchedfor", "nextdoor", "gowork", "amazon.", "ebay.", "reddit.",
               ".ltds.uk", "//ltds.uk", "firedata.uk", "securitydata.uk", "threebestrated", "opencompanies.", "companyshark", "datalog.co.uk", "hadaa.app", "initask", "tavily.com", "smartsheet.", "alarmgrowth", "//www.solicitors.com", "//solicitors.com", "starofservice", "tracxn", "signalhire", "lusha.")
TINYFISH = os.environ.get("TINYFISH_API_KEY", "").strip()  # free: 30 searches a minute, 500 an hour (checked 26 Dec 2026)
TF_HOUR, TF_GAP = 480, 2.1
SEARCH_MAX = int(os.environ.get("SEARCH_RUN_MAX") or (700 if TINYFISH else 10))  # Tavily free plan: about 1,000 a month
_search_used = [0]
_search_cap = [SEARCH_MAX]  # raised campaign by campaign so the first one cannot use them all


_tf_times, _tf_lock, _tf_off = collections.deque(), threading.Lock(), [False]


def tf_ready():
    while _tf_times and time.time() - _tf_times[0] > 3600:
        _tf_times.popleft()
    return bool(TINYFISH) and not _tf_off[0] and len(_tf_times) < TF_HOUR


def tinyfish(query):
    """Result addresses from the free TinyFish search; [] when this hour's free searches are used up."""
    with _tf_lock:
        if not tf_ready():
            return []
        if _tf_times and time.time() - _tf_times[-1] < TF_GAP:
            time.sleep(TF_GAP - (time.time() - _tf_times[-1]))
        _tf_times.append(time.time())
    req = urllib.request.Request("https://api.search.tinyfish.ai?" + urllib.parse.urlencode({
        "query": query, "location": "GB", "language": "en",
        "exclude_domains": "find-and-update.company-information.service.gov.uk,endole.co.uk,facebook.com,linkedin.com,pomanda.com,yell.com"}),
                                 headers={"X-API-Key": TINYFISH, "Accept": "application/json", "User-Agent": "HWK-prospect/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return [x.get("url") or "" for x in json.loads(r.read()).get("results", [])]
    except Exception:
        _tf_fail[0] += 1
        if _tf_fail[0] >= 5:
            _tf_off[0] = True  # bad key or limit reached: stop for this run rather than keep knocking
        raise


_tf_fail = [0]


STREET = re.compile(r"\d|\b(road|street|lane|avenue|house|floor|unit|suite|court|building|park|way|drive|close|place|square|centre|center|works|farm|office|flat|c/o|po box)\b", re.I)
_queries, _held_back = [], [0]


def safe_query(name, town=""):
    """The only text ever sent to an outside search service: the firm's registered name and its town. The services have no
    data agreement with us, so an email address, a phone number or anything that is not clearly a town is taken out first."""
    n = re.sub(r"\S*@\S*|https?://\S*", " ", name or "")
    n = re.sub(r"\+?\(?\d[\d\s().-]{6,}\d", " ", n)
    n = re.sub(r"\s+", " ", re.sub(r"[^\w &'().,/+-]", " ", n)).strip()[:120]
    t = re.sub(r"\s+", " ", town or "").strip()
    if t and (len(t) > 30 or STREET.search(t) or not re.fullmatch(r"[A-Za-z][A-Za-z '.-]+", t)):
        t = ""
        _held_back[0] += 1
    q = f"{n} {t}".strip() if len(REGISTERED.sub("", n).strip(" .,&-")) > 1 else ""
    if q and q not in _queries:
        _queries.append(q)
    return q


REGISTERED = re.compile(r"\b(ltd|limited|llp|plc|cic)\b\.?", re.I)


def names_person(name, directors=()):
    """True when the firm's name holds any director's surname (Companies House style: "SMITH, John Paul"). Surname alone is
    enough: "SID SMITH LTD" may be run by Sidney Smith."""
    words = set(re.findall(r"[a-z]+", (name or "").lower().replace("'", "")))
    return any(set(w for w in re.findall(r"[a-z]+", (d or "").lower().partition(",")[0].replace("'", "")) if len(w) > 2) & words
               for d in directors or ())


def may_search(name, directors=()):
    """A firm is searched by name only when it is a registered company and its name is not a person's name."""
    ok = bool(REGISTERED.search(name or "")) and not names_person(name, directors)
    _not_searched[0] += not ok
    return ok


_not_searched = [0]


def search_api(query):
    if not query:
        return []
    return _search(query)


def _search(query):
    """Free-tier web search APIs (keys are GitHub secrets; nothing runs without a key).
    Tavily: 1,000 searches a month free; Exa: $10 credit a month free (no card on either). Exa first, then Tavily."""
    if _search_used[0] >= min(SEARCH_MAX, _search_cap[0]):
        return []
    urls = []
    exa, tav = os.environ.get("EXA_API_KEY"), os.environ.get("TAVILY_API_KEY")
    try:
        if TINYFISH:
            if tf_ready():
                urls = tinyfish(query)
                _search_used[0] += 1
        elif exa:
            req = urllib.request.Request("https://api.exa.ai/search", method="POST",
                                         data=json.dumps({"query": query, "numResults": 5, "type": "keyword"}).encode(),
                                         headers={"x-api-key": exa, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                urls = [x.get("url", "") for x in json.loads(r.read()).get("results", [])]
            _search_used[0] += 1
        elif tav:
            req = urllib.request.Request("https://api.tavily.com/search", method="POST",
                                         data=json.dumps({"query": query, "max_results": 5}).encode(),
                                         headers={"Authorization": f"Bearer {tav}", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                urls = [x.get("url", "") for x in json.loads(r.read()).get("results", [])]
            _search_used[0] += 1
    except Exception as e:
        _search_used[0] += 1
        print(f"search failed: {type(e).__name__} {getattr(e, 'code', '')}")
    return [u for u in urls if u and not any(d in u.lower() for d in DIRECTORIES) and root_domain(urllib.parse.urlparse(u).netloc) not in _shared][:6]


PLAIN = {"solicitors", "solicitor", "law", "legal", "lawyers", "capital", "staffing", "care", "healthcare", "talent"}
_shared = set()  # sites found to be on several different firms: directories this list does not know by name yet


def own_marks(name):
    words = core_words(name)
    return [w for w in words if len(w) > 2 and w not in GENERIC | PLAIN] + ["".join(words)] + (["".join(w[0] for w in words)] if len(words) > 2 else [])


def drop_directories(state):
    """Takes back any site that cannot be the firm's own, so it is looked for again: a known directory, a site on 3 or more
    different firms, or one matched by name only whose address holds nothing of the firm's name."""
    _shared.update(state.get("_directories", []))
    found, on = [], collections.defaultdict(set)
    for status in ("needs_email", "precheck_pass"):
        for r in store.rows(store.POOL, ("status", "eq", status)):
            try:
                d = json.loads(r.get("data") or "{}")
            except ValueError:
                continue
            if d.get("website") and d.get("website_how") and d.get("company_number"):
                root = root_domain(urllib.parse.urlparse(d["website"]).netloc)
                found.append((r, d, root))
                on[root].add(d["company_number"])
    _shared.update(root for root, firms in on.items() if len(firms) >= 3)
    state["_directories"] = sorted(_shared)
    n = collections.Counter()
    for r, d, root in found:
        known = root in _shared or any(x in d["website"].lower() for x in DIRECTORIES)
        fire = "fire" in r["campaign"]  # the name test was loose for this niche only
        if known or (fire and d["website_how"] == "name_on_site" and not any(m in root.replace("-", "") for m in own_marks(d["company"]) + [w for w in core_words(d["company"]) if len(w) == 2 and root.startswith(w)])):
            n["directory" if known else "name only"] += 1
            d.update(website=None, website_how=None, emails=[], pages_ok=0, mx_ok=None, status="needs_website")
            d.pop("web_searched", None)
            store.update(store.POOL, [("id", "eq", r["id"])], {"status": "needs_website", "data": json.dumps(d, ensure_ascii=False)})
    print(f"sites taken back: {n['directory']} directory pages, {n['name only']} that only shared a name; {len(_shared)} shared sites known")


def search_site(name, number, town=""):
    """Last step: one web search for the firm's own site; kept only if the site shows the company number,
    or the full name with Ltd/Limited/LLP (same ownership rule as the domain guesses)."""
    words = core_words(name)
    phrase = " ".join(words)
    num = number.lstrip("0")
    marks = own_marks(name)
    for u in search_api(safe_query(name, town)):
        base = urllib.parse.urlparse(u)
        root = root_domain(base.netloc)
        own_name = any(m in root.replace("-", "") for m in marks)
        if not own_name and base.netloc.lower() not in (root, "www." + root):
            continue  # a page on somebody else's site (company-name.directory.uk)
        home = f"{base.scheme}://{base.netloc}"
        for url in dict.fromkeys([home, u] + ([home + "/contact", home + "/privacy-policy"] if own_name else [])):
            if url != home and not own_name:
                continue  # an inner page of a site not named after the firm is usually a listing about it
            page = fetch(url)
            if not page:
                continue
            if num and len(num) >= 5 and (number in page or re.search(rf"\b0*{num}\b", page)):
                return home, "company_number_on_site"
            text = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", re.sub(r"<[^>]+>", " ", page.lower()).replace("&", " and ")))
            if own_name and phrase and f" {phrase} " in f" {text} " and re.search(r"\b(limited|ltd|llp)\b", text):
                return home, "name_on_site"
    return None, None


def site_details(site, company=""):
    """Own-domain emails published on the site, pages read, and whether the domain accepts mail. With no own-domain email,
    a personal-type one that clearly matches the company counts."""
    emails, matched, pages_ok = {}, {}, 0
    base = urllib.parse.urlparse(site)
    origin, dom = f"{base.scheme}://{base.netloc}", root_domain(base.netloc)
    for p in PATHS:
        page = fetch(site if p == "" else origin + p)
        if not page:
            continue
        pages_ok += 1
        for how, e in find(page):
            if e not in emails and root_domain(e.split("@")[1]) == dom:
                emails[e] = {"email": e, "url": site if p == "" else origin + p, "how": how}
            elif personal(e) and e not in matched and usable(e, company):
                matched[e] = {"email": e, "url": site if p == "" else origin + p, "how": how, "clear_match": True}
        time.sleep(0.3)
    if not emails and matched:
        emails, dom = matched, next(iter(matched)).split("@")[1]
    return list(emails.values())[:6], pages_ok, mx_ok(dom)


SEARCH_MARK = "v2"  # change it to search every firm again after the search itself has been improved


def retry_pool(campaigns, tables, minutes=30, most=240):
    """Firms kept earlier without a website: one web search each. Found: the row is completed and dated today, so the
    daily tasks see it. Not found: marked so it is not searched again. Needs the free TinyFish key."""
    if not TINYFISH:
        return
    end = time.time() + 60 * minutes
    done = {(r.get("detail") or "").split(" | ")[0].strip() for r in store.rows(store.LOG, ("event", "eq", "precheck_checked"))}
    for t in tables:
        done |= {str(r["company_number"]) for r in store.rows(t) if r.get("company_number")}
    queues, common = [], collections.Counter()

    def place_of(d):
        parts = [x.strip() for x in (d.get("registered_office") or "").split(",")]
        return parts[-2] if len(parts) > 2 else ""

    for name in campaigns:
        q = []
        wrong = store.rows(store.POOL, ("campaign", "eq", name), ("status", "eq", "needs_email"), ("data", "like", "%.ltds.uk%"))
        for r in store.rows(store.POOL, ("campaign", "eq", name), ("status", "eq", "needs_website")) + wrong:
            try:
                d = json.loads(r.get("data") or "{}")
            except ValueError:
                continue
            common[place_of(d).lower()] += 1
            if r["status"] == "needs_email":  # 26 Dec 2026: a company directory was taken for the firm's own site
                d.update(website=None, website_how=None, emails=[], pages_ok=0, mx_ok=None, status="needs_website")
                store.update(store.POOL, [("id", "eq", r["id"])], {"status": "needs_website", "data": json.dumps(d, ensure_ascii=False)})
            if d.get("company_number") and SEARCH_MARK not in str(d.get("web_searched")) and r["firm_key"] not in done and d["company_number"] not in done:
                q.append((r, d))
        # firms with staff first: very small companies and subsidiaries rarely have a site of their own
        queues.append(sorted(q, key=lambda x: (x[1].get("accounts_type") in ("micro-entity", "", "audit-exemption-subsidiary"), -x[0]["id"])))
    waiting = sum(map(len, queues))
    work = [x for group in itertools.zip_longest(*queues) for x in group if x][:most]  # campaigns take turns, newest first

    def one(item):
        r, d = item
        if time.time() > end or not tf_ready():
            return None
        fails = _tf_fail[0]
        place = place_of(d)
        site, how = None, None
        if may_search(d["company"], d.get("active_directors")):
            site, how = search_site(d["company"], d["company_number"], place if common[place.lower()] >= 3 else "")
        if not site and _tf_fail[0] > fails:
            return None  # a search failed: leave the firm for another run
        d["web_searched"], new = f"{TODAY} {SEARCH_MARK}", {}
        if site:
            emails, pages, mx = site_details(site, d["company"])
            d.update(website=site, website_how=how, emails=emails, pages_ok=pages, mx_ok=mx,
                     status="precheck_pass" if emails and mx else "needs_email")
            if r["campaign"].startswith("web_"):
                home = fetch(site)
                d["weak_signals"] = weak_signals(home, site) if home else ["site did not load"]
            new = {"status": d["status"], "run_on": TODAY.isoformat()}
        store.update(store.POOL, [("id", "eq", r["id"])], dict(new, data=json.dumps(d, ensure_ascii=False)))
        return d.get("status")

    def safe(item):
        try:
            return one(item)
        except Exception as e:  # one firm must never stop the rest
            print(f"retry failed: {type(e).__name__} {getattr(e, 'code', '')}")

    with concurrent.futures.ThreadPoolExecutor(6) as ex:
        got = collections.Counter(ex.map(safe, work))
    got.pop(None, 0)
    print(f"no-website backlog: {waiting} waiting, {sum(got.values())} searched, {got['precheck_pass']} now with website and email, {got['needs_email']} with website only")


def signals(number, accounts_type):
    out = []
    since = (TODAY - dt.timedelta(days=183)).isoformat()
    fh = ch(f"/company/{number}/filing-history", {"items_per_page": 50})
    for f in fh.get("items", []):
        if f.get("date", "") < since:
            continue
        t = f.get("type", "")
        if t in SIGNAL_TYPES:
            out.append({"type": "filing", "code": t, "date": f.get("date"), "what": SIGNAL_TYPES[t],
                        "url": f"https://find-and-update.company-information.service.gov.uk/company/{number}/filing-history"})
        if t == "AA" and accounts_type in ("small", "full", "medium", "total-exemption-full"):
            desc = f.get("description", "")
            out.append({"type": "filing", "code": "AA", "date": f.get("date"), "what": f"accounts filed ({desc or accounts_type})",
                        "url": f"https://find-and-update.company-information.service.gov.uk/company/{number}/filing-history"})
    return out


# Trades with no industry code of their own are listed by company name instead (one word at a time).
NAME_SEARCH = {"web_paving": ["paving", "driveways", "driveway", "patios"]}
TRADE_WORDS = {
    "web_roofing": r"roof|slat(e|er|ing)|\btil(er|ing)|thatch|gutter|lead ?work|asphalt",
    "web_paving": r"pav(e|ing|er|ers|iour|iours)\b|drive(s|way|ways)?\b|patio|landscap|groundwork|resin",
    "web_landscaping": r"landscap|garden|lawn|turf|fenc|patio|decking|horticultur|grounds ?(care|maintenance)",
    "web_joinery": r"joiner|carpent|wood|timber|stair|door|window|kitchen|cabinet|furniture|bespoke|loft",
}
NOT_TRADE = re.compile(r"\b(transport|logistics|haulage|survey\w*|consult\w*|training|academy|lifting|cranes?|rig|rigging|erection|erectors?"
                       r"|hire|plant|loos|toilets|marine|pipework|bolting|ipaf|memorials?|shutters?|shopfronts?|sips|asbestos|rail|railways?"
                       r"|civils?|engineer\w*|systems?|structureclad|fabrications?|farms?|tree|trees|arborists?|arboricultur\w*|carpentry|damp"
                       r"|software|media|investments?|estates?|lettings|import|export|wholesale|manufactur\w*|franchis\w*|fantastic)\b", re.I)


# Fire and security installers: guarding, events, locksmiths, training, fireplaces and the like are a different business.
NOT_FIRE_SECURITY = re.compile(r"\b(guard(s|ing)?|manned|patrols?|door supervis\w*|doormen|stewards?|stewarding|events?|close protection|bodyguards?|k9|k-9|dogs?"
                               r"|key ?holding|locksmiths?|cyber\w*|recruit\w*|staffing|training|academy|investigat\w*|detectives?|risk assess\w*"
                               r"|fireplaces?|firewood|fireworks|stoves?|pyrotechnics?|pizza|grill|holdings?|property|properties|lettings)\b", re.I)


def is_trade(niche, name):
    """Website campaigns: is this a firm of that trade, going by its name? A trade word always wins; otherwise a clear
    sign of another business drops it. A plain name (e.g. a surname) is kept, except where firms are listed by name."""
    if niche == "fire_security":
        return not NOT_FIRE_SECURITY.search(name)
    words = TRADE_WORDS.get(niche)
    if not words:
        return True
    if re.search(words, name, re.I) and not re.search(r"\bfantastic\b", name, re.I):
        return True
    return niche not in NAME_SEARCH and not NOT_TRADE.search(name)


def sweep_pool():
    """Marks firms from the last 7 days that are not in the trade, so the daily task does not spend checks on them."""
    since, n = (TODAY - dt.timedelta(days=7)).isoformat(), 0
    for niche in TRADE_WORDS:
        for r in store.rows(store.POOL, ("campaign", "eq", f"{niche}_ch"), ("run_on", "gte", since)):
            if r.get("status") != "not_a_trade" and not is_trade(niche, r.get("company") or ""):
                store.update(store.POOL, [("id", "eq", r["id"])], {"status": "not_a_trade"})
                n += 1
    print(f"pool: {n} firms marked not a trade")


BACK = 100  # each run starts this many places back: firms already done are skipped at once, any missed by an error are picked up


def list_page(q, totals):
    """One page of the company search. Companies House answers 500, not an empty page, when asked for the page after the last
    one, so the total is checked first: past the end is an empty page, anything else is a real error."""
    which = q.get("company_name_includes") or q.get("sic_codes")
    if which in totals and q["start_index"] >= totals[which]:
        return {}
    try:
        res = ch("/advanced-search/companies", q)
    except urllib.error.HTTPError as e:
        if e.code < 500 or not q["start_index"]:
            raise
        total = ch("/advanced-search/companies", {**q, "start_index": 0, "size": 1}).get("hits")
        if total is None or q["start_index"] < int(total):
            raise
        print(f"end of a list reached at {q['start_index']} of {total}")
        return {}
    if res.get("hits") is not None:
        totals[which] = int(res["hits"])
    return res


def look_up(c, it, num, virtual, client):
    """One firm's details from Companies House and its own site, or None when it does not fit."""
    a = it.get("registered_office_address", {})
    prof = ch(f"/company/{num}")
    acc = (prof.get("accounts", {}).get("last_accounts", {}) or {}).get("type", "")
    if acc in ("dormant", "null") or acc in c.get("skip_accounts", []) or (client and acc in ("audit-exemption-subsidiary", "group")):
        return None  # skip_accounts: account types filed by firms too small for this campaign
    off = ch(f"/company/{num}/officers", {"items_per_page": 35})
    directors = [o.get("name") for o in off.get("items", []) if not o.get("resigned_on") and o.get("officer_role") in ("director", "llp-designated-member", "llp-member")]
    if len(directors) < c.get("min_directors", 2 if client else 0):
        return None  # client audiences start at about 10 staff: one-director companies almost never fit
    staff = employees(num) if not str(c.get("niche", "")).startswith("web_") else None
    lo, hi = c.get("staff_range", (0, 10 ** 9))
    if staff and not lo <= staff <= hi:
        return None  # filed accounts show a size this campaign does not want (0 or blank proves nothing)
    site, site_how = find_site(it.get("company_name", ""), num, (a.get("locality") or a.get("postal_town") or "").strip(), directors)
    emails, pages_ok, mx = site_details(site, it.get("company_name", "")) if site else ([], 0, None)
    return {
        "company": it.get("company_name"), "company_number": num, "legal_form": it.get("company_type"),
        "incorporated": it.get("date_of_creation"), "sic_codes": it.get("sic_codes", []),
        "registered_office": addr_text(a), "accounts_type": acc,
        "employees": staff, "employees_source": f"https://find-and-update.company-information.service.gov.uk/company/{num}/filing-history" if staff else None,
        "website": site, "website_how": site_how, "pages_ok": pages_ok,
        "emails": emails, "mx_ok": mx,
        "active_directors": directors[:6], "signals": signals(num, acc), **({"virtual_office": True} if virtual else {}), **({"web_searched": f"{TODAY} {SEARCH_MARK}"} if not site and tf_ready() else {}),
        "status": "precheck_pass" if (site and emails and mx and not (site_how or "").endswith("check_owner")) else ("needs_email" if site else "needs_website"),
    }


def run_campaign(c, state, seen):
    name = c["name"]
    st = state.setdefault(name, {"start_index": 0})
    limit = int(c.get("max_per_day", 50))
    cutoff = (TODAY - dt.timedelta(days=366)).isoformat()
    kept, checked, pages, dropped = [], 0, 0, 0
    errors, in_a_row, last, totals = 0, 0, None, {}
    names = list(c.get("name_words") or NAME_SEARCH.get(c.get("niche"), []))
    marks = st.setdefault("names", {}) if names else {}
    if names:
        marks[names[0]] = max(0, marks.get(names[0], 0) - BACK)
    else:
        st["start_index"] = max(0, st.get("start_index", 0) - BACK)
    t_end = min(time.time() + 60 * int(c.get("minutes", 18)), c.get("_deadline", float("inf")))  # per-campaign budget, capped by its share of the run
    while len(kept) < limit and pages < 9 and time.time() < t_end and in_a_row < 5:
        q = {"company_status": "active", "incorporated_to": cutoff, "size": 100}
        if names:
            q.update(company_name_includes=names[0], start_index=marks.get(names[0], 0))
        else:
            q.update(sic_codes=",".join(c["sic_codes"]), start_index=st["start_index"])
        if c.get("locations"):  # no locations = UK-wide
            q["location"] = ",".join(c["locations"])
        try:
            res = list_page(q, totals)
        except Exception as e:
            errors, last = errors + 1, e
            break  # save what this run already has
        items = res.get("items", [])
        pages += 1
        if not items and names:  # this word is finished: start it again another day and move to the next
            marks[names.pop(0)] = 0
            if not names:
                break
            continue
        if not items:
            st["start_index"] = 0  # wrapped: start again next run (seen.json stops repeats)
            break
        for it in items:
            if len(kept) >= limit or time.time() > t_end:
                break
            if names:
                marks[names[0]] = marks.get(names[0], 0) + 1
            else:
                st["start_index"] += 1  # only firms actually looked at, so a full run never skips the rest of a page
            num = it.get("company_number", "")
            if not num or num in seen:
                continue
            seen[num] = TODAY.isoformat()
            checked += 1
            if it.get("company_type") not in ("ltd", "llp"):
                continue
            if str(c.get("niche", "")).startswith("web_") and re.search(r"\b(recruit\w*|staffing|agency|labour|personnel|workforce|supply)\b", it.get("company_name", "").lower()):
                continue  # labour and staffing agencies registered under trade SIC codes are not trades
            if not is_trade(c.get("niche"), it.get("company_name", "")):
                dropped += 1
                continue
            a = it.get("registered_office_address", {})
            virtual = is_virtual(a)
            if virtual and not str(c.get("niche", "")).startswith("web_"):
                continue  # trades often register at an accountant's or virtual office: kept and marked, the daily task checks where they work
            client = str(c.get("niche", "")).startswith("client_")
            if client and re.search(r"\b(holdings?|bidco|topco|midco|gp|nominees?|trustees?|spv|general partner|funds?(?! (?:manag|advis|partner))|feeder|carry|carried interest|mortgages?|reit)\b", it.get("company_name", ""), re.I):
                continue  # shells and fund vehicles, not firms with their own office and staff
            try:
                firm = look_up(c, it, num, virtual, client)
                in_a_row = 0
            except Exception as e:  # one firm's error must not lose the others: it is looked at again next run
                seen.pop(num, None)
                errors, in_a_row, last = errors + 1, in_a_row + 1, e
                if in_a_row >= 5:
                    break
                continue
            if firm:
                kept.append(firm)
    if str(c.get("niche", "")).startswith("web_"):
        for f in kept:
            if f.get("website"):
                home = fetch(f["website"])
                f["weak_signals"] = weak_signals(home, f["website"]) if home else ["site did not load"]
        add_pagespeed(kept)
    if last is not None and not kept:
        raise last
    if errors:
        print(f"{label(c)}: {errors} lookups failed ({type(last).__name__} {getattr(last, 'code', '')}), tried again next run")
    store.send_firms(name, kept)
    good = sum(1 for k in kept if k["status"] == "precheck_pass")
    print(f"{label(c)}: {checked} listed, {dropped} not a trade, {len(kept)} kept, {good} with website + usable email + MX")


OVERPASS = ("https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter")


def weak_signals(page, url):
    low = page.lower()
    out = []
    if url.startswith("http://"):
        out.append("no https")
    if 'name="viewport"' not in low and "name='viewport'" not in low:
        out.append("not mobile-friendly (no viewport tag)")
    yrs = [int(y) for y in re.findall(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?(20\d\d)", low)]
    if yrs and max(yrs) <= 2021:
        out.append(f"copyright {max(yrs)}")
    if "tel:" not in low:
        out.append("no tap-to-call link")
    if "<form" not in low:
        out.append("no quote or contact form on the home page")
    return out


PSI_KEY = os.environ.get("PSI_API_KEY", "").strip()


def pagespeed(url):
    """Google PageSpeed Insights (mobile). Free; uses PSI_API_KEY if set (25,000 a day), else the small keyless quota."""
    q = {"url": url, "strategy": "mobile", "category": ["performance", "seo", "accessibility"]}
    if PSI_KEY:
        q["key"] = PSI_KEY
    try:
        with urllib.request.urlopen("https://www.googleapis.com/pagespeedonline/v5/runPagespeed?" + urllib.parse.urlencode(q, doseq=True), timeout=90) as r:
            cats = json.loads(r.read()).get("lighthouseResult", {}).get("categories", {})
        return {k: round((v.get("score") or 0) * 100) for k, v in cats.items()}
    except Exception as e:
        return {"error": str(e)[:80]}


def add_pagespeed(firms):
    for f in firms:
        if f.get("website") and not (f.get("website_how") or "").endswith("check_owner"):
            f["pagespeed"] = pagespeed(f["website"])
            ps = f["pagespeed"]
            weak = f.setdefault("weak_signals", [])
            if ps.get("performance", 100) < 60: weak.append(f"mobile performance {ps['performance']}")
            if ps.get("seo", 100) < 85: weak.append(f"SEO {ps['seo']}")
            if ps.get("accessibility", 100) < 75: weak.append(f"accessibility {ps['accessibility']}")


HELD = "held_personal_email"  # only a personal-type address with no clear match is published; the address itself is not kept


def business_address(name, town):
    """The firm's own site and own-domain email, for a firm listed only with a personal-type address. None when not found."""
    site, _ = search_site(name, "", town) if may_search(name) else (None, None)
    if not site:
        return None
    emails, pages, mx = site_details(site, name)
    home = fetch(site) if emails and mx else ""
    return (site, {e["email"]: e for e in emails}, weak_signals(home, site), pages) if home else None


def hold_pool():
    """Firms already in the pool as ready to check, but only with a personal-type address that does not clearly match: look once, then hold."""
    since, n, fixed = (TODAY - dt.timedelta(days=30)).isoformat(), 0, 0
    for r in store.rows(store.POOL, ("campaign", "like", "%_osm"), ("status", "eq", "precheck_pass"), ("run_on", "gte", since)):
        try:
            d = json.loads(r.get("data") or "{}")
        except ValueError:
            continue
        mails = [e.get("email") for e in d.get("emails", [])]
        own = [e for e in d.get("emails", []) if usable(e.get("email"), d.get("company"))]
        if len(own) == len(mails):
            continue
        if not own:
            found = business_address(d.get("company") or "", "") if tf_ready() else None
            if found:
                site, emails, weak, pages = found
                d.update(website=site, weak_signals=weak, pages_ok=pages, type="A")
                own, fixed = list(emails.values())[:6], fixed + 1
        d.update(emails=own, status="precheck_pass" if own else HELD)
        n += not own
        store.update(store.POOL, [("id", "eq", r["id"])], {"status": d["status"], "data": json.dumps(d, ensure_ascii=False)})
    print(f"pool: {n} firms held (only a personal-type address, no clear match), {fixed} given their own business address")


def release_pool():
    """Firms held before clear matches were accepted (27 Dec 2026): read the published address again, once."""
    n = freed = 0
    for r in store.rows(store.POOL, ("status", "eq", HELD)):
        d = json.loads(r.get("data") or "{}")
        m = re.search(r"/(node|way|relation)/(\d+)$", d.get("osm") or "")
        if d.get("match_checked") or not m:
            continue
        req = urllib.request.Request(f"https://api.openstreetmap.org/api/0.6/{m[1]}/{m[2]}.json",
                                     headers={"User-Agent": "HWK-prospect/1.0 (info@hwkholdings.com)"})
        try:
            with urllib.request.urlopen(req, timeout=30) as x:
                tg = json.loads(x.read())["elements"][0].get("tags", {})
        except urllib.error.HTTPError as e:
            if e.code not in (404, 410):
                continue  # busy: try again next run
            tg = {}
        except Exception:
            continue
        mail = (tg.get("email") or tg.get("contact:email") or "").strip().lower()
        d["match_checked"], new, n = True, {}, n + 1
        if "@" in mail and usable(mail, d.get("company")) and mx_ok(mail.split("@")[1]):
            d.update(emails=[{"email": mail, "url": d["osm"], "how": "osm_listing", "clear_match": True}], mx_ok=True, status="precheck_pass")
            new, freed = {"status": "precheck_pass", "run_on": TODAY.isoformat()}, freed + 1
        store.update(store.POOL, [("id", "eq", r["id"])], dict(new, data=json.dumps(d, ensure_ascii=False)))
        time.sleep(1)
    print(f"pool: {n} held firms checked again, {freed} accepted (clear match)")


def run_osm(c, state, seen):
    """Website outreach: OSM trades across the UK. Keeps firms with a weak site (type A) or no site (type B)."""
    name = c["name"]
    limit = int(c.get("max_per_day", 40))
    t_end = min(time.time() + 60 * int(c.get("minutes", 15)), c.get("_deadline", float("inf")))
    sel = "".join(f'nwr["{k}"="{v}"](area.a);' for k, v in (t.split("=") for t in c["osm_tags"]))
    area = c.get("osm_area", 'area["ISO3166-1"="GB"][admin_level=2]')
    q = f'[out:json][timeout:180];{area}->.a;({sel});out tags center;'
    els, problem = None, ""
    for attempt in range(4):  # the free map servers are often busy: wait, then try the other one
        host = OVERPASS[attempt % len(OVERPASS)]
        try:
            req = urllib.request.Request(host, data=urllib.parse.urlencode({"data": q}).encode(),
                                         headers={"User-Agent": "HWK-prospect/1.0 (info@hwkholdings.com)"})
            with urllib.request.urlopen(req, timeout=200) as r:
                els = json.loads(r.read()).get("elements", [])
            break
        except Exception as e:
            problem = f"{type(e).__name__} {getattr(e, 'code', '')}"
            if time.time() > t_end:
                break
            time.sleep(20 * (attempt + 1))
    if els is None:
        print(f"{label(c)}: map lookup failed ({problem})")
        return
    kept, checked = [], 0
    for el in els:
        if len(kept) >= limit or time.time() > t_end:
            break
        tg = el.get("tags", {})
        key = f"osm:{el.get('type')}/{el.get('id')}"
        if key in seen or not tg.get("name"):
            continue
        seen[key] = TODAY.isoformat()
        checked += 1
        site = tg.get("website") or tg.get("contact:website") or ""
        if site and not site.startswith("http"):
            site = "https://" + site
        listed_email = (tg.get("email") or tg.get("contact:email") or "").lower()
        emails, weak, pages_ok = {}, [], 0
        if site:
            base = urllib.parse.urlparse(site)
            origin, dom = f"{base.scheme}://{base.netloc}", root_domain(base.netloc)
            home = fetch(site)
            if not home:
                continue
            weak = weak_signals(home, site)
            if not weak:
                continue  # modern site: not a prospect
            for p in PATHS:
                page = home if p == "" else fetch(origin + p)
                if not page:
                    continue
                pages_ok += 1
                for how, e in find(page):
                    if e not in emails and root_domain(e.split("@")[1]) == dom:
                        emails[e] = {"email": e, "url": site if p == "" else origin + p, "how": how}
                time.sleep(0.3)
        held = bool(listed_email) and not usable(listed_email, tg["name"]) and not emails
        if held:  # look for the firm's own address first; hold it if there is none
            found = business_address(tg["name"], tg.get("addr:city") or tg.get("addr:town") or "")
            if found:
                site, emails, weak, pages_ok = found
                held = False
                if not weak:
                    continue  # it has a modern site of its own: not a prospect
        if listed_email and usable(listed_email, tg["name"]) and not (personal(listed_email) and emails) and listed_email not in emails:
            emails[listed_email] = {"email": listed_email, "url": f"https://www.openstreetmap.org/{el.get('type')}/{el.get('id')}", "how": "osm_listing", **({"clear_match": True} if personal(listed_email) else {})}
        if not emails and not held:
            continue
        mx = None if held else mx_ok(next(iter(emails)).split("@")[1])
        ps = pagespeed(site) if site else {}
        kept.append({"pagespeed": ps,
            "company": tg.get("name"), "osm": f"https://www.openstreetmap.org/{el.get('type')}/{el.get('id')}",
            "type": "A" if site else "B", "website": site or None, "weak_signals": weak,
            "phone": tg.get("phone") or tg.get("contact:phone"), "postcode": tg.get("addr:postcode"),
            "emails": list(emails.values())[:6], "mx_ok": mx, "pages_ok": pages_ok,
            **({"match_checked": True} if held else {}),
            "status": HELD if held else "precheck_pass" if mx else "no_mx",
            "todo": "Companies House check (ltd, active), reviews, preview, why_buy",
        })
    store.send_firms(name, kept)
    print(f"{label(c)}: {checked} OSM listings checked, {len(kept)} kept (weak or no site, with email)")


def label(c):
    """Name for the public log: client campaigns are never named."""
    return "client campaign" if str(c.get("niche", "")).startswith("client_") else c["name"]


def main():
    print("keys: " + ", ".join(f"{n} {'set' if os.environ.get(n) else 'not set'}" for n in ("CH_API_KEY", "TINYFISH_API_KEY", "TAVILY_API_KEY", "EXA_API_KEY", "PSI_API_KEY")))
    if not store.ready():
        return 1
    if not KEY:
        print("CH_API_KEY missing: Companies House campaigns cannot run")
        return 1
    cfg, state, seen = store.load("campaigns"), store.load("state") or {}, store.Seen()
    print(f"{len(seen)} firms already seen")
    extra = store.load("campaigns_update") or {}  # changes on top of the base list: same name replaces, new name adds
    byname = {c["name"]: c for c in cfg["campaigns"]}
    byname.update({c["name"]: c for c in extra.get("campaigns", [])})
    own = os.environ.get("OWN_JOB", "").strip()  # a campaign with a job of its own, so it takes no time from the others
    only = own or store.run_input("campaign")
    run_end = time.time() + 60 * float(store.run_input("minutes") or (38 if own else 85))
    todo = [c for c in byname.values() if c.get("active") and (c["name"] == only if only else not c.get("own_job"))]
    if store.target_reached(extra.get("client_stop")):
        todo = [c for c in todo if not str(c.get("niche", "")).startswith("client_")]
    # Campaigns with "rotate": "<group>" take turns: each run takes the next k of the group.
    if not only:
        groups = {}
        for c in todo:
            if c.get("rotate"):
                groups.setdefault(c["rotate"], []).append(c["name"])
        turn, pick = int(state.get("_turn", 0)), set()
        for g, names in groups.items():
            k = min(int(cfg.get("rotate", {}).get(g, len(names))), len(names))
            pick |= {names[(turn * k + i) % len(names)] for i in range(k)}
        state["_turn"] = turn + 1
        todo = [c for c in todo if not c.get("rotate") or c["name"] in pick]
    try:
        if not own:
            sweep_pool()
    except Exception as e:  # tidying must never stop the research
        print(f"pool sweep failed ({type(e).__name__} {getattr(e, 'code', '')})")
    try:
        if not own:
            hold_pool()
            release_pool()
    except Exception as e:
        print(f"personal-type check failed ({type(e).__name__} {getattr(e, 'code', '')})")
    try:
        drop_directories(state)
        store.save("state", "main", json.dumps(state))
    except Exception as e:
        print(f"directory check failed ({type(e).__name__} {getattr(e, 'code', '')})")
    try:
        stop = (extra.get("client_stop") or {}).get("table")
        again = [c["name"] for c in todo if c.get("source") != "osm"]
        if "hwk_fire_names" in again and "hwk_fire_security" not in again:
            again.append("hwk_fire_security")  # same niche, found by industry code
        retry_pool(again, [store.CONTACTS, store.REJECTS] + ([stop] if stop else []), minutes=8 if own else 30)
    except Exception as e:
        print(f"no-website backlog failed ({type(e).__name__} {getattr(e, 'code', '')})")
    failed = 0
    for i, c in enumerate(todo):
        left = run_end - time.time()
        if left <= 30:
            print(f"{label(c)}: skipped, run time cap reached")
            continue
        c["_deadline"] = time.time() + left * c.get("weight", 1) / sum(x.get("weight", 1) for x in todo[i:])
        _search_cap[0] = _search_used[0] + -(-(SEARCH_MAX - _search_used[0]) // (len(todo) - i))
        before, place = set(seen), json.dumps(state.get(c["name"]))
        try:
            (run_osm if c.get("source") == "osm" else run_campaign)(c, state, seen)
        except Exception as e:  # one campaign failing must not stop the others
            failed += 1
            for k in set(seen) - before:  # not saved, so look at these firms again next time
                seen.pop(k)
            if place != "null":  # and go back to where this campaign was
                state[c["name"]] = json.loads(place)
            print(f"{label(c)}: FAILED ({type(e).__name__} {getattr(e, 'code', '')})")
        store.save("state", "main", json.dumps(state))
        seen.store()
    store.save("search_queries", "main", json.dumps({"run": store.RUN_ID, "sent": len(_queries), "text": _queries[:400]}))  # private record of what was sent
    print(f"search texts: {len(_queries)} sent, firm name and town only; {_held_back[0]} unclear towns left out; {_not_searched[0]} firms not searched (named after a person, or not a registered company)")
    print(f"web searches used: {_search_used[0]}; staff numbers from accounts: {dict(_emp)}")
    return 1 if todo and failed == len(todo) else 0


if __name__ == "__main__":
    sys.exit(main())
