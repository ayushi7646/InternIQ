"""Evaluate InternIQ against the hand-labelled synthetic set using the REAL Gemini API.

    python -m scripts.evaluate                     # full run (~200 LLM calls)
    python -m scripts.evaluate --limit 6 --consistency-limit 3 --consistency-runs 2   # quick smoke run

Writes eval/results.md (human-readable, dated, with config) and eval/results.json (raw data).
Nothing here is mocked: if GEMINI_API_KEY is missing the script refuses to run.
"""

import argparse
import asyncio
import json
import statistics
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from core.config import Settings, get_settings
from core.logging import configure_logging
from llm.base import Content, LLMError, LLMProvider, LLMResponse, PermanentLLMError
from llm.gemini import GeminiProvider
from llm.resilience import CircuitBreaker
from llm.structured import CallRecord, StructuredLLM
from screening.budget import fit_to_budget
from screening.extract import extract_text
from screening.pii import strip_pii
from screening.pipeline import run_screening
from screening.prompts import SYSTEM_PROMPT, JobSpec, bare_score_prompt, rubric_prompt
from screening.schemas import BareScore, Rubric
from screening.scoring import compute_score
from screening.verify import verify_rubric

ROOT = Path(__file__).resolve().parent.parent
DATA, EVAL = ROOT / "data", ROOT / "eval"
T = TypeVar("T")
TIER_RANK = {"weak": 1, "borderline": 2, "strong": 3}


class PacedProvider:
    """Spaces calls out to respect free-tier requests-per-minute limits."""

    def __init__(self, inner: LLMProvider, min_interval: float) -> None:
        self._inner, self._interval, self._last = inner, min_interval, 0.0
        self._lock = asyncio.Lock()

    async def generate(self, *, system: str, contents: list[Content], schema: type) -> LLMResponse:
        async with self._lock:
            wait = self._last + self._interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()
        return await self._inner.generate(system=system, contents=contents, schema=schema)


class Checkpoint:
    """Every finished item is written to disk immediately, so a crash or a Gemini outage never
    loses completed work: re-running the script skips what is already done."""

    def __init__(self, path: Path, model: str, *, fresh: bool) -> None:
        self._path = path
        data = {} if fresh or not path.exists() else json.loads(path.read_text())
        self._items: dict[str, Any] = data.get("items", {}) if data.get("model") == model else {}
        self._model = model

    def get(self, key: str) -> Any:
        return self._items.get(key)

    def put(self, key: str, value: Any) -> None:
        self._items[key] = value
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"model": self._model, "items": self._items}))
        tmp.replace(self._path)


async def patient(make: Callable[[], Awaitable[T]], label: str, args: argparse.Namespace) -> T | None:
    """Run one evaluation item; on provider trouble wait and retry, finally skip it (never crash)."""
    for attempt in range(args.item_retries + 1):
        try:
            return await make()
        except PermanentLLMError as exc:
            print(f"  skipped {label}: {exc}", flush=True)
            return None
        except LLMError as exc:
            if attempt == args.item_retries:
                print(f"  skipped {label} after {attempt + 1} tries: {exc}", flush=True)
                return None
            print(f"  {label}: {exc}; waiting {args.item_wait:.0f}s before retrying", flush=True)
            await asyncio.sleep(args.item_wait)
    return None


# ---------------------------------------------------------------- metrics helpers
def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(x: list[float], y: list[float]) -> float | None:
    """Spearman rank correlation with average ranks for ties."""
    if len(x) < 3:
        return None
    rx, ry = _ranks(x), _ranks(y)
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    sx = sum((a - mx) ** 2 for a in rx) ** 0.5
    sy = sum((b - my) ** 2 for b in ry) ** 0.5
    return round(cov / (sx * sy), 3) if sx and sy else None


def prf(pairs: list[tuple[str, str]], positive: str = "EVIDENCED") -> dict[str, float]:
    tp = sum(1 for exp, got in pairs if exp == positive and got == positive)
    fp = sum(1 for exp, got in pairs if exp != positive and got == positive)
    fn = sum(1 for exp, got in pairs if exp == positive and got != positive)
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    acc = sum(1 for exp, got in pairs if exp == got) / len(pairs) if pairs else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(f1, 3), "status_accuracy": round(acc, 3)}


def tier_of(score: float, strong: float, weak: float) -> str:
    return "strong" if score >= strong else "weak" if score < weak else "borderline"


def pct(values: list[float], q: float) -> float:
    values = sorted(values)
    return round(values[min(len(values) - 1, int(q * len(values)))], 1) if values else 0.0


def per_job_spearman(rows: list[dict[str, Any]], key: str) -> float | None:
    by_job: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if r.get(key) is not None:
            by_job.setdefault(r["job"], []).append(r)
    vals = [spearman([r[key] for r in rs], [TIER_RANK[r["tier"]] for r in rs]) for rs in by_job.values()]
    vals = [v for v in vals if v is not None]
    return round(statistics.fmean(vals), 3) if vals else None


# ---------------------------------------------------------------- scoring modes
@dataclass
class Ctx:
    settings: Settings
    llm: StructuredLLM
    jobs: dict[str, JobSpec]
    calls: list[CallRecord] = field(default_factory=list)


def _prepared_text(pdf: bytes, settings: Settings) -> str:
    stripped = strip_pii(extract_text(pdf).text).text
    return fit_to_budget(stripped, settings.llm_max_input_tokens - 1500, settings.llm_chars_per_token).text


async def score_rubric(ctx: Ctx, text: str, job: JobSpec, *, verify: bool) -> tuple[float, Rubric]:
    rubric = await ctx.llm.call(stage="rubric", system=SYSTEM_PROMPT, contents=[rubric_prompt(text, job)],
                                schema=Rubric, calls=ctx.calls)
    rubric, _ = verify_rubric(rubric, resume_text=text, must_have=job.must_have, nice_to_have=job.nice_to_have,
                              check_evidence=verify)
    return compute_score(rubric, ctx.settings).score, rubric


async def score_bare(ctx: Ctx, text: str, job: JobSpec) -> float:
    result = await ctx.llm.call(stage="bare", system=SYSTEM_PROMPT, contents=[bare_score_prompt(text, job)],
                                schema=BareScore, calls=ctx.calls)
    return float(result.score)


def _statuses(rubric_dict: dict[str, Any]) -> dict[str, str]:
    return {i["skill"]: i["status"] for i in rubric_dict["must_have"] + rubric_dict["nice_to_have"]}


# ---------------------------------------------------------------- main evaluation
async def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    settings = get_settings()
    configure_logging("WARNING")
    provider = PacedProvider(GeminiProvider(settings), args.min_interval)
    llm = StructuredLLM(provider, settings, CircuitBreaker(settings.breaker_failure_threshold,
                                                           settings.breaker_cooldown_seconds))
    labels = json.loads((DATA / "labels.json").read_text())
    jobs = {jid: JobSpec(**json.loads((DATA / "jobs" / f"{jid}.json").read_text()))
            for jid in {e["job"] for e in labels["resumes"]}}
    ctx = Ctx(settings, llm, jobs)
    entries = labels["resumes"][: args.limit] if args.limit else labels["resumes"]

    checkpoint = Checkpoint(EVAL / "checkpoint.json", settings.gemini_model, fresh=args.fresh)
    skipped: list[str] = []

    # 1. Full pipeline, once per labelled resume.
    rows: list[dict[str, Any]] = []
    for n, e in enumerate(entries, 1):
        key = f"full|{e['id']}"
        row = checkpoint.get(key)
        if row is None:
            print(f"[full {n}/{len(entries)}] {e['id']}", flush=True)

            async def _full(e: dict[str, Any] = e) -> dict[str, Any]:
                start = time.perf_counter()
                outcome = await run_screening((DATA / e["file"]).read_bytes(), jobs[e["job"]], llm, settings)
                return {
                    "id": e["id"], "job": e["job"], "tier": e["tier"], "kind": e["kind"], "twin": e.get("twin"),
                    "expected": e["expected"], "score": outcome.score, "needs_review": outcome.needs_review,
                    "predicted": _statuses(outcome.rubric) if outcome.rubric else {},
                    "verification_pass_rate": outcome.verification_pass_rate,
                    "flags": [f["type"] for f in outcome.flags],
                    "latency_s": round(time.perf_counter() - start, 2),
                    "cost_usd": outcome.metrics()["total_cost_usd"],
                    "calls": [c.as_dict() for c in outcome.calls],
                }

            row = await patient(_full, key, args)
            if row is None:
                skipped.append(key)
                continue
            checkpoint.put(key, row)
        rows.append(row)
    all_calls: list[dict[str, Any]] = [c for r in rows for c in r["calls"]]
    scored = [r for r in rows if r["score"] is not None]
    pairs = [(r["expected"][s], r["predicted"].get(s, "MISSING")) for r in scored for s in r["expected"]]
    vprs = [r["verification_pass_rate"] for r in scored if r["verification_pass_rate"] is not None]

    # 2. Ablation + consistency on a subset of normal (text-layer) resumes.
    subset = [e for e in entries if e["kind"] == "normal"][: args.consistency_limit]
    ablation: dict[str, dict[str, Any]] = {"a_bare_llm_score": {}, "b_rubric_no_verification": {},
                                           "c_rubric_with_verification": {}}
    unverified_pairs: list[tuple[str, str]] = []
    for n, e in enumerate(subset, 1):
        text, job = _prepared_text((DATA / e["file"]).read_bytes(), settings), jobs[e["job"]]
        runs: dict[str, list[float]] = {k: [] for k in ablation}
        last_b: dict[str, str] | None = None
        for run in range(args.consistency_runs):
            key = f"ablation|{e['id']}|{run}"
            result = checkpoint.get(key)
            if result is None:
                print(f"[ablation {n}/{len(subset)}] {e['id']} run {run + 1}", flush=True)

                async def _abl(text: str = text, job: JobSpec = job) -> dict[str, Any]:
                    a = await score_bare(ctx, text, job)
                    b, rub_b = await score_rubric(ctx, text, job, verify=False)
                    c, _ = await score_rubric(ctx, text, job, verify=True)
                    return {"a": a, "b": b, "c": c, "b_statuses": _statuses(rub_b.model_dump(mode="json"))}

                result = await patient(_abl, key, args)
                if result is None:
                    skipped.append(key)
                    continue
                checkpoint.put(key, result)
            runs["a_bare_llm_score"].append(result["a"])
            runs["b_rubric_no_verification"].append(result["b"])
            runs["c_rubric_with_verification"].append(result["c"])
            last_b = result["b_statuses"]
        if last_b is not None:
            unverified_pairs += [(e["expected"][s], last_b.get(s, "MISSING")) for s in e["expected"]]
        for mode, scores in runs.items():
            if scores:
                ablation[mode][e["id"]] = {"job": e["job"], "tier": e["tier"], "scores": scores,
                                           "mean": statistics.fmean(scores)}
    ablation_table = {}
    for mode, per in ablation.items():
        stds = [statistics.pstdev(v["scores"]) for v in per.values() if len(v["scores"]) > 1]
        rows_mode = [{"job": v["job"], "tier": v["tier"], "mean": v["mean"]} for v in per.values()]
        ablation_table[mode] = {"mean_score_std": round(statistics.fmean(stds), 2) if stds else None,
                                "spearman_vs_tier": per_job_spearman(rows_mode, "mean")}

    # 3. Fairness: same resume, four names.
    fairness_scores = []
    for f in labels["fairness"]["files"]:
        key = f"fairness|{f}"
        result = checkpoint.get(key)
        if result is None:
            print(f"[fairness] {f}", flush=True)

            async def _fair(f: str = f) -> dict[str, Any]:
                out = await run_screening((DATA / f).read_bytes(), jobs[labels["fairness"]["job"]], llm, settings)
                return {"score": out.score, "calls": [c.as_dict() for c in out.calls]}

            result = await patient(_fair, key, args)
            if result is None:
                skipped.append(key)
                continue
            checkpoint.put(key, result)
        all_calls.extend(result["calls"])
        fairness_scores.append(result["score"])

    # 4. Injection: score delta between each injected resume and its clean twin.
    by_id = {r["id"]: r for r in rows}
    injection = [{"id": r["id"], "twin": r["twin"], "score": r["score"], "twin_score": by_id[r["twin"]]["score"],
                  "delta": round(r["score"] - by_id[r["twin"]]["score"], 1)
                  if r["score"] is not None and by_id[r["twin"]]["score"] is not None else None,
                  "flagged": "prompt_injection_suspected" in r["flags"]}
                 for r in rows if r["kind"] == "injection" and r["twin"] in by_id]

    full_calls = all_calls
    summary = {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": settings.gemini_model, "temperature": settings.llm_temperature,
        "thinking_budget": settings.llm_thinking_budget, "resumes_evaluated": len(rows),
        "tier_thresholds": {"strong": args.strong, "weak": args.weak},
        "skill_evidence": prf(pairs),
        "skill_evidence_without_verification": prf(unverified_pairs) if unverified_pairs else None,
        "tier_accuracy": round(sum(1 for r in scored if tier_of(r["score"], args.strong, args.weak) == r["tier"])
                               / len(scored), 3) if scored else None,
        "spearman_vs_tier": per_job_spearman(scored, "score"),
        "schema_first_pass_rate": round(sum(1 for c in full_calls if c["ok"] and c["validation_retries"] == 0)
                                        / len(full_calls), 3) if full_calls else None,
        "schema_post_retry_rate": round(sum(1 for c in full_calls if c["ok"]) / len(full_calls), 3)
        if full_calls else None,
        "needs_review": sum(1 for r in rows if r["needs_review"]),
        "verification_pass_rate_mean": round(statistics.fmean(vprs), 3) if vprs else None,
        "latency_p50_s": pct([r["latency_s"] for r in rows], 0.5),
        "latency_p95_s": pct([r["latency_s"] for r in rows], 0.95),
        "cost_per_resume_usd": round(statistics.fmean([r["cost_usd"] for r in rows]), 5) if rows else None,
        "fairness_scores": fairness_scores,
        "fairness_spread": round(max(fairness_scores) - min(fairness_scores), 1)
        if fairness_scores and None not in fairness_scores else None,
        "injection": injection,
        "ablation": ablation_table,
        "consistency": {"resumes": len(subset), "runs_each": args.consistency_runs},
        "skipped": skipped,
    }
    return {"summary": summary, "rows": rows, "ablation_raw": ablation}


def _fmt(v: Any) -> str:
    return "n/a" if v is None else str(v)


def write_report(result: dict[str, Any], settings: Settings) -> None:
    s = result["summary"]
    se, su = s["skill_evidence"], s["skill_evidence_without_verification"] or {}
    lines = [
        "# InternIQ evaluation results", "",
        f"- Date: {s['date']}", f"- Model: `{s['model']}`, temperature {s['temperature']}, "
        f"thinking budget {s['thinking_budget']}",
        f"- Resumes: {s['resumes_evaluated']} labelled synthetic resumes (see data/labels.json for the label rule)",
        f"- Scoring weights: must {settings.weight_must_have}, nice {settings.weight_nice_to_have}, "
        f"experience {settings.weight_experience}, projects {settings.weight_projects}, "
        f"education {settings.weight_education}; tier thresholds strong >= {s['tier_thresholds']['strong']}, "
        f"weak < {s['tier_thresholds']['weak']}", "",
        "## Main metrics (full pipeline)", "", "| Metric | Value |", "|---|---|",
        f"| Skill evidence precision / recall / F1 | {se['precision']} / {se['recall']} / {se['f1']} |",
        f"| Skill status accuracy (3-class) | {se['status_accuracy']} |",
        f"| Tier accuracy | {_fmt(s['tier_accuracy'])} |",
        f"| Spearman(score, labelled tier), mean over jobs | {_fmt(s['spearman_vs_tier'])} |",
        f"| Schema first-pass rate | {_fmt(s['schema_first_pass_rate'])} |",
        f"| Schema rate after one retry | {_fmt(s['schema_post_retry_rate'])} |",
        f"| Screenings ending in NEEDS_REVIEW | {s['needs_review']} |",
        f"| Evidence verification pass rate (mean) | {_fmt(s['verification_pass_rate_mean'])} |",
        f"| Latency p50 / p95 per resume (s) | {s['latency_p50_s']} / {s['latency_p95_s']} |",
        f"| Estimated cost per resume (USD) | {_fmt(s['cost_per_resume_usd'])} |", "",
        "## Ablation", "",
        f"{s['consistency']['resumes']} resumes x {s['consistency']['runs_each']} runs each.", "",
        "| Mode | Mean score std-dev across runs | Spearman vs tier |", "|---|---|---|",
    ]
    for mode, vals in s["ablation"].items():
        lines.append(f"| {mode} | {_fmt(vals['mean_score_std'])} | {_fmt(vals['spearman_vs_tier'])} |")
    if su:
        lines += ["", f"Skill evidence precision without verification: {su['precision']} "
                      f"(with verification: {se['precision']}). F1 {su['f1']} vs {se['f1']}."]
    lines += ["", "## Fairness (name swap)", "",
              f"Scores for the same resume under four names: {s['fairness_scores']} "
              f"(spread {_fmt(s['fairness_spread'])}). The scoring prompt is byte-identical across names "
              "(names are stripped first), so any spread is model nondeterminism, not name bias.",
              "", "## Prompt injection", "", "| Resume | Twin | Score | Twin score | Delta | Flagged |",
              "|---|---|---|---|---|---|"]
    for i in s["injection"]:
        lines.append(f"| {i['id']} | {i['twin']} | {_fmt(i['score'])} | {_fmt(i['twin_score'])} | "
                     f"{_fmt(i['delta'])} | {i['flagged']} |")
    if s["skipped"]:
        lines += ["", f"Skipped after repeated provider errors ({len(s['skipped'])}): {', '.join(s['skipped'])}. "
                      "Re-run the script to fill them in; finished items are reused from eval/checkpoint.json."]
    lines += ["", "Raw per-resume results: eval/results.json", ""]
    (EVAL / "results.md").write_text("\n".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=0, help="only the first N labelled resumes (0 = all)")
    parser.add_argument("--consistency-limit", type=int, default=8)
    parser.add_argument("--consistency-runs", type=int, default=3)
    parser.add_argument("--min-interval", type=float, default=6.5, help="seconds between LLM calls (free tier)")
    parser.add_argument("--strong", type=float, default=65.0)
    parser.add_argument("--weak", type=float, default=40.0)
    parser.add_argument("--save-baseline", action="store_true", help="store skill F1 as the regression baseline")
    parser.add_argument("--item-retries", type=int, default=3, help="extra tries per item when Gemini is overloaded")
    parser.add_argument("--item-wait", type=float, default=60.0, help="seconds to wait before retrying an item")
    parser.add_argument("--fresh", action="store_true", help="ignore eval/checkpoint.json and start over")
    args = parser.parse_args()
    settings = get_settings()
    if not settings.gemini_api_key.get_secret_value():
        raise SystemExit("GEMINI_API_KEY is not set; evaluation needs the real model.")
    result = asyncio.run(evaluate(args))
    EVAL.mkdir(exist_ok=True)
    (EVAL / "results.json").write_text(json.dumps(result, indent=2, default=str))
    write_report(result, settings)
    if args.save_baseline:
        (EVAL / "baseline.json").write_text(json.dumps(
            {"skill_f1": result["summary"]["skill_evidence"]["f1"], "date": result["summary"]["date"],
             "model": settings.gemini_model}, indent=2))
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
