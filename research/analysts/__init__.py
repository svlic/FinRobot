"""Modular research analyst package."""

from ..config import Settings
from ..prompts import FINDINGS, FOCUS, METHODS, SCOPES, format_rules
from ..prompts import build_instructions as instructions
from ..web import ComplexityError, ResearchError, respond
from .context import (
    cash_flow_model,
    context_for,
    data_sources,
    method_for,
    method_options,
)
from .runner import (
    DEADLINE,
    GATEWAY_TIMEOUT,
    MAX_DEPTH,
    MAX_REQUESTS,
    MAX_SEARCHES,
    READ_TIMEOUT,
    analyze,
    defer_follow_up,
    failure,
    record_search,
    remaining,
    retry_delay,
    split,
    unit,
)
from .validator import (
    Assumptions,
    CycleAssumptions,
    DiscountRates,
    OutputError,
    _topics,
    validate,
)

__all__ = [
    "DEADLINE",
    "FINDINGS",
    "FOCUS",
    "GATEWAY_TIMEOUT",
    "MAX_DEPTH",
    "MAX_REQUESTS",
    "MAX_SEARCHES",
    "METHODS",
    "READ_TIMEOUT",
    "SCOPES",
    "Assumptions",
    "ComplexityError",
    "CycleAssumptions",
    "DiscountRates",
    "OutputError",
    "ResearchError",
    "Settings",
    "_topics",
    "analyze",
    "cash_flow_model",
    "context_for",
    "data_sources",
    "defer_follow_up",
    "failure",
    "format_rules",
    "instructions",
    "method_for",
    "method_options",
    "record_search",
    "remaining",
    "respond",
    "retry_delay",
    "split",
    "unit",
    "validate",
]
