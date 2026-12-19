"""Offline Phase 1 tests: schemas, SQLite store, token bucket, LLM client."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import litellm
import pytest
from pydantic import ValidationError

from evidencelens.config import Settings
from evidencelens.llm_client import AsyncTokenBucket, HybridLLMClient, LLMUsage
from evidencelens.schemas import (
    ArgumentBrief,
    EvidenceClaim,
    JudgeVerdict,
    ResearchFrame,
    ResearchMode,
    RubricScore,
    SourceTier,
    VerdictOutcome,
)
from evidencelens.storage import EvidenceStore


def _verdict(**overrides):
    data = {
        "outcome": VerdictOutcome.PRO,
        "verified_primary_source_count": 3,
        "winning_side_summary": "Pro side is better supported.",
        "rubric_scores": [
            {
                "criterion": "evidence_quality",
                "pro_score": 8,
                "con_score": 5,
                "rationale": "More primary sources.",
            }
        ],
        "conditional_thresholds": [],
        "rejected_claims": [],
        "open_gaps": ["Long-term data"],
        "confidence": 0.8,
    }
    data.update(overrides)
    return data


def _fake_response(content: str, prompt_tokens: int = 10, completion_tokens: int = 5):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
        ),
    )


def _settings(**overrides) -> Settings:
    base = {
        "nvidia_nim_api_key": "test-nim-key",
        "openrouter_api_key": "test-or-key",
        "nim_rpm_limit": 600,
        "max_retries": 3,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


# --- Schemas ----------------------------------------------------------------


def test_judge_verdict_valid_pro():
    verdict = JudgeVerdict.model_validate(_verdict())
    assert verdict.outcome == VerdictOutcome.PRO
    assert verdict.confidence == 0.8


def test_judge_verdict_insufficient_evidence_rejects_three_plus_sources():
    with pytest.raises(ValidationError):
        JudgeVerdict.model_validate(
            _verdict(
                outcome=VerdictOutcome.INSUFFICIENT_EVIDENCE,
                verified_primary_source_count=3,
            )
        )
    with pytest.raises(ValidationError):
        JudgeVerdict.model_validate(
            _verdict(
                outcome=VerdictOutcome.INSUFFICIENT_EVIDENCE,
                verified_primary_source_count=5,
            )
        )


def test_judge_verdict_insufficient_evidence_allows_two_sources():
    verdict = JudgeVerdict.model_validate(
        _verdict(
            outcome=VerdictOutcome.INSUFFICIENT_EVIDENCE,
            verified_primary_source_count=2,
        )
    )
    assert verdict.outcome == VerdictOutcome.INSUFFICIENT_EVIDENCE


def test_judge_verdict_conditional_requires_thresholds():
    with pytest.raises(ValidationError):
        JudgeVerdict.model_validate(
            _verdict(outcome=VerdictOutcome.CONDITIONAL, conditional_thresholds=[])
        )
    verdict = JudgeVerdict.model_validate(
        _verdict(
            outcome=VerdictOutcome.CONDITIONAL,
            conditional_thresholds=["Only if cost drops below $50/MWh"],
        )
    )
    assert verdict.conditional_thresholds


def test_judge_verdict_rejects_unknown_fields_and_bad_ranges():
    with pytest.raises(ValidationError):
        JudgeVerdict.model_validate(_verdict(extra_field="nope"))
    with pytest.raises(ValidationError):
        JudgeVerdict.model_validate(_verdict(confidence=1.5))
    with pytest.raises(ValidationError):
        JudgeVerdict.model_validate(
            _verdict(
                rubric_scores=[
                    {
                        "criterion": "c",
                        "pro_score": 0,
                        "con_score": 11,
                        "rationale": "bad",
                    }
                ]
            )
        )


def test_research_frame_requires_three_to_five_criteria():
    frame = ResearchFrame(
        query="Is X good?",
        is_debatable=True,
        pro_thesis="Yes",
        con_thesis="No",
        rubric_criteria=["a", "b", "c"],
    )
    assert len(frame.rubric_criteria) == 3
    with pytest.raises(ValidationError):
        ResearchFrame(
            query="Is X good?",
            is_debatable=True,
            pro_thesis="Yes",
            con_thesis="No",
            rubric_criteria=["a", "b"],
        )
    with pytest.raises(ValidationError):
        ResearchFrame(
            query="Is X good?",
            is_debatable=True,
            pro_thesis="Yes",
            con_thesis="No",
            rubric_criteria=["a", "b", "c", "d", "e", "f"],
        )


def test_claim_and_brief_models_validate():
    claim = EvidenceClaim(
        claim_id="c1",
        claim_text="X grew 10%.",
        source_url="https://example.org/report",
        exact_excerpt="X grew 10% in 2025.",
        retrieved_at="2026-01-01T00:00:00Z",
        source_tier=SourceTier.TIER_1_PRIMARY,
    )
    assert claim.quote_verified is False
    brief = ArgumentBrief(
        side="PRO",
        model_used="nvidia_nim/test",
        claims=[claim],
        strongest_point="Primary data.",
        acknowledged_limitations=["Small sample"],
    )
    assert brief.side == "PRO"
    assert ResearchMode.DEEP.value == "DEEP"
    assert RubricScore(
        criterion="c", pro_score=1, con_score=10, rationale="r"
    ).con_score == 10


# --- SQLite storage ---------------------------------------------------------


def test_store_round_trip(tmp_path):
    store = EvidenceStore(tmp_path / "phase1.db")
    store.init_db()

    run = store.create_run("Is nuclear power needed?", ResearchMode.STANDARD.value)
    run_id = run["run_id"]
    assert run["status"] == "PENDING"

    frame = ResearchFrame(
        query="Is nuclear power needed?",
        is_debatable=True,
        pro_thesis="Yes",
        con_thesis="No",
        rubric_criteria=["cost", "emissions", "reliability"],
    )
    frame_id = store.save_stage_output(run_id, "frame", frame)
    verdict = JudgeVerdict.model_validate(_verdict())
    verdict_id = store.save_stage_output(
        run_id,
        "judge",
        verdict,
        model_used="openrouter/test",
        prompt_tokens=100,
        completion_tokens=50,
        latency_ms=12.5,
    )
    assert verdict_id > frame_id > 0

    stages = store.get_run_stages(run_id)
    assert [s["stage_name"] for s in stages] == ["frame", "judge"]
    assert stages[0]["payload"] == json.loads(frame.model_dump_json())
    assert stages[1]["payload"] == json.loads(verdict.model_dump_json())
    assert stages[1]["model_used"] == "openrouter/test"
    assert stages[1]["prompt_tokens"] == 100
    assert stages[1]["completion_tokens"] == 50
    assert stages[1]["latency_ms"] == pytest.approx(12.5)

    assert store.update_run_status(run_id, "COMPLETED") is True
    assert store.update_run_status("missing-run", "COMPLETED") is False
    assert store.get_run(run_id)["status"] == "COMPLETED"

    with pytest.raises(TypeError):
        store.save_stage_output(run_id, "bad", {"not": "a model"})  # type: ignore[arg-type]


def test_store_enforces_foreign_keys_and_wal(tmp_path):
    import sqlite3

    db_path = tmp_path / "fk.db"
    store = EvidenceStore(db_path)

    with pytest.raises(sqlite3.IntegrityError):
        store.save_stage_output(
            "does-not-exist",
            "frame",
            ResearchFrame(
                query="q",
                is_debatable=False,
                pro_thesis="p",
                con_thesis="c",
                rubric_criteria=["a", "b", "c"],
            ),
        )
    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


# --- AsyncTokenBucket -------------------------------------------------------


async def test_token_bucket_spaces_concurrent_calls():
    bucket = AsyncTokenBucket(rpm=600)  # 0.1s interval, burst 1
    stamps: list[float] = []

    async def worker() -> None:
        await bucket.acquire()
        stamps.append(time.monotonic())

    started = time.monotonic()
    await asyncio.gather(*(worker() for _ in range(4)))
    elapsed = time.monotonic() - started

    stamps.sort()
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert all(gap >= 0.08 for gap in gaps), gaps
    assert 0.25 <= elapsed < 1.0, elapsed


def test_token_bucket_rejects_invalid_rpm():
    with pytest.raises(ValueError):
        AsyncTokenBucket(rpm=0)
    with pytest.raises(ValueError):
        AsyncTokenBucket(rpm=-5)


# --- HybridLLMClient --------------------------------------------------------


def test_model_routing_for_roles():
    client = HybridLLMClient(_settings())
    assert client.model_for_role("advocate") == "nvidia_nim/minimaxai/minimax-m3.1-flash"
    assert client.model_for_role("skeptic") == (
        "nvidia_nim/nvidia/nemotron-3-super-120b-a12b"
    )
    assert client.model_for_role("framer") == (
        "openrouter/deepseek/deepseek-v4.1-flash-1214"
    )
    assert client.model_for_role("judge") == (
        "openrouter/deepseek/deepseek-v4.1-flash-1214"
    )
    with pytest.raises(ValueError):
        client.model_for_role("unknown")  # type: ignore[arg-type]


async def test_routing_and_rate_limit_only_for_nim(monkeypatch):
    calls: list[dict] = []

    async def fake_acompletion(**kwargs):
        calls.append(kwargs)
        return _fake_response(
            json.dumps(
                {
                    "query": "q",
                    "is_debatable": True,
                    "pro_thesis": "p",
                    "con_thesis": "c",
                    "rubric_criteria": ["a", "b", "c"],
                }
            )
        )

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    acquires = {"nim": 0, "all": 0}

    class SpyBucket(AsyncTokenBucket):
        async def acquire(self) -> None:
            acquires["all"] += 1
            await super().acquire()

    client = HybridLLMClient(
        _settings(nim_rpm_limit=6000), token_bucket=SpyBucket(rpm=6000)
    )
    await client.complete_structured("advocate", "sys", "user", ResearchFrame)
    await client.complete_structured("judge", "sys", "user", ResearchFrame)

    assert calls[0]["model"] == "nvidia_nim/minimaxai/minimax-m3.1-flash"
    assert calls[1]["model"] == "openrouter/deepseek/deepseek-v4.1-flash-1214"
    assert calls[0]["api_key"] == "test-nim-key"
    assert calls[1]["api_key"] == "test-or-key"
    # Only the NIM call passed through the shared token bucket.
    assert acquires["all"] == 1


async def test_nemotron_default_sampling_and_override(monkeypatch):
    calls: list[dict] = []

    async def fake_acompletion(**kwargs):
        calls.append(kwargs)
        return _fake_response(
            json.dumps(
                {
                    "query": "q",
                    "is_debatable": True,
                    "pro_thesis": "p",
                    "con_thesis": "c",
                    "rubric_criteria": ["a", "b", "c"],
                }
            )
        )

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    client = HybridLLMClient(_settings(nim_rpm_limit=6000))

    await client.complete_structured("skeptic", "sys", "user", ResearchFrame)
    assert len(calls) == 1
    assert calls[0]["temperature"] == 1.0
    assert calls[0]["top_p"] == 0.95

    calls.clear()
    await client.complete_structured(
        "skeptic", "sys", "user", ResearchFrame, temperature=0.3, top_p=0.7
    )
    assert calls[0]["temperature"] == 0.3
    assert calls[0]["top_p"] == 0.7

    # Non-Nemotron roles do not get injected sampling defaults.
    calls.clear()
    await client.complete_structured("advocate", "sys", "user", ResearchFrame)
    assert "temperature" not in calls[0]
    assert "top_p" not in calls[0]


async def test_429_retry_recovers(monkeypatch):
    calls = {"n": 0}
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async def fake_acompletion(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise litellm.RateLimitError(
                message="rate limited",
                model=kwargs["model"],
                llm_provider="nvidia_nim",
            )
        return _fake_response(
            json.dumps(
                {
                    "query": "q",
                    "is_debatable": True,
                    "pro_thesis": "p",
                    "con_thesis": "c",
                    "rubric_criteria": ["a", "b", "c"],
                }
            ),
            prompt_tokens=11,
            completion_tokens=7,
        )

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    client = HybridLLMClient(
        _settings(nim_rpm_limit=6000, max_retries=3), sleep=fake_sleep
    )
    frame, usage = await client.complete_structured(
        "advocate", "sys", "user", ResearchFrame
    )
    assert calls["n"] == 2
    assert len(sleeps) == 1 and sleeps[0] > 0
    assert frame.pro_thesis == "p"
    assert isinstance(usage, LLMUsage)
    assert usage.prompt_tokens == 11
    assert usage.completion_tokens == 7
    assert usage.model == "nvidia_nim/minimaxai/minimax-m3.1-flash"


async def test_429_exhausts_retries(monkeypatch):
    calls = {"n": 0}

    async def fake_sleep(delay: float) -> None:
        return None

    async def fake_acompletion(**kwargs):
        calls["n"] += 1
        raise litellm.RateLimitError(
            message="rate limited", model=kwargs["model"], llm_provider="nvidia_nim"
        )

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    client = HybridLLMClient(
        _settings(nim_rpm_limit=6000, max_retries=2), sleep=fake_sleep
    )
    with pytest.raises(litellm.RateLimitError):
        await client.complete_structured("advocate", "sys", "user", ResearchFrame)
    assert calls["n"] == 3  # initial attempt + 2 retries


async def test_malformed_json_repairs_once_into_valid_model(monkeypatch):
    calls: list[list[dict]] = []

    async def fake_acompletion(**kwargs):
        calls.append(kwargs["messages"])
        if len(calls) == 1:
            return _fake_response("this is not json", prompt_tokens=20, completion_tokens=3)
        payload = {
            "query": "q",
            "is_debatable": True,
            "pro_thesis": "p",
            "con_thesis": "c",
            "rubric_criteria": ["a", "b", "c"],
        }
        return _fake_response(
            "```json\n" + json.dumps(payload) + "\n```",
            prompt_tokens=30,
            completion_tokens=4,
        )

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    client = HybridLLMClient(_settings(nim_rpm_limit=6000))
    frame, usage = await client.complete_structured(
        "framer", "sys", "user", ResearchFrame
    )
    assert frame.query == "q"
    assert len(calls) == 2
    repair_text = calls[1][-1]["content"]
    assert "could not be parsed" in repair_text
    assert "ResearchFrame" in repair_text
    assert usage.prompt_tokens == 50
    assert usage.completion_tokens == 7
    assert usage.model == "openrouter/deepseek/deepseek-v4.1-flash-1214"


async def test_repair_attempt_failure_raises_after_two_calls(monkeypatch):
    calls = {"n": 0}

    async def fake_acompletion(**kwargs):
        calls["n"] += 1
        return _fake_response("still not json")

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    client = HybridLLMClient(_settings(nim_rpm_limit=6000))
    with pytest.raises(ValidationError):
        await client.complete_structured("judge", "sys", "user", ResearchFrame)
    assert calls["n"] == 2
