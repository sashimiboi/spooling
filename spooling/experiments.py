"""Experiments: scenario-based evaluation with Pydantic Evals.

Define a bundle of test cases + judge rubrics once, run them against a task
function, and persist the reports into Spooling.

Execution pattern: **plain** — `task_fn(inputs) -> str` produces an output per
case using a Pydantic AI agent, and the configured LLM judges score those
outputs against their rubrics.

Experiments and their runs land in two tables (see the `experiments` and
`experiment_runs` tables): `experiments` stores the catalog; `experiment_runs`
stores each run's reports.

CLI:
    spooling experiment create --file cases.json
    spooling experiment list
    spooling experiment run --id <exp-id>
    spooling experiment show --run <run-id>
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from spooling.db import get_connection

DEFAULT_OLLAMA_HOST = os.environ.get("SPOOLING_OLLAMA_HOST", "http://localhost:11434")
DEFAULT_JUDGE_MODEL = os.environ.get("SPOOLING_JUDGE_MODEL", "qwen2.5:7b")
DEFAULT_OUTPUT_RUBRIC = (
    "Pass if the output directly and correctly addresses the user's request. "
    "Score 0-1 based on accuracy and completeness."
)


def _judge_config() -> dict:
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT config FROM providers WHERE id = 'spooling-agent'"
        ).fetchone()
        conn.close()
    except Exception:
        row = None
    cfg = (row or {}).get("config") if row else {}
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except Exception:
            cfg = {}
    return cfg or {}


def _pick_judge_model(cfg: dict) -> str:
    return (cfg or {}).get("judge_model") or DEFAULT_JUDGE_MODEL


def _judge_provider(cfg: dict, model_id: str) -> str:
    explicit = (cfg or {}).get("judge_provider")
    if explicit in ("anthropic", "ollama"):
        return explicit
    key = (cfg or {}).get("anthropic_api_key") or os.getenv("ANTHROPIC_API_KEY")
    if key and model_id.lower().startswith(("claude", "anthropic")):
        return "anthropic"
    return "ollama"


def _make_judge_model(cfg: dict):
    model_id = _pick_judge_model(cfg)
    if _judge_provider(cfg, model_id) == "anthropic":
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        api_key = (cfg or {}).get("anthropic_api_key") or os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("Anthropic judge selected but ANTHROPIC_API_KEY is not set.")
        return AnthropicModel(model_id, provider=AnthropicProvider(api_key=api_key))

    from pydantic_ai.models.ollama import OllamaModel
    from pydantic_ai.providers.ollama import OllamaProvider

    host = (cfg or {}).get("ollama_url") or DEFAULT_OLLAMA_HOST
    base = host.rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    return OllamaModel(model_id, provider=OllamaProvider(base_url=base))


def _resolve_rubric(rubric: dict) -> tuple[str, bool]:
    etype = (rubric.get("evaluator_type") or "").strip()
    if etype in {"LLMJudge", "GEval", "OutputEvaluator", "TrajectoryEvaluator"}:
        return (rubric.get("rubric_text") or DEFAULT_OUTPUT_RUBRIC, etype == "TrajectoryEvaluator")
    raise ValueError(f"Unknown evaluator type: {etype!r}")


@dataclass
class ExperimentSpec:
    id: str
    name: str
    description: Optional[str]
    cases: list[dict]           # [{name, input, expected_output?, metadata?}, ...]
    evaluators: list[dict]      # [{type: "LLMJudge", rubric: "..."} or legacy names]
    config: dict                # optional knobs


# --- Catalog operations ----------------------------------------------------

def create_experiment(spec: ExperimentSpec) -> str:
    """Persist an experiment spec. Returns the id."""
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO experiments (id, name, description, cases, evaluators, config)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET
                   name = EXCLUDED.name,
                   description = EXCLUDED.description,
                   cases = EXCLUDED.cases,
                   evaluators = EXCLUDED.evaluators,
                   config = EXCLUDED.config""",
            (
                spec.id, spec.name, spec.description,
                json.dumps(spec.cases),
                json.dumps(spec.evaluators),
                json.dumps(spec.config),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return spec.id


def load_experiment(experiment_id: str) -> Optional[ExperimentSpec]:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM experiments WHERE id = %s", (experiment_id,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return ExperimentSpec(
        id=row["id"],
        name=row["name"],
        description=row.get("description"),
        cases=row.get("cases") or [],
        evaluators=row.get("evaluators") or [],
        config=row.get("config") or {},
    )


def list_experiments() -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """SELECT id, name, description, created_at,
                      jsonb_array_length(cases) AS case_count,
                      jsonb_array_length(evaluators) AS evaluator_count
               FROM experiments ORDER BY created_at DESC"""
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


# --- Judge / case builders -------------------------------------------------

def _evaluator_key(ev: dict, index: int) -> str:
    return ev.get("name") or ev.get("type") or f"evaluator-{index}"


def _build_judge(ev: dict):
    """Build a Pydantic Evals LLMJudge from an evaluator spec dict."""
    from pydantic_evals.evaluators import LLMJudge, OutputConfig

    marker = {"evaluator_type": ev.get("type"), "rubric_text": ev.get("rubric")}
    rubric_text, _needs_trajectory = _resolve_rubric(marker)
    return LLMJudge(
        rubric=rubric_text,
        model=_make_judge_model(_judge_config()),
        include_input=True,
        score=OutputConfig(include_reason=False),
        assertion=OutputConfig(include_reason=True),
    )


def _build_cases(spec: ExperimentSpec, judge) -> list:
    from pydantic_evals import Case

    cases = []
    for i, c in enumerate(spec.cases):
        cases.append(Case(
            name=c.get("name") or f"case-{i}",
            inputs=c["input"],
            expected_output=c.get("expected_output"),
            metadata=c.get("metadata") or {},
            evaluators=[judge],
        ))
    return cases


# --- Task function ---------------------------------------------------------

def _plain_task_fn() -> Callable[[Any], str]:
    """Return a task function that runs a Pydantic AI agent per case."""
    from pydantic_ai import Agent

    agent = Agent(_make_judge_model(_judge_config()))

    def _fn(inputs):
        prompt = inputs if isinstance(inputs, str) else json.dumps(inputs)
        result = agent.run_sync(prompt)
        return str(result.output)

    return _fn


# --- Running ---------------------------------------------------------------

def _run_one_evaluator(spec: ExperimentSpec, ev: dict, key: str, task_fn) -> dict:
    """Run a single judge over every case, returning a report-shaped dict."""
    from pydantic_evals import Dataset

    judge = _build_judge(ev)
    dataset = Dataset(name=f"{spec.id}:{key}", cases=_build_cases(spec, judge))
    report = dataset.evaluate_sync(task_fn, progress=False)

    scores: list[float | None] = []
    test_passes: list[bool | None] = []
    reasons: list[str | None] = []
    for case in report.cases:
        score_result = next(iter(case.scores.values()), None)
        pass_result = next(iter(case.assertions.values()), None)
        scores.append(float(score_result.value) if score_result is not None else None)
        test_passes.append(bool(pass_result.value) if pass_result is not None else None)
        reason = None
        if pass_result is not None:
            reason = pass_result.reason
        if not reason and score_result is not None:
            reason = score_result.reason
        reasons.append(reason)

    numeric = [s for s in scores if s is not None]
    overall = round(sum(numeric) / len(numeric), 4) if numeric else None
    return {
        "evaluator_name": key,
        "overall_score": overall,
        "scores": scores,
        "test_passes": test_passes,
        "reasons": reasons,
    }


def run_experiment(experiment_id: str) -> str:
    """Run an experiment and persist a new experiment_runs row. Returns the run id."""
    spec = load_experiment(experiment_id)
    if spec is None:
        raise ValueError(f"Unknown experiment: {experiment_id}")

    if not spec.cases or not spec.evaluators:
        raise ValueError("Experiment needs at least one case and one evaluator.")

    if (spec.config or {}).get("simulated"):
        raise ValueError(
            "Simulated (multi-turn) experiments are no longer supported after "
            "the move to Pydantic Evals; use plain mode with an explicit task."
        )

    run_id = f"run-{uuid.uuid4().hex[:12]}"
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO experiment_runs (id, experiment_id, status)
               VALUES (%s, %s, 'running')""",
            (run_id, experiment_id),
        )
        conn.commit()

        try:
            task_fn = _plain_task_fn()
            reports = [
                _run_one_evaluator(spec, ev, _evaluator_key(ev, i), task_fn)
                for i, ev in enumerate(spec.evaluators)
            ]
        except Exception as e:
            conn.execute(
                """UPDATE experiment_runs
                   SET status = 'error', finished_at = now(), error = %s
                   WHERE id = %s""",
                (str(e)[:1000], run_id),
            )
            conn.commit()
            raise

        overall = {
            r["evaluator_name"]: r["overall_score"] for r in reports
        }

        conn.execute(
            """UPDATE experiment_runs
               SET status = 'complete',
                   finished_at = now(),
                   reports = %s,
                   overall_scores = %s,
                   created_trace_ids = %s
               WHERE id = %s""",
            (json.dumps(reports, default=str),
             json.dumps(overall, default=str),
             json.dumps([]),
             run_id),
        )
        conn.commit()
    finally:
        conn.close()
    return run_id


def load_run(run_id: str) -> Optional[dict]:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM experiment_runs WHERE id = %s", (run_id,)
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def list_runs(experiment_id: Optional[str] = None, limit: int = 20) -> list[dict]:
    conn = get_connection()
    try:
        if experiment_id:
            rows = conn.execute(
                """SELECT id, experiment_id, started_at, finished_at,
                          status, overall_scores
                   FROM experiment_runs WHERE experiment_id = %s
                   ORDER BY started_at DESC LIMIT %s""",
                (experiment_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT id, experiment_id, started_at, finished_at,
                          status, overall_scores
                   FROM experiment_runs
                   ORDER BY started_at DESC LIMIT %s""",
                (limit,),
            ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


# --- File-based spec loader (for CLI `spooling experiment create --file`) ----

def load_spec_from_file(path: str) -> ExperimentSpec:
    with open(path) as f:
        data = json.load(f)
    return ExperimentSpec(
        id=data.get("id") or f"exp-{uuid.uuid4().hex[:10]}",
        name=data["name"],
        description=data.get("description"),
        cases=data.get("cases", []),
        evaluators=data.get("evaluators", []),
        config=data.get("config", {}),
    )
