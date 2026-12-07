"""Character-to-byte offset mapping lexer with NFKC, BOM, zero-width, and Emoji support."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from glass_vial_query.vial_mouth_tok.contracts import (
    MouthToken,
    TokenKind,
    TokenizedQueryBundle,
    ZERO_WIDTH_CHARS,
)

DOMAIN_PHRASES: tuple[tuple[str, TokenKind, str], ...] = (
    ("usp type iii", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("usp type ii", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("usp type i", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("ep type iii", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("ep type ii", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("ep type i", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("5.0中硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("5.0硼硅玻璃", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("7.0低硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("一级耐水硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("ybb中性硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("ybb低硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("硫化处理钠钙", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("普通模制钠钙", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("中性硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("中硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("低硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("普通硼硅", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("钠钙玻璃", TokenKind.GLASS_ALIAS, "B-GLASS"),
    ("13mm钳口", TokenKind.NECK_FINISH, "B-NECK"),
    ("20mm压盖", TokenKind.NECK_FINISH, "B-NECK"),
    ("20mm螺旋口", TokenKind.NECK_FINISH, "B-NECK"),
    ("13mm铝塑组合盖", TokenKind.STOPPER_CAP, "B-STOPPER"),
    ("20mm铝塑组合盖", TokenKind.STOPPER_CAP, "B-STOPPER"),
    ("13mm丁基胶塞", TokenKind.STOPPER_CAP, "B-STOPPER"),
    ("20mm覆膜胶塞", TokenKind.STOPPER_CAP, "B-STOPPER"),
    ("丁基胶塞", TokenKind.STOPPER_CAP, "B-STOPPER"),
    ("铝塑组合盖", TokenKind.STOPPER_CAP, "B-STOPPER"),
    ("管制注射剂瓶", TokenKind.VIAL_FORM, "B-VIAL"),
    ("管制西林瓶", TokenKind.VIAL_FORM, "B-VIAL"),
    ("模制输液瓶", TokenKind.VIAL_FORM, "B-VIAL"),
    ("模制瓶", TokenKind.VIAL_FORM, "B-VIAL"),
    ("西林瓶", TokenKind.VIAL_FORM, "B-VIAL"),
    ("安瓿瓶", TokenKind.VIAL_FORM, "B-VIAL"),
    ("冻干粉针", TokenKind.DRUG_CONTEXT, "B-CTX"),
    ("121℃灭菌", TokenKind.DRUG_CONTEXT, "B-CTX"),
    ("121c灭菌", TokenKind.DRUG_CONTEXT, "B-CTX"),
    ("冻干", TokenKind.DRUG_CONTEXT, "B-CTX"),
    ("灭菌", TokenKind.DRUG_CONTEXT, "B-CTX"),
    ("强碱", TokenKind.DRUG_CONTEXT, "B-CTX"),
)

CAPACITY_RE = re.compile(r"^(?:\d+(?:\.\d+)?)(?:r|ml)$", re.IGNORECASE)
NECK_MM_RE = re.compile(r"^(?:13|20|28|32)mm(?:钳口|压盖|螺旋口|胶塞|铝盖)?$", re.IGNORECASE)
PH_RE = re.compile(r"^ph\s*[:=]?\s*(\d+(?:\.\d+)?)$", re.IGNORECASE)
SEGMENT_RE = re.compile(
    r"ph\s*[:=]?\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?(?:r|ml|mm[钳压螺胶铝\u4e00-\u9fff]*)|[a-z0-9.]+|[\u4e00-\u9fff]+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NormalizedCharMap:
    cleaned_text: str
    raw_char_starts: tuple[int, ...]
    raw_char_ends: tuple[int, ...]
    char_to_byte_offsets: tuple[int, ...]
    had_bom: bool
    zero_width_count: int
    fullwidth_count: int


def build_char_byte_offsets(raw_text: str) -> tuple[int, ...]:
    offsets = [0]
    running = 0
    for ch in raw_text:
        running += len(ch.encode("utf-8"))
        offsets.append(running)
    return tuple(offsets)


def build_normalized_char_map(raw_query: str) -> NormalizedCharMap:
    """Normalize raw text while keeping exact [start, end) character span back-pointers."""
    char_to_byte = build_char_byte_offsets(raw_query)
    had_bom = raw_query.startswith("\ufeff")
    cleaned_chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    zw_count = 0
    fw_count = 0

    for idx, ch in enumerate(raw_query):
        if ch in ZERO_WIDTH_CHARS:
            zw_count += 1
            continue
        if unicodedata.category(ch) == "Mn":
            # Combining mark attaches to previous visible base character span.
            if ends:
                ends[-1] = idx + 1
            continue
        nfkc = unicodedata.normalize("NFKC", ch)
        if nfkc != ch:
            fw_count += 1
        for sub_ch in nfkc:
            cleaned_chars.append(sub_ch)
            starts.append(idx)
            ends.append(idx + 1)

    return NormalizedCharMap(
        cleaned_text="".join(cleaned_chars),
        raw_char_starts=tuple(starts),
        raw_char_ends=tuple(ends),
        char_to_byte_offsets=char_to_byte,
        had_bom=had_bom,
        zero_width_count=zw_count,
        fullwidth_count=fw_count,
    )


def _classify_segment(seg_lower: str) -> tuple[TokenKind, str]:
    if PH_RE.match(seg_lower):
        return TokenKind.DRUG_CONTEXT, "B-CTX"
    if CAPACITY_RE.match(seg_lower):
        return TokenKind.CAPACITY, "B-CAP"
    if NECK_MM_RE.match(seg_lower):
        return TokenKind.NECK_FINISH, "B-NECK"
    for phrase, kind, bio in DOMAIN_PHRASES:
        if seg_lower == phrase:
            return kind, bio
    return TokenKind.TERM, "O"


def lex_vial_query(raw_query: str) -> TokenizedQueryBundle:
    """Tokenize a procurement query with exact character and byte offsets."""
    if not isinstance(raw_query, str):
        raw_query = str(raw_query)

    cmap = build_normalized_char_map(raw_query)
    cleaned = cmap.cleaned_text
    cleaned_lower = cleaned.lower()
    occupied = [False] * len(cleaned)
    matched_spans: list[tuple[int, int, str, TokenKind, str]] = []

    # 1. Greedy longest-phrase match for known domain multi-word expressions.
    pos = 0
    while pos < len(cleaned):
        if occupied[pos] or cleaned[pos].isspace():
            pos += 1
            continue
        hit: tuple[int, int, str, TokenKind, str] | None = None
        for phrase, kind, bio in DOMAIN_PHRASES:
            end_pos = pos + len(phrase)
            if end_pos <= len(cleaned_lower) and cleaned_lower[pos:end_pos] == phrase:
                if phrase.isascii() and end_pos < len(cleaned_lower) and cleaned_lower[end_pos].isalnum():
                    continue
                if phrase.isascii() and pos > 0 and cleaned_lower[pos - 1].isalnum():
                    continue
                hit = (pos, end_pos, cleaned[pos:end_pos], kind, bio)
                break
        if hit is not None:
            s_i, e_i, _, _, _ = hit
            for k in range(s_i, e_i):
                occupied[k] = True
            matched_spans.append(hit)
            pos = e_i
        else:
            pos += 1

    # 2. Regex segmentation on remaining unconsumed spans.
    idx = 0
    while idx < len(cleaned):
        if occupied[idx]:
            idx += 1
            continue
        end_idx = idx
        while end_idx < len(cleaned) and not occupied[end_idx]:
            end_idx += 1
        chunk = cleaned[idx:end_idx]
        for m in SEGMENT_RE.finditer(chunk):
            s_i = idx + m.start()
            e_i = idx + m.end()
            seg_text = m.group(0)
            kind, bio = _classify_segment(seg_text.lower())
            matched_spans.append((s_i, e_i, seg_text, kind, bio))
        idx = end_idx

    matched_spans.sort(key=lambda item: item[0])

    tokens: list[MouthToken] = []
    capacities: list[str] = []
    necks: list[str] = []
    glass_aliases: list[str] = []
    extracted_ph: str | None = None
    mentions_lyo = False
    mentions_autoclave = False
    domain_count = 0

    for s_i, e_i, seg_text, kind, bio in matched_spans:
        raw_start = cmap.raw_char_starts[s_i]
        raw_end = cmap.raw_char_ends[e_i - 1]
        byte_start = cmap.char_to_byte_offsets[raw_start]
        byte_end = cmap.char_to_byte_offsets[raw_end]
        raw_slice = raw_query[raw_start:raw_end]
        norm_key = seg_text.strip().lower()
        tok = MouthToken(
            text=seg_text,
            normalized_key=norm_key,
            raw_slice=raw_slice,
            char_start=raw_start,
            char_end=raw_end,
            byte_start=byte_start,
            byte_end=byte_end,
            token_kind=kind,
            bio_tag=bio,
        )
        tokens.append(tok)

        if kind != TokenKind.TERM:
            domain_count += 1
        if kind == TokenKind.CAPACITY:
            capacities.append(seg_text.upper())
        elif kind == TokenKind.NECK_FINISH:
            necks.append(seg_text.lower())
        elif kind == TokenKind.GLASS_ALIAS:
            glass_aliases.append(seg_text)
        elif kind == TokenKind.DRUG_CONTEXT:
            ph_match = PH_RE.match(norm_key)
            if ph_match:
                extracted_ph = ph_match.group(1)
            if "冻干" in norm_key or "lyophil" in norm_key:
                mentions_lyo = True
            if "灭菌" in norm_key or "121" in norm_key:
                mentions_autoclave = True

    diagnostics: list[str] = []
    if not tokens:
        diagnostics.append("ERR_EMPTY_QUERY")
    if cmap.had_bom:
        diagnostics.append("INFO_BOM_STRIPPED")
    if cmap.zero_width_count > 0:
        diagnostics.append(f"INFO_ZERO_WIDTH_CLEANED:{cmap.zero_width_count}")
    if cmap.fullwidth_count > 0:
        diagnostics.append(f"INFO_FULLWIDTH_NFKC:{cmap.fullwidth_count}")

    return TokenizedQueryBundle(
        raw_query=raw_query,
        cleaned_query=cleaned,
        tokens=tuple(tokens),
        had_bom=cmap.had_bom,
        stripped_zero_width_count=cmap.zero_width_count,
        fullwidth_converted_count=cmap.fullwidth_count,
        extracted_capacities=tuple(dict.fromkeys(capacities)),
        extracted_necks=tuple(dict.fromkeys(necks)),
        extracted_glass_aliases=tuple(dict.fromkeys(glass_aliases)),
        extracted_ph=extracted_ph,
        mentions_lyophilization=mentions_lyo,
        mentions_autoclave=mentions_autoclave,
        domain_token_count=domain_count,
        diagnostics=tuple(diagnostics),
    )
