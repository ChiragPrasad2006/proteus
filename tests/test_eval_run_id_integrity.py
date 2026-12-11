"""Tests for eval run_id integrity and the --scenarios CLI flag.

Covers:
- ``eval.metrics`` always writing ``run_id``/``source_run`` and defaulting its
  output path to ``metrics_<run_id>.json``
- ``eval.blind_review`` refusing to merge metrics whose ``run_id`` differs from
  the blind key's, and preferring ``metrics_<run_id>.json`` over ``metrics.json``
- ``eval.runner --scenarios`` running the held-out CC scenario file
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.blind_review import export_blind_review, score_review  # noqa: E402
from eval.metrics import compute_metrics  # noqa: E402

SCENARIOS = REPO_ROOT / "eval" / "scenarios.json"
HELDOUT = REPO_ROOT / "eval" / "heldout_cc_scenarios.json"


def _write_run(path: Path, run_id: str, scenario_ids: list[str]) -> None:
    results = []
    for sid in scenario_ids:
        for config in ("baseline_a", "baseline_b", "proteus"):
            results.append(
                {
                    "scenario_id": sid,
                    "config_name": config,
                    "draft": f"Hi there,\n\nDraft for {sid}.\n\nBest,\nAlex",
                    "audience_type": "1on1_private",
                    "confidence_level": "high",
                    "resolution_meta": {},
                    "latency_ms": 10,
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            )
    path.write_text(
        json.dumps({"run_id": run_id, "mode": "dry-run", "results": results}),
        encoding="utf-8",
    )


class TestMetricsRunIdIntegrity(unittest.TestCase):
    """``eval.metrics`` must always stamp and honour the run_id."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="metrics_runid_")
        self.tmp = Path(self.temp_dir.name)
        self.run_path = self.tmp / "live_run.json"
        _write_run(self.run_path, "abc12345", ["casual_1on1_001"])

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _run_cli(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "eval.metrics", "--run", str(self.run_path),
             "--scenarios", str(SCENARIOS), *extra],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )

    def test_metrics_output_contains_run_id_and_source_run(self) -> None:
        out = self.tmp / "metrics_explicit.json"
        result = self._run_cli("--output", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["run_id"], "abc12345")
        self.assertEqual(data["source_run"], str(self.run_path))

    def test_metrics_default_output_is_metrics_run_id_json(self) -> None:
        result = self._run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        default = REPO_ROOT / "eval" / "results" / "metrics_abc12345.json"
        self.assertTrue(default.exists(), f"expected {default} to be written")
        try:
            data = json.loads(default.read_text(encoding="utf-8"))
            self.assertEqual(data["run_id"], "abc12345")
        finally:
            default.unlink(missing_ok=True)


class TestBlindReviewRunIdGuard(unittest.TestCase):
    """``eval.blind_review`` must never merge metrics from a different run."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="blind_runid_")
        self.tmp = Path(self.temp_dir.name)
        self.run_path = self.tmp / "live_run.json"
        _write_run(self.run_path, "run0001", ["casual_1on1_001"])
        self.key_path, _, _ = export_blind_review(
            self.run_path, SCENARIOS, self.tmp, seed=42
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _metrics_file(self, name: str, run_id: str | None) -> Path:
        path = self.tmp / name
        payload: dict = {"per_draft": [], "aggregated": {"overall": {}, "by_category": {}}}
        if run_id is not None:
            payload["run_id"] = run_id
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _completed_review(self) -> Path:
        key_map = json.loads(self.key_path.read_text(encoding="utf-8"))["mapping"]
        rev = {v: k for k, v in key_map["casual_1on1_001"].items()}
        path = self.tmp / "completed_review.json"
        path.write_text(
            json.dumps(
                {
                    "run_id": "run0001",
                    "reviews": [
                        {
                            "scenario_id": "casual_1on1_001",
                            "preferred_draft": rev["proteus"],
                            "voice_consistency": 4,
                            "recipient_appropriateness": 4,
                            "audience_formality": 4,
                            "contextual_relevance": 4,
                            "factual_correctness": 4,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_mismatched_run_id_fails_loudly(self) -> None:
        metrics = self._metrics_file("metrics_other.json", "run9999")
        completed = self._completed_review()
        with self.assertRaises(SystemExit) as ctx:
            score_review(
                completed,
                self.key_path,
                metrics,
                self.tmp / "report.md",
                SCENARIOS,
                run_results_path=self.run_path,
            )
        message = str(ctx.exception)
        self.assertIn("run9999", message)
        self.assertIn("run0001", message)

    def test_matching_run_id_scores_successfully(self) -> None:
        metrics = self._metrics_file("metrics_match.json", "run0001")
        completed = self._completed_review()
        report = self.tmp / "report.md"
        score_review(
            completed,
            self.key_path,
            metrics,
            report,
            SCENARIOS,
            run_results_path=self.run_path,
        )
        self.assertTrue(report.exists())
        self.assertIn("Proteus 3-Baseline Benchmark Report", report.read_text(encoding="utf-8"))

    def test_metrics_without_run_id_is_rejected(self) -> None:
        metrics = self._metrics_file("metrics_legacy.json", None)
        completed = self._completed_review()
        with self.assertRaises(SystemExit):
            score_review(
                completed,
                self.key_path,
                metrics,
                self.tmp / "report.md",
                SCENARIOS,
                run_results_path=self.run_path,
            )

    def test_cli_prefers_metrics_run_id_json_over_metrics_json(self) -> None:
        # A stale metrics.json (wrong run) must not be used when a
        # metrics_<run_id>.json exists for the current run.
        self._metrics_file("metrics.json", "stale_run")
        good = self._metrics_file("metrics_run0001.json", "run0001")
        completed = self._completed_review()
        result = subprocess.run(
            [
                sys.executable, "-m", "eval.blind_review", "score",
                "--review", str(completed),
                "--key", str(self.key_path),
                "--output", str(self.tmp / "cli_report.md"),
                "--scenarios", str(SCENARIOS),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = (self.tmp / "cli_report.md").read_text(encoding="utf-8")
        self.assertIn("Proteus 3-Baseline Benchmark Report", report)
        self.assertTrue(good.exists())


class TestRunnerScenariosFlag(unittest.TestCase):
    """``eval.runner --scenarios`` must run an alternate scenario file."""

    def test_heldout_cc_scenarios_file_is_valid(self) -> None:
        data = json.loads(HELDOUT.read_text(encoding="utf-8"))
        scenarios = data["scenarios"]
        self.assertEqual(len(scenarios), 8)
        ids = [s["id"] for s in scenarios]
        self.assertEqual(len(set(ids)), 8)
        required = {
            "id", "category", "to", "cc", "bcc", "task_prompt", "incoming_context",
            "required_facts", "expected_audience", "expected_confidence",
            "forbidden_patterns", "reviewer_notes",
        }
        for s in scenarios:
            self.assertEqual(required - set(s), set(), s.get("id"))
            self.assertEqual(s["category"], "familiar_plus_cc_escalation")
            self.assertEqual(s["expected_audience"], "group_cc")
            self.assertEqual(s["expected_confidence"], "low")
            self.assertTrue(s["cc"])

    def test_heldout_scenarios_are_fresh_and_use_seed_contacts(self) -> None:
        heldout = json.loads(HELDOUT.read_text(encoding="utf-8"))["scenarios"]
        original = json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
        original_ids = {s["id"] for s in original}
        seed_contacts = {
            c["recipient_email"]
            for c in json.loads(
                (REPO_ROOT / "eval" / "seed_corpus.json").read_text(encoding="utf-8")
            )["contacts"]
        }
        original_prompts = {s["task_prompt"] for s in original}
        for s in heldout:
            self.assertNotIn(s["id"], original_ids)
            self.assertNotIn(s["task_prompt"], original_prompts)
            self.assertIn(s["to"][0], seed_contacts)
            self.assertIn(s["cc"][0], seed_contacts)

    def test_runner_cli_accepts_scenarios_flag(self) -> None:
        result = subprocess.run(
            [
                sys.executable, "-m", "eval.runner", "--help",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--scenarios", result.stdout)

    def test_runner_executes_heldout_scenarios_in_dry_run(self) -> None:
        from eval.runner import BaselineRunner

        with tempfile.TemporaryDirectory(prefix="heldout_run_") as tmp:
            out = Path(tmp) / "heldout.json"
            runner = BaselineRunner(
                seed_corpus_path=REPO_ROOT / "eval" / "seed_corpus.json",
                scenarios_path=HELDOUT,
                mode="dry-run",
                output_path=out,
            )
            results = runner.run()
            self.assertEqual(len(results), 24)
            self.assertEqual(len({r.scenario_id for r in results}), 8)
            proteus = [r for r in results if r.config_name == "proteus"]
            self.assertEqual(len(proteus), 8)
            for r in proteus:
                self.assertEqual(r.audience_type, "group_cc")
                self.assertEqual(r.confidence_level, "low")


if __name__ == "__main__":
    unittest.main()
