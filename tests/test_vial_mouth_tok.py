"""Unit tests for UTF-8 char/byte offset-preserving vial mouth tokenization."""

from __future__ import annotations

import unittest

from glass_vial_query.core import VialQueryError
from glass_vial_query.vial_mouth_tok import MouthTokenizerService, TokenKind, tokenize_vial_query


class TestVialMouthTok(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = MouthTokenizerService()

    def test_bom_fullwidth_zero_width_and_emoji_offsets(self) -> None:
        raw = "\ufeff🧪２０ｍｌ\u200b中硼硅西林瓶 ２０ｍｍ压盖 ｐＨ9.2 冻干"
        bundle = self.svc.tokenize(raw)
        self.assertTrue(bundle.had_bom)
        self.assertGreaterEqual(bundle.stripped_zero_width_count, 2)
        self.assertGreater(bundle.fullwidth_converted_count, 0)
        self.assertTrue(self.svc.verify_all_offsets(bundle))

        raw_bytes = raw.encode("utf-8")
        for tok in bundle.tokens:
            self.assertEqual(raw[tok.char_start : tok.char_end], tok.raw_slice)
            self.assertEqual(raw_bytes[tok.byte_start : tok.byte_end].decode("utf-8"), tok.raw_slice)

        self.assertIn("20ML", bundle.extracted_capacities)
        self.assertIn("中硼硅", bundle.extracted_glass_aliases)
        self.assertIn("20mm压盖", bundle.extracted_necks)
        self.assertEqual(bundle.extracted_ph, "9.2")
        self.assertTrue(bundle.mentions_lyophilization)

    def test_combining_marks_and_mixed_script_alignment(self) -> None:
        raw = "2R 5.0中硼硅 e\u0301 13mm钳口 USP Type I"
        bundle = tokenize_vial_query(raw)
        self.assertTrue(self.svc.verify_all_offsets(bundle))
        kinds = [tok.token_kind for tok in bundle.tokens]
        self.assertIn(TokenKind.CAPACITY, kinds)
        self.assertIn(TokenKind.NECK_FINISH, kinds)
        self.assertIn(TokenKind.GLASS_ALIAS, kinds)
        spans = self.svc.extract_raw_spans(bundle)
        self.assertTrue(all(item["char_slice"] == item["byte_slice"] for item in spans))

    def test_zero_width_inside_alphanumeric_token(self) -> None:
        raw = "1\u200b3\u200cmm钳口 2\u200dR管制西林瓶"
        bundle = self.svc.tokenize(raw)
        self.assertTrue(self.svc.verify_all_offsets(bundle))
        neck_tok = next(t for t in bundle.tokens if t.token_kind == TokenKind.NECK_FINISH)
        self.assertEqual(neck_tok.text, "13mm钳口")
        self.assertEqual(raw[neck_tok.char_start : neck_tok.char_end], "1\u200b3\u200cmm钳口")

    def test_empty_and_invisible_only_queries_rejected(self) -> None:
        for empty_candidate in ("", "   \t\n", "\ufeff\u200b\u200c\u200d"):
            with self.assertRaises(VialQueryError) as ctx:
                self.svc.tokenize(empty_candidate)
            self.assertEqual(ctx.exception.code, "ERR_EMPTY_QUERY")

        allowed = self.svc.tokenize("\ufeff\u200b", allow_empty=True)
        self.assertTrue(allowed.is_empty)
        self.assertIn("ERR_EMPTY_QUERY", allowed.diagnostics)

    def test_domain_token_count_distinguishes_non_pharma_text(self) -> None:
        pharma = self.svc.tokenize("10R 中硼硅西林瓶 20mm压盖 121℃灭菌")
        non_pharma = self.svc.tokenize("304不锈钢双层保温杯 500ml运动水壶")
        self.assertGreaterEqual(pharma.domain_token_count, 3)
        self.assertEqual(non_pharma.domain_token_count, 1)  # only 500ml matches capacity pattern
        self.assertEqual(len(non_pharma.extracted_glass_aliases), 0)
        self.assertEqual(len(non_pharma.extracted_necks), 0)

    def test_ascii_boundary_guard_prevents_partial_phrase_split(self) -> None:
        raw = "USP Type III 钠钙玻璃 50ml模制瓶"
        bundle = self.svc.tokenize(raw)
        self.assertIn("USP Type III", bundle.extracted_glass_aliases)
        self.assertNotIn("USP Type I", bundle.extracted_glass_aliases)
        self.assertTrue(self.svc.verify_all_offsets(bundle))
