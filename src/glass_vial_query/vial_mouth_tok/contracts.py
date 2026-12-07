"""Contracts for UTF-8 character and byte offset-preserving vial query tokenization."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TokenKind(str, Enum):
    CAPACITY = "CAPACITY"
    NECK_FINISH = "NECK_FINISH"
    GLASS_ALIAS = "GLASS_ALIAS"
    VIAL_FORM = "VIAL_FORM"
    DRUG_CONTEXT = "DRUG_CONTEXT"
    STOPPER_CAP = "STOPPER_CAP"
    TERM = "TERM"


ZERO_WIDTH_CHARS: frozenset[str] = frozenset(
    {
        "\ufeff",  # UTF-8 BOM
        "\u200b",  # Zero-width space
        "\u200c",  # Zero-width non-joiner
        "\u200d",  # Zero-width joiner
        "\u2060",  # Word joiner
        "\u00ad",  # Soft hyphen
    }
)


@dataclass(frozen=True)
class MouthToken:
    """Single tokenized unit with exact character and UTF-8 byte offsets into raw input."""

    text: str
    normalized_key: str
    raw_slice: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    token_kind: TokenKind
    bio_tag: str = "O"

    def verify_alignment(self, raw_query: str) -> bool:
        if not (0 <= self.char_start <= self.char_end <= len(raw_query)):
            return False
        sliced = raw_query[self.char_start : self.char_end]
        if sliced != self.raw_slice:
            return False
        raw_bytes = raw_query.encode("utf-8")
        if not (0 <= self.byte_start <= self.byte_end <= len(raw_bytes)):
            return False
        return raw_bytes[self.byte_start : self.byte_end].decode("utf-8") == self.raw_slice

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "normalized_key": self.normalized_key,
            "raw_slice": self.raw_slice,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "token_kind": self.token_kind.value,
            "bio_tag": self.bio_tag,
        }


@dataclass(frozen=True)
class TokenizedQueryBundle:
    """Complete tokenization output with extracted structural hints and diagnostics."""

    raw_query: str
    cleaned_query: str
    tokens: tuple[MouthToken, ...]
    had_bom: bool
    stripped_zero_width_count: int
    fullwidth_converted_count: int
    extracted_capacities: tuple[str, ...] = ()
    extracted_necks: tuple[str, ...] = ()
    extracted_glass_aliases: tuple[str, ...] = ()
    extracted_ph: str | None = None
    mentions_lyophilization: bool = False
    mentions_autoclave: bool = False
    domain_token_count: int = 0
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_empty(self) -> bool:
        return len(self.tokens) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "cleaned_query": self.cleaned_query,
            "tokens": [tok.to_dict() for tok in self.tokens],
            "had_bom": self.had_bom,
            "stripped_zero_width_count": self.stripped_zero_width_count,
            "fullwidth_converted_count": self.fullwidth_converted_count,
            "extracted_capacities": list(self.extracted_capacities),
            "extracted_necks": list(self.extracted_necks),
            "extracted_glass_aliases": list(self.extracted_glass_aliases),
            "extracted_ph": self.extracted_ph,
            "mentions_lyophilization": self.mentions_lyophilization,
            "mentions_autoclave": self.mentions_autoclave,
            "domain_token_count": self.domain_token_count,
            "diagnostics": list(self.diagnostics),
        }
