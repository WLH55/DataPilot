"""Per-collection same-ID RRF hybrid semantic retriever and Fail-Closed answerability pre-check."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Text, and_, cast, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from datapilot.core.contracts import Additivity
from datapilot.core.errors import FailClosedError
from datapilot.core.security import RowFilter
from datapilot.data.guardrails.models import TableGuardrailSpec
from datapilot.db.tables import (
    semantic_columns,
    semantic_embeddings,
    semantic_events,
    semantic_fewshots,
    semantic_metrics,
    semantic_rules,
    semantic_tables,
    semantic_terms,
    value_anchors,
)
from datapilot.semantic.models import (
    AnswerabilityResult,
    BusinessEvent,
    BusinessRule,
    CertifiedFewShot,
    ColumnCatalogEntry,
    EmbeddingProvider,
    RetrievedContext,
    SemanticMetric,
    SemanticTerm,
    TableCatalogEntry,
    ValueAnchor,
)
from datapilot.semantic.store import (
    row_to_anchor,
    row_to_column,
    row_to_event,
    row_to_fewshot,
    row_to_metric,
    row_to_rule,
    row_to_table,
    row_to_term,
)

type EntityExtractor = Callable[[str], Awaitable[Sequence[str]]]

_ACTIVE_CATALOG_STATUSES = ("certified", "draft")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}")
_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_QUERY_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "what",
        "show",
        "give",
        "find",
        "tell",
        "check",
        "get",
        "query",
        "list",
        "compare",
        "please",
        "during",
        "by",
        "in",
        "of",
        "on",
        "to",
        "vs",
        "last",
        "past",
        "recent",
        "week",
        "month",
        "year",
        "today",
        "yesterday",
        "how",
        "many",
        "much",
        "帮我",
        "查一下",
        "查询",
        "看一下",
        "统计",
        "分析",
        "最近",
        "上周",
        "上个月",
        "昨天",
        "今天",
        "多少",
        "一下",
        "什么",
        "哪些",
        "请问",
    }
)


def rrf_fuse(
    rankings: Sequence[Sequence[str]],
    *,
    k: int = 60,
    weights: Sequence[float] | None = None,
) -> list[tuple[str, float]]:
    """Fuse multiple ranked lists of homogeneous asset IDs via Reciprocal Rank Fusion."""
    if k < 1:
        raise ValueError("RRF constant k must be >= 1.")
    channel_weights = list(weights) if weights is not None else [1.0 for _ in range(len(rankings))]
    if len(channel_weights) != len(rankings):
        raise ValueError("weights length must match rankings length.")
    if any(w < 0.0 for w in channel_weights):
        raise ValueError("RRF channel weights must be non-negative.")

    scores: dict[str, float] = {}
    for ranking, weight in zip(rankings, channel_weights, strict=True):
        if weight == 0.0:
            continue
        seen_in_channel: set[str] = set()
        rank = 0
        for raw_id in ranking:
            item_id = raw_id.strip()
            if not item_id or item_id in seen_in_channel:
                continue
            seen_in_channel.add(item_id)
            rank += 1
            scores[item_id] = scores.get(item_id, 0.0) + (weight / (k + rank))

    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _extract_query_tokens(text: str, *, max_tokens: int = 12) -> tuple[str, ...]:
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.finditer(text.strip()):
        tok = match.group(0).lower()
        if len(tok) < 2 or tok in _QUERY_STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
        if len(tokens) >= max_tokens:
            break
    return tuple(tokens)


def _text_matches_needle(haystack_lower: str, needle_lower: str) -> bool:
    if not needle_lower or not haystack_lower:
        return False
    if needle_lower.isascii():
        pattern = rf"(?<![a-z0-9_]){re.escape(needle_lower)}(?![a-z0-9_])"
        return bool(re.search(pattern, haystack_lower))
    return needle_lower in haystack_lower


def _lexical_match_score(
    question_lower: str,
    tokens: Sequence[str],
    fields: Sequence[str],
    synonyms: Sequence[str] = (),
) -> float:
    score = 0.0
    all_texts = [f.strip().lower() for f in fields if f and f.strip()]
    syn_texts = [s.strip().lower() for s in synonyms if s and s.strip()]
    for idx, text in enumerate(all_texts):
        boost = 2.0 if idx == 0 else 1.2
        if len(text) >= 2 and _text_matches_needle(question_lower, text):
            score += 3.0 * boost
        for tok in tokens:
            if tok == text:
                score += 2.5 * boost
            elif tok in text:
                score += 1.0 * boost
    for syn in syn_texts:
        if len(syn) >= 2 and _text_matches_needle(question_lower, syn):
            score += 2.5
        for tok in tokens:
            if tok == syn:
                score += 2.0
            elif tok in syn:
                score += 0.8
    return score


def _entity_matches_fields(
    entity_lower: str,
    fields: Sequence[str],
    synonyms: Sequence[str] = (),
) -> bool:
    spaced_entity = entity_lower.replace("_", " ")
    for raw in (*fields, *synonyms):
        text = raw.strip().lower()
        if not text:
            continue
        spaced_text = text.replace("_", " ")
        if (
            entity_lower == text
            or spaced_entity == spaced_text
            or _text_matches_needle(text, entity_lower)
            or _text_matches_needle(spaced_text, spaced_entity)
        ):
            return True
    return False


def _anchor_match_score(question_lower: str, tokens: set[str], anchor: ValueAnchor) -> float:
    norm = anchor.normalized_value.strip().lower()
    label = (anchor.display_label or "").strip().lower()
    if norm in tokens:
        return 3.0
    if len(norm) >= 2 and _text_matches_needle(question_lower, norm):
        return 2.5
    if label and len(label) >= 2 and _text_matches_needle(question_lower, label):
        return 2.2
    for tok in tokens:
        if len(tok) >= 3 and (tok in norm or (label and tok in label)):
            return 1.0
    return 0.0


def _build_text_predicates(
    question: str,
    question_lower: str,
    tokens: Sequence[str],
    text_columns: Sequence[Any],
    *,
    synonyms_col: Any | None = None,
) -> Any:
    clauses: list[Any] = []
    for col in text_columns:
        clauses.append(func.similarity(col, question) > 0.1)
        clauses.append(
            and_(
                func.length(col) >= 2,
                func.strpos(literal(question_lower), func.lower(col)) > 0,
            )
        )
        for tok in tokens:
            clauses.append(col.ilike(f"%{_escape_like(tok)}%", escape="\\"))
    if synonyms_col is not None:
        syn_text = cast(synonyms_col, Text)
        for tok in tokens:
            clauses.append(syn_text.ilike(f"%{_escape_like(tok)}%", escape="\\"))
        syn_elem = func.jsonb_array_elements_text(synonyms_col).table_valued("value")
        clauses.append(
            exists(
                select(literal(1))
                .select_from(syn_elem)
                .where(
                    and_(
                        func.length(syn_elem.c.value) >= 2,
                        or_(
                            func.strpos(literal(question_lower), func.lower(syn_elem.c.value)) > 0,
                            func.similarity(syn_elem.c.value, question) > 0.2,
                        ),
                    )
                )
            )
        )
    return or_(*clauses) if clauses else literal(False)


class SemanticRetriever:
    """Hybrid per-collection semantic retriever with no-Embed fallback and Fail-Closed pre-check."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        embedder: EmbeddingProvider | None = None,
        vector_match_max_distance: float = 0.35,
    ) -> None:
        self._engine = engine
        self._embedder = embedder
        self._vector_match_max_distance = vector_match_max_distance

    async def _embed_if_enabled(self, texts: Sequence[str]) -> list[list[float]] | None:
        if self._embedder is None or not self._embedder.is_embed_configured:
            return None
        return await self._embedder.embed_if_configured(texts)

    async def _vector_rank(
        self,
        conn: AsyncConnection,
        collections: tuple[str, ...],
        query_vector: list[float] | None,
        *,
        limit: int,
        project_to_table: bool = False,
    ) -> list[str]:
        if not query_vector or limit < 1:
            return []
        dist = semantic_embeddings.c.embedding.cosine_distance(query_vector)
        stmt = (
            select(
                semantic_embeddings.c.collection,
                semantic_embeddings.c.asset_id,
                semantic_embeddings.c.parent_table_id,
                dist.label("distance"),
            )
            .where(
                and_(
                    semantic_embeddings.c.collection.in_(collections),
                    semantic_embeddings.c.dimensions == len(query_vector),
                )
            )
            .order_by(dist.asc())
            .limit(limit)
        )
        rows = (await conn.execute(stmt)).mappings().all()
        ranked: list[str] = []
        seen: set[str] = set()
        for row in rows:
            target = (
                (row["parent_table_id"] if str(row["collection"]) == "column" else row["asset_id"])
                if project_to_table
                else row["asset_id"]
            )
            if not target:
                continue
            target_id = str(target)
            if target_id not in seen:
                seen.add(target_id)
                ranked.append(target_id)
        return ranked

    async def _search_metrics_lexical(
        self, conn: AsyncConnection, question: str, tokens: Sequence[str], *, limit: int
    ) -> tuple[list[str], dict[str, SemanticMetric]]:
        q_lower = question.lower()
        pred = _build_text_predicates(
            question,
            q_lower,
            tokens,
            (
                semantic_metrics.c.name,
                semantic_metrics.c.display_name,
                semantic_metrics.c.description,
            ),
            synonyms_col=semantic_metrics.c.synonyms,
        )
        stmt = (
            select(semantic_metrics)
            .where(and_(semantic_metrics.c.status.in_(_ACTIVE_CATALOG_STATUSES), pred))
            .limit(max(limit * 5, 30))
        )
        rows = (await conn.execute(stmt)).mappings().all()
        scored: list[tuple[float, str, SemanticMetric]] = []
        for row in rows:
            metric = row_to_metric(row)
            score = _lexical_match_score(
                q_lower,
                tokens,
                (metric.name, metric.display_name, metric.description),
                metric.synonyms,
            )
            if score > 0.0:
                scored.append((score, metric.id, metric))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [item[1] for item in scored[:limit]], {item[1]: item[2] for item in scored}

    async def _search_terms_lexical(
        self, conn: AsyncConnection, question: str, tokens: Sequence[str], *, limit: int
    ) -> tuple[list[str], dict[str, SemanticTerm]]:
        q_lower = question.lower()
        pred = _build_text_predicates(
            question,
            q_lower,
            tokens,
            (semantic_terms.c.name, semantic_terms.c.display_name, semantic_terms.c.description),
            synonyms_col=semantic_terms.c.synonyms,
        )
        stmt = (
            select(semantic_terms)
            .where(and_(semantic_terms.c.status.in_(_ACTIVE_CATALOG_STATUSES), pred))
            .limit(max(limit * 5, 30))
        )
        rows = (await conn.execute(stmt)).mappings().all()
        scored: list[tuple[float, str, SemanticTerm]] = []
        for row in rows:
            term = row_to_term(row)
            score = _lexical_match_score(
                q_lower,
                tokens,
                (term.name, term.display_name, term.description),
                term.synonyms,
            )
            if score > 0.0:
                scored.append((score, term.id, term))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [item[1] for item in scored[:limit]], {item[1]: item[2] for item in scored}

    async def _search_fewshots_lexical(
        self, conn: AsyncConnection, question: str, tokens: Sequence[str], *, limit: int
    ) -> tuple[list[str], dict[str, CertifiedFewShot]]:
        q_lower = question.lower()
        pred = _build_text_predicates(
            question,
            q_lower,
            tokens,
            (semantic_fewshots.c.question, semantic_fewshots.c.notes),
        )
        stmt = (
            select(semantic_fewshots)
            .where(and_(semantic_fewshots.c.status.in_(_ACTIVE_CATALOG_STATUSES), pred))
            .limit(max(limit * 5, 25))
        )
        rows = (await conn.execute(stmt)).mappings().all()
        scored: list[tuple[float, str, CertifiedFewShot]] = []
        for row in rows:
            shot = row_to_fewshot(row)
            score = _lexical_match_score(q_lower, tokens, (shot.question, shot.notes))
            if score > 0.0:
                scored.append((score, shot.id, shot))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [item[1] for item in scored[:limit]], {item[1]: item[2] for item in scored}

    async def _search_tables_lexical(
        self,
        conn: AsyncConnection,
        question: str,
        tokens: Sequence[str],
        *,
        datasource_id: str | None,
        limit: int,
    ) -> list[str]:
        q_lower = question.lower()
        tbl_pred = _build_text_predicates(
            question,
            q_lower,
            tokens,
            (
                semantic_tables.c.table_fqn,
                semantic_tables.c.display_name,
                semantic_tables.c.description,
            ),
            synonyms_col=semantic_tables.c.synonyms,
        )
        tbl_conds: list[Any] = [
            semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
            tbl_pred,
        ]
        if datasource_id is not None:
            tbl_conds.append(semantic_tables.c.datasource_id == datasource_id)
        tbl_rows = (
            (await conn.execute(select(semantic_tables).where(and_(*tbl_conds)).limit(50)))
            .mappings()
            .all()
        )

        col_pred = _build_text_predicates(
            question,
            q_lower,
            tokens,
            (semantic_columns.c.column_name, semantic_columns.c.description),
            synonyms_col=semantic_columns.c.synonyms,
        )
        col_stmt = (
            select(
                semantic_columns.c.table_id,
                semantic_columns.c.column_name,
                semantic_columns.c.description,
                semantic_columns.c.synonyms,
            )
            .select_from(
                semantic_columns.join(
                    semantic_tables, semantic_columns.c.table_id == semantic_tables.c.id
                )
            )
            .where(
                and_(
                    semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                    *(
                        [semantic_tables.c.datasource_id == datasource_id]
                        if datasource_id is not None
                        else []
                    ),
                    col_pred,
                )
            )
            .limit(80)
        )
        col_rows = (await conn.execute(col_stmt)).mappings().all()

        table_scores: dict[str, float] = {}
        for row in tbl_rows:
            tid = str(row["id"])
            score = _lexical_match_score(
                q_lower,
                tokens,
                (
                    str(row["table_fqn"] or ""),
                    str(row["display_name"] or ""),
                    str(row["description"] or ""),
                ),
                [str(s) for s in (row["synonyms"] or ())],
            )
            if score > 0.0:
                table_scores[tid] = table_scores.get(tid, 0.0) + score
        for row in col_rows:
            tid = str(row["table_id"])
            score = _lexical_match_score(
                q_lower,
                tokens,
                (str(row["column_name"] or ""), str(row["description"] or "")),
                [str(s) for s in (row["synonyms"] or ())],
            )
            if score > 0.0:
                table_scores[tid] = table_scores.get(tid, 0.0) + (0.8 * score)

        ranked = sorted(table_scores.items(), key=lambda pair: (-pair[1], pair[0]))
        return [tid for tid, _ in ranked[:limit]]

    async def _search_value_anchors(
        self,
        conn: AsyncConnection,
        question: str,
        tokens: Sequence[str],
        *,
        datasource_id: str | None,
        limit: int = 20,
    ) -> list[ValueAnchor]:
        q_lower = question.lower()
        token_set = set(tokens)
        match_clauses: list[Any] = [
            and_(
                func.length(value_anchors.c.normalized_value) >= 2,
                func.strpos(literal(q_lower), value_anchors.c.normalized_value) > 0,
            ),
            and_(
                value_anchors.c.display_label.is_not(None),
                func.length(value_anchors.c.display_label) >= 2,
                func.strpos(literal(q_lower), func.lower(value_anchors.c.display_label)) > 0,
            ),
            func.similarity(value_anchors.c.normalized_value, q_lower) > 0.3,
        ]
        if tokens:
            match_clauses.append(value_anchors.c.normalized_value.in_(list(tokens)))
            for tok in tokens:
                match_clauses.append(
                    value_anchors.c.normalized_value.ilike(f"%{_escape_like(tok)}%", escape="\\")
                )

        conds: list[Any] = [
            semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
            or_(*match_clauses),
        ]
        if datasource_id is not None:
            conds.append(semantic_tables.c.datasource_id == datasource_id)

        stmt = (
            select(value_anchors)
            .select_from(
                value_anchors.join(
                    semantic_tables, value_anchors.c.table_id == semantic_tables.c.id
                )
            )
            .where(and_(*conds))
            .order_by(value_anchors.c.frequency.desc())
            .limit(max(limit * 3, 40))
        )
        rows = (await conn.execute(stmt)).mappings().all()
        scored: list[tuple[float, int, ValueAnchor]] = []
        for row in rows:
            anchor = row_to_anchor(row)
            score = _anchor_match_score(q_lower, token_set, anchor)
            if score > 0.0:
                scored.append((score, anchor.frequency, anchor))
        scored.sort(key=lambda item: (-item[0], -item[1], item[2].table_fqn, item[2].raw_value))
        return [item[2] for item in scored[:limit]]

    async def _fetch_by_ids(
        self,
        conn: AsyncConnection,
        table: Any,
        ids: Sequence[str],
        *,
        datasource_id: str | None = None,
    ) -> dict[str, Mapping[Any, Any]]:
        if not ids:
            return {}
        conds: list[Any] = [
            table.c.id.in_(list(ids)),
            table.c.status.in_(_ACTIVE_CATALOG_STATUSES),
        ]
        if datasource_id is not None and hasattr(table.c, "datasource_id"):
            conds.append(table.c.datasource_id == datasource_id)
        rows = (await conn.execute(select(table).where(and_(*conds)))).mappings().all()
        return {str(row["id"]): row for row in rows}

    async def _hydrate_tables(
        self, conn: AsyncConnection, table_rows: Sequence[Mapping[Any, Any]]
    ) -> list[TableCatalogEntry]:
        if not table_rows:
            return []
        table_ids = [str(row["id"]) for row in table_rows]
        col_stmt = (
            select(semantic_columns)
            .where(semantic_columns.c.table_id.in_(table_ids))
            .order_by(
                semantic_columns.c.ordinal_position.asc(),
                semantic_columns.c.column_name.asc(),
            )
        )
        cols_by_table: dict[str, list[ColumnCatalogEntry]] = {tid: [] for tid in table_ids}
        for crow in (await conn.execute(col_stmt)).mappings().all():
            cols_by_table[str(crow["table_id"])].append(row_to_column(crow))
        return [row_to_table(row, cols_by_table.get(str(row["id"]), ())) for row in table_rows]

    def _build_table_specs(
        self,
        tables: Sequence[TableCatalogEntry],
        metrics: Sequence[SemanticMetric],
    ) -> dict[str, TableGuardrailSpec]:
        filters_by_table: dict[str, list[RowFilter]] = {}
        additivity_by_table: dict[str, dict[str, Additivity]] = {}
        for metric in metrics:
            for route in metric.routes:
                fqn = route.table_fqn
                bucket = filters_by_table.setdefault(fqn, [])
                bucket.extend(metric.default_filters)
                bucket.extend(route.filters)
                expr_col = (route.expression or metric.expression).strip().lower()
                if metric.additivity is not Additivity.NONE and _SIMPLE_IDENT_RE.match(expr_col):
                    additivity_by_table.setdefault(fqn, {}).setdefault(expr_col, metric.additivity)

        specs: dict[str, TableGuardrailSpec] = {}
        for tbl in tables:
            extra_filters = tuple(filters_by_table.get(tbl.table_fqn, ()))
            spec = tbl.to_guardrail_spec(extra_required_filters=extra_filters)
            metric_add = additivity_by_table.get(tbl.table_fqn)
            if metric_add:
                table_col_names = {col.column_name for col in tbl.columns}
                merged_add = dict(spec.column_additivity)
                changed = False
                for col_name, additivity in metric_add.items():
                    if col_name in table_col_names and col_name not in merged_add:
                        merged_add[col_name] = additivity
                        changed = True
                if changed:
                    spec = spec.model_copy(update={"column_additivity": merged_add})
            specs[tbl.table_fqn] = spec
        return specs

    async def retrieve_context(
        self,
        question: str,
        *,
        datasource_id: str | None = None,
        date_range: tuple[datetime, datetime] | None = None,
        table_limit: int = 6,
        metric_limit: int = 5,
        term_limit: int = 5,
        fewshot_limit: int = 3,
        catalog_fallback_max_tables: int = 50,
    ) -> RetrievedContext:
        """Run per-collection same-ID RRF hybrid retrieval with deterministic expansion."""
        cleaned_question = question.strip()
        if not cleaned_question:
            return RetrievedContext()
        tokens = _extract_query_tokens(cleaned_question)
        vectors = await self._embed_if_enabled([cleaned_question])
        query_vector = vectors[0] if vectors and vectors[0] else None

        async with self._engine.connect() as conn:
            # 1. Metrics bucket (metric_id only)
            vec_metric_ids = await self._vector_rank(
                conn, ("metric",), query_vector, limit=max(metric_limit * 3, 15)
            )
            lex_metric_ids, lex_metric_map = await self._search_metrics_lexical(
                conn, cleaned_question, tokens, limit=max(metric_limit * 3, 15)
            )
            top_metric_ids = [
                mid for mid, _ in rrf_fuse([vec_metric_ids, lex_metric_ids])[:metric_limit]
            ]
            missing_metric_ids = [mid for mid in top_metric_ids if mid not in lex_metric_map]
            fetched_metrics = await self._fetch_by_ids(conn, semantic_metrics, missing_metric_ids)
            final_metrics = tuple(
                lex_metric_map[mid]
                if mid in lex_metric_map
                else row_to_metric(fetched_metrics[mid])
                for mid in top_metric_ids
                if mid in lex_metric_map or mid in fetched_metrics
            )

            # 2. Terms bucket (term_id only)
            vec_term_ids = await self._vector_rank(
                conn, ("term",), query_vector, limit=max(term_limit * 3, 15)
            )
            lex_term_ids, lex_term_map = await self._search_terms_lexical(
                conn, cleaned_question, tokens, limit=max(term_limit * 3, 15)
            )
            top_term_ids = [tid for tid, _ in rrf_fuse([vec_term_ids, lex_term_ids])[:term_limit]]
            missing_term_ids = [tid for tid in top_term_ids if tid not in lex_term_map]
            fetched_terms = await self._fetch_by_ids(conn, semantic_terms, missing_term_ids)
            final_terms = tuple(
                lex_term_map[tid] if tid in lex_term_map else row_to_term(fetched_terms[tid])
                for tid in top_term_ids
                if tid in lex_term_map or tid in fetched_terms
            )

            # 3. Few-shot bucket (fewshot_id only)
            vec_shot_ids = await self._vector_rank(
                conn, ("fewshot",), query_vector, limit=max(fewshot_limit * 3, 12)
            )
            lex_shot_ids, lex_shot_map = await self._search_fewshots_lexical(
                conn, cleaned_question, tokens, limit=max(fewshot_limit * 3, 12)
            )
            top_shot_ids = [
                sid for sid, _ in rrf_fuse([vec_shot_ids, lex_shot_ids])[:fewshot_limit]
            ]
            missing_shot_ids = [sid for sid in top_shot_ids if sid not in lex_shot_map]
            fetched_shots = await self._fetch_by_ids(conn, semantic_fewshots, missing_shot_ids)
            final_fewshots = tuple(
                lex_shot_map[sid] if sid in lex_shot_map else row_to_fewshot(fetched_shots[sid])
                for sid in top_shot_ids
                if sid in lex_shot_map or sid in fetched_shots
            )

            # 4. Tables bucket (all 3 signals projected onto same table_id space)
            vec_table_ids = await self._vector_rank(
                conn,
                ("table", "column"),
                query_vector,
                limit=max(table_limit * 4, 24),
                project_to_table=True,
            )
            lex_table_ids = await self._search_tables_lexical(
                conn,
                cleaned_question,
                tokens,
                datasource_id=datasource_id,
                limit=max(table_limit * 3, 18),
            )
            matched_anchors = await self._search_value_anchors(
                conn, cleaned_question, tokens, datasource_id=datasource_id
            )
            anchor_table_ids = list(
                dict.fromkeys(anchor.table_id for anchor in matched_anchors if anchor.table_id)
            )
            top_table_ids = [
                tid
                for tid, _ in rrf_fuse(
                    [vec_table_ids, lex_table_ids, anchor_table_ids],
                    weights=[1.0, 1.0, 1.5],
                )[:table_limit]
            ]

            table_rows_map = await self._fetch_by_ids(
                conn, semantic_tables, top_table_ids, datasource_id=datasource_id
            )
            ordered_table_rows: list[Mapping[Any, Any]] = [
                table_rows_map[tid] for tid in top_table_ids if tid in table_rows_map
            ]

            # 5. Deterministic expansion: metric routes[] tables
            existing_fqns = {str(row["table_fqn"]).lower() for row in ordered_table_rows}
            route_fqns = list(
                dict.fromkeys(
                    route.table_fqn
                    for metric in final_metrics
                    for route in sorted(metric.routes, key=lambda r: r.priority)
                    if route.table_fqn not in existing_fqns
                )
            )
            if route_fqns:
                route_conds: list[Any] = [
                    semantic_tables.c.table_fqn.in_(route_fqns),
                    semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                ]
                if datasource_id is not None:
                    route_conds.append(semantic_tables.c.datasource_id == datasource_id)
                route_rows = (
                    (await conn.execute(select(semantic_tables).where(and_(*route_conds))))
                    .mappings()
                    .all()
                )
                by_fqn = {str(row["table_fqn"]).lower(): row for row in route_rows}
                for fqn in route_fqns:
                    if fqn in by_fqn:
                        ordered_table_rows.append(by_fqn[fqn])
                        existing_fqns.add(fqn)

            final_tables = tuple(await self._hydrate_tables(conn, ordered_table_rows))
            final_table_fqns = {tbl.table_fqn.lower() for tbl in final_tables}
            final_metric_names = {metric.name.lower() for metric in final_metrics}

            # 6. Deterministic expansion: active business rules matching tables or metrics
            rule_rows = (
                (
                    await conn.execute(
                        select(semantic_rules)
                        .where(semantic_rules.c.status == "active")
                        .order_by(semantic_rules.c.rule_key.asc())
                    )
                )
                .mappings()
                .all()
            )
            matched_rules: list[BusinessRule] = []
            for rrow in rule_rows:
                rule = row_to_rule(rrow)
                rule_tables = {t.lower() for t in rule.applies_to_tables}
                rule_metrics = {m.lower() for m in rule.applies_to_metrics}
                has_targets = bool(rule_tables or rule_metrics)
                if not has_targets:
                    matched_rules.append(rule)
                elif (rule_tables & final_table_fqns) or (rule_metrics & final_metric_names):
                    matched_rules.append(rule)

            # 7. Deterministic expansion: active events overlapping date_range
            matched_events: list[BusinessEvent] = []
            if date_range is not None:
                start_dt, end_dt = date_range
                ev_stmt = (
                    select(semantic_events)
                    .where(
                        and_(
                            semantic_events.c.status == "active",
                            semantic_events.c.start_time <= end_dt,
                            or_(
                                semantic_events.c.end_time.is_(None),
                                semantic_events.c.end_time >= start_dt,
                            ),
                        )
                    )
                    .order_by(semantic_events.c.start_time.asc())
                )
                for erow in (await conn.execute(ev_stmt)).mappings().all():
                    event = row_to_event(erow)
                    event_tables = {t.lower() for t in event.affected_tables}
                    event_metrics = {m.lower() for m in event.affected_metrics}
                    has_targets = bool(event_tables or event_metrics)
                    if (
                        not has_targets
                        or not (final_table_fqns or final_metric_names)
                        or (event_tables & final_table_fqns)
                        or (event_metrics & final_metric_names)
                    ):
                        matched_events.append(event)

            # 8. No-Embed compact catalog directory fallback (<= catalog_fallback_max_tables)
            catalog_directory: tuple[str, ...] = ()
            if self._embedder is None or not self._embedder.is_embed_configured:
                dir_conds: list[Any] = [semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES)]
                if datasource_id is not None:
                    dir_conds.append(semantic_tables.c.datasource_id == datasource_id)
                dir_stmt = (
                    select(
                        semantic_tables.c.table_fqn,
                        semantic_tables.c.display_name,
                        semantic_tables.c.description,
                    )
                    .where(and_(*dir_conds))
                    .order_by(semantic_tables.c.table_fqn.asc())
                    .limit(catalog_fallback_max_tables + 1)
                )
                dir_rows = (await conn.execute(dir_stmt)).mappings().all()
                if 0 < len(dir_rows) <= catalog_fallback_max_tables:
                    entries: list[str] = []
                    for drow in dir_rows:
                        fqn = str(drow["table_fqn"])
                        raw_desc = (
                            str(drow["description"] or "").strip()
                            or str(drow["display_name"] or "").strip()
                            or "no description"
                        )
                        short_desc = raw_desc[:120]
                        entries.append(f"{fqn}: {short_desc}")
                    catalog_directory = tuple(entries)

        table_specs = self._build_table_specs(final_tables, final_metrics)
        return RetrievedContext(
            tables=final_tables,
            table_specs=table_specs,
            terms=final_terms,
            metrics=final_metrics,
            rules=tuple(matched_rules),
            events=tuple(matched_events),
            value_anchors=tuple(matched_anchors),
            fewshots=final_fewshots,
            catalog_directory=catalog_directory,
        )

    async def _entity_covered_in_db(
        self,
        conn: AsyncConnection,
        entity: str,
        entity_vector: list[float] | None,
    ) -> bool:
        ent_lower = entity.strip().lower()
        ent_spaced = ent_lower.replace("_", " ")
        ent_underscore = ent_lower.replace(" ", "_")
        like_patterns = tuple(
            dict.fromkeys(
                f"%{_escape_like(pat)}%" for pat in (ent_lower, ent_spaced, ent_underscore) if pat
            )
        )

        def _any_ilike(col: Any) -> Any:
            return or_(*(col.ilike(pat, escape="\\") for pat in like_patterns))

        # 1. Tables
        tbl_stmt = (
            select(
                semantic_tables.c.table_fqn,
                semantic_tables.c.display_name,
                semantic_tables.c.description,
                semantic_tables.c.synonyms,
            )
            .where(
                and_(
                    semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                    or_(
                        _any_ilike(semantic_tables.c.table_fqn),
                        _any_ilike(semantic_tables.c.display_name),
                        _any_ilike(semantic_tables.c.description),
                        _any_ilike(cast(semantic_tables.c.synonyms, Text)),
                    ),
                )
            )
            .limit(10)
        )
        for row in (await conn.execute(tbl_stmt)).mappings().all():
            if _entity_matches_fields(
                ent_lower,
                (
                    str(row["table_fqn"] or ""),
                    str(row["display_name"] or ""),
                    str(row["description"] or ""),
                ),
                [str(s) for s in (row["synonyms"] or ())],
            ):
                return True

        # 2. Columns
        col_stmt = (
            select(
                semantic_columns.c.column_name,
                semantic_columns.c.description,
                semantic_columns.c.synonyms,
            )
            .select_from(
                semantic_columns.join(
                    semantic_tables, semantic_columns.c.table_id == semantic_tables.c.id
                )
            )
            .where(
                and_(
                    semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                    or_(
                        _any_ilike(semantic_columns.c.column_name),
                        _any_ilike(semantic_columns.c.description),
                        _any_ilike(cast(semantic_columns.c.synonyms, Text)),
                    ),
                )
            )
            .limit(10)
        )
        for row in (await conn.execute(col_stmt)).mappings().all():
            if _entity_matches_fields(
                ent_lower,
                (str(row["column_name"] or ""), str(row["description"] or "")),
                [str(s) for s in (row["synonyms"] or ())],
            ):
                return True

        # 3. Terms
        term_stmt = (
            select(
                semantic_terms.c.name,
                semantic_terms.c.display_name,
                semantic_terms.c.description,
                semantic_terms.c.synonyms,
            )
            .where(
                and_(
                    semantic_terms.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                    or_(
                        _any_ilike(semantic_terms.c.name),
                        _any_ilike(semantic_terms.c.display_name),
                        _any_ilike(semantic_terms.c.description),
                        _any_ilike(cast(semantic_terms.c.synonyms, Text)),
                    ),
                )
            )
            .limit(10)
        )
        for row in (await conn.execute(term_stmt)).mappings().all():
            if _entity_matches_fields(
                ent_lower,
                (
                    str(row["name"] or ""),
                    str(row["display_name"] or ""),
                    str(row["description"] or ""),
                ),
                [str(s) for s in (row["synonyms"] or ())],
            ):
                return True

        # 4. Metrics
        metric_stmt = (
            select(
                semantic_metrics.c.name,
                semantic_metrics.c.display_name,
                semantic_metrics.c.description,
                semantic_metrics.c.synonyms,
            )
            .where(
                and_(
                    semantic_metrics.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                    or_(
                        _any_ilike(semantic_metrics.c.name),
                        _any_ilike(semantic_metrics.c.display_name),
                        _any_ilike(semantic_metrics.c.description),
                        _any_ilike(cast(semantic_metrics.c.synonyms, Text)),
                    ),
                )
            )
            .limit(10)
        )
        for row in (await conn.execute(metric_stmt)).mappings().all():
            if _entity_matches_fields(
                ent_lower,
                (
                    str(row["name"] or ""),
                    str(row["display_name"] or ""),
                    str(row["description"] or ""),
                ),
                [str(s) for s in (row["synonyms"] or ())],
            ):
                return True

        # 5. Value anchors literal rescue
        anchor_stmt = (
            select(value_anchors)
            .select_from(
                value_anchors.join(
                    semantic_tables, value_anchors.c.table_id == semantic_tables.c.id
                )
            )
            .where(
                and_(
                    semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                    or_(
                        value_anchors.c.normalized_value == ent_lower,
                        _any_ilike(value_anchors.c.normalized_value),
                        _any_ilike(value_anchors.c.display_label),
                    ),
                )
            )
            .limit(10)
        )
        for row in (await conn.execute(anchor_stmt)).mappings().all():
            anchor = row_to_anchor(row)
            if _entity_matches_fields(
                ent_lower,
                (anchor.normalized_value, anchor.raw_value, anchor.display_label or ""),
            ):
                return True

        # 6. Optional vector match rescue (only active/non-drifted assets eligible)
        if entity_vector:
            dist = semantic_embeddings.c.embedding.cosine_distance(entity_vector)
            active_asset_pred = or_(
                and_(
                    semantic_embeddings.c.collection == "table",
                    exists(
                        select(literal(1)).where(
                            and_(
                                semantic_tables.c.id == semantic_embeddings.c.asset_id,
                                semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                            )
                        )
                    ),
                ),
                and_(
                    semantic_embeddings.c.collection == "column",
                    exists(
                        select(literal(1))
                        .select_from(
                            semantic_columns.join(
                                semantic_tables,
                                semantic_columns.c.table_id == semantic_tables.c.id,
                            )
                        )
                        .where(
                            and_(
                                semantic_columns.c.id == semantic_embeddings.c.asset_id,
                                semantic_columns.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                                semantic_tables.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                            )
                        )
                    ),
                ),
                and_(
                    semantic_embeddings.c.collection == "term",
                    exists(
                        select(literal(1)).where(
                            and_(
                                semantic_terms.c.id == semantic_embeddings.c.asset_id,
                                semantic_terms.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                            )
                        )
                    ),
                ),
                and_(
                    semantic_embeddings.c.collection == "metric",
                    exists(
                        select(literal(1)).where(
                            and_(
                                semantic_metrics.c.id == semantic_embeddings.c.asset_id,
                                semantic_metrics.c.status.in_(_ACTIVE_CATALOG_STATUSES),
                            )
                        )
                    ),
                ),
            )
            vec_stmt = (
                select(dist.label("distance"))
                .where(
                    and_(
                        semantic_embeddings.c.collection.in_(("table", "column", "term", "metric")),
                        semantic_embeddings.c.dimensions == len(entity_vector),
                        active_asset_pred,
                    )
                )
                .order_by(dist.asc())
                .limit(1)
            )
            vec_row = (await conn.execute(vec_stmt)).mappings().one_or_none()
            if (
                vec_row is not None
                and float(vec_row["distance"]) <= self._vector_match_max_distance
            ):
                return True

        return False

    async def check_answerable(
        self,
        question: str,
        *,
        entity_extractor: EntityExtractor | None = None,
        min_coverage: float = 1.0,
    ) -> AnswerabilityResult:
        """Fail-closed entity coverage check across semantic catalog and value_anchors."""
        if not (0.0 <= min_coverage <= 1.0):
            raise ValueError("min_coverage must be within [0.0, 1.0].")

        if entity_extractor is not None:
            try:
                raw_entities = await entity_extractor(question)
            except FailClosedError:
                raise
            except Exception as exc:
                raise FailClosedError(
                    "ANSWERABILITY_EXTRACTION_FAILED",
                    f"Entity extraction failed during answerability pre-check: {exc}",
                ) from exc
        else:
            raw_entities = _extract_query_tokens(question)

        seen_lower: set[str] = set()
        required: list[str] = []
        for raw in raw_entities:
            cleaned = str(raw).strip()
            key = cleaned.lower()
            if cleaned and key not in seen_lower:
                seen_lower.add(key)
                required.append(cleaned)

        if not required:
            return AnswerabilityResult(
                answerable=False,
                coverage=0.0,
                required_entities=(),
                covered_entities=(),
                missing_entities=(),
                reason="No verifiable business entities were extracted from the question.",
            )

        entity_vectors = await self._embed_if_enabled(required)
        covered: list[str] = []
        missing: list[str] = []
        async with self._engine.connect() as conn:
            for idx, entity in enumerate(required):
                vec = (
                    entity_vectors[idx]
                    if entity_vectors is not None and idx < len(entity_vectors)
                    else None
                )
                if await self._entity_covered_in_db(conn, entity, vec):
                    covered.append(entity)
                else:
                    missing.append(entity)

        coverage = round(len(covered) / len(required), 4)
        answerable = coverage >= min_coverage
        reason = (
            "All required entities covered by semantic catalog."
            if answerable
            else f"Insufficient semantic coverage ({coverage:.2%}); missing: {', '.join(missing)}"
        )
        return AnswerabilityResult(
            answerable=answerable,
            coverage=coverage,
            required_entities=tuple(required),
            covered_entities=tuple(covered),
            missing_entities=tuple(missing),
            reason=reason,
        )
