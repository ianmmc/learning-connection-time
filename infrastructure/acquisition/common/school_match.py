"""Shared school-name normalization — the identity key for matching a school across sources (REQ-117).

A school's match key is its name with punctuation and level/type words stripped, so `Brick Mill
ES/ECC` and `brick mill esecc` collide. Stage 8 consensus uses it to group a school across models;
the Stage 7 GT validator uses it to match our extracted school to the hand-verified one; Stage 5's
topology denominator counts roster schools through it. They MUST use the SAME function or matching
silently drifts — hence one home in `common`. Pure.

IDEMPOTENT BY DESIGN: norm_school(norm_school(x)) == norm_school(x). Stage 7 persists this key into
school_fact.school, so consumers that compare persisted keys across code versions (merge_fact_runs,
the #237 detector) re-normalize through the CURRENT function at read time — idempotence is what makes
that self-healing instead of a double-strip corruption. (Review of PR #247: a stopword-list change
would otherwise fragment the cross-run merge key with no backfill path.)
"""
import functools
import re
import unicodedata
from urllib.parse import urlsplit

from infrastructure.acquisition.common.discover import _host_matches

# LEVEL/TYPE words — safe to strip ANYWHERE in the name: they never carry the distinguishing part of
# a school's identity ("Marion High School" == "Marion"). Includes the ES/MS/HS abbreviations real
# district sites use interchangeably with the full words ("Lincoln HS" == "Lincoln High School" —
# PR #247 review: the unabbreviated-only list made the same school two keys, a false-positive
# contamination flag in the #237 detector).
_GENERIC = re.compile(
    r"\b(elementary|middle|high|intermediate|school|schools|jr|junior|senior|academy|the|of|at"
    r"|es|ms|hs|and|sr|jrsr)\b")
# 'and' added 2026-08-15 (#693): '&' was already punctuation-dropped by _base, so the SAME
# conjunction normalized two ways by typography — 'Science & Health' == 'science health' but
# 'Science and Health' != it, the exact Cleveland false-split. Measured safe: 0 collisions across
# all 83 corpus districts' rosters (findings report §9); persisted keys self-heal by re-normalizing
# through the CURRENT function (module docstring).
# 'sr'/'jrsr' added 2026-08-16 (#787, same asymmetry class): _base DELETES '/' (that deletion is
# load-bearing — the documented 'Brick Mill ES/ECC' == 'brick mill esecc' collision rides on it),
# so 'X Jr/Sr High' fuses to 'x jrsr' while 'X Jr Sr High' word-splits to 'x sr' ('jr' was a
# stopword, 'sr' was not) — one school, two keys. Both fused and split forms are now stopworded.
# Measured safe: 0 sr/jrsr collisions across the same 83 rosters.

# DISTRICT-TYPE qualifiers (#236) — stripped ONLY as a TRAILING run that ENDS IN A HARD DISTRICT
# MARKER (district / ISD / USD / … / SD), never mid-name and never bare. The #236 double-counts are a
# district qualifier APPENDED to a school's name ("Union Hill ISD", "Elmbrook District"); but
# 'unified'/'consolidated'/'independent' are also ordinary words inside real schools' proper names
# ("Meridian Consolidated School" is a different school than "Meridian School" — PR #247 review: the
# anywhere-strip merged them, so bare qualifiers now stay: "Lincoln Unified" keeps 'unified' unless a
# marker follows). community/county are allowed INSIDE a marker-terminated run ("Franklin Community
# School District") but never stripped bare (they distinguish schools: "Franklin County High" !=
# "Franklin High").
_DISTRICT_QUALIFIERS = ("unified", "consolidated", "independent", "community", "county")
_DISTRICT_QUALIFIER_ALT = "|".join(_DISTRICT_QUALIFIERS)
_DISTRICT_TAIL = re.compile(
    rf"(?:^|\s)(?:(?:{_DISTRICT_QUALIFIER_ALT})\s+)*(?:schools?\s+)?"
    r"(?:district|isd|usd|cisd|cusd|ccsd|ufsd|csd|psd|sd)$")
_PUBLIC_QUALIFIERS = re.compile(rf"(?:^|\s)(?:{_DISTRICT_QUALIFIER_ALT})$")
_CONNECTORS = frozenset({"the", "of", "at", "and"})

# NCES SCH_NAME abbreviation TAILS (#499 PR-A, REQ-144) — the CCD directory abbreviates level/type
# words the full-word list above never sees ("Liberty Bell El Sch", "Southern Lehigh SHS"), so a
# roster slot and its extracted fact ("liberty bell") could never share a key. Stripped ONLY as a
# TRAILING run: "El" is also the Spanish article ("El Camino High" must keep it mid-name; a
# trailing "Roosevelt El" is safely the abbreviation). Fixed-point loop below handles cascades.
_NCES_TAIL = re.compile(r"(?:^|\s)(?:(?:el|elem|sch|schs|shs|jshs|jhs|ihs)\s*)+$")


def _base(name) -> str:
    """Lowercase, transliterate accents (NFKD: José -> jose, not the mangled 'jos'), turn hyphens/
    dashes into SPACES (so 'Lincoln-Unified' word-splits like 'Lincoln Unified' — deleting the hyphen
    fused the tokens and hid the suffix from the word-boundary strip), drop other punctuation,
    collapse whitespace."""
    s = unicodedata.normalize("NFKD", str(name).lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[-‐-―]", " ", s)
    s = re.sub(r"[^a-z0-9 ]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_school_strict(name) -> str:
    """The stripped key, with NO empty-key fallback: a name that is ALL type/qualifier words returns
    "" (falsy). This is the JUNK FILTER form — the #237 detector drops roster entries that strict-
    normalize to nothing (a scraped 'School District' header is not a school), which the fallback in
    norm_school would smuggle through as a matchable key. Strips to a FIXED POINT (a generic word's
    removal can expose a new marker tail, e.g. "Lincoln ISD Academy" → "lincoln isd" → "lincoln") —
    the loop is what makes the key idempotent."""
    if not name:
        return ""
    s = _base(name)
    while True:
        t = re.sub(r"\s+", " ", _GENERIC.sub("", _DISTRICT_TAIL.sub("", _NCES_TAIL.sub("", s)))).strip()
        if t == s:
            return t
        s = t


def norm_school(name) -> str:
    """The match key. Empty-key guard (#236): a name that is ALL stopwords (e.g. "The School
    District") would strip to "" and merge every all-type name into one bucket — fall back to the
    punctuation-normalized (un-stripped) form so those stay distinct. Use norm_school_strict when
    you want the falsy "" to FILTER such names instead."""
    if not name:
        return ""
    stripped = norm_school_strict(name)
    return stripped or _base(name)


def norm_document(text_: str) -> str:
    """Put a DOCUMENT into the same character space as a `norm_school` key: lowercase, accents
    folded, hyphens→spaces, other punctuation dropped, whitespace collapsed (#826).

    Deliberately applies `_base` only — never the generic-word stripping. A roster key is stripped
    ('memphis central'); the document must keep its type words so that key is still findable inside
    "Memphis Central High School". Stripping both sides would delete the very words that make the
    substring test meaningful.

    Why this exists: roster keys were already normalized (they go through `norm_school`) but were
    searched for inside RAW lowercased text, so a key like 'st marys' could never match "St. Mary's".
    The defect was the ASYMMETRY, not a missing normalization."""
    return _base(text_ or "")


def _public_district_stems(district_name) -> set:
    """District-name stems for '<Name> [qualifier] Public Schools' districts (#1426).

    Checks the punctuation/case-normalized terminal tokens of `district_name` for literal
    'public schools' BEFORE any school-type or district-marker stripping, so non-'Public Schools'
    forms (e.g. 'Bangor Public School District', 'Bangor Public School', 'Bangor Public') return
    an empty set and stay byte-identical to pre-#1426 behavior. Returns every stem formed by
    stripping trailing 'public schools' and, progressively, trailing `_DISTRICT_QUALIFIERS`."""
    if not district_name:
        return set()
    toks = _base(re.sub(r"\s+", " ", str(district_name))).split()
    if len(toks) < 3 or toks[-2:] != ["public", "schools"]:
        return set()
    stem = norm_school(" ".join(toks[:-2]))
    stems = set()
    while stem:
        stems.add(stem)
        shorter = _PUBLIC_QUALIFIERS.sub("", stem).strip()
        if shorter == stem:
            break
        stem = shorter
    return stems


def _has_token_span(haystack: list, needle: list) -> bool:
    n = len(needle)
    return bool(n) and any(haystack[i:i + n] == needle for i in range(len(haystack) - n + 1))


def _qualify_stem_phrase(raw_name: str, stem: str, dtoks: list, other_keys: set | None = None) -> str:
    """Build a multi-word qualifying phrase from `raw_name` when its key equals a '<Name> Public
    Schools' district stem (#1426, #1312): 'Bangor High' counts, a bare 'Bangor' does not.
    Returns "" when `raw_name` has no non-colliding second word."""
    toks = _base(raw_name).split()
    stoks = stem.split()
    n = len(stoks)
    blocked = other_keys or set()

    def _collides(cand: list) -> bool:
        return (bool(dtoks) and _has_token_span(dtoks, cand)) or (" ".join(cand) in blocked)

    idx = next((i for i in range(len(toks) - n + 1) if toks[i:i + n] == stoks), None)
    cand_toks = None
    if idx is not None:
        r = idx + n
        while r < len(toks):
            while r < len(toks) and toks[r] in _CONNECTORS:
                r += 1
            if r >= len(toks):
                break
            cand = toks[idx:r + 1]
            if not _collides(cand):
                cand_toks = cand
                break
            r += 1
        if cand_toks is None:
            l = idx - 1
            while l >= 0:
                while l >= 0 and toks[l] in _CONNECTORS:
                    l -= 1
                if l < 0:
                    break
                cand = toks[l:idx + n]
                if not _collides(cand):
                    cand_toks = cand
                    break
                l -= 1
    elif len(toks) > n and not _collides(toks):
        cand_toks = toks
    if not cand_toks:
        return ""
    return " ".join(cand_toks)


def roster_stem_qualifiers(school_names, district_name=None, min_len: int = 4) -> dict:
    """For '<Name> [qualifier] Public Schools' districts (#1426, #1312), map each affected
    district-stem roster key to the sorted tuple of qualifying multi-word phrases built from the
    matching school names. Returns {} for all other districts.

    Keeping the canonical key in `roster_match_keys` and qualifying only at hit time preserves
    voting denominators, Stage 7 identity resolution, and measurement joins. An affected stem whose
    school name(s) offer no qualifying second word maps to `()`, preventing bare-stem hits without
    dropping the key or altering coverage basis."""
    pub_stems = _public_district_stems(district_name)
    if not pub_stems:
        return {}
    dkey = norm_school(district_name)
    dtoks = _base(re.sub(r"\s+", " ", str(district_name))).split()
    all_keys = set(roster_match_keys(school_names, district_name, min_len))
    by_key: dict[str, set[str]] = {}
    for nm in school_names or []:
        k = norm_school(nm)
        if len(k) < min_len or (dkey and k == dkey) or k not in pub_stems:
            continue
        phrases = by_key.setdefault(k, set())
        phrase = _qualify_stem_phrase(nm, k, dtoks, all_keys - {k})
        if phrase:
            phrases.add(phrase)
    return {k: tuple(sorted(phrases)) for k, phrases in sorted(by_key.items())}


def roster_key_hits(text_: str, keys, qualifiers: dict | None = None, *, segments=None) -> list:
    """Which keys in `keys` match `text_` under Stage 5's `roster_school_names_hit` rule
    (#826, #1426) — the ONE matching function shared by `compute_signals` and measurement scripts.

    Ordinary keys keep the historical substring test on `norm_document(text_)` (#1290/#1291).
    Keys in `qualifiers` (district-name stems in '<Name> Public Schools' districts) require a
    whole-token, whitespace-tolerant match on at least one qualifying phrase within a single
    text segment (`segments` when provided, else `(text_,)`), so a file boundary cannot supply
    the second word. Each key counts at most once regardless of how many phrases or segments
    match."""
    if not keys:
        return []
    basis = norm_document(text_)
    if not qualifiers:
        return [k for k in keys if k and k in basis]
    cov_docs = None
    hits = []
    for k in keys:
        if not k:
            continue
        if k in qualifiers:
            phrases = qualifiers[k]
            if phrases:
                if cov_docs is None:
                    seg_texts = (text_,) if segments is None else segments
                    cov_docs = [coverage_document(s) for s in seg_texts if s]
                pat = _coverage_pattern(tuple(phrases))
                if any(pat.search(doc) for doc in cov_docs):
                    hits.append(k)
        elif k in basis:
            hits.append(k)
    return hits


def roster_match_keys(school_names, district_name=None, min_len: int = 4) -> list:
    """The roster keys a document is scanned for (#826) — the ONE construction, so the ingest and
    any measurement script cannot drift.

    Two filters, both about keys that cannot carry evidence:
      * `min_len` — short stems over-match ("Marion High"/"Marion Middle" both → 'marion').
      * the DISTRICT-NAME COLLISION — a roster entry normalizing to the district's own normalized
        name is dropped. Level-stripping collapses "Springfield Elementary School" and "Springfield
        School District" onto the same key, so every mention of the DISTRICT would score as a school
        hit. Measured 2026-08-18: 53 of 114 corpus districts have such an entry, and 309 records had
        it as their ONLY hit — a pure false positive.

    The drop is honest rather than lossy: where the collision exists, the district name and the
    school name are the same string, so no evidence could distinguish "the page names this school"
    from "the page names the district". Reporting a hit there is false confidence, not information.
    For a single-school district whose one school shares the district name this zeroes the signal —
    correctly: both consumers threshold at >= 2 (hub) / >= 3 (homepage), so such a district could
    never reach either regardless, and a count it cannot act on is better absent than wrong."""
    dkey = norm_school(district_name) if district_name else ""
    out = set()
    for nm in school_names or []:
        k = norm_school(nm)
        if len(k) >= min_len and not (dkey and k == dkey):
            out.add(k)
    return sorted(out)


# ---------------------------------------------------------------------------------------------
# Roster-anchored identity resolution (#693/#721) — measured design in
# docs/technical-notes/learning-loop-reports/2026-08-15-693-721-roster-anchored-identity.md.
#
# norm_school above is deliberately UNTOUCHED: it is the persisted key (REQ-117) and the 2026-08-15
# measurement showed stopword widening reaches 4 pairs corpus-wide while the roster reaches 323+.
# Resolution layers ON TOP, at the consensus boundary, and is band-scoped — the band in the
# grouping key is the only thing separating the 35 level-collapse districts (APOPKA ELEMENTARY /
# MIDDLE / HIGH all norm to 'apopka'), so every rule below matches within the claimed band FIRST
# and falls to cross-band only when the claimed band has no candidate (that fall-through is what
# detects #721's multiband campuses and wrong-band claims).
# ---------------------------------------------------------------------------------------------

# Grade-span tokens glued onto extracted names ('kinston k12') — these never distinguish two
# schools within one band, unlike bare numbers ("PS 121" vs "PS 122"), so ONLY these exact shapes
# are stripped, never digit tokens generally. DIGITS ARE REQUIRED on the k-forms: bare 'prek'/'pk'
# is an excluded-GRADE marker, not a span — 'bucks hill prek' is plausibly a preschool program
# whose schedule must NOT fuse into Bucks Hill Elementary; it stays unmatched so the rung-4
# exclusion screen adjudicates it (2026-08-15 corpus validation). jr/sr moved to _GENERIC (#787):
# norm_school strips them before the resolver ever sees a key, so a span-alternative here was dead.
_GRADE_SPAN = re.compile(r"\b(?:pre|p)?k\s*\d{1,2}\b"
                         r"|\b\d{1,2}\s*(?:th)?\s+grades?\b")


def _strip_grade_span(nkey: str) -> str:
    return re.sub(r"\s+", " ", _GRADE_SPAN.sub(" ", nkey)).strip()


def _acronyms(raw_name: str) -> set:
    """Acronym forms of a roster school's FULL name — computed on the un-stripped base because the
    level words carry the acronym's tail ('Essex Middle School' -> 'ems'; the stripped form loses
    it, a 5x undercount in the 2026-08-15 measurement). Two variants: the whole name, and the name
    minus trailing 'school(s)' ('Albert D. Lawton School' -> 'adls' AND 'adl')."""
    toks = _base(raw_name).split()
    out = set()
    for cut in (toks, toks[:-1] if toks and toks[-1] in ("school", "schools") else None):
        if cut and len(cut) > 1:
            out.add("".join(t[0] for t in cut))
    return out


def corroborating_school_slug(url, raw_names):
    """#776: only a school branch or dedicated subdomain can corroborate a name-in-lieu."""
    try:
        parsed = urlsplit(url or "")
        host = (parsed.hostname or "").rstrip(".")
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not host:
        return None
    labels = host.split(".")
    assets = ("thrillshare.com", "cloudfront.net", "amazonaws.com", "5il.co", "edl.io", "apptegy.net")
    if (set(re.split(r"[.-]", host)) & {"cdn", "assets", "files"}
            or any(_host_matches(host, suffix) for suffix in assets)):
        return None
    branch = re.match(r"^/o/([^/]+)", parsed.path)
    if branch:
        slug = branch[1]
    # Without a public suffix list, don't infer subdomains under k12.<state>.us.
    elif len(labels) >= 3 and labels[0] != "www" and not (labels[-3] == "k12" and labels[-1] == "us"):
        slug = labels[0]
    else:
        return None
    key = norm_school_strict(slug).replace(" ", "")
    if key and any(key == norm_school_strict(name).replace(" ", "")
                   or slug.lower() in _acronyms(name) for name in raw_names):
        return slug
    return None


def resolve_school_identity(name, band, roster_recs):
    """Resolve an extracted school name to a roster identity. Pure.

    roster_recs: {band: [{"name": raw roster name, "school_id": NCESSCH}, ...]} — the Stage-1 slot
    spine with ids (a superset of #707's names-only roster_by_band; both ride the same context).

    Returns (key, info):
      key  — the normalized identity to group on: the ROSTER school's norm key when uniquely
             resolved (so variant spellings collide), else norm_school(name) unchanged.
      info — None when the roster offers nothing (unmatched: caller applies the #693 rung-4/5
             screen + name-in-lieu policy), else a dict:
               {"rule": exact|grade_span|leading_initial|acronym|token_set|token_subset,
                "school_id": ..., "roster_school": raw name,
                "rostered_bands": [bands this school_id appears in]}         — resolved, or
               {"rule": "ambiguous", "candidates": [raw names]}              — 2+ roster schools
                match: the split MUST be kept (#681's false-agreement defect otherwise; §7 of the
                findings report). stem_collision marks a shared same-band by_norm entry,
                not a short name matching several distinct stems.

    The judge cannot mint an identity (the #707 rule): this changes GROUPING only — consensus
    thresholds are untouched by the caller's contract."""
    nkey = norm_school(name)
    if not nkey or not roster_recs:
        return nkey, None
    # #777: a strict-DEGENERATE key ('hs', 'the schools' — all type/referent words) must never
    # resolve: 'HS' is a band label, not a name, and an acronym coincidence ('Hill School' -> hs)
    # would mint a specific school_id from an unspecific extraction, bypassing the #245 guard and
    # #707's roster_unique/band_referent machinery, which own exactly this class.
    if not norm_school_strict(name):
        return nkey, None

    # Index the roster once per call: per-band and cross-band views, each key -> {school_id}.
    # #786: an id-LESS roster entry (blank NCESSCH — newly-opened/closing CCD rows) indexes under
    # a name-based sentinel: it still COUNTS as a candidate for "is this name unique" (dropping it
    # turned a real 2-candidate ambiguity into a false-confident match), but a sentinel can never
    # be the resolved winner — no identity without an id.
    def _sid_of(r):
        return r.get("school_id") or f"_noid:{norm_school(r.get('name'))}"

    def _index(recs):
        by_norm, by_acr, toks = {}, {}, []
        for r in recs:
            rk = norm_school(r.get("name"))
            if not rk:
                continue
            sid = _sid_of(r)
            by_norm.setdefault(rk, set()).add(sid)
            # #1349: a grade-span-only name ('K-8 School') strips to ''; never index the empty key.
            rk_stripped = _strip_grade_span(rk)
            if rk_stripped:
                by_norm.setdefault(rk_stripped, set()).add(sid)
            for a in _acronyms(r.get("name")):
                by_acr.setdefault(a, set()).add(sid)
            toks.append((frozenset(rk.split()), sid))
        return by_norm, by_acr, toks

    id_meta = {}                     # sid (real or sentinel) -> (raw name, [bands])
    for b, recs in roster_recs.items():
        for r in recs or []:
            raw = r.get("name")
            if not norm_school(raw):
                continue
            meta = id_meta.setdefault(_sid_of(r), (raw, []))
            if b not in meta[1]:
                meta[1].append(b)

    def _try(recs):
        """Run the FORMS x RULES ladder against one roster view; return (rule, {school_id}, by_stem) or
        None. Forms are cheap artifact-corrections of the extracted key (grade-span token,
        leading single-letter); each form gets the full rule ladder — 'x hannah gibbons' needs
        leading-initial THEN token-subset to reach 'Hannah Gibbons-Nottingham' (2026-08-15
        corpus validation). A form is only safe because a REAL distinguishing token exact-matches
        at the unmodified form first and never falls through."""
        by_norm, by_acr, toks = _index(recs)
        stripped = _strip_grade_span(nkey)
        words = nkey.split()
        no_initial = " ".join(words[1:]) if len(words) > 1 and len(words[0]) == 1 else None
        forms = [("", nkey)]
        # #1349: never match a grade-span-only name whose stripped form is empty.
        if stripped and stripped != nkey:
            forms.append(("grade_span", stripped))
        if no_initial:
            forms.append(("leading_initial", no_initial))
        for form_name, form in forms:
            ktoks = frozenset(form.split())
            for rule, hits in (
                    ("exact", by_norm.get(form)),
                    ("acronym", by_acr.get(form.replace(" ", ""))),
                    ("token_set", {sid for rt, sid in toks if rt == ktoks} or None),
                    # key ⊂ roster tokens ('lincoln west science health' ⊂ roster). The REVERSE
                    # direction (roster ⊂ key) is deliberately absent: measured value-negative —
                    # it minted 'regular day bell schedule' -> Bell Middle (findings report §3).
                    ("token_subset", {sid for rt, sid in toks if ktoks and ktoks < rt} or None)):
                # #790: the leading_initial form composes with NEAR-EXACT rules only (exact /
                # token_set). Initial-strip + subset was one guess stacked on another: against a
                # stale roster missing the true 'J Edgar Hoover', 'j edgar hoover' confidently
                # bound to an unrelated 'Edgar Hoover Annex'. Costs the one corpus case that
                # needed the composite (x-hannah, Cleveland) — it now lands roster_unmatched,
                # which is safe, visible, and still counted (findings report §9 review round).
                if form_name == "leading_initial" and rule not in ("exact", "token_set"):
                    continue
                if hits:
                    return (f"{form_name}+{rule}" if form_name and rule != "exact"
                            else form_name or rule), hits, rule == "exact"
        return None

    # Claimed band first (level-collapse safety), then cross-band (multiband/wrong-band detection).
    same_band = roster_recs.get(band) or []
    for view in (same_band, [r for recs in roster_recs.values() for r in (recs or [])]):
        hit = _try(view)
        if not hit:
            continue
        rule, sids, by_stem = hit
        if len(sids) > 1:
            info = {"rule": "ambiguous",
                    "candidates": sorted(id_meta[s][0] for s in sids if s in id_meta)}
            if view is same_band and by_stem:
                info["stem_collision"] = True
            return nkey, info
        sid = next(iter(sids))
        if str(sid).startswith("_noid:"):
            # #786: the unique candidate has no NCESSCH — it disambiguated the field (no false
            # confidence in a sibling), but an identity cannot be minted without an id.
            return nkey, None
        raw, bands = id_meta.get(sid, (None, []))
        return norm_school(raw), {"rule": rule, "school_id": sid, "roster_school": raw,
                                  "rostered_bands": sorted(bands), "resolved_from": nkey}
    return nkey, None


# ---------------------------------------------------------------------------------------------
# Record-grain coverage (#1274): WHICH roster schools a text names, and their bands. A coverage
# fact, never a gate or a ranking key (plan 2026-12-05 D4). Built from the SAME pieces Stage 5 and
# Stage 7 already use: `roster_match_keys` decides what a key is, `_base` puts the text in the
# key's character space (via `coverage_document`), and `resolve_school_identity` — the Stage 7
# consensus resolver — turns a key into a roster identity. Matching is whole-token, longest key
# first (#1290); `roster_school_names_hit` keeps its own substring matcher. No band is claimed (a
# page naming a school says nothing about which band the name was meant for), so resolution runs
# over the cross-band view.
# ---------------------------------------------------------------------------------------------


def spine_key_identities(roster_recs, district_name=None) -> dict:
    """{roster key: resolve_school_identity info} for one district's slot spine. Computed once per
    district: a key's identity does not depend on the text it is found in. A key that is ambiguous,
    or whose one candidate has no NCESSCH, is still scanned for and reported as unresolved (the
    id-less candidate as `{"candidates": [its name]}`). A key that resolves to NO candidate — a name
    of type words only, such as "The Academy" (#1296) — is not scanned for: it would match prose."""
    recs = [r for rs in (roster_recs or {}).values() for r in rs or []]
    names = [r.get("name") or "" for r in recs]
    qualifiers = roster_stem_qualifiers(names, district_name)
    out = {}
    for k in roster_match_keys(names, district_name):
        info = resolve_school_identity(k, None, roster_recs)[1]
        if info is None and norm_school_strict(k):
            noid = sorted({r.get("name") for r in recs if not r.get("school_id") and norm_school(r.get("name")) == k})
            info = {"rule": "no_id", "candidates": noid} if noid else None
        if info is not None:
            out[k] = {**info, "qualifiers": qualifiers[k]} if k in qualifiers else info
    return out


def coverage_document(text_: str) -> str:
    """`norm_document` with every whitespace run (newlines and tabs included) made one space FIRST.
    Differs from norm_document, which deletes newlines and glues words across them; #1291 tracks unifying the two.
    Punctuation is still handled by `_base` exactly as for `norm_school` keys, so keys and document agree."""
    return _base(re.sub(r"\s+", " ", text_ or ""))


@functools.lru_cache(maxsize=64)
def _coverage_pattern(keys: tuple):
    """One alternation, longest key first, bounded by non-alphanumerics on both sides: a key inside a
    longer word does not match, and where a longer key matches, a shorter key it contains is not also
    counted at that position (the regex resumes after the longer match)."""
    alts = "|".join(re.escape(k) for k in sorted(keys, key=lambda k: (-len(k), k)))
    return re.compile(rf"(?<![a-z0-9])(?:{alts})(?![a-z0-9])")


def named_keys(text_: str, keys, qualifiers: dict | None = None) -> set:
    """The roster keys one text names under the coverage matching rule (whole tokens, longest first).
    Keys in `qualifiers` (or `key_identities` entries carrying `"qualifiers"`) match only via their
    qualifying multi-word phrases (#1426)."""
    if qualifiers is None and isinstance(keys, dict):
        qualifiers = {k: info["qualifiers"] for k, info in keys.items()
                      if isinstance(info, dict) and "qualifiers" in info} or None
    if not qualifiers:
        clean = tuple(sorted(k for k in keys if k))
        if not clean:
            return set()
        return set(_coverage_pattern(clean).findall(coverage_document(text_)))
    ordinary = {k for k in keys if k and k not in qualifiers}
    phrase_to_keys: dict[str, list[str]] = {k: [k] for k in ordinary}
    for k in keys:
        if not k or k not in qualifiers:
            continue
        for p in qualifiers[k]:
            if p and p not in ordinary:
                phrase_to_keys.setdefault(p, []).append(k)
    if not phrase_to_keys:
        return set()
    matched = _coverage_pattern(tuple(sorted(phrase_to_keys))).findall(coverage_document(text_))
    return {k for p in matched for k in phrase_to_keys[p]}


def named_coverage(text_: str, key_identities: dict) -> dict:
    """The roster schools one text names: {"schools": {school_id: [bands]}, "unresolved":
    {key: [candidate roster names]}, "bands": [union of the schools' bands]}. A school spanning
    bands appears once, listing every band the slot spine places it in."""
    found = named_keys(text_, key_identities)
    schools, unresolved = {}, {}
    for k, info in key_identities.items():
        if k not in found:
            continue
        if info and info.get("school_id"):
            schools[info["school_id"]] = info["rostered_bands"]
        else:
            unresolved[k] = (info or {}).get("candidates") or []
    return {"schools": dict(sorted(schools.items())), "unresolved": unresolved,
            "bands": sorted({b for bs in schools.values() for b in bs})}


def spine_schools(roster_recs) -> list:
    """The spine's distinct schools, [{school_id (None when NCESSCH is blank), name, bands}], one
    entry per school however many bands it serves (identity = NCESSCH, else the raw name)."""
    by = {}
    for b, recs in (roster_recs or {}).items():
        for r in recs or []:
            if not (r.get("school_id") or r.get("name")):
                continue
            s = by.setdefault(r.get("school_id") or "name:" + r.get("name"),
                              {"school_id": r.get("school_id") or None, "name": r.get("name"), "bands": []})
            if b not in s["bands"]:
                s["bands"].append(b)
    return [{**s, "bands": sorted(s["bands"])} for _, s in sorted(by.items())]


def record_coverage(roster_recs, key_identities: dict, texts_by_file: dict, year=None):
    """The stored per-record coverage fact (`signals_json.roster_coverage`), or None when the spine
    has no school (absent, never an empty set that would read as "names nothing").
      basis "named":          one entry per usable text representation, keyed by filename, so
                              whichever one release later sends has its own set;
      basis "whole_district": no key and exactly ONE spine school with an NCESSCH: the school is
                              known without the page naming it (`schools`, `bands`);
      basis "whole_district_no_id": the same, but that one school has a blank NCESSCH, so there is
                              no identity to list (`school_name`, `bands`);
      basis "no_key":         no key and two or more spine schools (their names collide with the
                              district's, or carry no usable key): `candidates` lists them and
                              coverage claims NONE of them."""
    schools = spine_schools(roster_recs)
    if not schools:
        return None
    head = {"roster": "slot_spine", "year": year}
    if key_identities:
        return {"basis": "named", **head,
                "by_file": {f: named_coverage(t, key_identities) for f, t in sorted(texts_by_file.items())}}
    if len(schools) > 1:
        return {"basis": "no_key", **head, "candidates": schools}
    (one,) = schools
    if not one["school_id"]:
        return {"basis": "whole_district_no_id", **head, "school_name": one["name"], "bands": one["bands"]}
    return {"basis": "whole_district", **head, "schools": {one["school_id"]: one["bands"]}, "bands": one["bands"]}
