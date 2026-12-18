"""Zero-framework shared contracts, exceptions, runtime policies, and security primitives."""

from datapilot.core.contracts import (
    Additivity,
    ChartEncodings,
    ChartSpec,
    ChartType,
    ColumnMeta,
    DataObjectMeta,
    LogicalDataType,
    eligible_chart_types,
    validate_chart_eligibility,
)
from datapilot.core.errors import (
    DataPilotError,
    FailClosedError,
    FailureDisposition,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.core.policy import DEEP_POLICY, FAST_POLICY, HarnessPolicy
from datapilot.core.security import (
    CoreSettings,
    CredentialCipher,
    RowFilter,
    TableGrant,
    UserContext,
)

__all__ = [
    "Additivity",
    "ChartEncodings",
    "ChartSpec",
    "ChartType",
    "ColumnMeta",
    "CoreSettings",
    "CredentialCipher",
    "DEEP_POLICY",
    "DataObjectMeta",
    "DataPilotError",
    "FAST_POLICY",
    "FailClosedError",
    "FailureDisposition",
    "HarnessPolicy",
    "LogicalDataType",
    "RecoverableToolError",
    "RetryableTransientError",
    "RowFilter",
    "TableGrant",
    "UserContext",
    "eligible_chart_types",
    "validate_chart_eligibility",
]
