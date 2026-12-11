"""GPU validation of the calibrated confidence thresholds.

Runs the repo's **real production retrieval pipeline** (``LanceDBVectorStore``
+ ``all-MiniLM-L12-v2``) with the embedder placed on the GPU, and verifies
that the calibrated ``ConfidenceThresholds`` (min_usable_similarity=0.40,
high_min_similarity=0.45) separate genuine same-recipient evidence from
unrelated / cold-start material using **real** cosine similarities computed
from the seed corpus rather than replayed JSON.

This is a read-only validation task: it touches no user data, sends no mail,
and writes only its report to ``eval/results/``.

Usage:
    D:/MLops/.venv/Scripts/python.exe eval/gpu_validate_thresholds.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from backend.config import Settings  # noqa: E402
from backend.generation.confidence import ConfidenceThresholds  # noqa: E402
from backend.generation.context_resolver import (  # noqa: E402
    classify_audience,
    resolve_draft_context,
)
from backend.schemas import (  # noqa: E402
    CleanedSentEmail,
    RecipientProfile,
    UserStyleProfile,
)
from backend.retrieval.embedder import LocalEmbedder  # noqa: E402
from backend.retrieval.vector_store import LanceDBVectorStore  # noqa: E402
from backend.storage.profile_store import ProfileStore  # noqa: E402

SEED_CORPUS = REPO_ROOT / "eval" / "seed_corpus.json"
SCENARIOS = REPO_ROOT / "eval" / "scenarios.json"
OUT_PATH = REPO_ROOT / "eval" / "results" / "gpu_threshold_validation.json"


def _gpu_embedder() -> LocalEmbedder:
    """Load all-MiniLM-L12-v2 onto the GPU (bypassing the CPU-only default)."""
    from sentence_transformers import SentenceTransformer

    embedder = LocalEmbedder()
    embedder.load()
    model = SentenceTransformer(
        LocalEmbedder.MODEL_NAME,
        device="cuda",
        cache_folder=str(embedder.cache_dir),
    )
    embedder._model = model
    return embedder


def _build_environment(embedder: LocalEmbedder):
    """Mirror ``BaselineRunner._setup_temp_environment`` but on the GPU."""
    corpus = json.loads(SEED_CORPUS.read_text(encoding="utf-8"))
    temp_dir = Path(tempfile.mkdtemp(prefix="proteus_gpu_eval_"))
    settings = Settings(
        local_user_data_dir=temp_dir,
        lancedb_dir=temp_dir / "lancedb",
        profiler_mode="heuristic",
        model_name="qwen3:8b",
    )
    settings.ensure_local_directories()

    store = ProfileStore(settings)
    vector_store = LanceDBVectorStore(settings)

    persona = corpus["persona"]
    store.save_profile(
        UserStyleProfile(
            profile_id="eval-profile",
            created_at=datetime.now().astimezone(),
            deterministic_stylometry=persona["deterministic_stylometry"],
            global_style_card=persona["global_style_card"],
            corpus_statistics={
                "total_sent_emails": len(corpus["historical_emails"]),
                "clean_emails_retained": len(corpus["historical_emails"]),
                "top_recipients": [],
            },
            global_learned_rules=persona["global_learned_rules"],
        )
    )
    for contact in corpus["contacts"]:
        store.upsert_recipient_profile(RecipientProfile(**contact))

    cleaned = []
    for he in corpus["historical_emails"]:
        cleaned.append(
            CleanedSentEmail(
                message_id=he["message_id"],
                recipient_email=he["recipient_email"],
                recipient_domain=he["recipient_domain"],
                subject=he["subject"],
                raw_body=he["clean_body"],
                clean_body=he["clean_body"],
                signature=he.get("signoff", ""),
                word_count=he["word_count"],
                timestamp=datetime.fromisoformat(he["timestamp"]),
                thread_id="",
            )
        )
    store.save_cleaned_emails(cleaned)

    vector_store._get_or_create_table(force_recreate=True)
    texts = [embedder.prepare_text(e.subject, e.clean_body) for e in cleaned]
    vectors = embedder.encode(texts)
    data = [
        {
            "message_id": e.message_id,
            "recipient_email": e.recipient_email,
            "recipient_domain": e.recipient_domain,
            "subject": e.subject,
            "clean_body": e.clean_body,
            "greeting": he["greeting"],
            "signoff": he["signoff"],
            "word_count": e.word_count,
            "timestamp": e.timestamp.isoformat(),
            "timestamp_epoch": e.timestamp.timestamp(),
            "audience_mode": he["audience_mode"],
            "cc_count": he["cc_count"],
            "bcc_count": he["bcc_count"],
            "vector": vector.tolist(),
        }
        for e, vector, he in zip(cleaned, vectors, corpus["historical_emails"])
    ]
    vector_store._get_or_create_table().add(data)
    return corpus, settings, store, vector_store


def main() -> int:
    import torch

    if not torch.cuda.is_available():
        print("FATAL: CUDA is not available; cannot run the GPU validation task.")
        return 2

    scenarios = json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    print(f"GPU: {torch.cuda.get_device_name(0)}")
    print(f"torch: {torch.__version__} | cuda: {torch.version.cuda}")

    embedder = _gpu_embedder()
    print(f"model: {LocalEmbedder.MODEL_NAME} on {embedder._model.device}")

    t0 = time.perf_counter()
    corpus, settings, store, vector_store = _build_environment(embedder)
    setup_ms = (time.perf_counter() - t0) * 1000.0
    if torch.cuda.is_available():
        torch.cuda.synchronize()
    print(
        f"indexed {len(corpus['historical_emails'])} corpus emails on GPU "
        f"in {setup_ms:.0f} ms"
    )
    print(f"peak GPU memory: {torch.cuda.max_memory_allocated() / 1e6:.1f} MB")

    thresholds = ConfidenceThresholds()
    profile = store.load_profile()
    global_profile = profile.model_dump(mode="json") if profile else {}

    rows = []
    t1 = time.perf_counter()
    for scenario in scenarios:
        primary = scenario["to"][0]
        domain = primary.split("@")[-1] if "@" in primary else None
        query_text = " ".join(
            filter(None, [scenario.get("incoming_context"), scenario["task_prompt"]])
        )
        target_audience = classify_audience(
            scenario["to"], scenario["cc"], scenario.get("bcc", [])
        )

        retrieved = vector_store.retrieve_few_shot_examples(
            embedder=embedder,
            recipient_email=primary,
            recipient_domain=domain,
            query_text=query_text,
            k=5,
            target_audience_mode=target_audience,
            strict_audience=True,
        )

        recipient_profiles = {}
        for email in scenario["to"] + scenario["cc"]:
            rp = store.get_recipient_profile(email)
            if rp:
                recipient_profiles[email.lower()] = rp.model_dump(mode="json")

        ctx = resolve_draft_context(
            to=scenario["to"],
            cc=scenario["cc"],
            bcc=scenario.get("bcc", []),
            account_id="eval-account",
            retrieved_emails=retrieved,
            recipient_profiles=recipient_profiles,
            global_profile=global_profile,
            current_instructions="",
        )
        conf = ctx["resolution_meta"]["confidence"]
        signals = conf["signals"]

        top = signals.get("top_similarity")
        avg = signals.get("avg_similarity")
        rows.append(
            {
                "scenario_id": scenario["id"],
                "category": scenario["category"],
                "expected_confidence": scenario["expected_confidence"],
                "got_confidence": conf["level"],
                "match": conf["level"] == scenario["expected_confidence"],
                "top_similarity": None if top is None else round(float(top), 4),
                "avg_similarity": None if avg is None else round(float(avg), 4),
                "usable_example_count": signals.get("usable_example_count"),
                "audience_matched_count": signals.get("audience_matched_count"),
                "fallback_applied": conf.get("fallback_applied"),
            }
        )

    retrieval_ms = (time.perf_counter() - t1) * 1000.0
    if torch.cuda.is_available():
        torch.cuda.synchronize()

    correct = sum(1 for r in rows if r["match"])
    false_pos = [
        r["scenario_id"]
        for r in rows
        if r["expected_confidence"] == "low" and r["got_confidence"] != "low"
    ]
    report = {
        "device": torch.cuda.get_device_name(0),
        "model": LocalEmbedder.MODEL_NAME,
        "embed_device": str(embedder._model.device),
        "setup_ms": round(setup_ms, 1),
        "retrieval_ms": round(retrieval_ms, 1),
        "peak_gpu_memory_mb": round(torch.cuda.max_memory_allocated() / 1e6, 1),
        "thresholds": {
            "min_usable_similarity": thresholds.min_usable_similarity,
            "high_min_similarity": thresholds.high_min_similarity,
            "high_min_examples": thresholds.high_min_examples,
            "recent_window_days": thresholds.recent_window_days,
        },
        "summary": {
            "scenarios": len(rows),
            "confidence_correct": correct,
            "confidence_accuracy": round(correct / len(rows), 4) if rows else 0.0,
            "false_positives_on_low": false_pos,
        },
        "per_scenario": rows,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("\n" + "=" * 84)
    print(
        f"{'scenario':<34} {'exp':<7} {'got':<7} {'top':>8} {'avg':>8} "
        f"{'usable':>7} {'aud':>4}"
    )
    print("-" * 84)
    for r in rows:
        flag = " " if r["match"] else "!"
        top = "None" if r["top_similarity"] is None else f"{r['top_similarity']:.4f}"
        avg = "None" if r["avg_similarity"] is None else f"{r['avg_similarity']:.4f}"
        print(
            f"{flag}{r['scenario_id']:<33} {r['expected_confidence']:<7} "
            f"{r['got_confidence']:<7} {top:>8} {avg:>8} "
            f"{str(r['usable_example_count']):>7} {str(r['audience_matched_count']):>4}"
        )
    print("=" * 84)
    s = report["summary"]
    print(
        f"confidence accuracy : {s['confidence_correct']}/{s['scenarios']} = "
        f"{s['confidence_accuracy']}"
    )
    print(f"false positives on 'low' : {s['false_positives_on_low'] or 'none'}")
    print(f"peak GPU memory : {report['peak_gpu_memory_mb']} MB")
    print(f"retrieval wall time : {report['retrieval_ms']:.0f} ms for {len(rows)} scenarios")
    print(f"\nreport written to {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
