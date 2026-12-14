import argparse
import json
from pathlib import Path

import pytest

from scripts import evaluate
from tests.conftest import make_settings
from tests.fakes import FakeProvider


def test_spearman_handles_ties_and_perfect_orders() -> None:
    assert evaluate.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == 1.0
    assert evaluate.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == -1.0
    assert evaluate.spearman([1, 1, 2], [1, 2, 3]) == pytest.approx(0.866, abs=1e-3)
    assert evaluate.spearman([1, 2], [1, 2]) is None


def test_prf_on_evidenced_class() -> None:
    pairs = [("EVIDENCED", "EVIDENCED"), ("EVIDENCED", "MISSING"), ("MISSING", "EVIDENCED"), ("MISSING", "MISSING")]
    assert evaluate.prf(pairs) == {"precision": 0.5, "recall": 0.5, "f1": 0.5, "status_accuracy": 0.5}


def test_tier_thresholds() -> None:
    assert [evaluate.tier_of(s, 65, 40) for s in (80, 65, 50, 39.9)] == ["strong", "strong", "borderline", "weak"]


def _args(**overrides: object) -> argparse.Namespace:
    base = {"limit": 0, "consistency_limit": 2, "consistency_runs": 2, "min_interval": 0.0, "strong": 65.0,
            "weak": 40.0, "item_retries": 1, "item_wait": 0.0, "fresh": False}
    base.update(overrides)
    return argparse.Namespace(**base)


async def test_evaluate_runs_end_to_end_offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Smoke test of the script's plumbing with the fake provider. Its numbers are meaningless and
    are never written to eval/; real results come only from running against Gemini."""
    settings = make_settings()
    monkeypatch.setattr(evaluate, "get_settings", lambda: settings)

    def fake_gemini(_: object) -> FakeProvider:
        def responder(schema: type, contents: list) -> str:
            if schema is evaluate.BareScore:
                return json.dumps({"score": 50, "reasoning": "fake"})
            if schema.__name__ == "Transcription":
                return json.dumps({"text": "Experience\n- Wrote SQL daily for reports and dashboards.\n" * 5})
            from tests.fakes import default_responder
            return default_responder(schema, contents)
        return FakeProvider(responder=responder)

    monkeypatch.setattr(evaluate, "GeminiProvider", fake_gemini)
    monkeypatch.setattr(evaluate, "EVAL", tmp_path)
    args = _args()
    result = await evaluate.evaluate(args)
    summary = result["summary"]
    assert summary["resumes_evaluated"] == 29
    assert set(summary["ablation"]) == {"a_bare_llm_score", "b_rubric_no_verification", "c_rubric_with_verification"}
    assert len(summary["injection"]) == 3
    assert len(summary["fairness_scores"]) == 4
    evaluate.write_report(result, settings)
    report = (tmp_path / "results.md").read_text()
    assert "## Ablation" in report
    assert "Skill evidence precision" in report


async def test_outage_skips_item_and_rerun_resumes_from_checkpoint(monkeypatch: pytest.MonkeyPatch,
                                                                   tmp_path: Path) -> None:
    """Regression: one overloaded request (503 x4) used to crash the whole run and lose all
    finished work. Now the item is skipped, everything else completes, and a re-run fills
    in only what is missing."""
    from llm.base import TransientLLMError
    from tests.fakes import default_responder

    settings = make_settings(llm_max_retries=0, breaker_failure_threshold=1000)
    monkeypatch.setattr(evaluate, "get_settings", lambda: settings)
    monkeypatch.setattr(evaluate, "EVAL", tmp_path)
    state = {"calls": 0, "outage": True}

    def responder(schema: type, contents: list) -> str:
        state["calls"] += 1
        prompt = "\n".join(c for c in contents if isinstance(c, str))
        if state["outage"] and "Accounts Trainee" in prompt:  # r03 is "down"
            raise TransientLLMError("Gemini HTTP 503")
        if schema is evaluate.BareScore:
            return json.dumps({"score": 50, "reasoning": "fake"})
        if schema.__name__ == "Transcription":
            return json.dumps({"text": "Experience\n- Wrote SQL daily for reports and dashboards.\n" * 5})
        return default_responder(schema, contents)

    class Flaky(FakeProvider):
        async def generate(self, *, system: str, contents: list, schema: type):  # type: ignore[override]
            text = responder(schema, contents)
            from llm.base import LLMResponse
            return LLMResponse(text=text, model="fake", input_tokens=1, output_tokens=1)

    monkeypatch.setattr(evaluate, "GeminiProvider", lambda _: Flaky())
    first = await evaluate.evaluate(_args(limit=4, consistency_limit=1, consistency_runs=1))
    assert "full|r03" in first["summary"]["skipped"]
    assert first["summary"]["resumes_evaluated"] == 3
    assert (tmp_path / "checkpoint.json").exists()

    state["outage"], state["calls"] = False, 0
    second = await evaluate.evaluate(_args(limit=4, consistency_limit=1, consistency_runs=1))
    assert second["summary"]["skipped"] == []
    assert second["summary"]["resumes_evaluated"] == 4
    assert state["calls"] == 3  # only r03's three pipeline calls were redone
