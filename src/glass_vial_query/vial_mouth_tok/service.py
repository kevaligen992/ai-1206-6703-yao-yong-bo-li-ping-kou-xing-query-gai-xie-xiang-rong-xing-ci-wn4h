"""Public service facade for pharmaceutical vial mouth query tokenization."""

from __future__ import annotations

from glass_vial_query.core import VialQueryError
from glass_vial_query.vial_mouth_tok.contracts import MouthToken, TokenizedQueryBundle
from glass_vial_query.vial_mouth_tok.offset_lexer import lex_vial_query


class MouthTokenizerService:
    """Stateless tokenizer service preserving character and UTF-8 byte spans."""

    def tokenize(self, raw_query: str, *, allow_empty: bool = False) -> TokenizedQueryBundle:
        bundle = lex_vial_query(raw_query)
        if not allow_empty and bundle.is_empty:
            raise VialQueryError(
                "ERR_EMPTY_QUERY",
                "Query contains no valid lexical tokens after BOM/zero-width normalization",
                {"raw_length": len(raw_query)},
            )
        return bundle

    def verify_all_offsets(self, bundle: TokenizedQueryBundle) -> bool:
        return all(tok.verify_alignment(bundle.raw_query) for tok in bundle.tokens)

    def extract_raw_spans(self, bundle: TokenizedQueryBundle) -> list[dict[str, object]]:
        spans: list[dict[str, object]] = []
        raw_bytes = bundle.raw_query.encode("utf-8")
        for tok in bundle.tokens:
            byte_text = raw_bytes[tok.byte_start : tok.byte_end].decode("utf-8")
            spans.append(
                {
                    "normalized": tok.text,
                    "char_slice": bundle.raw_query[tok.char_start : tok.char_end],
                    "byte_slice": byte_text,
                    "kind": tok.token_kind.value,
                    "char_span": [tok.char_start, tok.char_end],
                    "byte_span": [tok.byte_start, tok.byte_end],
                }
            )
        return spans


def tokenize_vial_query(raw_query: str, *, allow_empty: bool = False) -> TokenizedQueryBundle:
    """Convenience entry point for direct CLI or downstream orchestration calls."""
    return MouthTokenizerService().tokenize(raw_query, allow_empty=allow_empty)
