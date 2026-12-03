"""Tests for the Pydantic Evals-backed judge mapping (spooling.evals)."""

import pytest

from spooling import evals


def test_named_rubric_maps_to_judge_text():
    rubric_text, needs_trajectory = evals._resolve_rubric(
        {"evaluator_type": "HelpfulnessEvaluator", "rubric_text": None}
    )
    assert "helpful" in rubric_text.lower()
    assert needs_trajectory is False


def test_tool_rubric_requires_trajectory():
    text, needs_trajectory = evals._resolve_rubric(
        {"evaluator_type": "ToolSelectionAccuracyEvaluator", "rubric_text": None}
    )
    assert "tool" in text.lower()
    assert needs_trajectory is True


def test_custom_output_rubric_uses_row_text():
    text, needs_trajectory = evals._resolve_rubric(
        {"evaluator_type": "OutputEvaluator", "rubric_text": "Must mention redis."}
    )
    assert text == "Must mention redis."
    assert needs_trajectory is False


def test_trajectory_evaluator_uses_row_text_and_trajectory():
    text, needs_trajectory = evals._resolve_rubric(
        {"evaluator_type": "TrajectoryEvaluator", "rubric_text": "Follow the plan."}
    )
    assert text == "Follow the plan."
    assert needs_trajectory is True


def test_llm_judge_without_text_uses_default():
    text, needs_trajectory = evals._resolve_rubric(
        {"evaluator_type": "LLMJudge", "rubric_text": None}
    )
    assert text == evals.DEFAULT_OUTPUT_RUBRIC
    assert needs_trajectory is False


def test_unknown_evaluator_type_raises():
    with pytest.raises(ValueError):
        evals._resolve_rubric({"evaluator_type": "NotARealEvaluator", "rubric_text": None})


def test_make_ollama_model_alias_exists():
    assert callable(evals._make_ollama_model)


def test_judge_provider_auto_detects_anthropic(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert evals._judge_provider({}, "claude-3-5-sonnet") == "anthropic"
    assert evals._judge_provider({}, "qwen2.5:7b") == "ollama"
    assert evals._judge_provider({"judge_provider": "ollama"}, "claude-3") == "ollama"


# --- integration: schema + persistence path --------------------------------

from spooling import db as db_mod  # noqa: E402


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "spooling.db")
    c = db_mod.get_connection()
    yield c
    c.close()


def seed_trace(conn, trace_id="tr-1", session_id="ses-1"):
    conn.execute(
        "INSERT INTO sessions (id, provider_id, project, started_at) VALUES (?, ?, ?, ?)",
        (session_id, "claude-code", "proj", "2026-01-01T00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO traces (id, session_id, provider_id, project, started_at) VALUES (?, ?, ?, ?, ?)",
        (trace_id, session_id, "claude-code", "proj", "2026-01-01T00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        ("m1", session_id, "user", "How do I cache with Redis?", "2026-01-01T00:00:01+00:00"),
    )
    conn.execute(
        "INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        ("m2", session_id, "assistant", "Use redis-py with a TTL.", "2026-01-01T00:00:02+00:00"),
    )
    conn.commit()


def add_judge_rubric(conn, rubric_id="custom-judge", evaluator_type="LLMJudge", text=None):
    conn.execute(
        """INSERT INTO eval_rubrics
               (id, name, kind, target_kind, description, evaluator_type, rubric_text, is_default)
           VALUES (?, ?, 'llm_judge', 'trace', 'test', ?, ?, 0)""",
        (rubric_id, rubric_id, evaluator_type, text),
    )
    conn.commit()


def test_run_llm_judge_persists_and_returns_id(conn, monkeypatch):
    seed_trace(conn)
    add_judge_rubric(conn)

    async def fake_evaluate(self, *args, **kwargs):
        return {"judge_score": 0.8, "judge_pass": True}

    monkeypatch.setattr(
        "pydantic_evals.evaluators.LLMJudge.evaluate", fake_evaluate
    )
    monkeypatch.setattr(evals, "_make_judge_model", lambda cfg: object())

    eval_id = evals.run_rubric("custom-judge", "tr-1")
    assert eval_id and eval_id.startswith("eval-")

    row = conn.execute("SELECT * FROM evals WHERE id = %s", (eval_id,)).fetchone()
    assert row["score"] == 0.8
    assert row["passed"] == 1
    assert row["label"] == "pass"
    assert row["trace_id"] == "tr-1"


def test_run_function_rubric_persists(conn):
    seed_trace(conn)
    conn.execute(
        """INSERT INTO eval_rubrics (id, name, kind, target_kind)
           VALUES ('fn-test', 'fn-test', 'function', 'trace')"""
    )
    conn.commit()

    @evals.register_function_rubric("fn-test")
    def _grader(target, children):
        return evals.EvalResult(score=1.0, passed=True, label="ok", rationale="fine")

    eval_id = evals.run_rubric("fn-test", "tr-1")
    assert eval_id and eval_id.startswith("eval-")
    row = conn.execute("SELECT * FROM evals WHERE id = %s", (eval_id,)).fetchone()
    assert row["score"] == 1.0
    assert row["passed"] == 1
