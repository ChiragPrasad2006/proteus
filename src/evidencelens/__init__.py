"""EvidenceLens - adversarial research engine (Phase 1 foundation)."""

from .config import Settings
from .llm_client import AsyncTokenBucket, HybridLLMClient, LLMUsage
from .schemas import (
    ArgumentBrief,
    EvidenceClaim,
    JudgeVerdict,
    ResearchFrame,
    ResearchMode,
    RubricScore,
    SourceTier,
    VerdictOutcome,
)
from .storage import EvidenceStore

__all__ = [
    "ArgumentBrief",
    "AsyncTokenBucket",
    "EvidenceClaim",
    "EvidenceStore",
    "HybridLLMClient",
    "JudgeVerdict",
    "LLMUsage",
    "ResearchFrame",
    "ResearchMode",
    "RubricScore",
    "Settings",
    "SourceTier",
    "VerdictOutcome",
]
