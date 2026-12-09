"""Unit tests + a tiny synthetic bug benchmark for the PR Co-Pilot engine.  Run: ``pytest -q``"""
from __future__ import annotations

import json

import pytest

from src import analyzer as az

CORE_PREFIXES = ("SEC-", "COR-", "PERF-", "JS-")

# Human-labelled ground truth for the bundled samples (security / correctness / performance rules only).
BENCHMARK = {
    "sample_pr.diff": {
        "SEC-SECRET", "COR-AWAIT", "COR-BLOCKING", "COR-TIMEOUT", "COR-BARE-EXCEPT",
        "COR-MUTABLE-DEFAULT", "COR-ZERO-DIV",
    },
    "sql_injection.diff": {"SEC-SQLI", "SEC-WEAK-HASH"},
    "unoptimized_loop.diff": {
        "PERF-NESTED-LOOP", "PERF-RANGE-LEN", "PERF-STR-CONCAT", "PERF-LIST-MEMBERSHIP", "COR-ZERO-DIV",
    },
    "express_handler.js": {
        "SEC-SECRET", "SEC-SQLI", "SEC-EVAL", "SEC-XSS", "JS-VAR", "JS-LOOSE-EQ", "JS-CONSOLE", "COR-BARE-EXCEPT",
    },
}


def _sample(name: str):
    text = (az.SAMPLES_DIR / name).read_text(encoding="utf-8")
    hint = name if name.endswith(".js") else None
    return text, hint


def _rules(name: str) -> set[str]:
    text, hint = _sample(name)
    return {f.rule_id for f in az.run_static_analysis(az.parse_input(text, hint))}


# ---------------------------------------------------------------- parser
def test_diff_parser_tracks_new_line_numbers():
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,4 @@\n"
        " import os\n-x = 1\n+x = 2\n+y = 3\n \n"
    )
    (fd,) = az.parse_input(diff)
    assert fd.path == "a.py" and fd.language == "python"
    assert fd.added_lines == {2: "x = 2", 3: "y = 3"}
    assert fd.deleted_count == 1


def test_snippet_is_wrapped_as_added_file():
    (fd,) = az.parse_input("def f(x):\n    return x\n")
    assert fd.path == "snippet.py" and set(fd.added_lines) == {1, 2}


def test_javascript_snippet_detected():
    (fd,) = az.parse_input("const a = 1;\nconsole.log(a);\n")
    assert fd.language == "javascript"


def test_empty_input_rejected():
    with pytest.raises(ValueError):
        az.parse_input("   \n")


def test_removed_dashes_line_is_not_mistaken_for_header():
    diff = "--- a/f.py\n+++ b/f.py\n@@ -1,2 +1,1 @@\n--- not a header\n+print('x')\n"
    (fd,) = az.parse_unified_diff(diff)
    assert fd.deleted_count == 1 and 1 in fd.added_lines


# ---------------------------------------------------------------- static rules
def test_sql_injection_detected_through_variable_taint():
    code = 'def f(cur, name):\n    q = f"SELECT * FROM t WHERE n = \'{name}\'"\n    cur.execute(q)\n'
    assert "SEC-SQLI" in {f.rule_id for f in az.run_static_analysis(az.parse_input(code))}


def test_parameterized_query_is_not_flagged():
    code = 'def f(cur, name: str) -> None:\n    """Look up."""\n    cur.execute("SELECT * FROM t WHERE n = ?", (name,))\n'
    assert "SEC-SQLI" not in {f.rule_id for f in az.run_static_analysis(az.parse_input(code))}


def test_guarded_division_is_not_flagged():
    code = 'def avg(xs: list) -> float:\n    """Mean."""\n    if not xs:\n        return 0.0\n    return sum(xs) / len(xs)\n'
    assert "COR-ZERO-DIV" not in {f.rule_id for f in az.run_static_analysis(az.parse_input(code))}


def test_awaited_and_scheduled_coroutines_are_not_flagged():
    code = (
        "import asyncio\n\nasync def a() -> None:\n    \"\"\"x\"\"\"\n\n"
        "async def b() -> None:\n    \"\"\"y\"\"\"\n    await a()\n    t = asyncio.create_task(a())\n    await t\n"
    )
    assert "COR-AWAIT" not in {f.rule_id for f in az.run_static_analysis(az.parse_input(code))}


def test_findings_only_on_added_lines_of_a_real_diff():
    diff = (
        "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1,4 +1,4 @@\n"
        " def old():\n     try:\n         pass\n-    except:\n+    except ValueError:\n         pass\n"
    )
    assert "COR-BARE-EXCEPT" not in {f.rule_id for f in az.run_static_analysis(az.parse_input(diff))}


def test_fragment_hunk_regex_fallback_still_finds_sqli():
    diff = (
        "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -50,3 +50,4 @@ class Repo:\n"
        "         return None\n+    query = \"DELETE FROM users WHERE id = \" + uid +\n"
        "         x = (\n"
    )
    assert "SEC-SQLI" in {f.rule_id for f in az.run_static_analysis(az.parse_input(diff))}


# ---------------------------------------------------------------- benchmark (precision / recall)
@pytest.mark.parametrize("name", sorted(BENCHMARK))
def test_sample_rules_match_labels(name):
    predicted = {r for r in _rules(name) if r.startswith(CORE_PREFIXES)}
    assert predicted == BENCHMARK[name]


def test_overall_precision_recall_on_synthetic_benchmark():
    tp = fp = fn = 0
    for name, expected in BENCHMARK.items():
        predicted = {r for r in _rules(name) if r.startswith(CORE_PREFIXES)}
        tp += len(predicted & expected)
        fp += len(predicted - expected)
        fn += len(expected - predicted)
    precision, recall = tp / (tp + fp), tp / (tp + fn)
    assert precision >= 0.9 and recall >= 0.9


# ---------------------------------------------------------------- RAG
def test_retriever_ranks_the_relevant_standard_first():
    index = az.get_standards_index()
    top = index.search("f-string sql query injection username execute", k=3)
    assert top[0][0].id == "STD-SEC-01"


def test_retriever_filters_by_language():
    index = az.get_standards_index()
    ids = {s.id for s, _, _ in index.search("var strict equality innerHTML", k=10, languages={"python"})}
    assert not any(i.startswith("STD-JS") for i in ids)


def test_report_includes_pinned_mentor_standard():
    text, hint = _sample("sample_pr.diff")
    report = az.review_pull_request(text, filename_hint=hint)
    assert "STD-MENT-01" in {s["id"] for s in report["standards"]["retrieved"]}


# ---------------------------------------------------------------- pipeline / schema
def test_demo_report_schema_and_json_roundtrip():
    text, hint = _sample("sql_injection.diff")
    report = az.review_pull_request(text, mode="demo", filename_hint=hint)
    assert {"meta", "readiness", "summary", "comments", "mentor_feedback", "standards", "diff"} <= set(report)
    assert 0 <= report["readiness"]["score"] <= 100
    assert report["meta"]["mode"] == "demo"
    json.loads(az.export_json(report))
    assert "# BitElevate PR Review" in az.to_markdown(report)


def test_critical_issue_caps_score_and_blocks():
    text, hint = _sample("sql_injection.diff")
    r = az.review_pull_request(text, filename_hint=hint)["readiness"]
    assert r["score"] <= 49 and r["blocking"]


def test_clean_code_scores_high():
    code = (
        'def total(values: list[float]) -> float:\n    """Sum a list of numbers."""\n    return sum(values)\n'
    )
    r = az.review_pull_request(code)["readiness"]
    assert r["score"] >= 90 and not r["blocking"]


def test_demo_mode_is_deterministic():
    text, hint = _sample("unoptimized_loop.diff")
    a = az.review_pull_request(text, filename_hint=hint)
    b = az.review_pull_request(text, filename_hint=hint)
    for key in ("readiness", "comments", "mentor_feedback", "summary"):
        assert a[key] == b[key]


def test_live_mode_without_key_falls_back_with_warning(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    text, hint = _sample("sample_pr.diff")
    report = az.review_pull_request(text, mode="live", provider="openai", api_key="", filename_hint=hint)
    assert report["meta"]["mode"] == "demo" and report["meta"]["warnings"]


# ---------------------------------------------------------------- LLM grounding (no network)
def test_validation_drops_hallucinated_lines_and_files():
    valid = {"a.py": {1, 2, 3}}
    data = {
        "summary": "ok",
        "dimension_scores": {"correctness": 80, "security": "x", "quality": 120},
        "comments": [
            {"file": "a.py", "line": 2, "dimension": "Correctness", "severity": "HIGH", "title": "t", "comment": "real", "hint": "h"},
            {"file": "a.py", "line": 99, "dimension": "security", "severity": "high", "title": "t", "comment": "fake line"},
            {"file": "ghost.py", "line": 1, "dimension": "security", "severity": "high", "title": "t", "comment": "fake file"},
            {"file": "a.py", "line": "L3", "dimension": "weird", "severity": "nope", "comment": "coerced"},
        ],
    }
    out, dropped = az.validate_llm_output(data, valid)
    assert dropped == 2 and [c["line"] for c in out["comments"]] == [2, 3]
    assert out["comments"][0]["dimension"] == "correctness" and out["comments"][0]["severity"] == "high"
    assert out["comments"][1]["dimension"] == "quality" and out["comments"][1]["severity"] == "medium"
    assert out["dimension_scores"] == {"correctness": 80, "security": None, "quality": 100}


def test_extract_json_handles_fences_and_prose():
    assert az.extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert az.extract_json('Sure! {"a": 2} hope that helps') == {"a": 2}
    with pytest.raises(az.LLMError):
        az.extract_json("no json here")


def test_live_pipeline_with_mocked_provider(monkeypatch):
    payload = {
        "summary": "Model summary.",
        "dimension_scores": {"correctness": 60, "security": 90, "quality": 80},
        "comments": [
            {"file": "snippet.py", "line": 2, "dimension": "correctness", "severity": "medium", "title": "Empty list",
             "comment": "Fails on empty input.", "hint": "Try [] as input."},
            {"file": "snippet.py", "line": 500, "dimension": "security", "severity": "critical", "title": "Fake",
             "comment": "hallucinated"},
        ],
        "mentor_feedback": {"strengths": ["Nice"], "hints": ["h"], "next_steps": ["n"], "encouragement": "Go!"},
    }
    monkeypatch.setattr(
        az, "call_llm",
        lambda *a, **k: az.LLMResponse(json.dumps(payload), prompt_tokens=1200, completion_tokens=150),
    )
    code = "def first(xs):\n    return xs[0]\n"
    report = az.review_pull_request(code, mode="live", provider="groq", api_key="test-key")
    assert report["meta"]["mode"] == "live" and report["meta"]["dropped_llm_comments"] == 1
    assert report["meta"]["tokens"] == {"prompt": 1200, "completion": 150}
    assert any(c["source"] == "llm" and c["line"] == 2 for c in report["comments"])
    assert report["summary"] == "Model summary."


def test_live_failure_falls_back_to_demo(monkeypatch):
    def boom(*a, **k):
        raise az.LLMError("HTTP 401: bad key")

    monkeypatch.setattr(az, "call_llm", boom)
    report = az.review_pull_request("def f():\n    pass\n", mode="live", provider="openai", api_key="bad")
    assert report["meta"]["mode"] == "demo" and "401" in report["meta"]["warnings"][0]
