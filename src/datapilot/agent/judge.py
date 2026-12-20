"""Mandatory 0-Token number grounding hook with one rewrite and deterministic fallback."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from datapilot.agent.state import (
    DataExecutorProtocol,
    LlmRouterProtocol,
    ProtectedWorkingMemory,
)
from datapilot.core.contracts import DataObjectMeta
from datapilot.core.errors import DataPilotError
from datapilot.llm.config import ModelRole

type RewriteCallable = Callable[[str], Awaitable[tuple[str, int, int]]]

_REWRITE_SYSTEM_PROMPT = (
    "你是严谨的数据分析助手。请严格按照修正指令修订分析报告正文：\n"
    "1. 所有数字、百分比与变化幅度的引用必须严格来自已查询的有效数据对象，"
    "严禁编造或推测任何未出现的数据。\n"
    "2. 直接输出修订后的完整报告正文，不要输出思维过程或多余前缀。"
)


class GroundingOutcome(BaseModel):
    """Outcome of the end-of-loop 0-Token number grounding check."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    final_text: str
    grounding_passed: bool
    grounding_rewrite_count: int = Field(default=0, ge=0)
    used_deterministic_fallback: bool = False
    ungrounded_numbers: tuple[float, ...] = ()
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)


def _build_grounding_rewrite_instruction(
    ungrounded_numbers: Sequence[float],
    ungrounded_tokens: Sequence[str],
) -> str:
    tokens_display = ", ".join(ungrounded_tokens) if ungrounded_tokens else "无"
    nums_display = ", ".join(str(num) for num in ungrounded_numbers)
    return (
        "0-Token 数值溯源校验未通过。"
        "以下数字在当前有效查询结果（Parquet 数据对象）中不存在或无法推导：\n"
        f"- 未溯源原始写法：{tokens_display}\n"
        f"- 未溯源数值列表：[{nums_display}]\n"
        "请严格基于当前有效查询结果重写报告正文：删除或修正上述未溯源数字，"
        "严禁编造、估算或臆造任何未在查询结果中出现的数值与百分比。"
    )


def _format_objects_summary(
    objects: Sequence[DataObjectMeta],
    object_previews: Mapping[str, str] | None,
) -> str:
    blocks: list[str] = []
    for obj in objects:
        cols = ", ".join(f"{c.name}({c.data_type.value})" for c in obj.columns)
        header = f"- obj_id={obj.obj_id} | rows={obj.row_count} | columns=[{cols}]"
        preview = object_previews.get(obj.obj_id, "").strip() if object_previews else ""
        blocks.append(f"{header}\n{preview}" if preview else header)
    return "\n".join(blocks)


async def verify_and_ground_answer(
    llm_router: LlmRouterProtocol,
    data_executor: DataExecutorProtocol,
    *,
    question: str,
    draft_answer: str,
    working_memory: ProtectedWorkingMemory,
    object_previews: Mapping[str, str] | None = None,
    rewrite_fn: RewriteCallable | None = None,
) -> GroundingOutcome:
    """Verify prose numbers against Parquet DataObjects (1 rewrite, then deterministic fallback)."""
    objects = working_memory.data_objects
    if not objects:
        return GroundingOutcome(final_text=draft_answer, grounding_passed=True)

    initial_report = data_executor.verify_answer_numbers(draft_answer, objects)
    if initial_report.passed:
        return GroundingOutcome(final_text=draft_answer, grounding_passed=True)

    instruction = _build_grounding_rewrite_instruction(
        initial_report.ungrounded_numbers,
        initial_report.ungrounded_tokens,
    )
    prompt_tokens = 0
    completion_tokens = 0
    rewritten = ""
    try:
        if rewrite_fn is not None:
            rewritten, prompt_tokens, completion_tokens = await rewrite_fn(instruction)
        else:
            messages = [
                {"role": "system", "content": _REWRITE_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"## 用户问题\n{question.strip()}\n\n"
                        f"## 有效数据对象摘要\n"
                        f"{_format_objects_summary(objects, object_previews)}\n\n"
                        f"## 当前草稿\n{draft_answer}\n\n"
                        f"## 修正指令\n{instruction}"
                    ),
                },
            ]
            response = await llm_router.chat(ModelRole.REASONING, messages)
            rewritten = response.content
            prompt_tokens = response.prompt_tokens
            completion_tokens = response.completion_tokens
    except (DataPilotError, TimeoutError, ConnectionError, OSError, RuntimeError):
        rewritten = ""

    if rewritten.strip():
        recheck = data_executor.verify_answer_numbers(rewritten, objects)
        if recheck.passed:
            return GroundingOutcome(
                final_text=rewritten,
                grounding_passed=True,
                grounding_rewrite_count=1,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )
        ungrounded = recheck.ungrounded_numbers
    else:
        ungrounded = initial_report.ungrounded_numbers

    fallback_text = data_executor.format_grounded_fallback_summary(objects)
    return GroundingOutcome(
        final_text=fallback_text,
        grounding_passed=True,
        grounding_rewrite_count=1,
        used_deterministic_fallback=True,
        ungrounded_numbers=ungrounded,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


__all__ = ["GroundingOutcome", "RewriteCallable", "verify_and_ground_answer"]
