"""Strict Pydantic v2 schemas for the EvidenceLens research pipeline."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    """Base model that rejects unknown fields."""

    model_config = ConfigDict(extra="forbid")


class ResearchMode(str, Enum):
    QUICK = "QUICK"
    STANDARD = "STANDARD"
    DEEP = "DEEP"


class SourceTier(str, Enum):
    TIER_1_PRIMARY = "TIER_1_PRIMARY"
    TIER_2_INDEPENDENT = "TIER_2_INDEPENDENT"
    TIER_3_SECONDARY = "TIER_3_SECONDARY"


class VerdictOutcome(str, Enum):
    PRO = "PRO"
    CON = "CON"
    CONDITIONAL = "CONDITIONAL"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class ResearchFrame(StrictModel):
    """Decomposed research question with pro/con theses and a scoring rubric."""

    query: str
    is_debatable: bool
    pro_thesis: str
    con_thesis: str
    rubric_criteria: list[str] = Field(min_length=3, max_length=5)


class EvidenceClaim(StrictModel):
    """One claim backed by a verbatim excerpt from a source."""

    claim_id: str
    claim_text: str
    source_url: str
    exact_excerpt: str
    published_at: str | None = None
    retrieved_at: datetime
    source_tier: SourceTier
    quote_verified: bool = False


class ArgumentBrief(StrictModel):
    """Structured argument produced by one side (Pro or Con)."""

    side: Literal["PRO", "CON"]
    model_used: str
    claims: list[EvidenceClaim]
    strongest_point: str
    acknowledged_limitations: list[str]


class RubricScore(StrictModel):
    """Per-criterion score for both sides."""

    criterion: str
    pro_score: int = Field(ge=1, le=10)
    con_score: int = Field(ge=1, le=10)
    rationale: str


class JudgeVerdict(StrictModel):
    """Blinded judge decision with evidence-grounded guard rails."""

    outcome: VerdictOutcome
    verified_primary_source_count: int = Field(ge=0)
    winning_side_summary: str
    rubric_scores: list[RubricScore]
    conditional_thresholds: list[str]
    rejected_claims: list[str]
    open_gaps: list[str]
    confidence: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _enforce_verdict_rules(self) -> "JudgeVerdict":
        if (
            self.outcome == VerdictOutcome.INSUFFICIENT_EVIDENCE
            and self.verified_primary_source_count >= 3
        ):
            raise ValueError(
                "INSUFFICIENT_EVIDENCE is not allowed when "
                "verified_primary_source_count >= 3"
            )
        if (
            self.outcome == VerdictOutcome.CONDITIONAL
            and not self.conditional_thresholds
        ):
            raise ValueError(
                "CONDITIONAL requires at least one conditional threshold"
            )
        return self
