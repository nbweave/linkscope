"""Offline boundary checks for rules 0.1.4; no vendor calls or labels inferred.

The URL cases exercise the existing TZ 6 category definitions. The one gateway
equivalence follows the IPFS project's documented dweb.link path/subdomain pair:
https://docs.ipfs.tech/how-to/address-ipfs-on-web/#automatic
These synthetic cases are regression evidence, not independent accuracy labels.
Use ``python -m unittest tests.test_classifier_rules_pbn_20261006`` when
pytest is unavailable; pytest discovers the same TestCase methods.
"""

from __future__ import annotations

import itertools
import math
import unittest
from urllib.parse import quote, urlsplit

from linkscope.modules.classify_rules import (
    CATEGORY_PRIORITY,
    PBN_AUTO_THRESHOLD,
    PBN_REVIEW_LOW,
    PBN_WEIGHTS,
    LinkFeatures,
    apply_host_and_url_rules,
    compute_pbn_score,
    f_high_dr_zero_traffic,
    pick_primary,
)


CID_V0 = "QmT5NvUtoM5nWFfrQdVrFtvGfKFmG7AHE8P34isapyhCxX"
CID_V1 = "bafybeicgmdpvw4duutrmdxl4a7gc52sxyuk7nz5gby77afwdteh3jc5bqa"


def _features(url: str, **overrides: object) -> LinkFeatures:
    parsed = urlsplit(url)
    values = {
        "host": parsed.hostname or "",
        "donor_domain": parsed.hostname or "",
        "path": parsed.path,
        "query": parsed.query,
        "fragment": parsed.fragment,
        "url_from": url,
        "placement": "inner",
        "is_content": True,
        "page_types": (),
        "page_categories": (),
        "powered_by": (),
        "link_type": "text",
        "is_root_source": None,
        "is_ugc": None,
        "is_dofollow": True,
        "is_form": False,
    }
    values.update(overrides)
    return LinkFeatures(**values)


def _hits(url: str, taxonomy: str = "b501", **overrides: object):
    return apply_host_and_url_rules(_features(url, **overrides), taxonomy)


def _category(url: str, taxonomy: str = "b501", **overrides: object) -> str:
    return pick_primary(hit.category for hit in _hits(url, taxonomy, **overrides))


class UrlEvidenceBoundaries(unittest.TestCase):
    def test_existing_sections_are_invariant_to_a_terminal_slash(self) -> None:
        for path, expected in (
            ("forum", "crowd"), ("forums", "crowd"), ("questions", "crowd"),
            ("profile", "submits"), ("directory", "submits"), ("listing", "submits"),
            ("blog", "articles"), ("articles", "articles"), ("news", "articles"),
        ):
            for spelling in (path, path.upper()):
                for suffix in ("", "/", "?lang=en", "#top"):
                    with self.subTest(path=spelling, suffix=suffix):
                        self.assertEqual(_category(f"https://plain.example/{spelling}{suffix}"), expected)

    def test_path_like_query_values_and_fragments_do_not_type_a_donor(self) -> None:
        for decoy in ("/forum/topic/1", "/articles/x", "/directory/1", "/profile/jane", "/viewtopic.php"):
            for quoted in (decoy, quote(decoy, safe="")):
                for url in (f"https://plain.example/p?next={quoted}", f"https://plain.example/p#example={quoted}"):
                    with self.subTest(url=url):
                        self.assertEqual(_category(url), "other")

    def test_query_noise_cannot_override_the_current_path(self) -> None:
        for path, expected in (("/article/x", "articles"), ("/profile/jane", "submits"), ("/thread/1", "crowd")):
            for decoy in ("/forum/1", "/articles/x", "/directory/1", "/profile/a"):
                with self.subTest(path=path, decoy=decoy):
                    self.assertEqual(_category(f"https://plain.example{path}?next={decoy}#example={decoy}"), expected)

    def test_similar_words_and_php_suffixes_are_not_category_tokens(self) -> None:
        for path in (
            "/forumish", "/directories-guide", "/profiled", "/articlebook", "/newsletter",
            "/viewtopic.php-example", "/showthread.phpfake", "/member.php.old-backup",
            "/t/123abc", "/add-sitewide-policy",
        ):
            with self.subTest(path=path):
                self.assertEqual(_category(f"https://plain.example{path}"), "other")

    def test_actual_engine_query_verbs_remain_supported(self) -> None:
        for path, expected in (
            ("/index.php?topic=12.0", "crowd"),
            ("/index.php?lang=en&topic=12.0", "crowd"),
            ("/forum.php?lang=en&mod=viewthread&tid=9", "crowd"),
            ("/p?showComment=1590000000000", "crowd"),
            ("/index.php?action=profile;u=3", "submits"),
            ("/index.php?u=3;action=profile", "submits"),
            ("/index.php?mode=viewprofile&u=3", "submits"),
            ("/index.php?showuser=12", "submits"),
            ("/home.php?mod=space&uid=1", "submits"),
        ):
            with self.subTest(path=path):
                self.assertEqual(_category(f"https://plain.example{path}"), expected)

    def test_nested_query_verbs_and_conflicting_duplicate_values_abstain(self) -> None:
        for path in (
            "/index.php?redirect=topic=1", "/index.php?topic=",
            "/index.php?next=%2Fp%3Ftopic%3D1", "/index.php?x=%26topic%3D1",
            "/forum.php?mod=viewthreaded", "/forum.php?x=mod=viewthread",
            "/index.php?mode=viewprofile-extra", "/index.php?x=mode=viewprofile",
            "/index.php?action=profile&action=edit", "/forum.php?mod=viewthread&mod=forumdisplay",
            "/p?showComment=123abc", "/p?showuser=123abc", "/p?next=%26showComment%3D123",
            "/index.php?topic=1&topic=2", "/p?x=value;action=profile",
            "/p?showComment=1&showComment=2", "/p?showuser=1&showuser=2",
        ):
            with self.subTest(path=path):
                self.assertEqual(_category(f"https://plain.example{path}"), "other")

    def test_query_parameter_order_and_duplicate_identical_values_do_not_matter(self) -> None:
        params = ("mode=viewprofile", "u=5", "lang=en")
        for values in itertools.permutations(params):
            query = "&".join((*values, "mode=viewprofile"))
            with self.subTest(query=query):
                self.assertEqual(_category(f"https://plain.example/index.php?{query}"), "submits")
        for query, expected in (("showComment=1&showComment=1", "crowd"), ("showuser=2&showuser=2", "submits")):
            self.assertEqual(_category(f"https://plain.example/p?{query}"), expected)

    def test_profile_and_real_message_precedence_is_preserved(self) -> None:
        self.assertEqual(_category("https://plain.example/forum/profile", powered_by=("phpBB",)), "submits")
        self.assertEqual(_category("https://plain.example/forum/index.php?action=profile;u=5", powered_by=("phpBB",)), "submits")
        self.assertEqual(_category("https://plain.example/viewtopic.php?t=1&mode=viewprofile"), "crowd")
        self.assertEqual(_category("https://plain.example/threads/1/post/2"), "crowd")

    def test_comment_fragments_do_not_invent_a_vendor_placement_flag(self) -> None:
        for flag in (True, False, None):
            hits = _hits("https://plain.example/blog/x#comment-42", is_content=flag)
            evidence = {token for hit in hits for token in hit.evidence}
            with self.subTest(is_content=flag):
                self.assertEqual(pick_primary(hit.category for hit in hits), "crowd")
                self.assertEqual("is_content=false" in evidence, flag is False)
        for suffix in ("?x=comment-42", "?x=1&comment-42", "#comment-42-example"):
            self.assertEqual(_category(f"https://plain.example/p{suffix}"), "other")

    def test_metadata_article_does_not_bypass_false_placement(self) -> None:
        for path in ("/articles", "/articles/", "/p"):
            for types in ((), ("/Article/How_to",)):
                with self.subTest(path=path, types=types):
                    self.assertEqual(_category(f"https://plain.example{path}", is_content=False, page_types=types), "other")
        self.assertEqual(_category("https://plain.example/p", page_types=("/Article/How_to",)), "articles")

    def test_reviewed_page_type_boundary_does_not_gain_unknown_vocabulary(self) -> None:
        cases = (
            ("/User_Generated_Content/Forum_Thread", "crowd"),
            ("/User_Generated_Content/Q&A_Page", "crowd"),
            ("/User_Generated_Content/Forums_Directory", "other"),
            ("/User_Generated_Content/Testimonials", "other"),
            ("/Core_Page/Forum_Thread", "other"),
            ("/Articleish/News", "other"),
        )
        for page_type, expected in cases:
            with self.subTest(page_type=page_type):
                self.assertEqual(_category("https://plain.example/p", page_types=(page_type,)), expected)


class GatewayAndTaxonomyBoundaries(unittest.TestCase):
    def test_documented_gateway_path_and_subdomain_have_the_same_tza_type(self) -> None:
        for url in (
            f"https://dweb.link/ipfs/{CID_V0}/wiki/Mars.html",
            f"https://dweb.link/ipfs/{CID_V1}",
            f"https://{CID_V1}.ipfs.dweb.link/wiki/Mars.html",
        ):
            with self.subTest(url=url):
                self.assertEqual(_category(url, "tza"), "web3")
                self.assertEqual(_category(url, "b501"), "other")

    def test_gateway_host_boundaries_and_cid_structure_are_required(self) -> None:
        for url in (
            "https://dweb.link/", "https://dweb.link/ipfs/", "https://dweb.link/ipfs/not-a-cid",
            f"https://dweb.link.example/ipfs/{CID_V0}", f"https://example.test/ipfs/{CID_V0}",
            f"https://sub.dweb.link/ipfs/{CID_V0}", f"https://dweb.link/?next=/ipfs/{CID_V0}",
            f"https://dweb.link/ipfs/{CID_V0[:-1]}", f"https://dweb.link/ipfs/{CID_V1[:-4]}",
            f"https://dweb.link/ipfs/{CID_V0.lower()}",
        ):
            with self.subTest(url=url):
                self.assertEqual(_category(url, "tza"), "other")

    def test_existing_host_identity_never_matches_lookalikes(self) -> None:
        for host in ("notion.site", "tenant.notion.site", "WWW.NOTION.SITE"):
            self.assertEqual(_category(f"https://{host}/p"), "web3")
        for host in ("notion.site.example", "not-notion.site", "notionsite.example"):
            self.assertEqual(_category(f"https://{host}/p"), "other")

    def test_mini_pbn_interpretation_and_priority_remain_separate(self) -> None:
        url = "https://tenant.medium.com/blog"
        b501 = _hits(url, "b501", page_types=("/Article/How_to",))
        self.assertEqual(pick_primary(hit.category for hit in b501), "submits")
        self.assertTrue(any(hit.subcategory == "mini_pbn" for hit in b501))
        self.assertFalse(any(hit.category == "articles" for hit in b501))
        self.assertEqual(_category(url, "tza", page_types=("/Article/How_to",)), "articles")
        expected = ("pbn", "web3", "regional_directory", "crowd", "articles", "submits", "other")
        self.assertEqual(CATEGORY_PRIORITY, expected)
        for permutation in itertools.permutations(expected):
            self.assertEqual(pick_primary(permutation), "pbn")


class PbnNumericBoundaries(unittest.TestCase):
    def test_missing_traffic_and_invalid_measurements_do_not_become_zero(self) -> None:
        for traffic in (None, True, False, float("nan"), float("inf"), float("-inf"), "nan", "inf"):
            with self.subTest(traffic=traffic):
                score, terms = compute_pbn_score({"domain_rating_source": 70, "traffic_domain": traffic})
                self.assertEqual(score, 0.0)
                self.assertEqual(terms["high_DR_zero_traffic"], 0.0)
        self.assertEqual(compute_pbn_score({"domain_rating_source": 70})[0], 0.0)
        self.assertEqual(compute_pbn_score({"domain_rating_source": 70, "traffic_domain": 0})[0], 0.30)

    def test_nonfinite_feature_strengths_are_never_positive_or_nonfinite(self) -> None:
        for name in set(PBN_WEIGHTS) - {"high_DR_zero_traffic"}:
            for value in (float("inf"), float("-inf"), float("nan"), "Infinity", "NaN", 10 ** 400):
                with self.subTest(name=name, value=str(value)):
                    score, terms = compute_pbn_score({name: value})
                    self.assertEqual(score, 0.0)
                    self.assertTrue(all(math.isfinite(term) and 0 <= term <= 1 for term in terms.values()))

    def test_bad_dr_and_positions_do_not_crash_or_assert_a_high_dr(self) -> None:
        for value in (float("inf"), float("-inf"), float("nan"), 10 ** 400, True, 100.001):
            with self.subTest(value=str(value)):
                self.assertEqual(compute_pbn_score({"domain_rating_source": value, "traffic_domain": 0})[0], 0)
        for value in (float("inf"), float("nan"), 10 ** 400, "not-a-count"):
            score, terms = compute_pbn_score({"domain_rating_source": 70, "traffic_domain": 0, "positions": value})
            self.assertTrue(math.isfinite(score))
            self.assertEqual(terms["high_DR_zero_traffic"], 1.0)

    def test_dr_and_traffic_boundaries_preserve_the_original_anomaly_weight(self) -> None:
        for dr, traffic, expected in (
            (49.999, 0, 0), (50, 0, 1), (70, -0.001, 0), (70, 0.001, 0.5),
            (70, 10, 0.5), (70, 10.001, 0), (70, None, 0), (100.001, 0, 0),
            (float("nan"), 0, 0), (70, float("inf"), 0), (10 ** 400, 0, 0),
        ):
            with self.subTest(dr=dr, traffic=traffic):
                self.assertEqual(f_high_dr_zero_traffic(dr, traffic, 0), expected)
        self.assertEqual(f_high_dr_zero_traffic(70, 0, 1), 0.85)

    def test_supported_combinations_reach_unchanged_thresholds(self) -> None:
        self.assertEqual((PBN_REVIEW_LOW, PBN_AUTO_THRESHOLD), (0.40, 0.60))
        base = {"domain_rating_source": 70, "traffic_domain": 0}
        review = {**base, "thin_templated_content": True}
        automatic = {**base, "shared_ip_cclass_cluster": True, "thin_templated_content": True}
        self.assertEqual(compute_pbn_score(review)[0], PBN_REVIEW_LOW)
        self.assertEqual(compute_pbn_score(automatic)[0], PBN_AUTO_THRESHOLD)
        # The weighting function is a low-level numeric API; actual provenance
        # and network corroboration belong to the optional evidence admission.
        self.assertEqual(compute_pbn_score({"shared_ip_cclass_cluster": True})[0], 0.20)
        self.assertEqual(compute_pbn_score({"same_cms_theme_plugins": True})[0], 0.10)
        self.assertEqual(compute_pbn_score({"is_spam": True, "class_c": 10})[0], 0.0)

    def test_extra_absent_features_are_invariant_and_positive_strength_is_monotone(self) -> None:
        names = tuple(name for name in PBN_WEIGHTS if name != "high_DR_zero_traffic")
        for flags in itertools.product((False, True), repeat=len(names)):
            features = dict(zip(names, flags))
            score, _ = compute_pbn_score(features)
            self.assertTrue(0 <= score <= 1)
            self.assertEqual(score, compute_pbn_score({**features, "unrelated": 999, "traffic_domain": None})[0])
            for name in names:
                self.assertGreaterEqual(compute_pbn_score({**features, name: True})[0], score)


if __name__ == "__main__":
    unittest.main()
