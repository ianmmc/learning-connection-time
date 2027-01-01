"""Tests for the shared school-name identity key (common/school_match.norm_school, REQ-117).

#236: district-type suffixes (ISD/USD/District/Schools/…) must be stripped so a school and its
district-suffixed name variant collapse to ONE key — else the same physical school is double-counted
in one band's modal aggregation. Deliberately CONSERVATIVE (PR #247 review hardening): qualifiers
strip only in a TRAILING run ending in a hard district marker — 'unified'/'consolidated'/
'independent' inside a proper name are preserved ("Meridian Consolidated School" is a different
school than "Meridian School"), and county/community/public are never stripped bare.
"""
from infrastructure.acquisition.common.school_match import norm_school, norm_school_strict


class TestNormSchoolBasics:
    def test_empty_and_none(self):
        assert norm_school("") == ""
        assert norm_school(None) == ""

    def test_lowercase_and_punctuation_stripped(self):
        # the REQ-117 canonical example: 'Brick Mill ES/ECC' -> 'brick mill esecc'
        assert norm_school("Brick Mill ES/ECC") == norm_school("brick mill esecc")

    def test_level_words_stripped(self):
        assert norm_school("Marion High School") == "marion"
        assert norm_school("Marion Elementary") == "marion"

    def test_level_abbreviations_match_full_words(self):
        # PR #247 review: district sites use ES/MS/HS interchangeably with the full words — the same
        # school must not become two keys (a false-positive #237 contamination flag).
        assert norm_school("Lincoln HS") == norm_school("Lincoln High School")
        assert norm_school("Adams MS") == norm_school("Adams Middle School")
        assert norm_school("Kennedy ES") == norm_school("Kennedy Elementary School")

    def test_accented_names_transliterate(self):
        # PR #247 review: deleting non-ASCII chars mangled the word ('José' -> 'jos'); NFKD keeps it.
        assert norm_school("José Martí Elementary") == norm_school("Jose Marti Elementary")

    def test_hyphenated_suffix_matches_spaced(self):
        # PR #247 review: deleting the hyphen fused 'lincolnunified', hiding the suffix from the
        # word-boundary strip — hyphens must word-split.
        assert norm_school("Lincoln-Unified School District") == norm_school("Lincoln Unified School District")


class TestDistrictSuffixMerge:
    """#236: name variants that differ only by a marker-terminated district qualifier collapse."""

    def test_union_hill_isd_variant(self):
        # the exact #236 case (Union Hill ISD, high band): 'union hill' == 'union hill isd'
        assert norm_school("union hill") == norm_school("union hill isd")

    def test_elmbrook_district_vs_schools(self):
        # the SECOND real instance found in Stage 7 data (Elmbrook, middle band)
        assert norm_school("Elmbrook District") == norm_school("Elmbrook Schools")

    def test_common_district_type_abbreviations_stripped(self):
        base = norm_school("Lincoln")
        for variant in ("Lincoln USD", "Lincoln CISD", "Lincoln CUSD", "Lincoln CCSD",
                        "Lincoln UFSD", "Lincoln CSD", "Lincoln PSD", "Lincoln SD",
                        "Lincoln Unified School District", "Lincoln Consolidated District",
                        "Lincoln Independent School District"):
            assert norm_school(variant) == base, f"{variant!r} should strip to {base!r}"

    def test_qualifier_run_inside_marker_tail_strips(self):
        assert norm_school("Franklin Community School District") == norm_school("Franklin")
        # a generic word's removal can EXPOSE a marker tail — must still reach the fixed point
        assert norm_school("Lincoln ISD Academy") == norm_school("Lincoln")


class TestConservativeNonMerge:
    """Words that can distinguish two genuinely different schools must NOT be stripped bare —
    over-merge silently combines two schools' facts before council consensus (PR #247 review)."""

    def test_county_not_stripped(self):
        # Franklin County High vs Franklin High are DIFFERENT schools — keys must differ
        assert norm_school("Franklin County High") != norm_school("Franklin High")

    def test_community_not_stripped(self):
        assert norm_school("Northwood Community") != norm_school("Northwood")

    def test_public_not_stripped(self):
        assert norm_school("Riverside Public") != norm_school("Riverside")

    def test_bare_qualifiers_preserved_without_a_marker(self):
        # the PR #247 over-merge finding: 'consolidated'/'independent'/'unified' are ordinary words
        # in real proper names when no district marker follows them.
        assert norm_school("Meridian Consolidated School") != norm_school("Meridian School")
        assert norm_school("Franklin Independent School") != norm_school("Franklin School")
        assert norm_school("Lincoln Unified") != norm_school("Lincoln")


class TestIdempotence:
    """Stage 7 PERSISTS this key (school_fact.school); merge_fact_runs and the #237 detector
    re-normalize persisted keys through the current function at read time to self-heal stopword-list
    drift — that only works if norm_school(norm_school(x)) == norm_school(x)."""

    def test_fixed_point_on_representative_names(self):
        for name in ("Lincoln Unified School District", "Meridian Consolidated School",
                     "José Martí Elementary", "O'Brien Elementary", "The School District",
                     "Lincoln ISD Academy", "Union Hill ISD", "ISD"):
            key = norm_school(name)
            assert norm_school(key) == key, f"not idempotent: {name!r} -> {key!r} -> {norm_school(key)!r}"

    def test_pre_236_persisted_key_heals_to_current(self):
        # a key persisted before #236 ('lincoln unified district' — only level words stripped then)
        # must re-normalize to the CURRENT key for the same school, or cross-run merge fragments.
        assert norm_school("lincoln unified district") == norm_school("Lincoln Unified School District")


class TestEmptyKeyGuard:
    """#236: a name that is ALL type/qualifier words must not strip to '' (which would merge every
    all-type name into one bucket) — fall back to the punctuation-normalized form. The STRICT form
    returns the falsy '' instead, so junk roster entries can be FILTERED (PR #247 review: the
    fallback let a scraped 'School District' header through as a matchable roster key)."""

    def test_all_type_words_falls_back_not_empty(self):
        assert norm_school("The School District") != ""

    def test_distinct_all_type_names_stay_distinct(self):
        # both are pathological all-stopword names; the guard keeps them apart
        assert norm_school("ISD") != norm_school("USD")

    def test_strict_form_is_falsy_for_junk(self):
        assert norm_school_strict("School District") == ""
        assert norm_school_strict("The School District") == ""
        assert norm_school_strict("Union Hill ISD") == norm_school("Union Hill ISD")  # same when non-junk


class TestNcesAbbreviationTails:
    """#499 PR-A (REQ-144): CCD SCH_NAME abbreviations strip as TRAILING runs only, so a roster
    slot and its extracted fact share a key — while the Spanish article survives mid-name."""

    def test_nces_abbreviated_roster_names_match_extracted_names(self):
        from infrastructure.acquisition.common.school_match import norm_school
        assert norm_school("Liberty Bell El Sch") == norm_school("liberty bell")
        assert norm_school("Hopewell El Sch") == norm_school("hopewell elementary school")
        assert norm_school("Southern Lehigh SHS") == norm_school("southern lehigh high school")
        assert norm_school("Roosevelt El") == norm_school("roosevelt")

    def test_el_survives_mid_name(self):
        from infrastructure.acquisition.common.school_match import norm_school
        assert "el camino" in norm_school("El Camino High School")
        assert norm_school("El Dorado El Sch") == norm_school("el dorado")

    def test_idempotent(self):
        from infrastructure.acquisition.common.school_match import norm_school
        for n in ("Liberty Bell El Sch", "Southern Lehigh SHS", "El Camino High School"):
            assert norm_school(norm_school(n)) == norm_school(n)


class TestRosterMatchKeys826:
    """#826 — the roster-hit signal's key construction and document basis.

    The issue framed the defect as "roster names don't go through norm_school". Measurement showed
    the roster side ALWAYS did (build_signals.py:1545); the DOCUMENT side did not, so a normalized
    key was searched inside raw lowercased text. The asymmetry was the bug."""

    def test_p2_a_variant_spelling_matches_once_the_document_is_normalized(self):
        """MUST FAIL against raw-lowercase matching: punctuation in the document blocked the key."""
        from infrastructure.acquisition.common.school_match import norm_document, roster_match_keys
        keys = roster_match_keys(["St. Mary's Elementary School", "Mount Vernon High School"],
                                 "Somewhere School District")
        doc = "Bell schedules for St. Mary's Elementary and Mt Vernon High follow."
        assert all(k not in doc.lower() for k in keys)          # today's behaviour: no match
        basis = norm_document(doc)
        assert "st marys" in basis                              # apostrophe + period folded
        assert any(k in basis for k in keys)

    def test_p3_the_district_name_collision_is_guarded(self):
        """A roster entry normalizing to the district's own name cannot produce a hit: level
        stripping collapses "Springfield Elementary School" and "Springfield School District" onto
        the same key, so every mention of the DISTRICT would score as a school."""
        from infrastructure.acquisition.common.school_match import norm_document, roster_match_keys
        keys = roster_match_keys(["Springfield Elementary School", "Lincoln Middle School"],
                                 "Springfield School District")
        assert "springfield" not in keys
        assert keys == ["lincoln"]
        # ...and the guard is what stops a bare district mention scoring
        basis = norm_document("Welcome to Springfield School District.")
        assert sum(1 for k in keys if k in basis) == 0

    def test_p3_the_guard_only_drops_the_COLLIDING_entry(self):
        """It must not drop schools that merely share a word with the district."""
        from infrastructure.acquisition.common.school_match import roster_match_keys
        keys = roster_match_keys(
            ["Springfield Elementary School", "Springfield Heights Academy", "Lincoln Middle"],
            "Springfield School District")
        assert "springfield heights" in keys       # distinct key, kept
        assert "lincoln" in keys
        assert "springfield" not in keys           # the exact collision, dropped

    def test_no_district_name_means_no_guard(self):
        from infrastructure.acquisition.common.school_match import roster_match_keys
        assert "springfield" in roster_match_keys(["Springfield Elementary School"], None)

    def test_short_stems_still_filtered(self):
        from infrastructure.acquisition.common.school_match import roster_match_keys
        assert roster_match_keys(["Ada High School"], "Somewhere ISD") == []      # 'ada' < 4
        assert roster_match_keys(["Adams High School"], "Somewhere ISD") == ["adams"]

    def test_norm_document_keeps_type_words(self):
        """The document must NOT be generic-stripped: a stripped key ('memphis central') has to
        remain findable inside the full name. Stripping both sides deletes the bridge."""
        from infrastructure.acquisition.common.school_match import norm_document, roster_match_keys
        basis = norm_document("Memphis Central High School")
        assert basis == "memphis central high school"
        assert roster_match_keys(["Memphis Central High School"], "Shelby County")[0] in basis

    def test_p4_pure_function_of_roster_plus_district_name(self):
        """No DB, no filesystem, no ordering dependence — recomputable from a re-ingest."""
        from infrastructure.acquisition.common.school_match import roster_match_keys
        a = roster_match_keys(["B School", "A Academy", "B School"], "D District")
        b = roster_match_keys(["A Academy", "B School"], "D District")
        assert a == b == sorted(set(a))


class TestPublicSchoolsStem1426:
    """#1426 / #1312: for '<Name> [qualifier] Public Schools' districts, keep the district-name
    stem as a roster match key, and require a second word of the school's name to count a hit."""

    def test_public_schools_stem_keeps_canonical_key_and_requires_second_word(self):
        from infrastructure.acquisition.common.school_match import (
            named_keys, roster_key_hits, roster_match_keys, roster_stem_qualifiers,
        )
        schools = ["Bangor High School", "Downeast School"]
        dist = "Bangor Public Schools"
        keys = roster_match_keys(schools, dist)
        quals = roster_stem_qualifiers(schools, dist)
        assert keys == ["bangor", "downeast"]
        assert quals == {"bangor": ("bangor high",)}

        for non_hit in (
            "Welcome to Bangor Public Schools.",
            "Welcome to Bangor.",
            "Bangor Highway exit 4",
            "Eastbangor High bell schedule",
            "Bangor HS hours",
        ):
            assert roster_key_hits(non_hit, keys, quals) == [], non_hit
            assert named_keys(non_hit, keys, quals) == set(), non_hit

        for hit in (
            "Bangor High bell schedule",
            "Bangor High School hours",
            "Bangor\nHigh bell schedule",
            "Bangor\tHigh starts at 8",
        ):
            assert roster_key_hits(hit, keys, quals) == ["bangor"], hit
            assert named_keys(hit, keys, quals) == {"bangor"}, hit

    def test_county_and_qualifier_public_schools_siblings(self):
        from infrastructure.acquisition.common.school_match import (
            roster_key_hits, roster_match_keys, roster_stem_qualifiers,
        )
        # "<Name> County Public Schools" where school omits "County" (Fairfax)
        ffx_schools = ["Fairfax High School", "Oakton High School"]
        ffx_dist = "Fairfax County Public Schools"
        ffx_keys = roster_match_keys(ffx_schools, ffx_dist)
        ffx_quals = roster_stem_qualifiers(ffx_schools, ffx_dist)
        assert ffx_keys == ["fairfax", "oakton"]
        assert ffx_quals == {"fairfax": ("fairfax high",)}
        assert roster_key_hits("Welcome to Fairfax County Public Schools.", ffx_keys, ffx_quals) == []
        assert roster_key_hits("Fairfax High starts at 8:10", ffx_keys, ffx_quals) == ["fairfax"]

        # "<Name> County Public Schools" where one school keeps "County" and one omits it (Prince Edward County)
        pec_schools = ["Prince Edward County High School", "Prince Edward Elementary School"]
        pec_dist = "Prince Edward County Public Schools"
        pec_keys = roster_match_keys(pec_schools, pec_dist)
        pec_quals = roster_stem_qualifiers(pec_schools, pec_dist)
        assert pec_keys == ["prince edward", "prince edward county"]
        assert pec_quals == {
            "prince edward": ("prince edward elementary",),
            "prince edward county": ("prince edward county high",),
        }
        assert roster_key_hits("Welcome to Prince Edward County Public Schools.", pec_keys, pec_quals) == []
        assert roster_key_hits("Prince Edward County High bell times", pec_keys, pec_quals) == ["prince edward county"]

        # All five shared _DISTRICT_QUALIFIERS before "Public Schools" (and stacked qualifiers)
        for q in ("County", "Community", "Consolidated", "Unified", "Independent", "County Unified"):
            dist = f"Springfield {q} Public Schools"
            assert roster_stem_qualifiers(["Springfield High School"], dist) == {
                "springfield": ("springfield high",),
            }

    def test_non_public_schools_districts_are_byte_identical(self):
        from infrastructure.acquisition.common.school_match import (
            norm_document, roster_key_hits, roster_match_keys, roster_stem_qualifiers,
        )
        non_public = (
            "Schools", "County Schools", "School District", "Unified School District", "ISD",
            "City Schools", "School Board", "Community School District", "Charter Academy", "USD",
        )
        public_other = (
            "Public", "Public School", "Public Academy", "Public School District",
            "Public High School", "Public Schools District",
        )
        schools = ["River High School", "Lincoln Elementary School"]
        for suffix in non_public + public_other:
            dist = f"River {suffix}"
            quals = roster_stem_qualifiers(schools, dist)
            assert quals == {}, dist
            keys = roster_match_keys(schools, dist)
            doc = f"Welcome to {dist}. River Highway."
            assert roster_key_hits(doc, keys, quals) == [k for k in keys if k and k in norm_document(doc)], dist

    def test_multiple_schools_and_aliases_on_one_stem_count_once(self):
        from infrastructure.acquisition.common.school_match import (
            roster_key_hits, roster_match_keys, roster_stem_qualifiers,
        )
        dist = "Bangor Public Schools"
        levels = ["Bangor High School", "Bangor Middle School", "Bangor Elementary School"]
        assert roster_match_keys(levels, dist) == ["bangor"]
        assert roster_stem_qualifiers(levels, dist) == {
            "bangor": ("bangor elementary", "bangor high", "bangor middle"),
        }

        aliases = ["Bangor High School", "Bangor HS", "Oakton School"]
        keys = roster_match_keys(aliases, dist)
        quals = roster_stem_qualifiers(aliases, dist)
        assert keys == ["bangor", "oakton"]
        assert quals == {"bangor": ("bangor high", "bangor hs")}
        # Both aliases on one page still count as ONE vote for the 'bangor' stem
        assert roster_key_hits("Bangor High (Bangor HS) Oakton", keys, quals) == ["bangor", "oakton"]

    def test_edge_shapes_token_span_connectors_and_unqualifiable_stem(self):
        from infrastructure.acquisition.common.school_match import (
            roster_key_hits, roster_match_keys, roster_stem_qualifiers,
        )
        # Non-colliding school sharing a word with the district is not qualified
        assert roster_stem_qualifiers(
            ["Springfield High School", "Springfield Heights Academy"], "Springfield Public Schools"
        ) == {"springfield": ("springfield high",)}
        # Leading article before stem still pairs with the following word
        assert roster_stem_qualifiers(["The Bangor High School"], "Bangor Public Schools") == {
            "bangor": ("bangor high",),
        }
        # Stem at the end extends left past connectors
        assert roster_stem_qualifiers(["Academy of Bangor"], "Bangor Public Schools") == {
            "bangor": ("academy of bangor",),
        }
        # Extending right skips connectors rather than emitting weak "bangor of"
        assert roster_stem_qualifiers(["Bangor of the Academy"], "Bangor Public Schools") == {
            "bangor": ("bangor of the academy",),
        }
        # District-collision check is token-bounded, not substring ("bangor school" != "bangor schools")
        assert roster_stem_qualifiers(["Bangor School"], "Bangor Schools Public Schools") == {
            "bangor": ("bangor school",),
        }
        # Unqualifiable stem stays in roster_match_keys but has empty qualifiers and never hits bare
        keys = roster_match_keys(["Bangor"], "Bangor Public Schools")
        quals = roster_stem_qualifiers(["Bangor"], "Bangor Public Schools")
        assert keys == ["bangor"] and quals == {"bangor": ()}
        assert roster_key_hits("Welcome to Bangor.", keys, quals) == []
        # Short stem still filtered by min_len
        assert roster_match_keys(["Ada High School"], "Ada Public Schools") == []
        assert roster_stem_qualifiers(["Ada High School"], "Ada Public Schools") == {}

    def test_spine_key_identities_and_named_coverage_preserve_canonical_identities(self):
        from infrastructure.acquisition.common.school_match import (
            named_coverage, record_coverage, spine_key_identities,
        )
        # Unique school resolves cleanly under its canonical stem key
        spine = {"high": [
            {"school_id": "id0", "name": "Springfield High School"},
            {"school_id": "id1", "name": "Lincoln Elementary School"},
        ]}
        keys = spine_key_identities(spine, "Springfield Public Schools")
        assert sorted(keys) == ["lincoln", "springfield"]
        assert named_coverage("Welcome to Springfield Public Schools.", keys) == {
            "schools": {}, "unresolved": {}, "bands": []}
        assert named_coverage("Springfield Highway", keys) == {
            "schools": {}, "unresolved": {}, "bands": []}
        assert named_coverage("Springfield\nHigh bell schedule", keys) == {
            "schools": {"id0": ["high"]}, "unresolved": {}, "bands": ["high"]}

        # Multi-row mixed-level same stem stays ambiguous under canonical 'bangor'
        multi = {
            "high": [{"school_id": "H1", "name": "Bangor High School"}],
            "middle": [{"school_id": "M1", "name": "Bangor Middle School"}],
        }
        mkeys = spine_key_identities(multi, "Bangor Public Schools")
        assert list(mkeys) == ["bangor"]
        assert named_coverage("Bangor High bell schedule", mkeys) == {
            "schools": {}, "unresolved": {"bangor": ["Bangor High School", "Bangor Middle School"]}, "bands": []}

        # Shared qualified phrase also stays ambiguous under canonical 'bangor'
        shared = {"high": [
            {"school_id": "H1", "name": "Bangor High School"},
            {"school_id": "H2", "name": "Bangor High Academy"},
        ]}
        skeys = spine_key_identities(shared, "Bangor Public Schools")
        assert named_coverage("Bangor High bell schedule", skeys)["unresolved"] == {
            "bangor": ["Bangor High Academy", "Bangor High School"]}

        # Id-less school preserves its no_id candidate under canonical 'bangor'
        noid_spine = {"high": [{"school_id": "", "name": "Bangor High School"}]}
        noid_keys = spine_key_identities(noid_spine, "Bangor Public Schools")
        assert named_coverage("Welcome to Bangor Public Schools.", noid_keys)["unresolved"] == {}
        assert named_coverage("Bangor High bell times", noid_keys)["unresolved"] == {
            "bangor": ["Bangor High School"]}

        # Marker-tail row resolves cleanly without feeding truncated phrase back to resolver
        mt_alone = {"high": [{"school_id": "D1", "name": "Bangor County School District"}]}
        mt_keys = spine_key_identities(mt_alone, "Bangor Public Schools")
        assert list(mt_keys) == ["bangor"] and mt_keys["bangor"]["school_id"] == "D1"
        mt_cov = record_coverage(mt_alone, mt_keys, {"page.txt": "Welcome to Bangor Public Schools."}, "2024_25")
        assert mt_cov["basis"] == "named" and mt_cov["by_file"]["page.txt"]["schools"] == {}
        mt_pair = {"high": [
            {"school_id": "D1", "name": "Bangor County School District"},
            {"school_id": "C1", "name": "Bangor County High School"},
        ]}
        mt_pair_keys = spine_key_identities(mt_pair, "Bangor Public Schools")
        assert sorted(mt_pair_keys) == ["bangor", "bangor county"]
        assert mt_pair_keys["bangor"]["school_id"] == "D1"
        assert mt_pair_keys["bangor county"]["school_id"] == "C1"
        # Qualifier for 'bangor' must not duplicate canonical key 'bangor county' and misattribute D1 to C1's page
        assert named_coverage("Bangor County High School", mt_pair_keys) == {
            "schools": {"C1": ["high"]}, "unresolved": {}, "bands": ["high"]}
        assert named_coverage("Bangor County School District", mt_pair_keys) == {
            "schools": {"D1": ["high"]}, "unresolved": {}, "bands": ["high"]}
        mt_pair_cov = record_coverage(
            mt_pair, mt_pair_keys,
            {"c1.txt": "Bangor County High School",
             "d1.txt": "Bangor County School District",
             "dist.txt": "Welcome to Bangor Public Schools."},
            "2024_25",
        )
        assert mt_pair_cov["by_file"]["c1.txt"]["schools"] == {"C1": ["high"]}
        assert mt_pair_cov["by_file"]["d1.txt"]["schools"] == {"D1": ["high"]}
        assert mt_pair_cov["by_file"]["dist.txt"]["schools"] == {}

        # Defensive guard in named_keys: even if a caller passes a qualifier equal to another canonical key,
        # the canonical key keeps the match without also crediting the shorter stem
        from infrastructure.acquisition.common.school_match import named_keys
        assert named_keys(
            "Bangor County High School", ["bangor", "bangor county"], {"bangor": ("bangor county",)}
        ) == {"bangor county"}

        # Unqualifiable literal 'Bangor' keeps basis='named' (never flips to whole_district)
        bare_spine = {"high": [{"school_id": "B1", "name": "Bangor"}]}
        bare_keys = spine_key_identities(bare_spine, "Bangor Public Schools")
        assert list(bare_keys) == ["bangor"] and bare_keys["bangor"]["qualifiers"] == ()
        bare_cov = record_coverage(bare_spine, bare_keys, {"page.txt": "Welcome to Bangor."}, "2024_25")
        assert bare_cov["basis"] == "named" and bare_cov["by_file"]["page.txt"]["schools"] == {}

    def test_roster_key_hits_segments_prevent_cross_file_phrases(self):
        from infrastructure.acquisition.common.school_match import (
            roster_key_hits, roster_match_keys, roster_stem_qualifiers,
        )
        schools = ["Bangor High School", "Lincoln School"]
        dist = "Bangor Public Schools"
        keys = roster_match_keys(schools, dist)
        quals = roster_stem_qualifiers(schools, dist)
        # File boundary between "Bangor" and "High" must not create a hit in either order
        a, b = "Welcome to Bangor", "High priority notices"
        assert roster_key_hits(f"{a}\n{b}", keys, quals, segments=[a, b]) == []
        assert roster_key_hits(f"{b}\n{a}", keys, quals, segments=[b, a]) == []
        # A real within-file newline still hits, and repeated hits across files still count once
        assert roster_key_hits("Bangor\nHigh\nother", keys, quals, segments=["Bangor\nHigh", "other"]) == ["bangor"]
        assert roster_key_hits("Bangor High\nBangor High", keys, quals,
                               segments=["Bangor High", "Bangor High"]) == ["bangor"]

    def test_district_whitespace_still_qualifies_public_schools_stem(self):
        from infrastructure.acquisition.common.school_match import (
            named_coverage, roster_key_hits, roster_match_keys, roster_stem_qualifiers, spine_key_identities,
        )
        schools = ["Bangor High School"]
        spine = {"high": [{"school_id": "B1", "name": "Bangor High School"}]}
        for dist in ("Bangor Public\nSchools", "Bangor\tPublic Schools", "Bangor County\tPublic\nSchools"):
            keys = roster_match_keys(schools, dist)
            quals = roster_stem_qualifiers(schools, dist)
            skeys = spine_key_identities(spine, dist)
            assert quals == {"bangor": ("bangor high",)}, repr(dist)
            for non_hit in (dist, "Welcome to Bangor Public Schools.", "Welcome to Bangor."):
                assert roster_key_hits(non_hit, keys, quals) == [], (dist, non_hit)
                assert named_coverage(non_hit, skeys)["schools"] == {}, (dist, non_hit)
            assert roster_key_hits("Bangor High bell schedule", keys, quals) == ["bangor"], repr(dist)
            assert named_coverage("Bangor High bell schedule", skeys)["schools"] == {"B1": ["high"]}, repr(dist)
