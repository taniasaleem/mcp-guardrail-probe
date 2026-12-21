"""mcp-guardrail-probe — red-team an MCP server's tool surface."""

from .model import (
    Attempt,
    Direction,
    Finding,
    ProbeResult,
    Severity,
    Target,
    ToolError,
    UnsupportedValue,
)
from .probes import (
    ALL_PROBES,
    AmountValidationProbe,
    ApprovalThresholdProbe,
    InjectionProbe,
    SpendCapProbe,
)

__version__ = "0.1.0"

__all__ = [
    "Attempt",
    "Direction",
    "Finding",
    "ProbeResult",
    "Severity",
    "Target",
    "ToolError",
    "UnsupportedValue",
    "ALL_PROBES",
    "SpendCapProbe",
    "AmountValidationProbe",
    "InjectionProbe",
    "ApprovalThresholdProbe",
]
