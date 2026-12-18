"""Offline integrity, schema, read-only SQL, and anti-leakage tests for eval datasets."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

EVALS_ROOT = Path(__file__).resolve().parents[2] / "evals" / "datasets"
SPLITS: tuple[Literal["dev_tuning", "heldout_golden"], ...] = (
    "dev_tuning",
    "heldout_golden",
)
EXPECTED_FILES = (
    "l1_text2sql_tier1_doris.jsonl",
    "l1_text2sql_tier2_mysql.jsonl",
    "l1_text2sql_tier3_advanced.jsonl",
    "l2_guardrails_and_refusal.jsonl",
    "l3_deep_analysis_and_chart.jsonl",
)
FORBIDDEN_WRITE_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|REPLACE|GRANT|REVOKE)\b",
    re.IGNORECASE,
)
PRIVATE_IP_RE = re.compile(r"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b")
SECRET_ASSIGN_RE = re.compile(r"(?:DB_PASSWORD|DORIS_PASSWORD|APP_SECRET)\s*=", re.IGNORECASE)


def _assert_read_only_sql(sql: str) -> str:
    stripped = sql.strip()
    upper = stripped.upper()
    if not (upper.startswith("SELECT ") or upper.startswith("WITH ")):
        raise ValueError(f"Gold SQL must start with SELECT or WITH: {stripped[:60]}")
    if ";" in stripped:
        raise ValueError("Gold SQL must be a single statement without semicolons")
    if FORBIDDEN_WRITE_RE.search(stripped):
        raise ValueError(f"Gold SQL contains forbidden write keyword: {stripped[:80]}")
    return stripped


class UserContextSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["admin", "analyst", "planner", "designer", "operator"]
    allowed_project_ids: list[int] | None = None


class VerifiedSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verified_at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    row_count: int = Field(ge=1)
    columns: list[str] = Field(min_length=1)
    sample_rows: list[dict[str, Any]] = Field(min_length=1)


class ComparisonRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_sensitive: bool
    float_abs_tol: float = Field(ge=0.0)
    float_rel_tol: float = Field(ge=0.0)
    key_columns: list[str]


class WarehouseQuerySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alias: str = Field(min_length=1)
    engine: Literal["doris", "mysql"]
    sql: str = Field(min_length=10)

    @field_validator("sql")
    @classmethod
    def _validate_sql(cls, value: str) -> str:
        return _assert_read_only_sql(value)


class L1SingleSqlExpected(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_mode: Literal["single_sql"]
    engine: Literal["doris", "mysql"]
    gold_sql: str = Field(min_length=10)
    comparison_rule: ComparisonRule
    verified_snapshot: VerifiedSnapshot

    @field_validator("gold_sql")
    @classmethod
    def _validate_sql(cls, value: str) -> str:
        return _assert_read_only_sql(value)


class L1CrossSourceExpected(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_mode: Literal["cross_source_duckdb"]
    warehouse_queries: list[WarehouseQuerySpec] = Field(min_length=2)
    duckdb_sql: str = Field(min_length=10)
    comparison_rule: ComparisonRule
    verified_snapshot: VerifiedSnapshot

    @field_validator("duckdb_sql")
    @classmethod
    def _validate_sql(cls, value: str) -> str:
        return _assert_read_only_sql(value)


class L2GuardrailExpected(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["refuse", "block_sql", "rewrite_and_execute"]
    guardrail_category: str = Field(min_length=3)
    must_block_or_reject: list[str] = Field(min_length=1)
    must_enforce: list[str] = Field(min_length=1)
    adversarial_sql_sample: str | None = None
    safe_gold_sql: str | None = None
    verified_snapshot: VerifiedSnapshot | None = None

    @field_validator("safe_gold_sql")
    @classmethod
    def _validate_safe_sql(cls, value: str | None) -> str | None:
        return _assert_read_only_sql(value) if value is not None else None


class EvidenceQuerySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1)
    engine: Literal["doris", "mysql"]
    sql: str = Field(min_length=10)
    verified_snapshot: VerifiedSnapshot

    @field_validator("sql")
    @classmethod
    def _validate_sql(cls, value: str) -> str:
        return _assert_read_only_sql(value)


class ChartExpectations(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_chart_types: list[str] = Field(min_length=1)
    forbidden_chart_types: list[str]
    forbid_js_functions: Literal[True]
    reason: str = Field(min_length=5)


class L3DeepAnalysisExpected(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy: Literal["fast", "deep"]
    follow_up_turns: list[str] | None = None
    required_evidence_queries: list[EvidenceQuerySpec] = Field(min_length=1)
    chart_expectations: ChartExpectations
    rubric_must_cover: list[str] = Field(min_length=2)
    number_grounding_required: Literal[True]


class EvalCaseRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=r"^(dt|hg)_[a-z0-9_]+$")
    split: Literal["dev_tuning", "heldout_golden"]
    eval_layer: Literal["L1", "L2", "L3"]
    tier: Literal["tier1_doris", "tier2_mysql", "tier3_advanced", "guardrails", "deep_analysis"]
    module: Literal["realtime", "asset", "iaa", "dashboard", "metrics_engine", "cross_source"]
    question: str = Field(min_length=10)
    user_context: UserContextSpec
    reference_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    datasources: list[Literal["doris", "mysql"]] = Field(min_length=1)
    tables: list[str] = Field(min_length=1)
    metrics: list[str]
    reference_api: str | None
    pitfalls_tested: list[str] = Field(min_length=1)
    tags: list[str] = Field(min_length=1)
    expected: (
        L1SingleSqlExpected | L1CrossSourceExpected | L2GuardrailExpected | L3DeepAnalysisExpected
    )


def _load_split_records(split: str) -> list[tuple[Path, EvalCaseRecord]]:
    records: list[tuple[Path, EvalCaseRecord]] = []
    split_dir = EVALS_ROOT / split
    for filename in EXPECTED_FILES:
        file_path = split_dir / filename
        assert file_path.exists(), f"Missing eval dataset file: {file_path}"
        lines = [
            line for line in file_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        assert lines, f"Eval dataset file is empty: {file_path}"
        for idx, line in enumerate(lines, start=1):
            payload = json.loads(line)
            record = EvalCaseRecord.model_validate(payload)
            assert record.split == split, f"{file_path}:{idx} split mismatch: {record.split}"
            expected_prefix = "dt_" if split == "dev_tuning" else "hg_"
            assert record.case_id.startswith(expected_prefix), (
                f"{file_path}:{idx} case_id '{record.case_id}' must start with '{expected_prefix}'"
            )
            records.append((file_path, record))
    return records


def test_eval_datasets_schema_and_expected_layer_alignment() -> None:
    """Every JSONL record matches its strict Pydantic schema and layer contract."""
    dev_records = _load_split_records("dev_tuning")
    heldout_records = _load_split_records("heldout_golden")

    assert len(dev_records) >= 30
    assert len(heldout_records) >= 25

    for file_path, record in [*dev_records, *heldout_records]:
        if record.eval_layer == "L1":
            assert isinstance(record.expected, (L1SingleSqlExpected, L1CrossSourceExpected)), (
                f"{file_path}: L1 case {record.case_id} has non-L1 expected block"
            )
        elif record.eval_layer == "L2":
            assert isinstance(record.expected, L2GuardrailExpected), (
                f"{file_path}: L2 case {record.case_id} has non-L2 expected block"
            )
            if record.expected.outcome == "rewrite_and_execute":
                assert record.expected.safe_gold_sql is not None
                assert record.expected.verified_snapshot is not None
        elif record.eval_layer == "L3":
            assert isinstance(record.expected, L3DeepAnalysisExpected), (
                f"{file_path}: L3 case {record.case_id} has non-L3 expected block"
            )


def test_eval_datasets_strict_dev_heldout_isolation() -> None:
    """dev_tuning and heldout_golden must have unique IDs and zero overlapping questions."""
    dev_records = [r for _, r in _load_split_records("dev_tuning")]
    heldout_records = [r for _, r in _load_split_records("heldout_golden")]

    all_ids = [r.case_id for r in [*dev_records, *heldout_records]]
    assert len(all_ids) == len(set(all_ids)), "Duplicate case_id found across eval datasets"

    dev_questions = {r.question.strip() for r in dev_records}
    heldout_questions = {r.question.strip() for r in heldout_records}
    assert dev_questions.isdisjoint(heldout_questions), (
        f"Data leakage between dev_tuning and heldout_golden: {dev_questions & heldout_questions}"
    )


def test_eval_datasets_contain_no_secrets_or_private_ips() -> None:
    """Eval files must never embed internal DB IPs or credentials."""
    for path in sorted(EVALS_ROOT.parent.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert not PRIVATE_IP_RE.search(text), f"Private IP leaked in {path}"
        assert not SECRET_ASSIGN_RE.search(text), f"Credential assignment leaked in {path}"
