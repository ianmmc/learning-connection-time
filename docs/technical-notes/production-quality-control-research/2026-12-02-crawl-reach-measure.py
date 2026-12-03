#!/usr/bin/env python3
"""Crawl reach — from the CCD district URL, does a bounded no-JS crawl REACH the documents behind
the gate@8-approved facts?

READ-ONLY for both databases (SELECTs only). No pipeline stage runs, no paid API, no model call.
Default mode reads ONLY the on-disk fetch cache and reproduces every table with no network;
`--fetch` performs the polite crawl (and fills the cache), then prints the same tables.

Usage:
  python3 docs/technical-notes/production-quality-control-research/2026-12-02-crawl-reach-measure.py           # cache-only
  python3 docs/technical-notes/production-quality-control-research/2026-12-02-crawl-reach-measure.py --fetch   # crawl
Cache: data/cache/crawl-reach/ (gitignored by the existing `data/cache/` rule).

LIVE production functions/predicates imported (never re-spelled, #879):
  * reference set ........ `bell_schedules` (LCT DB) districts + bands; the LATEST APPROVED
                           `stage8_approval.receipt_json`; included-school selection mirrors
                           `stage9_incorporate.provenance.collect_write_bearing_sources` (excluded
                           schools skipped; no rec_key = human-added fact)
  * gt:// exclusion ...... `common.benchmark.is_benchmark_url`
  * start URL ............ `school_sampling.lea_info(latest_nces_year())["website"]` (the NCES CCD
                           `WEBSITE` cell) resolved by `stage1_queue.queue_batch.resolve_scoping_domain`
                           (NCES first, else a human-confirmed `discovered_domain`) — the pipeline's
                           ONE dual-source rule
  * on-domain / CMS-slug . `stage2_discover.discover_stage2.gate_urls` (-> `discover.gate`, the exact
                           Stage-2 on-domain + CMS_HOSTS+slug + news-aggregator gate)
  * news/aggregator hosts  `discover.NEWS_AGG`; `discover.host_of`
  * loose URL key ........ `discover_stage2._normalize_url` (Stage-2's host+path dedup key)
  * schedule lexicon ..... `SCHED_KW` parsed at runtime from `infrastructure/scraper/capture_discovery.mjs`
                           (the list's ONLY home, REQ-084); C5's candidate rule mirrors
                           `findEmergentLinks` (substring of `anchor text + href`, lowercased)
  * WAF detection ........ `CHALLENGE_MARKERS` parsed at runtime from the same .mjs, applied as
                           `detectChallenge` does (cf-mitigated header, or a marker in the first 4000
                           chars of the tag-stripped body); User-Agent = the capture's own string
                           (`capture_discovery.mjs` newContext userAgent) — no personal details.

Check-map:
  C1  reference set: districts, targets (rec_keys of included, write-bearing schools in written
      bands), per-district counts, by kind / host class / original discovery source; districts
      with no usable start URL; a cross-check against `bell_schedules.source_urls`.
  C2  crawl health per district: pages fetched (BFS / PRIORITY / union), blocked hosts (WAF),
      robots disallows, errors, JS-suspect home pages, sitemap availability.
  C3  REACH (headline): target reached = its URL/final URL fetched OR linked from a fetched page,
      at budgets 10/30/80/150, BFS vs PRIORITY; per target and per district (>=1, all targets,
      all bands); Wilson 95% intervals (n=57 — small); click depth; sitemap-listed as a side column.
  C4  unreached targets categorised: no start URL / blocked / robots / target now dead (liveness
      probe) / JS-suspect site / different host never linked / budget / not linked within depth 3.
  C5  candidate load: discovered URLs matching the emergent lexicon at each budget vs the
      search-led discovery's own `record` / `candidate` rows for the same districts.
  C6  fairness caveat (printed).

SIMULATION EXACTNESS. The crawl runs each ordering's own deterministic frontier, fetching on a
cache miss; replay runs the SAME code against the cache, so every budget up to the pages an
ordering actually achieved is EXACT (not an approximation). Where an ordering was truncated (the
per-district union cap, the global request cap, or the wall-clock deadline) before its frontier
emptied, larger budgets are reported as TRUNCATED and counted with the reach achieved so far
(a lower bound). Pages change over time; a replay reproduces the cached web, not today's web.

Every check prints an explicit `NOTHING MEASURED` verdict on an empty sweep.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import heapq
import json
import math
import re
import statistics as st
import sys
import threading
import time
import urllib.robotparser
import warnings
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

from sqlalchemy import text

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import school_sampling as S
from infrastructure.acquisition.common.discover import NEWS_AGG, host_of
from infrastructure.acquisition.stage1_queue.queue_batch import resolve_scoping_domain
from infrastructure.acquisition.stage2_discover.discover_stage2 import _normalize_url, gate_urls
from infrastructure.database.connection import session_scope

NOTHING = "NOTHING MEASURED"
CACHE = paths.REPO_ROOT / "data" / "cache" / "crawl-reach"
MJS = paths.REPO_ROOT / "infrastructure" / "scraper" / "capture_discovery.mjs"
BUDGETS = (10, 30, 80, 150)
PAGE_CAP = 150               # per ordering
UNION_CAP = 190              # distinct page fetches per district across both orderings
MAX_DEPTH = 3
SCHOOL_HOST_CAP = 30         # pages per admitted school-site host, per ordering
GLOBAL_REQ_CAP = 9300        # crawl phase, CUMULATIVE across --fetch runs (run_meta.json); liveness uses the rest
HARD_REQ_CAP = 9700
CRAWL_DEADLINE_S = 65 * 60
TOTAL_DEADLINE_S = 75 * 60
TIMEOUT_S = 15
MIN_INTERVAL_S = 1.0
MAX_HTML_BYTES = 3_000_000
WORKERS = 14
ORDERINGS = ("bfs", "priority")
# Statuses treated as bot-blocking on first sight (one-attempt rule): 429 rate-limit, and 406 —
# the mod_security-style refusal of a plain client (seen on the smoke test; never evaded).
BOT_BLOCK_STATUS = (429, 406)
# Never follow login / admin / account / cart endpoints (GET-only, never log in) — the smoke test
# showed a Finalsite `/fs/admin` link drawing a Cloudflare challenge.
NOFOLLOW_RX = re.compile(r"(^|/)(wp-admin|wp-login\.php|login|log-in|logout|signin|sign-in|signup|sso|"
                         r"oauth|auth|admin|account|myaccount|cart|checkout|register|fs/admin|fs/auth)(/|$|\?|\.)|"
                         r"[?&](login|returnurl|redirect_uri)=", re.I)
WORKERS_LIVE = 20


# ----------------------------- live lists parsed from the capture code -----------------------------
def _mjs_list(name: str) -> list:
    src = MJS.read_text(encoding="utf-8")
    m = re.search(rf"const {name} = \[(.*?)\];", src, re.S)
    if not m:
        raise SystemExit(f"FATAL: could not find `{name}` in {MJS} — the live list moved; fix the import")
    body = "\n".join(line.split("//")[0] for line in m.group(1).splitlines())
    vals = re.findall(r"'([^']*)'", body)
    if not vals:
        raise SystemExit(f"FATAL: `{name}` parsed empty from {MJS}")
    return vals


def _mjs_user_agent() -> str:
    m = re.search(r"userAgent:\s*'([^']+)'", MJS.read_text(encoding="utf-8"))
    if not m:
        raise SystemExit("FATAL: capture userAgent not found in capture_discovery.mjs")
    return m.group(1)


SCHED_KW = _mjs_list("SCHED_KW")
CHALLENGE_MARKERS = _mjs_list("CHALLENGE_MARKERS")
USER_AGENT = _mjs_user_agent()
NAV_KW = ["schools", "our-schools", "directory", "parents", "students", "families", "about",
          "handbook", "calendar"]
SCHED_W, NAV_W = 10, 2

# School-site admission (crawl scope extension, NOT a production rule): an off-domain host linked
# from a district "schools/directory" page by an anchor that names a school.
SCHOOLS_PAGE_RX = re.compile(r"/(our-?)?schools?\b|/director|/campus|/locations", re.I)
NOT_SCHOOL_ANCHOR_RX = re.compile(r"news|pay|login|log in|portal|menu|lunch|job|career|store|report|"
                                  r"library|catalog|athletic|sport|tickets|survey|form", re.I)
SCHOOL_ANCHOR_RX = re.compile(r"\b(elementary|middle|high|school|academy|intermediate|junior|primary|"
                              r"campus|prep|charter|k-8|early college|learning center)\b", re.I)
GENERAL_HOSTS = ("google.com", "youtube.com", "facebook.com", "twitter.com", "x.com", "instagram.com",
                 "linkedin.com", "apple.com", "microsoft.com", "office.com", "live.com", "pinterest.com",
                 "tiktok.com", "vimeo.com", "flickr.com", "smugmug.com", "wordpress.org", "adobe.com",
                 "schoology.com", "instructure.com", "powerschool.com", "infinitecampus.org",
                 "infinitecampus.com", "clever.com", "classlink.com", "parentsquare.com",
                 "schoolmessenger.com", "myschoolbucks.com", "paypal.com", "amazon.com",
                 "amazonaws.com", "cloudfront.net", "smore.com", "canva.com", "linktr.ee", "bit.ly",
                 "tinyurl.com", "govdelivery.com", "nutrislice.com", "schoolcafe.com", "titank12.com",
                 "finalforms.com", "applitrack.com", "frontlineeducation.com", "k12paymentcenter.com",
                 "peachjar.com", "remind.com", "seesaw.me", "zoom.us", "gofan.co", "hudl.com",
                 "maxpreps.com", "arbitersports.com", "rschooltoday.com", "schoolpay.com", "bing.com",
                 "yahoo.com", "apps.apple.com", "play.google.com", "itunes.apple.com", "spotify.com",
                 "eventbrite.com", "surveymonkey.com", "jotform.com", "formstack.com", "issuu.com",
                 "calameo.com", "boarddocs.com", "simbli.eboardsolutions.com", "ed.gov", "w3.org",
                 "adobe.io", "gstatic.com", "googleapis.com", "cloudflare.com", "wix.com",
                 "squarespace.com", "weebly.com", "blackbaud.com", "blackbaudhosting.com",
                 "ezschoolpay.com", "nytimes.com", "kait8.com", "healthychildren.org", "screencastify.com",
                 "publicschoolworks.com", "myschoolbuilding.com", "follettdestiny.com", "schoolmint.net",
                 "schoolspring.com", "naviance.com", "myschoolquest.com", "sarconline.org", "sagepub.com",
                 "edsource.org", "lausd.net")
DOC_EXT = (".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".rtf", ".odt")
IMG_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".tif", ".tiff", ".heic")
OTHER_EXT = (".ics", ".zip", ".mp3", ".mp4", ".mov", ".avi", ".css", ".js", ".xml", ".rss", ".json",
             ".txt", ".csv", ".exe", ".dmg", ".wav", ".m4a", ".woff", ".woff2", ".ttf", ".ico")


def _host_in(h: str, suffixes) -> bool:
    return any(h == s or h.endswith("." + s) for s in suffixes)


# ----------------------------- URL helpers (measurement-local) -----------------------------
def strip_fragment(u: str) -> str:
    return u.split("#", 1)[0]


def strict_key(u: str) -> str:
    """Scheme-insensitive, www-insensitive, trailing-slash-insensitive, fragment-free; KEEPS the query
    (the Stage-2 `_normalize_url` drops it — too lossy for `?id=` style pages; reported as LOOSE)."""
    u = strip_fragment((u or "").strip())
    p = urlparse(u)
    h = (p.hostname or "").lower()
    if h.startswith("www."):
        h = h[4:]
    path = p.path.rstrip("/") or ""
    return f"{h}{path}" + (f"?{p.query}" if p.query else "")


DRIVE_ID_RX = re.compile(r"/(?:file|document|spreadsheets|presentation|forms)/(?:u/\d+/)?d/([A-Za-z0-9_-]{10,})")


def drive_key(u: str):
    h = host_of(u)
    if not _host_in(h, ("drive.google.com", "docs.google.com")):
        return None
    m = DRIVE_ID_RX.search(u)
    if m:
        return "gdrive:" + m.group(1)
    q = parse_qs(urlparse(u).query)
    if q.get("id"):
        return "gdrive:" + q["id"][0]
    return None


def keys_of(u: str) -> set:
    ks = {strict_key(u)}
    d = drive_key(u)
    if d:
        ks.add(d)
    return ks


def link_kind(u: str) -> str:
    h = host_of(u)
    if _host_in(h, ("drive.google.com", "docs.google.com")):
        return "drive"
    path = urlparse(u).path.lower()
    if path.endswith(".pdf"):
        return "pdf"
    if path.endswith(DOC_EXT):
        return "doc"
    if path.endswith(IMG_EXT):
        return "image"
    if path.endswith(OTHER_EXT):
        return "other"
    return "html"


def emergent_hit(anchor: str, href: str) -> bool:
    """Mirror of capture_discovery.mjs findEmergentLinks: substring of `${text} ${href}`.lower()."""
    hay = f"{anchor} {href}".lower()
    return any(k in hay for k in SCHED_KW)


def priority_score(anchor: str, href: str) -> int:
    p = urlparse(href)
    hay = f"{anchor} {p.path} {p.query}".lower()
    return (SCHED_W * sum(1 for k in SCHED_KW if k in hay)
            + NAV_W * sum(1 for k in NAV_KW if k in hay))


# ----------------------------- HTML parsing (stdlib) -----------------------------
class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.title, self.base = [], "", None
        self._a = None
        self._skip = 0
        self._in_title = False
        self.text_len = 0
        self.text_head = []
        self.n_anchors = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript", "template"):
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "base" and a.get("href") and self.base is None:
            self.base = a["href"]
        elif tag in ("a", "area") and a.get("href"):
            self.n_anchors += 1
            self._a = [a["href"], [a.get("title") or a.get("aria-label") or ""]] if tag == "a" else None
            if tag == "area":
                self.links.append((a["href"], a.get("alt") or "[area]"))
        elif tag in ("iframe", "frame", "embed") and (a.get("src")):
            self.links.append((a["src"], f"[{tag}]"))
        elif tag == "meta" and (a.get("http-equiv") or "").lower() == "refresh":
            m = re.search(r"url\s*=\s*['\"]?([^'\";]+)", a.get("content") or "", re.I)
            if m:
                self.links.append((m.group(1).strip(), "[meta-refresh]"))

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template") and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._a is not None:
            href, parts = self._a
            self.links.append((href, " ".join(" ".join(parts).split())[:200]))
            self._a = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title += data
        if self._a is not None:
            self._a[1].append(data)
        t = data.strip()
        if t:
            self.text_len += len(t)
            if sum(len(x) for x in self.text_head) < 4000:
                self.text_head.append(t)


def parse_html(body: str, url: str) -> dict:
    p = LinkParser()
    try:
        p.feed(body)
        p.close()
    except Exception:
        pass
    base = urljoin(url, p.base) if p.base else url
    out, seen = [], set()
    for href, anchor in p.links:
        href = (href or "").strip()
        if not href or href.lower().startswith(("mailto:", "tel:", "javascript:", "data:", "#", "sms:")):
            continue
        try:
            absu = strip_fragment(urljoin(base, href))
        except Exception:
            continue
        if not absu.lower().startswith(("http://", "https://")):
            continue
        if (absu, anchor) in seen:
            continue
        seen.add((absu, anchor))
        out.append([absu, anchor])
    return {"links": out, "title": " ".join(p.title.split())[:200], "text_len": p.text_len,
            "text_head": " ".join(p.text_head)[:4000], "n_anchors": p.n_anchors}


EXTRA_CHALLENGE_TITLES = ("client challenge",)


def extra_challenge(body_or_title: str, is_title: bool = False):
    """MEASUREMENT-LOCAL extension (NOT in production CHALLENGE_MARKERS): a bot-challenge interstitial
    whose <title> is 'Client Challenge' (first seen on this run's home pages; 0 links, 237 chars of
    text). Reported separately so the production-detector gap is visible, never silently merged."""
    if is_title:
        t = (body_or_title or "").strip().lower()
    else:
        m = re.search(r"<title[^>]*>(.*?)</title>", (body_or_title or "")[:20000], re.I | re.S)
        t = (m.group(1).strip().lower() if m else "")
    return f"title '{t}' (not in production CHALLENGE_MARKERS)" if t in EXTRA_CHALLENGE_TITLES else None


def detect_challenge(headers: dict, text_head: str):
    """Mirror of capture_discovery.mjs detectChallenge (header first, then bounded body markers)."""
    if "challenge" in str(headers.get("cf-mitigated", "")).lower():
        return "cf-mitigated header"
    t = (text_head or "")[:4000].lower()
    for m in CHALLENGE_MARKERS:
        if m in t:
            return f'body marker "{m}"'
    return None


# ----------------------------- cache -----------------------------
def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()


def cpath(kind: str, key: str) -> Path:
    return CACHE / kind / f"{_h(key)}.json.gz"


def cread(kind: str, key: str):
    p = cpath(kind, key)
    if not p.exists():
        return None
    with gzip.open(p, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def cwrite(kind: str, key: str, obj) -> None:
    p = cpath(kind, key)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(obj, fh)
    tmp.replace(p)


# ----------------------------- the polite fetcher (live mode only) -----------------------------
class Net:
    def __init__(self, live: bool):
        self.live = live
        self.t0 = time.time()
        self.lock = threading.Lock()
        self.host_locks = defaultdict(threading.Lock)
        self.host_last = {}
        self.host_delay = {}
        self.requests = 0
        mp = CACHE / "run_meta.json"
        self.prior = json.loads(mp.read_text()).get("requests_cumulative", 0) if mp.exists() else 0
        self.stopped = None
        self.blocked = {}            # host -> reason (persisted to cache/hosts)
        self.forbid_count = Counter()
        if live:
            import requests
            from urllib3.exceptions import InsecureRequestWarning
            warnings.simplefilter("ignore", InsecureRequestWarning)
            self.requests_mod = requests
            self._tls = threading.local()
        for p in (CACHE / "hosts").glob("*.json.gz") if (CACHE / "hosts").exists() else []:
            with gzip.open(p, "rt") as fh:
                d = json.load(fh)
            if d.get("blocked"):
                self.blocked[d["host"]] = d["blocked"]

    def session(self):
        s = getattr(self._tls, "s", None)
        if s is None:
            s = self.requests_mod.Session()
            s.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*;q=0.5"})
            self._tls.s = s
        return s

    def can_request(self, phase: str = "crawl") -> bool:
        if not self.live:
            return False
        el = time.time() - self.t0
        cap = (GLOBAL_REQ_CAP if phase == "crawl" else HARD_REQ_CAP) - self.prior
        dl = CRAWL_DEADLINE_S if phase == "crawl" else TOTAL_DEADLINE_S
        if self.requests >= cap:
            self.stopped = self.stopped or f"request cap {cap} reached"
            return False
        if el >= dl:
            self.stopped = self.stopped or f"deadline {dl}s reached"
            return False
        return True

    def block(self, host: str, reason: str) -> None:
        with self.lock:
            if host in self.blocked:
                return
            self.blocked[host] = reason
        cwrite("hosts", host, {"host": host, "blocked": reason, "at": time.time() - self.t0})

    def request(self, method: str, url: str, phase: str = "crawl", read_html=True):
        """One polite request: per-host sequential with >= MIN_INTERVAL (or robots crawl-delay),
        15 s timeout, ONE retry for a transient network error, never follows redirects itself."""
        host = host_of(url)
        with self.host_locks[host]:
            for attempt in (0, 1):
                if not self.can_request(phase):
                    return None
                gap = max(MIN_INTERVAL_S, self.host_delay.get(host, 0))
                wait = self.host_last.get(host, 0) + gap - time.time()
                if wait > 0:
                    time.sleep(wait)
                with self.lock:
                    self.requests += 1
                try:
                    r = self.session().request(method, url, timeout=TIMEOUT_S, allow_redirects=False,
                                               stream=True, verify=False)
                    self.host_last[host] = time.time()
                    ctype = r.headers.get("content-type", "").lower()
                    body = ""
                    if method == "GET" and read_html and ("html" in ctype or (not ctype and r.status_code < 300)
                                                         or r.status_code in (403, 406, 429, 503)):
                        raw = r.raw.read(MAX_HTML_BYTES, decode_content=True) or b""
                        enc = r.encoding or "utf-8"
                        try:
                            body = raw.decode(enc, "replace")
                        except LookupError:
                            body = raw.decode("utf-8", "replace")
                    r.close()
                    hdr = {k.lower(): v for k, v in r.headers.items()
                           if k.lower() in ("content-type", "location", "cf-mitigated", "server",
                                            "content-length", "retry-after")}
                    return {"status": r.status_code, "headers": hdr, "body": body}
                except (self.requests_mod.ConnectionError, self.requests_mod.Timeout) as e:
                    self.host_last[host] = time.time()
                    if attempt == 0:
                        continue
                    return {"status": None, "error": type(e).__name__, "headers": {}, "body": ""}
                except Exception as e:  # malformed responses, decoding, invalid URL
                    self.host_last[host] = time.time()
                    return {"status": None, "error": type(e).__name__, "headers": {}, "body": ""}


# ----------------------------- robots + sitemaps -----------------------------
def get_robots(net: Net, scheme_host: str):
    """{status, allow_all|disallow_all|text, crawl_delay, sitemaps} cached per scheme://host."""
    rec = cread("robots", scheme_host)
    if rec is not None:
        return rec
    if not net.can_request():
        return None
    host = host_of(scheme_host)
    if host in net.blocked:
        return {"status": "blocked", "mode": "blocked", "text": "", "sitemaps": [], "crawl_delay": None}
    url = scheme_host + "/robots.txt"
    out = {"status": None, "mode": "allow_all", "text": "", "sitemaps": [], "crawl_delay": None}
    hops = 0
    while True:
        r = net.request("GET", url, read_html=True)
        if r is None:
            return None
        out["status"] = r.get("status")
        st_ = r.get("status")
        if st_ in (301, 302, 303, 307, 308):
            loc = r["headers"].get("location")
            if loc and hops < 5:
                url, hops = urljoin(url, loc), hops + 1
                continue
            out["mode"] = "allow_all"   # RFC 9309 2.3.1.2: >5 redirects / no target -> unavailable -> allow
            break
        ch = detect_challenge(r["headers"], re.sub(r"<[^>]+>", " ", r.get("body") or ""))
        if ch or st_ in BOT_BLOCK_STATUS:
            out["mode"] = "blocked"
            net.block(host, f"robots.txt: {ch or f'HTTP {st_}'}")
        elif st_ is None:
            out["mode"] = "allow_all"          # unreachable robots -> RFC 9309 treats as allow
        elif 200 <= st_ < 300:
            txt = (r.get("body") or "")[:500_000]
            if "<html" in txt[:2000].lower():
                out["mode"] = "allow_all"       # soft-404 HTML page served as robots.txt
            else:
                out["mode"], out["text"] = "parse", txt
                out["sitemaps"] = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", txt)[:10]
                m = re.search(r"(?im)^\s*crawl-delay:\s*([\d.]+)", txt)
                out["crawl_delay"] = float(m.group(1)) if m else None
        elif st_ in (401, 403):
            out["mode"] = "allow_all"           # RFC 9309 2.3.1.3: 4xx -> unavailable -> allow
        elif 400 <= st_ < 500:
            out["mode"] = "allow_all"
        else:
            out["mode"] = "disallow_all"        # 5xx -> RFC 9309: assume complete disallow
        break
    cwrite("robots", scheme_host, out)
    return out


_RP_CACHE = {}


def robots_allows(rec: dict, url: str) -> bool:
    if rec is None:
        return True
    mode = rec.get("mode")
    if mode in ("allow_all",):
        return True
    if mode in ("disallow_all", "blocked"):
        return False
    key = _h(rec.get("text", ""))
    rp = _RP_CACHE.get(key)
    if rp is None:
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(rec.get("text", "").splitlines())
        _RP_CACHE[key] = rp
    try:
        return rp.can_fetch(USER_AGENT, url)
    except Exception:
        return True


def get_sitemaps(net: Net, did: str, robots: dict, scope_ok) -> dict:
    """Advertised sitemaps only (robots `Sitemap:` lines); <=5 files incl. index children; <loc> only."""
    rec = cread("sitemaps", did)
    if rec is not None:
        return rec
    if robots is None:
        return {"advertised": [], "fetched": [], "urls": []}
    adv = list(robots.get("sitemaps") or [])
    out = {"advertised": adv, "fetched": [], "urls": []}
    if not net.live:
        return out
    queue, n = list(adv), 0
    while queue and n < 5:
        sm = queue.pop(0)
        if not scope_ok(sm) or host_of(sm) in net.blocked:
            continue
        if not robots_allows(robots, sm):
            out.setdefault("robots_disallowed", []).append(sm)
            continue
        got = _read_body(net, sm)
        if got is None:
            break
        n += 1
        status, body = got
        body = body if status == 200 else ""
        out["fetched"].append({"url": sm, "status": status})
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", body)[:50_000]
        if "<sitemapindex" in body[:2000].lower():
            queue.extend(locs[:10])
        else:
            out["urls"].extend(locs)
    out["urls"] = out["urls"][:50_000]
    cwrite("sitemaps", did, out)
    return out


def _read_body(net: Net, url: str):
    host = host_of(url)
    with net.host_locks[host]:
        if not net.can_request():
            return None
        wait = net.host_last.get(host, 0) + MIN_INTERVAL_S - time.time()
        if wait > 0:
            time.sleep(wait)
        with net.lock:
            net.requests += 1
        try:
            r = net.session().get(url, timeout=TIMEOUT_S, allow_redirects=False, stream=True, verify=False)
            status = r.status_code
            raw = r.raw.read(5_000_000, decode_content=True) or b"" if status == 200 else b""
            r.close()
            net.host_last[host] = time.time()
            if url.endswith(".gz") or raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            return status, raw.decode("utf-8", "replace")
        except Exception as e:
            net.host_last[host] = time.time()
            return type(e).__name__, ""


# ----------------------------- page fetch (cached) -----------------------------
def fetch_page(net: Net, url: str, scope_ok, district_ctx, adopt_any: bool = False) -> dict | None:
    """Cached GET of one page with manual in-scope redirect following (<=5 hops). Returns the page
    record, or None when not cached and no fetch is allowed (replay / cap / deadline)."""
    rec = cread("pages", url)
    if rec is not None:
        return rec
    if not net.live or not net.can_request():
        return None
    with district_ctx["lock"]:
        if district_ctx["union"] >= UNION_CAP:
            return None
        district_ctx["union"] += 1
    cur, hops, chain = url, 0, []
    rec = {"url": url, "final_url": url, "status": None, "kind": "html", "links": [], "title": "",
           "text_len": 0, "n_anchors": 0, "challenge": None, "error": None, "chain": chain,
           "offscope_redirect": None}
    while True:
        h = host_of(cur)
        if h in net.blocked:
            rec["error"] = "host_blocked"
            break
        r = net.request("GET", cur)
        if r is None:
            return None            # cap/deadline mid-chain: leave uncached (truncation)
        st_ = r.get("status")
        rec["status"], rec["final_url"] = st_, cur
        if r.get("error"):
            rec["error"] = r["error"]
            break
        loc = r["headers"].get("location")
        if st_ in (301, 302, 303, 307, 308) and loc:
            nxt = strip_fragment(urljoin(cur, loc))
            chain.append(nxt)
            if hops >= 5:
                rec["error"] = "too_many_redirects"
                break
            if not (scope_ok(nxt) or host_of(nxt) == h or adopt_any):
                rec["offscope_redirect"], rec["final_url"] = nxt, nxt
                break
            cur, hops = nxt, hops + 1
            continue
        ctype = r["headers"].get("content-type", "").lower()
        body = r.get("body") or ""
        stripped = re.sub(r"<[^>]+>", " ", body[:200_000])
        ch = detect_challenge(r["headers"], " ".join(stripped.split())) or extra_challenge(body)
        if ch or st_ in BOT_BLOCK_STATUS:
            rec["challenge"] = ch or f"HTTP {st_}"
            net.block(h, f"{rec['challenge']} at {cur}")
            break
        if st_ == 403:
            srv = r["headers"].get("server", "").lower()
            with net.lock:
                net.forbid_count[h] += 1
                n403 = net.forbid_count[h]
            if any(v in srv for v in ("cloudflare", "akamai", "incapsula", "sucuri", "imperva")) or n403 >= 2 or adopt_any:
                rec["challenge"] = f"HTTP 403 (server={srv or '?'}, n403={n403})"
                net.block(h, f"{rec['challenge']} at {cur}")
            break
        if "pdf" in ctype:
            rec["kind"] = "pdf"
        elif ctype and "html" not in ctype:
            rec["kind"] = "nonhtml:" + ctype.split(";")[0]
        elif st_ and 200 <= st_ < 300:
            rec.update(parse_html(body, cur))
            rec.pop("text_head", None)
        break
    cwrite("pages", url, rec)
    return rec


# ----------------------------- the crawl simulation (one ordering) -----------------------------
class District:
    def __init__(self, did, name, start, dhost, source):
        self.did, self.name, self.start, self.dhost, self.source = did, name, start, dhost, source
        self.adopted = None
        self.ctx = {"lock": threading.Lock(), "union": 0}

    def base_scope(self, url: str) -> bool:
        if not self.dhost:
            return False
        if gate_urls([url], self.dhost)[0]["kept"]:
            return True
        h = host_of(url)
        return bool(self.adopted) and (h == self.adopted or h.endswith("." + self.adopted))


def run_ordering(net: Net, D: District, ordering: str, robots_for):
    """Deterministic frontier walk to PAGE_CAP budgeted fetches — a GENERATOR yielding after each
    budgeted fetch so the two orderings advance in LOCKSTEP under the shared union cap; its return
    value (StopIteration.value) is the per-ordering trace."""
    school_hosts, school_host_pages = set(), Counter()
    fetched = []          # [{i, url, final_url, depth, status, kind, n_links, title, text_len}]
    linked = {}           # key -> (first page index, depth, anchor, url)
    fetched_keys = {}     # key -> (page index, depth)
    visited = set()
    best_depth = {}
    best_score = {}
    seq = 0
    frontier = []         # bfs: list as FIFO via index; priority: heap
    fifo_i = 0
    stats = Counter()
    truncated = None
    emergent_first = {}   # key -> page index first seen as an emergent-lexicon hit
    sim_blocked = set()   # hosts this walk saw challenged (incl. the measurement-local title rule)

    def scope_ok(u):
        h = host_of(u)
        return D.base_scope(u) or h in school_hosts

    def push(u, depth, anchor):
        nonlocal seq
        k = strict_key(u)
        if k in visited:
            return
        sc = priority_score(anchor, u)
        if ordering == "bfs":
            if k in best_depth:
                return
            best_depth[k] = depth
            frontier.append((u, depth))
        else:
            if k in best_depth and best_depth[k] <= depth and best_score.get(k, -1) >= sc:
                return
            best_depth[k] = min(depth, best_depth.get(k, depth))
            best_score[k] = max(sc, best_score.get(k, -1))
            seq += 1
            heapq.heappush(frontier, (-best_score[k], best_depth[k], seq, u))

    def pop():
        nonlocal fifo_i
        if ordering == "bfs":
            while fifo_i < len(frontier):
                u, d = frontier[fifo_i]
                fifo_i += 1
                if strict_key(u) not in visited:
                    return u, d
            return None
        while frontier:
            _s, d, _q, u = heapq.heappop(frontier)
            k = strict_key(u)
            if k in visited:
                continue
            return u, best_depth.get(k, d)
        return None

    push(D.start, 0, "[start]")
    while len(fetched) < PAGE_CAP:
        nxt = pop()
        if nxt is None:
            break
        u, depth = nxt
        k = strict_key(u)
        visited.add(k)
        h = host_of(u)
        if h in school_hosts and not D.base_scope(u):
            if school_host_pages[h] >= SCHOOL_HOST_CAP:
                stats["school_host_cap_skips"] += 1
                continue
        p = urlparse(u)
        sh = f"{p.scheme}://{p.netloc}"
        rb = robots_for(sh)
        if rb is None and cread("pages", u) is None:
            truncated = "robots unavailable (cap/deadline/replay miss)"
            visited.discard(k)
            break
        if rb is not None and not robots_allows(rb, u):
            stats["robots_disallowed"] += 1
            stats["robots_blocked_host" if rb.get("mode") == "blocked" else "robots_rule"] += 1
            continue
        rec = cread("pages", u)
        if rec is None and (h in net.blocked or h in sim_blocked):
            stats["skipped_blocked_host"] += 1
            continue
        if rec is None:
            rec = fetch_page(net, u, scope_ok, D.ctx, adopt_any=(depth == 0))
            if rec is None:
                truncated = net.stopped or ("union cap" if D.ctx["union"] >= UNION_CAP else "replay cache miss")
                visited.discard(k)
                break
        if not rec.get("challenge") and extra_challenge(rec.get("title", ""), is_title=True):
            rec = {**rec, "challenge": extra_challenge(rec.get("title", ""), is_title=True), "links": []}
        if rec.get("challenge"):
            sim_blocked.add(host_of(rec.get("final_url") or u))
        i = len(fetched)
        if depth == 0 and D.adopted is None:
            fh = host_of(rec.get("offscope_redirect") or rec.get("final_url") or "")
            if fh and not D.base_scope("http://" + fh + "/"):
                D.adopted = fh
        if h in school_hosts and not D.base_scope(u):
            school_host_pages[h] += 1
        fu = rec.get("final_url") or u
        fetched.append({"i": i, "url": u, "final_url": fu, "depth": depth, "status": rec.get("status"),
                        "kind": rec.get("kind"), "n_links": len(rec.get("links") or []),
                        "n_anchors": rec.get("n_anchors", 0), "title": rec.get("title", ""),
                        "text_len": rec.get("text_len", 0), "challenge": rec.get("challenge"),
                        "error": rec.get("error"), "offscope_redirect": rec.get("offscope_redirect")})
        for kk in keys_of(u) | keys_of(fu) | set().union(*[keys_of(c) for c in rec.get("chain") or []] or [set()]):
            fetched_keys.setdefault(kk, (i, depth))
            visited.add(kk) if not kk.startswith("gdrive:") else None
        if rec.get("challenge"):
            stats["challenged_pages"] += 1
        if rec.get("error"):
            stats["errors"] += 1
        elif rec.get("status") and rec["status"] >= 400:
            stats[f"http_{rec['status']}"] += 1
        if rec.get("offscope_redirect"):
            for kk in keys_of(rec["offscope_redirect"]):
                linked.setdefault(kk, (i, depth + 1, "[redirect]", rec["offscope_redirect"]))
        is_schools_page = bool(SCHOOLS_PAGE_RX.search(urlparse(fu).path))
        for lu, anchor in rec.get("links") or []:
            for kk in keys_of(lu):
                if kk not in linked:
                    linked[kk] = (i, depth + 1, anchor, lu)
            if emergent_hit(anchor, lu):
                emergent_first.setdefault(strict_key(lu), i)
            kind = link_kind(lu)
            if kind != "html":
                continue
            lh = host_of(lu)
            if (is_schools_page and depth <= 2 and not scope_ok(lu) and lh and SCHOOL_ANCHOR_RX.search(anchor or "")
                    and len(anchor or "") <= 60 and not NOT_SCHOOL_ANCHOR_RX.search(anchor or "")
                    and not _host_in(lh, GENERAL_HOSTS) and not _host_in(lh, NEWS_AGG)
                    and not lh.endswith((".gov", ".edu", ".mil")) and len(school_hosts) < 60):
                school_hosts.add(lh)
                stats["school_hosts_admitted"] += 1
            if depth + 1 <= MAX_DEPTH and scope_ok(lu) and not NOFOLLOW_RX.search(urlparse(lu).path + "?" + urlparse(lu).query):
                push(lu, depth + 1, anchor)
        yield i
    frontier_left = (len(frontier) - fifo_i) if ordering == "bfs" else len(frontier)
    return {"fetched": fetched, "fetched_keys": fetched_keys, "linked": linked, "stats": dict(stats),
            "truncated": truncated, "frontier_left": frontier_left, "exhausted": frontier_left == 0 and not truncated,
            "school_hosts": sorted(school_hosts), "emergent_first": emergent_first, "adopted": D.adopted}


def crawl_district(net: Net, D: District) -> dict:
    out = {"did": D.did, "start": D.start, "dhost": D.dhost, "source": D.source}
    if not D.start:
        out["no_start"] = True
        return out
    robots = {}

    def robots_for(sh):
        if sh not in robots:
            rb = get_robots(net, sh)
            if rb is not None and rb.get("crawl_delay"):
                net.host_delay[host_of(sh)] = min(float(rb["crawl_delay"]), 10.0)
            if rb is None:
                return None
            robots[sh] = rb
        return robots[sh]

    gens = {o: run_ordering(net, D, o, robots_for) for o in ORDERINGS}
    while gens:
        for o in list(gens):
            try:
                next(gens[o])
            except StopIteration as e:
                out[o] = e.value
                del gens[o]
    p = urlparse(D.start)
    start_sh = f"{p.scheme}://{p.netloc}"
    rb = robots.get(start_sh) or cread("robots", start_sh)
    fin = out["bfs"]["fetched"][0]["final_url"] if out["bfs"]["fetched"] else None
    if fin:
        fp = urlparse(fin)
        rb2 = robots.get(f"{fp.scheme}://{fp.netloc}") or cread("robots", f"{fp.scheme}://{fp.netloc}")
        if rb2 and rb2.get("sitemaps"):
            rb = rb2
    out["robots_start"] = {"mode": (rb or {}).get("mode"), "status": (rb or {}).get("status"),
                           "n_sitemaps": len((rb or {}).get("sitemaps") or [])}
    out["sitemap"] = get_sitemaps(net, D.did, rb, D.base_scope)
    out["robots_hosts"] = {k: v.get("mode") for k, v in robots.items()}
    return out


# ----------------------------- reference set -----------------------------
def load_reference():
    with session_scope() as s:
        bs = s.execute(text("SELECT district_id, grade_level, source_urls FROM bell_schedules")).fetchall()
    bands_written = defaultdict(set)
    written_urls = defaultdict(set)
    for did, band, urls in bs:
        bands_written[did].add(band)
        for u in (urls or []):
            written_urls[did].add(u)
    dids = sorted(bands_written)
    year = S.latest_nces_year()
    lea = S.lea_info(year)
    targets, districts, notes = [], {}, Counter()
    with gdb.session_scope() as g:
        dd = dict(g.execute(text("SELECT district_id, domain FROM discovered_domain")).fetchall())
        for did in dids:
            row = g.execute(text("SELECT approval_id, receipt_json FROM stage8_approval WHERE district_id=:d "
                                 "AND disposition='approved' ORDER BY approval_id DESC LIMIT 1"), {"d": did}).first()
            latest = g.execute(text("SELECT disposition FROM stage8_approval WHERE district_id=:d "
                                    "ORDER BY approval_id DESC LIMIT 1"), {"d": did}).scalar()
            info = lea.get(did, {})
            website = info.get("website", "")
            dom, src = resolve_scoping_domain(website, did, dd)
            if src == "nces":
                w = website.strip()
                start = w if "//" in w else "http://" + w
            elif src == "discovered":
                start = "http://" + dom
            else:
                start = ""
            districts[did] = {"did": did, "name": info.get("name", ""), "state": info.get("state", ""),
                              "website": website, "dhost": dom, "source": src, "start": start,
                              "bands": sorted(bands_written[did]), "latest_disposition": latest,
                              "approval_id": row[0] if row else None, "band_targets": defaultdict(set),
                              "band_nontarget": Counter(), "written_urls": written_urls[did]}
            if not row:
                notes["no approved receipt"] += 1
                continue
            rc = json.loads(row[1])
            per = defaultdict(lambda: {"bands": set(), "schools": set()})
            for band, bd in (rc.get("bands") or {}).items():
                if band not in bands_written[did]:
                    continue
                for sc in bd.get("schools", []):
                    if sc.get("excluded"):
                        continue
                    rk = sc.get("rec_key")
                    if not rk:
                        districts[did]["band_nontarget"]["human_added"] += 1
                        continue
                    per[rk]["bands"].add(band)
                    per[rk]["schools"].add(sc.get("school") or "")
                    per[rk]["evidence_url"] = (sc.get("evidence") or {}).get("url")
            for rk, v in per.items():
                rdid, hsh = rk.split(":", 1)
                r = g.execute(text("SELECT url, final_url, kind, is_emergent FROM record WHERE rec_key=:k"),
                              {"k": rk}).first()
                c = g.execute(text("SELECT url, final_url, source, found_on, final_host FROM capture "
                                   "WHERE district_id=:d AND hash=:h"), {"d": rdid, "h": hsh}).first()
                url = (r[0] if r else None) or (c[0] if c else None) or v.get("evidence_url")
                if url and BM.is_benchmark_url(url):
                    for b in v["bands"]:
                        districts[did]["band_nontarget"]["gt"] += 1
                    notes["gt:// school-sources excluded"] += 1
                    continue
                urls = {u for u in (r[0] if r else None, r[1] if r else None, c[0] if c else None,
                                    c[1] if c else None, v.get("evidence_url")) if u}
                t = {"did": did, "rec_key": rk, "url": url, "urls": sorted(urls),
                     "kind": (r[2] if r else None) or "unknown", "source": (c[2] if c else None) or "unknown",
                     "found_on": c[3] if c else None, "bands": sorted(v["bands"]),
                     "n_schools": len(v["schools"]), "host": host_of(url or "")}
                h = t["host"]
                if dom and (h == dom or h == "www." + dom):
                    t["host_class"] = "ccd-domain"
                elif dom and h.endswith("." + dom):
                    t["host_class"] = "ccd-subdomain"
                elif dom and gate_urls([url], dom)[0]["kept"]:
                    t["host_class"] = "cms-slug"
                else:
                    t["host_class"] = "other-host"
                targets.append(t)
                for b in v["bands"]:
                    districts[did]["band_targets"][b].add(rk)
    return districts, targets, notes, year


def search_load(dids):
    with gdb.session_scope() as g:
        rec = dict(g.execute(text("SELECT district_id, COUNT(*) FROM record WHERE url NOT LIKE 'gt://%' "
                                  "AND district_id = ANY(:d) GROUP BY 1"), {"d": list(dids)}).fetchall())
        cand = dict(g.execute(text("SELECT district_id, COUNT(*) FROM candidate WHERE district_id = ANY(:d) "
                                   "GROUP BY 1"), {"d": list(dids)}).fetchall())
        cap = dict(g.execute(text("SELECT district_id, COUNT(*) FROM capture WHERE source <> 'benchmark_gt' "
                                  "AND district_id = ANY(:d) GROUP BY 1"), {"d": list(dids)}).fetchall())
    return rec, cand, cap


# ----------------------------- liveness of unreached targets -----------------------------
def liveness(net: Net, t: dict, robots_cache: dict):
    rec = cread("liveness", t["rec_key"])
    if rec is not None:
        return rec
    if not net.live or not net.can_request("liveness"):
        return None
    u = t.get("url")
    h = host_of(u or "")
    if not u or not u.startswith("http"):
        return None
    if _host_in(h, ("google.com",)):
        out = {"checked": False, "why": "google host (not a school site) — not probed"}
        cwrite("liveness", t["rec_key"], out)
        return out
    if h in net.blocked:
        out = {"checked": False, "why": "host blocked"}
        cwrite("liveness", t["rec_key"], out)
        return out
    p = urlparse(u)
    sh = f"{p.scheme}://{p.netloc}"
    rb = robots_cache.get(sh) or get_robots(net, sh)
    if rb is not None and not robots_allows(rb, u):
        out = {"checked": False, "why": "robots disallows target"}
        cwrite("liveness", t["rec_key"], out)
        return out
    method = "HEAD" if t["kind"] in ("pdf", "image") or link_kind(u) in ("pdf", "image", "doc") else "GET"
    cur, status, hops = u, None, 0
    while hops <= 5:
        r = net.request(method, cur, phase="liveness")
        if r is None:
            return None
        status = r.get("status") if not r.get("error") else r["error"]
        loc = r["headers"].get("location")
        if isinstance(status, int) and status in (301, 302, 303, 307, 308) and loc:
            cur, hops = strip_fragment(urljoin(cur, loc)), hops + 1
            if host_of(cur) != h and not _host_in(host_of(cur), (h.replace("www.", ""),)):
                break
            continue
        if isinstance(status, int) and (status in BOT_BLOCK_STATUS or detect_challenge(r["headers"], re.sub(r"<[^>]+>", " ", r.get("body") or ""))):
            net.block(h, f"liveness: HTTP {status}")
        break
    out = {"checked": True, "method": method, "status": status, "final": cur}
    cwrite("liveness", t["rec_key"], out)
    return out


# ----------------------------- stats helpers -----------------------------
def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(c - h, 3), round(c + h, 3))


def rate(k, n):
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {k / n:.3f} [{lo}, {hi}]" if n else f"{k}/0 = n/a"


def reach_index(trace: dict, t: dict):
    """(index of the page at which the target became fetched-or-linked, depth, how) or None."""
    best = None
    for u in t["urls"]:
        for kk in keys_of(u):
            if kk in trace["fetched_keys"]:
                i, d = trace["fetched_keys"][kk]
                cand = (i, d, "fetched")
                best = cand if best is None or cand[0] < best[0] else best
            if kk in trace["linked"]:
                i, d, _a, _u = trace["linked"][kk]
                cand = (i, d, "linked")
                best = cand if best is None or cand[0] < best[0] else best
    return best


def _target_robots_blocked(t: dict) -> bool:
    u = t.get("url") or ""
    p = urlparse(u)
    if not p.scheme.startswith("http"):
        return False
    rb = cread("robots", f"{p.scheme}://{p.netloc}")
    return rb is not None and not robots_allows(rb, u)


def loose_reached(trace: dict, t: dict, k: int) -> bool:
    idx = trace.get("_loose")
    if idx is None:
        idx = {}
        for e in trace["fetched"]:
            for u in (e["url"], e["final_url"]):
                if u:
                    idx.setdefault(_normalize_url(u), e["i"])
        for _kk, (i, _d, _a, lu) in trace["linked"].items():
            lk_ = _normalize_url(lu)
            if i < idx.get(lk_, 10 ** 9):
                idx[lk_] = i
        trace["_loose"] = idx
    return any(idx.get(_normalize_url(u), 10 ** 9) < k for u in t["urls"])


# ----------------------------- main -----------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true", help="perform the polite crawl (fills the cache)")
    ap.add_argument("--only", nargs="*", help="restrict to these district ids (smoke test)")
    args = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    net = Net(live=args.fetch)
    districts, targets, notes, year = load_reference()
    if args.only:
        districts = {d: v for d, v in districts.items() if d in set(args.only)}
        targets = [t for t in targets if t["did"] in districts]
    by_d = defaultdict(list)
    for t in targets:
        by_d[t["did"]].append(t)

    print("=" * 100)
    print("CRAWL REACH — does a bounded no-JS crawl from the CCD URL reach the gate@8-approved sources?")
    print(f"mode={'FETCH' if args.fetch else 'CACHE-ONLY'}  cache={CACHE}  UA={USER_AGENT!r}")
    print(f"live lists: SCHED_KW={SCHED_KW}  CHALLENGE_MARKERS={len(CHALLENGE_MARKERS)}  NAV_KW={NAV_KW}")
    print(f"caps: {PAGE_CAP} pages/ordering, union {UNION_CAP}/district, depth<={MAX_DEPTH}, "
          f"{SCHOOL_HOST_CAP}/school host, {GLOBAL_REQ_CAP} crawl requests, {HARD_REQ_CAP} total")

    # ---------------- C1 ----------------
    print("\n" + "=" * 100 + "\nC1  REFERENCE SET (bell_schedules districts; latest approved gate@8 receipt)")
    n_d = len(districts)
    if not n_d:
        print(f"  {NOTHING}: bell_schedules holds no districts")
        return
    print(f"  districts in bell_schedules: {n_d}   CCD vintage for WEBSITE: {year}")
    print(f"  targets (distinct non-gt:// rec_keys behind written bands): {len(targets)}   notes: {dict(notes)}")
    tpd = [len(by_d[d]) for d in districts]
    print(f"  targets/district: median={st.median(tpd)} mean={st.mean(tpd):.1f} min={min(tpd)} max={max(tpd)}"
          f"   districts with 0 targets: {sum(1 for x in tpd if x == 0)}")
    for lab, key in (("kind", "kind"), ("host class", "host_class"), ("original discovery source", "source")):
        print(f"  by {lab}: {dict(Counter(t[key] for t in targets).most_common())}")
    print("  kind x source:", dict(Counter((t['kind'], t['source']) for t in targets).most_common()))
    print("  host class x source:", dict(Counter((t['host_class'], t['source']) for t in targets).most_common()))
    srcs = Counter(d["source"] or "NONE" for d in districts.values())
    print(f"  start-URL source (resolve_scoping_domain): {dict(srcs)}")
    for d in districts.values():
        if not d["start"]:
            print(f"    no usable start URL: {d['did']} {d['name']} (WEBSITE={d['website']!r})")
        elif d["source"] == "discovered":
            print(f"    start from CONFIRMED discovered_domain (CCD blank): {d['did']} {d['name']} -> {d['start']}")
    nontarget = Counter()
    for d in districts.values():
        nontarget.update(d["band_nontarget"])
    print(f"  school-sources not crawlable (excluded from targets): {dict(nontarget)}")
    # cross-check vs bell_schedules.source_urls
    miss = 0
    for did, d in districts.items():
        tk = set()
        for t in by_d[did]:
            for u in t["urls"]:
                tk |= keys_of(u)
        for u in d["written_urls"]:
            if not BM.is_benchmark_url(u) and not (keys_of(u) & tk):
                miss += 1
    print(f"  cross-check: bell_schedules.source_urls not matched by any target URL: {miss}")
    bands_no_target = [(did, b) for did, d in districts.items() for b in d["bands"] if not d["band_targets"].get(b)]
    print(f"  written bands with NO crawlable target (gt:// / human-added only): {len(bands_no_target)} {bands_no_target[:10]}")

    # ---------------- crawl / replay ----------------
    Ds = {did: District(did, d["name"], d["start"], d["dhost"], d["source"]) for did, d in districts.items()}
    t0 = time.time()
    results = {}
    with ThreadPoolExecutor(max_workers=WORKERS_LIVE if args.fetch else 1) as ex:
        futs = {did: ex.submit(crawl_district, net, D) for did, D in Ds.items()}
        for did, f in futs.items():
            results[did] = f.result()
    crawl_wall = time.time() - t0

    # liveness probes for targets unreached at the largest budget in BOTH orderings
    unreached_any = []
    for did, R in results.items():
        if R.get("no_start"):
            continue
        for t in by_d[did]:
            if all(reach_index(R[o], t) is None for o in ORDERINGS):
                unreached_any.append(t)
    live_res = {}
    robots_cache = {}
    if args.fetch:
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            fl = {t["rec_key"]: ex.submit(liveness, net, t, robots_cache) for t in unreached_any}
            for k, f in fl.items():
                live_res[k] = f.result()
    else:
        for t in unreached_any:
            live_res[t["rec_key"]] = cread("liveness", t["rec_key"])
    if args.fetch:
        prev = json.loads((CACHE / "run_meta.json").read_text()) if (CACHE / "run_meta.json").exists() else {}
        runs = prev.get("runs", []) + [{"requests": net.requests, "wall_s": round(time.time() - net.t0, 1),
                                         "only": args.only, "stopped": net.stopped}]
        meta = {"requests": net.requests, "requests_cumulative": sum(r["requests"] for r in runs), "runs": runs, "crawl_wall_s": round(crawl_wall, 1),
                "total_wall_s": round(time.time() - net.t0, 1), "stopped": net.stopped,
                "blocked": net.blocked, "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        (CACHE / "run_meta.json").write_text(json.dumps(meta, indent=1))
    meta = json.loads((CACHE / "run_meta.json").read_text()) if (CACHE / "run_meta.json").exists() else {}
    print(f"\n  crawl run meta (from the --fetch run): {json.dumps({k: v for k, v in meta.items() if k != 'blocked'})}")

    crawled = [did for did, R in results.items() if not R.get("no_start") and R["bfs"]["fetched"]]
    if not crawled:
        print(f"\n{NOTHING}: no district has any cached page — run with --fetch first")
        return

    # ---------------- C2 ----------------
    print("\n" + "=" * 100 + "\nC2  CRAWL HEALTH (per district)")
    print(f"  {'did':8} {'host':28} {'bfs':>4} {'pri':>4} {'uni':>4} {'home lnk/txt':>13} {'JS?':4} {'robots':10} "
          f"{'smap':>6} {'adopt/sch':>9} {'err':>4} {'blk':>4} {'rb-dis':>6}  trunc")
    js_suspect, blocked_d, smap_d, health = set(), set(), 0, Counter()
    for did in sorted(results):
        R = results[did]
        if R.get("no_start"):
            print(f"  {did:8} {'(no start URL)':28}")
            continue
        fb = R["bfs"]["fetched"]
        home = fb[0] if fb else None
        hl = (home or {}).get("n_anchors", 0)
        ht = (home or {}).get("text_len", 0)
        js = (bool(home) and not home.get("error") and 200 <= (home.get("status") or 0) < 300
              and not home.get("challenge") and home.get("kind") == "html" and (hl < 10 or ht < 300))
        if js:
            js_suspect.add(did)
        blk = sorted({h for h, v in net.blocked.items()
                      if any(host_of(e["url"]) == h or host_of(e["final_url"] or "") == h
                             for o in ORDERINGS for e in R[o]["fetched"])}
                     | ({host_of(R["start"])} & set(net.blocked)))
        if blk:
            blocked_d.add(did)
        union = len({e["url"] for o in ORDERINGS for e in R[o]["fetched"]})
        sm = R["sitemap"]
        if sm.get("urls"):
            smap_d += 1
        errs = sum(R[o]["stats"].get("errors", 0) for o in ("bfs",))
        rbd = max(R[o]["stats"].get("robots_disallowed", 0) for o in ORDERINGS)
        tr = "; ".join(f"{o}:{R[o]['truncated']}" for o in ORDERINGS if R[o]["truncated"])
        health["pages_bfs"] += len(fb)
        health["pages_pri"] += len(R["priority"]["fetched"])
        health["pages_union"] += union
        print(f"  {did:8} {host_of(R['start'])[:28]:28} {len(fb):>4} {len(R['priority']['fetched']):>4} {union:>4} "
              f"{hl:>5}/{ht:<7} {'JS' if js else '':4} {str(R['robots_start']['mode'])[:10]:10} "
              f"{len(sm.get('urls') or []):>6} {('A' if R['bfs']['adopted'] else '-')}/{len(R['bfs']['school_hosts']):<7} "
              f"{errs:>4} {len(blk):>4} {rbd:>6}  {tr}{' BLOCKED:' + ','.join(blk) if blk else ''}"
              f"{' (home ' + str(home.get('status')) + ')' if home and (home.get('status') or 0) >= 400 else ''}"
              f"{' (home err ' + str(home.get('error')) + ')' if home and home.get('error') else ''}")
    print(f"  totals: {dict(health)}  districts crawled: {len(crawled)}  JS-suspect home pages: {len(js_suspect)} "
          f"{sorted(js_suspect)}  districts touching a blocked host: {len(blocked_d)}  "
          f"with advertised+fetched sitemap URLs: {smap_d}")
    print(f"  blocked hosts (all): {meta.get('blocked') or net.blocked}")
    off = Counter()
    for did in crawled:
        D = Ds[did]
        for u in {e["url"] for o in ORDERINGS for e in results[did][o]["fetched"]}:
            if not D.base_scope(u):
                off[host_of(u)] += 1
    print(f"  pages (in the replayed walks) on hosts OUTSIDE the Stage-2 gate scope (admitted school sites / "
          f"start-redirect): {sum(off.values())} on {len(off)} hosts: {dict(off.most_common(40))}")
    ch_home = sorted(did for did in crawled if "not in production" in str(results[did]['bfs']['fetched'][0].get('challenge') or ''))
    print(f"  home page = 'Client Challenge' interstitial (measurement-local rule; production markers MISS it): "
          f"{len(ch_home)} {ch_home}")

    # ---------------- C3 ----------------
    print("\n" + "=" * 100 + "\nC3  REACH (fetched-or-linked; strict key + Drive-ID equivalence)")
    eligible = [d for d in districts if by_d[d]]
    for o in ORDERINGS:
        print(f"\n  ordering = {o.upper()}")
        print(f"  {'budget':>6} | {'targets reached':28} | {'loose(host+path)':16} | {'dist >=1 (n=' + str(len(districts)) + ')':30} | "
              f"{'dist all targets':30} | {'dist all bands':30} | trunc<budget")
        for k in BUDGETS:
            tr_n = sum(1 for d in districts if not results[d].get("no_start")
                       and not results[d][o]["exhausted"] and len(results[d][o]["fetched"]) < k)
            hit_t = 0
            loose_t = 0
            d1 = dall = dbands = 0
            for did in districts:
                R = results[did]
                ts = by_d[did]
                if R.get("no_start"):
                    continue
                got = {t["rec_key"]: (lambda ri: ri is not None and ri[0] < k)(reach_index(R[o], t)) for t in ts}
                hit_t += sum(got.values())
                loose_t += sum(1 for t in ts if loose_reached(R[o], t, k))
                if ts and any(got.values()):
                    d1 += 1
                if ts and all(got.values()):
                    dall += 1
                bt = districts[did]["band_targets"]
                if bt and all(any(got.get(rk) for rk in bt[b]) for b in districts[did]["bands"] if bt.get(b)):
                    dbands += 1
            n = len(districts)
            print(f"  {k:>6} | {rate(hit_t, len(targets)):28} | {loose_t:>4}/{len(targets):<11} | {rate(d1, n):30} | "
                  f"{rate(dall, n):30} | {rate(dbands, n):30} | {tr_n}")
        depths = Counter()
        hows = Counter()
        for did in districts:
            if results[did].get("no_start"):
                continue
            for t in by_d[did]:
                ri = reach_index(results[did][o], t)
                if ri is not None:
                    depths[ri[1]] += 1
                    hows[ri[2]] += 1
        print(f"  click depth of reached targets (@{PAGE_CAP}): {dict(sorted(depths.items()))}   how: {dict(hows)}")
        bykind = defaultdict(lambda: [0, 0])
        for did in districts:
            for t in by_d[did]:
                R = results[did]
                ok = (not R.get("no_start")) and reach_index(R[o], t) is not None
                for key in (("kind", t["kind"]), ("host", t["host_class"]), ("src", t["source"])):
                    bykind[key][0] += ok
                    bykind[key][1] += 1
        print("  reach @150 by stratum: " + "  ".join(f"{a}={b}:{v[0]}/{v[1]}" for (a, b), v in sorted(bykind.items())))
    print(f"\n  denominators: rates are over ALL {len(districts)} reference districts (no-start = not reached); "
          f"{len(eligible)} have >=1 crawlable target. n is small — read the Wilson intervals, not the points.")
    # sitemap side-channel
    sm_hit = sum(1 for t in targets if not results[t["did"]].get("no_start")
                 and any(kk in {k2 for su in results[t["did"]]["sitemap"].get("urls", []) for k2 in keys_of(su)}
                         for u in t["urls"] for kk in keys_of(u)))
    either = sum(1 for t in targets if not results[t["did"]].get("no_start") and (
        reach_index(results[t["did"]]["priority"], t) is not None or reach_index(results[t["did"]]["bfs"], t) is not None
        or any(kk in {k2 for su in results[t["did"]]["sitemap"].get("urls", []) for k2 in keys_of(su)}
               for u in t["urls"] for kk in keys_of(u))))
    print(f"  sitemap-listed targets: {sm_hit}/{len(targets)}   reached by BFS@150 OR PRIORITY@150 OR sitemap: {either}/{len(targets)}")
    per_d = []
    for did in sorted(districts):
        R = results[did]
        ts = by_d[did]
        if R.get("no_start"):
            per_d.append(f"{did}:NOSTART(0/{len(ts)})")
            continue
        b = sum(1 for t in ts if reach_index(R["bfs"], t) is not None)
        p = sum(1 for t in ts if reach_index(R["priority"], t) is not None)
        per_d.append(f"{did}:{b}/{p}/{len(ts)}")
    print("  per district @150 (bfs/priority/targets): " + " ".join(per_d))

    # ---------------- C4 ----------------
    print("\n" + "=" * 100 + "\nC4  WHY UNREACHED (PRIORITY @150; precedence top-down)")
    cats = Counter()
    examples = defaultdict(list)
    for did in sorted(districts):
        R = results[did]
        for t in by_d[did]:
            if not R.get("no_start") and reach_index(R["priority"], t) is not None:
                continue
            if R.get("no_start"):
                c = "no start URL (blank CCD WEBSITE)"
            else:
                tr = R["priority"]
                th = host_of(t["url"] or "")
                lv = live_res.get(t["rec_key"])
                crawled_hosts = {host_of(e["final_url"] or e["url"]) for o in ORDERINGS for e in R[o]["fetched"]}
                linked_hosts = {host_of(v[3]) for o in ORDERINGS for v in R[o]["linked"].values()}
                home = R["bfs"]["fetched"][0] if R["bfs"]["fetched"] else {}
                if "not in production" in str(home.get("challenge") or ""):
                    c = "bot-challenge interstitial on home page ('Client Challenge'; NOT in production CHALLENGE_MARKERS)"
                elif th in net.blocked or home.get("challenge") or (host_of(R["start"]) in net.blocked):
                    c = "blocked host (WAF one-attempt)"
                elif not R["bfs"]["fetched"] and R["bfs"]["stats"].get("robots_disallowed"):
                    c = "robots disallows the start page (crawl fetched 0 pages)"
                elif _target_robots_blocked(t):
                    c = "robots (target URL disallowed by its host's robots.txt)"
                elif lv and lv.get("checked") and (not isinstance(lv.get("status"), int) or lv["status"] >= 400):
                    c = f"target now dead ({lv.get('status')})"
                elif did in js_suspect:
                    c = "JS-rendered navigation (home page near-empty to a no-JS fetch)"
                elif th not in crawled_hosts and th not in linked_hosts and not R["bfs"]["adopted"] == th:
                    c = "target on a host the crawl never fetched or saw linked"
                elif not tr["exhausted"]:
                    c = "beyond budget (frontier not exhausted)"
                else:
                    c = "not linked within depth 3 (frontier exhausted)"
            cats[c] += 1
            if len(examples[c]) < 4:
                examples[c].append(f"{did} {t['kind']}/{t['source']} {(t['url'] or '')[:110]}")
    tot = sum(cats.values())
    if not tot:
        print(f"  {NOTHING}: every target reached")
    for c, n in cats.most_common():
        print(f"  {n:4}  {c}")
        for e in examples[c]:
            print(f"          e.g. {e}")
    lv_sum = Counter()
    for k, v in live_res.items():
        if v is None:
            lv_sum["not probed (cap/cache)"] += 1
        elif not v.get("checked"):
            lv_sum[v.get("why")] += 1
        else:
            s_ = v.get("status")
            lv_sum["alive (2xx/3xx)" if isinstance(s_, int) and s_ < 400 else f"dead/err {s_}"] += 1
    print(f"  liveness probes of targets unreached by BOTH orderings ({len(unreached_any)}): {dict(lv_sum)}")

    # ---------------- C5 ----------------
    print("\n" + "=" * 100 + "\nC5  CANDIDATE LOAD (emergent-lexicon URLs a pipeline would capture+screen) vs SEARCH")
    rec_n, cand_n, cap_n = search_load(list(districts))
    s_rec = sum(rec_n.get(d, 0) for d in crawled)
    s_cand = sum(cand_n.get(d, 0) for d in crawled)
    print(f"  search-led, same {len(crawled)} crawled districts: record rows (non-gt) = {s_rec} "
          f"(median/district {st.median([rec_n.get(d, 0) for d in crawled])}), candidate rows = {s_cand}, "
          f"capture rows (non-benchmark) = {sum(cap_n.get(d, 0) for d in crawled)}")
    for o in ORDERINGS:
        row = []
        for k in BUDGETS:
            per = [sum(1 for _kk, i in results[d][o]["emergent_first"].items() if i < k) for d in crawled]
            row.append(f"@{k}: total={sum(per)} median/district={st.median(per)} max={max(per)}")
        print(f"  {o.upper():8} " + " | ".join(row))
    print("  (lexicon = SCHED_KW substring of anchor text + href, exactly the emergent rule; distinct strict URL keys"
          " seen as links on the first k pages. Production caps emergent at 25/district per capture run.)")

    # ---------------- C6 ----------------
    print("\n" + "=" * 100 + "\nC6  FAIRNESS CAVEAT")
    print("  Every reference district is one search-led discovery already SUCCEEDED on, and every target is a\n"
          "  document search (or the one-hop emergent follow of a search hit) found. This measures whether a crawl\n"
          "  can REPLACE search on search's own successes; it cannot credit the crawl for documents or districts\n"
          "  search missed, and selection favours search-findable sites. Captures date from mid-2026: pages may have\n"
          "  moved since (C4 separates 'target now dead' via a liveness probe). No-JS fetch: JS-built navigation is\n"
          "  invisible here (Stage 3 renders with Chromium); C2's JS-suspect flag marks where this crawl is blind.")


if __name__ == "__main__":
    sys.exit(main())
