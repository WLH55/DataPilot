"""Offline unit tests for the 0-Token number grounding post-answer hook."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa

from datapilot.agent import ProtectedWorkingMemory, verify_and_ground_answer
from datapilot.core.contracts import Additivity
from datapilot.data.executor import DataExecutor
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage


class _FakeRewriteLlm:
    def __init__(self, responses: Sequence[ChatCompletionResult | Exception]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def chat(
        self,
        role: ModelRole,
        messages: Sequence[LlmMessage | Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ChatCompletionResult:
        del role, messages, tools, response_format, temperature, max_tokens
        self.calls += 1
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _make_wm(tmp_path: Path) -> tuple[DataExecutor, ProtectedWorkingMemory]:
    pq = ParquetStore(tmp_path / "pq")
    meta = pq.write_arrow_table(
        "obj_1",
        pa.table({"stat_date": ["2026-12-01", "2026-12-02"], "spend": [100.0, 250.0]}),
        source_kind="warehouse",
        column_additivity={"spend": Additivity.ADDITIVE},
    )
    return DataExecutor(pq), ProtectedWorkingMemory(data_objects=(meta,))


async def test_grounding_passes_without_llm_call_when_numbers_match(tmp_path: Path) -> None:
    executor, wm = _make_wm(tmp_path)
    llm = _FakeRewriteLlm([])
    out = await verify_and_ground_answer(
        llm,
        executor,
        question="花费是多少？",
        draft_answer="2026-12-01 花费 100.0，2026-12-02 花费 250.0。",
        working_memory=wm,
    )
    assert out.grounding_passed is True
    assert out.grounding_rewrite_count == 0
    assert out.used_deterministic_fallback is False
    assert llm.calls == 0


async def test_grounding_rewrites_once_on_hallucinated_number(tmp_path: Path) -> None:
    executor, wm = _make_wm(tmp_path)
    llm = _FakeRewriteLlm(
        [
            ChatCompletionResult(
                role=ModelRole.REASONING,
                model="fake",
                content="修正后：总花费 350.0。",
                prompt_tokens=20,
                completion_tokens=10,
                total_tokens=30,
                latency_ms=1.0,
                finish_reason="stop",
            )
        ]
    )
    out = await verify_and_ground_answer(
        llm,
        executor,
        question="总花费是多少？",
        draft_answer="总花费 9999.0。",
        working_memory=wm,
    )
    assert out.grounding_passed is True
    assert out.grounding_rewrite_count == 1
    assert out.used_deterministic_fallback is False
    assert out.final_text == "修正后：总花费 350.0。"
    assert out.prompt_tokens == 20 and out.completion_tokens == 10
    assert llm.calls == 1


async def test_grounding_falls_back_to_parquet_summary_when_rewrite_still_bad(
    tmp_path: Path,
) -> None:
    executor, wm = _make_wm(tmp_path)
    llm = _FakeRewriteLlm(
        [
            ChatCompletionResult(
                role=ModelRole.REASONING,
                model="fake",
                content="还是编造 8888.0。",
                prompt_tokens=15,
                completion_tokens=8,
                total_tokens=23,
                latency_ms=1.0,
                finish_reason="stop",
            )
        ]
    )
    out = await verify_and_ground_answer(
        llm,
        executor,
        question="总花费是多少？",
        draft_answer="编造 7777.0。",
        working_memory=wm,
    )
    assert out.grounding_passed is True
    assert out.grounding_rewrite_count == 1
    assert out.used_deterministic_fallback is True
    assert "obj_1" in out.final_text
    assert "100" in out.final_text and "250" in out.final_text


async def test_grounding_skips_check_when_no_data_objects(tmp_path: Path) -> None:
    executor = DataExecutor(ParquetStore(tmp_path / "pq"))
    llm = _FakeRewriteLlm([])
    out = await verify_and_ground_answer(
        llm,
        executor,
        question="你有哪些表？",
        draft_answer="当前没有授权表可用。",
        working_memory=ProtectedWorkingMemory(),
    )
    assert out.grounding_passed is True
    assert out.grounding_rewrite_count == 0
    assert out.final_text == "当前没有授权表可用。"
    assert llm.calls == 0
