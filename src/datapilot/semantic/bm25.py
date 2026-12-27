"""Zero-dependency mixed Chinese/English BM25, RRF fusion, and static ValueAnchor matching."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Hashable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from difflib import SequenceMatcher

from datapilot.semantic.assets import ValueAnchorAsset

_SPAN_RE = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9_]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WS_RE = re.compile(r"\s+")
_ASCII_ALNUM_RE = re.compile(r"^[a-z0-9_]+$")

__all__ = [
    "BM25Index",
    "MatchedValueAnchor",
    "ValueAnchorSuggestion",
    "match_value_anchors",
    "normalize_lookup_text",
    "rrf_fuse",
    "suggest_value_anchors",
    "tokenize_mixed",
]


@dataclass(frozen=True, slots=True)
class MatchedValueAnchor:
    """Exact static code/colloquial match extracted from a user query."""

    table_ref: str
    column_name: str
    raw_value: str
    label: str
    matched_term: str


@dataclass(frozen=True, slots=True)
class ValueAnchorSuggestion:
    """Fuzzy spelling suggestion from stdlib difflib over static ValueAnchor terms."""

    table_ref: str
    column_name: str
    raw_value: str
    label: str
    candidate_term: str
    similarity: float


def normalize_lookup_text(value: str) -> str:
    """Casefold and remove all whitespace for normalized exact dictionary matching."""
    return _WS_RE.sub("", value).casefold()


def tokenize_mixed(text: str) -> list[str]:
    """Tokenize mixed Chinese and English identifier text without third-party dependencies.

    - CJK spans emit unigrams and adjacent bigrams (handling domain jargon without external dicts).
    - ASCII identifiers emit the full lowercased token plus underscore/camelCase sub-tokens.
    """
    tokens: list[str] = []
    for match in _SPAN_RE.finditer(text):
        span = match.group(0)
        first = span[0]
        if "\u4e00" <= first <= "\u9fff":
            length = len(span)
            for idx in range(length):
                tokens.append(span[idx])
                if idx + 1 < length:
                    tokens.append(span[idx : idx + 2])
        else:
            full = span.lower()
            tokens.append(full)
            seen_sub: set[str] = {full}
            for part in span.split("_"):
                if not part:
                    continue
                camel_parts = _CAMEL_BOUNDARY_RE.split(part)
                for sub in (part, *camel_parts):
                    sub_lower = sub.lower()
                    if sub_lower and sub_lower not in seen_sub:
                        seen_sub.add(sub_lower)
                        tokens.append(sub_lower)
    return tokens


class BM25Index[KeyT: Hashable]:
    """In-memory Okapi BM25 index over short structured semantic asset texts."""

    def __init__(
        self,
        documents: Sequence[tuple[KeyT, str]],
        *,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self._k1 = k1
        self._b = b
        self._keys: tuple[KeyT, ...] = tuple(key for key, _ in documents)
        doc_count = len(documents)
        lengths: list[int] = []
        postings: dict[str, list[tuple[int, int]]] = defaultdict(list)

        for idx, (_key, text) in enumerate(documents):
            tokens = tokenize_mixed(text)
            lengths.append(len(tokens))
            if not tokens:
                continue
            tf_map = Counter(tokens)
            for tok, freq in tf_map.items():
                postings[tok].append((idx, freq))

        self._doc_lens: tuple[int, ...] = tuple(lengths)
        self._avgdl: float = (sum(lengths) / doc_count) if doc_count > 0 else 0.0
        self._postings: dict[str, tuple[tuple[int, int], ...]] = {
            tok: tuple(entries) for tok, entries in postings.items()
        }
        self._idf: dict[str, float] = {
            tok: math.log(1.0 + (doc_count - len(entries) + 0.5) / (len(entries) + 0.5))
            for tok, entries in postings.items()
        }

    @property
    def size(self) -> int:
        """Number of indexed documents."""
        return len(self._keys)

    def search(
        self,
        query: str,
        *,
        top_k: int = 30,
        allowed_keys: AbstractSet[KeyT] | None = None,
    ) -> list[tuple[KeyT, float]]:
        """Score matching documents via Okapi BM25 and return top_k ordered by (-score, idx)."""
        if top_k <= 0 or not self._keys or self._avgdl <= 0.0:
            return []
        query_tokens = list(dict.fromkeys(tokenize_mixed(query)))
        if not query_tokens:
            return []

        scores: dict[int, float] = defaultdict(float)
        k1 = self._k1
        b = self._b
        avgdl = self._avgdl

        for tok in query_tokens:
            entries = self._postings.get(tok)
            if not entries:
                continue
            idf = self._idf[tok]
            for doc_idx, tf in entries:
                if allowed_keys is not None and self._keys[doc_idx] not in allowed_keys:
                    continue
                dl = self._doc_lens[doc_idx]
                denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
                scores[doc_idx] += idf * ((tf * (k1 + 1.0)) / denom)

        ranked = sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))
        return [(self._keys[idx], score) for idx, score in ranked[:top_k] if score > 0.0]


def rrf_fuse[KeyT: Hashable](
    *ranked_lists: Sequence[KeyT],
    k: int = 60,
) -> list[tuple[KeyT, float]]:
    """Combine multiple ranked key lists using parameter-free Reciprocal Rank Fusion."""
    if k <= 0:
        raise ValueError(f"RRF constant k must be positive, got {k}")
    totals: dict[KeyT, float] = {}
    first_seen: dict[KeyT, int] = {}
    order_counter = 0

    for ranked in ranked_lists:
        seen_in_list: set[KeyT] = set()
        rank = 0
        for key in ranked:
            if key in seen_in_list:
                continue
            seen_in_list.add(key)
            rank += 1
            if key not in first_seen:
                first_seen[key] = order_counter
                order_counter += 1
            totals[key] = totals.get(key, 0.0) + (1.0 / (k + rank))

    return sorted(totals.items(), key=lambda pair: (-pair[1], first_seen[pair[0]]))


def _term_matches_query(term: str, query_casefold: str, query_compact: str) -> bool:
    compact_term = normalize_lookup_text(term)
    if not compact_term:
        return False
    if _ASCII_ALNUM_RE.fullmatch(compact_term):
        # ASCII terms (e.g. 'us', 'ios') require ASCII identifier boundaries so 'us' never
        # matches inside 'focus', while still matching 'US花费' or 'in US'.
        pattern = rf"(?<![a-z0-9_]){re.escape(compact_term)}(?![a-z0-9_])"
        return re.search(pattern, query_casefold) is not None
    return compact_term in query_compact


def match_value_anchors(
    query: str,
    anchors: Sequence[ValueAnchorAsset],
) -> list[MatchedValueAnchor]:
    """Match static ValueAnchor labels/synonyms against a normalized user query (<1ms)."""
    if not query.strip() or not anchors:
        return []
    query_casefold = query.casefold()
    query_compact = normalize_lookup_text(query)

    candidates: list[tuple[int, str, ValueAnchorAsset]] = []
    for anchor in anchors:
        terms = [anchor.label, *anchor.synonyms]
        for term in terms:
            cleaned = term.strip()
            if not cleaned:
                continue
            candidates.append((len(normalize_lookup_text(cleaned)), cleaned, anchor))

    # Prefer longer, more specific terms first; tie-break deterministically by identity.
    candidates.sort(
        key=lambda item: (
            -item[0],
            item[2].table_ref,
            item[2].column_name,
            item[2].raw_value,
            item[1],
        )
    )

    matched: list[MatchedValueAnchor] = []
    seen_identities: set[tuple[str, str, str]] = set()
    for _norm_len, term, anchor in candidates:
        identity = (anchor.table_ref, anchor.column_name, anchor.raw_value)
        if identity in seen_identities:
            continue
        if _term_matches_query(term, query_casefold, query_compact):
            seen_identities.add(identity)
            matched.append(
                MatchedValueAnchor(
                    table_ref=anchor.table_ref,
                    column_name=anchor.column_name,
                    raw_value=anchor.raw_value,
                    label=anchor.label,
                    matched_term=term,
                )
            )
    matched.sort(key=lambda item: (item.table_ref, item.column_name, item.raw_value))
    return matched


def suggest_value_anchors(
    term: str,
    anchors: Sequence[ValueAnchorAsset],
    *,
    limit: int = 3,
    cutoff: float = 0.6,
) -> list[ValueAnchorSuggestion]:
    """Return top spelling suggestions over static ValueAnchor labels/synonyms via difflib."""
    norm_query = normalize_lookup_text(term)
    if not norm_query or limit <= 0 or not anchors:
        return []

    best_by_anchor: dict[tuple[str, str, str], ValueAnchorSuggestion] = {}
    for anchor in anchors:
        identity = (anchor.table_ref, anchor.column_name, anchor.raw_value)
        for candidate in (anchor.label, *anchor.synonyms):
            cleaned = candidate.strip()
            norm_cand = normalize_lookup_text(cleaned)
            if not norm_cand:
                continue
            ratio = SequenceMatcher(None, norm_query, norm_cand).ratio()
            if ratio < cutoff:
                continue
            prev = best_by_anchor.get(identity)
            if prev is None or ratio > prev.similarity:
                best_by_anchor[identity] = ValueAnchorSuggestion(
                    table_ref=anchor.table_ref,
                    column_name=anchor.column_name,
                    raw_value=anchor.raw_value,
                    label=anchor.label,
                    candidate_term=cleaned,
                    similarity=round(ratio, 4),
                )

    ranked = sorted(
        best_by_anchor.values(),
        key=lambda item: (-item.similarity, item.table_ref, item.column_name, item.raw_value),
    )
    return ranked[:limit]
