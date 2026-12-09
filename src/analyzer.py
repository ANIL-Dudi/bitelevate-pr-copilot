"""BitElevate PR Co-Pilot - analysis engine.

End-to-end pipeline
-------------------
    raw input -> diff parser -> static analyzer -> RAG retriever -> LLM evaluator -> validated report
                                                                 \\-> Demo Mode (deterministic evaluator)

The module is UI-agnostic: ``review_pull_request`` takes text and returns a plain ``dict`` that is
JSON-serialisable, so the same engine can sit behind Streamlit, a CLI or a GitHub webhook.

Design principles
-----------------
1. Deterministic checks are the source of truth for what they can prove (AST / regex / complexity).
2. The LLM is only asked for what static analysis cannot see (logic, design, mentoring) and every
   comment it returns is validated against the real diff line numbers (anti-hallucination grounding).
3. Feedback is retrieved from a versioned rulebook (RAG) so reviews cite BitElevate standards by ID.
4. Everything works offline in Demo Mode, so a reviewer can try the product without an API key.
"""
from __future__ import annotations

import ast
import json
import math
import os
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

import requests

__version__ = "1.0.0"

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STANDARDS_PATH = ROOT / "data" / "coding_standards.md"
SAMPLES_DIR = ROOT / "samples"

SAMPLES: dict[str, str] = {
    "Buggy async API (FastAPI)": "sample_pr.diff",
    "SQL injection refactor (Flask)": "sql_injection.diff",
    "Unoptimized loops (reporting)": "unoptimized_loop.diff",
    "Express handler (JavaScript snippet)": "express_handler.js",
}

SEVERITIES = ("critical", "high", "medium", "low", "info")
SEVERITY_WEIGHT = {"critical": 25.0, "high": 14.0, "medium": 7.0, "low": 3.0, "info": 0.0}
DIMENSIONS = ("correctness", "security", "quality")
DIMENSION_LABELS = {
    "correctness": "Correctness & Edge Cases",
    "security": "Security & Best Practices",
    "quality": "Code Quality & Maintainability",
}
MAX_LINE_LENGTH = 100
MAX_DIFF_CHARS = 24_000  # prompt budget for the diff section (~6k tokens)


# --------------------------------------------------------------------------------------
# Diff model & parser
# --------------------------------------------------------------------------------------
@dataclass
class DiffLine:
    kind: str  # "add" | "del" | "ctx"
    old_no: Optional[int]
    new_no: Optional[int]
    text: str


@dataclass
class Hunk:
    header: str
    lines: list[DiffLine] = field(default_factory=list)


@dataclass
class FileDiff:
    path: str
    language: str
    status: str = "modified"  # added | modified | deleted
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def added_lines(self) -> dict[int, str]:
        return {
            ln.new_no: ln.text
            for h in self.hunks
            for ln in h.lines
            if ln.kind == "add" and ln.new_no is not None
        }

    @property
    def visible_lines(self) -> dict[int, str]:
        """New-side lines (added + context) a reviewer is allowed to comment on."""
        return {
            ln.new_no: ln.text
            for h in self.hunks
            for ln in h.lines
            if ln.kind != "del" and ln.new_no is not None
        }

    @property
    def deleted_count(self) -> int:
        return sum(1 for h in self.hunks for ln in h.lines if ln.kind == "del")


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_LANG_BY_EXT = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "javascript",
    ".tsx": "javascript",
}


def language_for(path: str) -> str:
    return _LANG_BY_EXT.get(Path(path).suffix.lower(), "text")


def guess_language(code: str) -> str:
    """Cheap heuristic used for pasted snippets that carry no file name."""
    py = len(re.findall(r"^\s*(def |class |import \w|from \w+ import |elif |async def |@\w+)", code, re.M))
    py += len(re.findall(r"^\s*(if|for|while|try|with|else)\b.*:\s*$", code, re.M))
    py += code.count("self.")
    js = len(re.findall(r"\b(const |let |var |function\b|=>|console\.log|require\(|module\.exports|===)", code))
    return "javascript" if js > py else "python"


def looks_like_diff(text: str) -> bool:
    return bool(
        re.search(
            r"^(diff --git |@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@|--- \S.*\n\+\+\+ \S)", text, re.M
        )
    )


def _strip_prefix(path: str) -> str:
    path = path.strip().split("\t")[0]
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


def parse_unified_diff(text: str, default_name: str = "changes.py") -> list[FileDiff]:
    """Parse a unified diff (``git diff`` / ``git show`` / ``diff -u``) into ``FileDiff`` objects.

    Line numbers are tracked from the hunk headers, so every ``DiffLine`` knows its exact position in the
    new file - the anchor that all review comments must reference.
    """
    files: list[FileDiff] = []
    cur: Optional[FileDiff] = None
    hunk: Optional[Hunk] = None
    old_no = new_no = old_rem = new_rem = 0
    pending_old: Optional[str] = None

    for raw in text.split("\n"):
        # ---- inside a hunk: decide whether this line is content or the start of a header ----
        if hunk is not None:
            if raw.startswith(("diff --git ", "@@ ")):
                hunk = None
            elif old_rem <= 0 and new_rem <= 0 and raw.startswith(("--- ", "+++ ")):
                hunk = None
            elif raw[:1] in ("+", "-", " ", "") or raw.startswith("\\"):
                if raw.startswith("\\"):  # "\ No newline at end of file"
                    continue
                kind = {"+": "add", "-": "del"}.get(raw[:1], "ctx")
                text_ = raw[1:] if raw else ""
                if kind == "add":
                    hunk.lines.append(DiffLine("add", None, new_no, text_))
                    new_no += 1
                    new_rem -= 1
                elif kind == "del":
                    hunk.lines.append(DiffLine("del", old_no, None, text_))
                    old_no += 1
                    old_rem -= 1
                else:
                    hunk.lines.append(DiffLine("ctx", old_no, new_no, text_))
                    old_no += 1
                    new_no += 1
                    old_rem -= 1
                    new_rem -= 1
                continue
            else:
                hunk = None

        # ---- header lines ----
        if raw.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", raw)
            path = m.group(2) if m else raw.split()[-1]
            cur = FileDiff(path=path, language=language_for(path))
            files.append(cur)
            pending_old = None
        elif raw.startswith("new file mode"):
            if cur:
                cur.status = "added"
        elif raw.startswith("deleted file mode"):
            if cur:
                cur.status = "deleted"
        elif raw.startswith("--- "):
            pending_old = _strip_prefix(raw[4:])
        elif raw.startswith("+++ "):
            new_path = _strip_prefix(raw[4:])
            if cur is None or cur.hunks:
                cur = FileDiff(path=new_path, language=language_for(new_path))
                files.append(cur)
            if new_path == "/dev/null":
                cur.status = "deleted"
                if pending_old and pending_old != "/dev/null":
                    cur.path, cur.language = pending_old, language_for(pending_old)
            else:
                cur.path, cur.language = new_path, language_for(new_path)
                if pending_old == "/dev/null":
                    cur.status = "added"
        elif raw.startswith("@@ "):
            m = _HUNK_RE.match(raw)
            if not m:
                continue
            if cur is None:  # bare hunks pasted without file headers
                lang = guess_language(text)
                name = default_name if default_name != "changes.py" else f"changes.{'js' if lang == 'javascript' else 'py'}"
                cur = FileDiff(path=name, language=language_for(name))
                files.append(cur)
            old_no, new_no = int(m.group(1)), int(m.group(3))
            old_rem = int(m.group(2)) if m.group(2) is not None else 1
            new_rem = int(m.group(4)) if m.group(4) is not None else 1
            hunk = Hunk(header=raw)
            cur.hunks.append(hunk)

    return [f for f in files if f.hunks]


def snippet_to_filediff(code: str, filename: Optional[str] = None) -> FileDiff:
    """Wrap a pasted code snippet as a single all-added file so it flows through the same pipeline."""
    if filename and language_for(filename) != "text":
        name, lang = filename, language_for(filename)
    else:
        lang = guess_language(code)
        name = f"snippet.{'js' if lang == 'javascript' else 'py'}"
    lines = code.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    hunk = Hunk(
        header=f"@@ -0,0 +1,{len(lines)} @@",
        lines=[DiffLine("add", None, i, t) for i, t in enumerate(lines, start=1)],
    )
    return FileDiff(path=name, language=lang, status="added", hunks=[hunk])


def parse_input(text: str, filename_hint: Optional[str] = None) -> list[FileDiff]:
    """Accept either a unified diff or a raw code snippet and return reviewable files."""
    if not text or not text.strip():
        raise ValueError("Nothing to review - paste a diff or code snippet, or load a sample PR.")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if looks_like_diff(text):
        files = parse_unified_diff(text, default_name=filename_hint or "changes.py")
    else:
        files = [snippet_to_filediff(text, filename_hint)]
    files = [f for f in files if f.status != "deleted" and f.added_lines]
    if not files:
        raise ValueError("No added lines were found in the input, so there is nothing to review.")
    return files


# --------------------------------------------------------------------------------------
# Rule catalog (every static finding maps to a BitElevate standard ID)
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class RuleSpec:
    dimension: str
    severity: str
    standard: str
    title: str
    message: str
    hint: str


RULES: dict[str, RuleSpec] = {
    # ---- security ----
    "SEC-SQLI": RuleSpec(
        "security", "critical", "STD-SEC-01",
        "SQL built from untrusted strings (SQL injection)",
        "This query is assembled with string formatting or concatenation, so user-controlled input can change the SQL itself.",
        "What happens if the value is `' OR '1'='1`? Look up how your driver's placeholders (`?`, `%s`, named params) keep data apart from the query text.",
    ),
    "SEC-SECRET": RuleSpec(
        "security", "high", "STD-SEC-02",
        "Hard-coded secret or credential",
        "A key/token/password literal is committed in source code and will live in Git history forever.",
        "If this repo became public today, who could use this value? Where do twelve-factor apps keep configuration, and how would you rotate this key?",
    ),
    "SEC-EVAL": RuleSpec(
        "security", "high", "STD-SEC-03",
        "Dynamic code evaluation",
        "`eval`/`exec`/`new Function` runs whatever text it receives with your server's privileges.",
        "Which characters could a caller send that turn this 'expression' into a command? Is there a data-only parser (JSON, `ast.literal_eval`) that already fits?",
    ),
    "SEC-SHELL": RuleSpec(
        "security", "high", "STD-SEC-04",
        "Shell invocation (command-injection risk)",
        "Running commands through a shell lets metacharacters in the input append extra commands.",
        "What does the shell do with a semicolon inside this string? How could `subprocess.run([...])` avoid involving a shell at all?",
    ),
    "SEC-WEAK-HASH": RuleSpec(
        "security", "high", "STD-SEC-05",
        "Weak hash algorithm",
        "MD5/SHA-1 are fast and broken for security use; password hashes can be brute-forced at enormous speed.",
        "Which property should a *password* hash have that a file checksum does not? Compare bcrypt, scrypt and argon2.",
    ),
    "SEC-DESERIALIZE": RuleSpec(
        "security", "high", "STD-SEC-05",
        "Unsafe deserialization",
        "`pickle`/`marshal`/`yaml.load` can execute code embedded in untrusted data.",
        "What data format could carry the same information without being able to run code? Look up `yaml.safe_load` and JSON.",
    ),
    "SEC-XSS": RuleSpec(
        "security", "high", "STD-JS-02",
        "Untrusted data written into the DOM (XSS)",
        "Assigning strings to `innerHTML` / `document.write` lets injected markup and event handlers execute.",
        "What happens if the input contains `<img src=x onerror=alert(1)>`? Which DOM property treats the same text as plain text?",
    ),
    # ---- correctness ----
    "COR-AWAIT": RuleSpec(
        "correctness", "high", "STD-COR-01",
        "Coroutine called without `await`",
        "Calling an `async def` function only creates a coroutine object; the body never runs unless it is awaited or scheduled.",
        "What type does this call actually return? Print `type(...)` and compare it with what the next line expects.",
    ),
    "COR-BLOCKING": RuleSpec(
        "correctness", "high", "STD-COR-02",
        "Blocking call inside `async def`",
        "A synchronous call here freezes the event loop, stalling every other request handled by the same process.",
        "While this line runs, what can the event loop do for the next request? Which awaitable or async-client alternative exists?",
    ),
    "COR-TIMEOUT": RuleSpec(
        "correctness", "medium", "STD-COR-03",
        "Network call without a timeout",
        "`requests` waits forever by default, so one slow dependency can exhaust all workers.",
        "If the other service never answers, how long does this request wait? What should the caller see after five seconds?",
    ),
    "COR-BARE-EXCEPT": RuleSpec(
        "correctness", "medium", "STD-COR-04",
        "Overly broad or silent error handling",
        "Catching everything (or nothing) hides real bugs and can swallow `KeyboardInterrupt`/`SystemExit`.",
        "Which exact failure are you expecting here? What would you want to see in the logs at 2 a.m. if something else went wrong?",
    ),
    "COR-MUTABLE-DEFAULT": RuleSpec(
        "correctness", "medium", "STD-COR-05",
        "Mutable default argument",
        "Default values are evaluated once at definition time, so every call shares the same list/dict/set.",
        "When is a default value evaluated - on every call or once? Call the function twice and print the default to find out.",
    ),
    "COR-RESOURCE": RuleSpec(
        "correctness", "low", "STD-COR-06",
        "File opened without a context manager",
        "If an exception occurs before `close()`, the handle leaks.",
        "If an exception is raised between `open()` and `close()`, which line runs next? How does `with` change that?",
    ),
    "COR-ZERO-DIV": RuleSpec(
        "correctness", "medium", "STD-COR-07",
        "Possible division by zero on empty input",
        "Dividing by `len(...)` without a guard raises `ZeroDivisionError` when the collection is empty.",
        "What should this function return for an empty list? Write that test first and see which line fails.",
    ),
    # ---- quality & performance ----
    "QUA-DOCSTRING": RuleSpec(
        "quality", "low", "STD-QUA-01",
        "Public function has no docstring",
        "Docstrings are the first thing teammates (and tooling) read.",
        "Could a teammate use this function correctly without reading its body? Write the one sentence that would let them.",
    ),
    "QUA-TYPEHINT": RuleSpec(
        "quality", "low", "STD-QUA-02",
        "Missing type hints",
        "Annotations document intent and let editors and `mypy` catch mistakes early.",
        "What types go in and what comes out? Add the annotations and see whether your editor flags any caller.",
    ),
    "QUA-COMPLEXITY": RuleSpec(
        "quality", "medium", "STD-QUA-03",
        "Function is too complex",
        "High cyclomatic complexity makes a function hard to test and review.",
        "Can you describe what this function does without using the word 'and'? Where is the natural seam to split it?",
    ),
    "QUA-LONG-FUNC": RuleSpec(
        "quality", "low", "STD-QUA-03",
        "Function is too long",
        "Long functions usually do more than one job.",
        "Which block could be extracted into a helper with a name that explains it?",
    ),
    "QUA-PARAMS": RuleSpec(
        "quality", "low", "STD-QUA-03",
        "Too many parameters",
        "Functions with many parameters are hard to call correctly.",
        "Do some of these parameters always travel together? Would a small dataclass express that?",
    ),
    "QUA-PRINT": RuleSpec(
        "quality", "low", "STD-QUA-04",
        "`print` used instead of logging",
        "Prints cannot be filtered, redirected or structured in production.",
        "How would you silence this message in production but keep it while debugging? Which log level fits it?",
    ),
    "QUA-NONE-CMP": RuleSpec(
        "quality", "low", "STD-QUA-05",
        "Comparison to `None` with `==` / `!=`",
        "`None` is a singleton; PEP 8 asks for identity checks.",
        "What is the difference between `==` and `is`? Which one does PEP 8 recommend for `None`, and why?",
    ),
    "QUA-LINE-LEN": RuleSpec(
        "quality", "info", "STD-QUA-05",
        "Line longer than 100 characters",
        "Long lines are harder to read in side-by-side diffs.",
        "Where could this line break naturally - at an operator, an argument or a variable?",
    ),
    "QUA-TODO": RuleSpec(
        "quality", "info", "STD-GIT-01",
        "TODO/FIXME left in the change",
        "Unresolved markers tend to be forgotten once the PR merges.",
        "Is this something to finish before merging, or should it become a tracked issue?",
    ),
    "PERF-NESTED-LOOP": RuleSpec(
        "quality", "medium", "STD-PERF-01",
        "Nested loop (quadratic work)",
        "A loop inside a loop over the same data makes runtime grow with the square of the input.",
        "If the input grows 10x, how many times does the inner line run? Which data structure answers 'have I seen this?' in constant time?",
    ),
    "PERF-RANGE-LEN": RuleSpec(
        "quality", "low", "STD-PERF-01",
        "`range(len(x))` loop",
        "Index loops are error-prone and noisier than iterating directly.",
        "Do you need the index here at all? Look up `enumerate` and plain `for item in items`.",
    ),
    "PERF-STR-CONCAT": RuleSpec(
        "quality", "low", "STD-PERF-01",
        "String built with `+=` inside a loop",
        "Repeated concatenation copies the string every iteration.",
        "What would you collect each piece into, so the string is built once at the end?",
    ),
    "PERF-LIST-MEMBERSHIP": RuleSpec(
        "quality", "medium", "STD-PERF-01",
        "List membership test inside a loop",
        "`x in some_list` scans the list, so inside a loop it becomes quadratic.",
        "Which built-in container gives constant-time membership checks?",
    ),
    "JS-VAR": RuleSpec(
        "quality", "low", "STD-JS-01",
        "`var` declaration",
        "`var` is function-scoped and hoisted, which causes subtle bugs.",
        "What scope does `var` give this variable compared with `let`/`const`? Could it be `const`?",
    ),
    "JS-LOOSE-EQ": RuleSpec(
        "quality", "low", "STD-JS-01",
        "Loose equality (`==` / `!=`)",
        "Loose equality applies surprising type coercion.",
        "What does `\"0\" == false` evaluate to, and why? What does `===` do differently?",
    ),
    "JS-CONSOLE": RuleSpec(
        "quality", "low", "STD-QUA-04",
        "`console.log` left in code",
        "Debug output leaks data and clutters production logs.",
        "Which project logger (with levels) should this go through instead?",
    ),
}


@dataclass
class Finding:
    rule_id: str
    file: str
    line: int
    severity: str
    dimension: str
    title: str
    message: str
    hint: str
    standard: str = ""
    source: str = "static"  # static | llm
    mentor_note: str = ""
    code: str = ""


# --------------------------------------------------------------------------------------
# Static analysis (deterministic): AST for Python, regex for everything else
# --------------------------------------------------------------------------------------
class _Emitter:
    """Creates de-duplicated findings for one file."""

    def __init__(self, path: str, sink: dict):
        self.path, self.sink = path, sink

    def __call__(self, rule_id: str, line: Optional[int], detail: Optional[str] = None) -> None:
        if line is None:
            return
        key = (rule_id, self.path, line)
        if key in self.sink:
            return
        spec = RULES[rule_id]
        message = spec.message + (f" ({detail})" if detail else "")
        self.sink[key] = Finding(
            rule_id=rule_id, file=self.path, line=line, severity=spec.severity,
            dimension=spec.dimension, title=spec.title, message=message, hint=spec.hint,
            standard=spec.standard,
        )


_SQL_RE = re.compile(
    r"\b(select\s.+?\sfrom|insert\s+into|update\s+\S+\s+set|delete\s+from|drop\s+table)\b", re.I | re.S
)
_REQUESTS_CALLS = {f"requests.{m}" for m in ("get", "post", "put", "patch", "delete", "head", "request")}
_BLOCKING_CALLS = _REQUESTS_CALLS | {
    "time.sleep", "urllib.request.urlopen", "subprocess.run", "subprocess.call", "subprocess.check_output",
}
_ASYNC_STDLIB = {"asyncio.sleep", "asyncio.wait_for", "asyncio.gather", "asyncio.wait", "asyncio.open_connection"}
_AWAIT_FLAG_PARENTS = (
    ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.BinOp, ast.Attribute,
    ast.Subscript, ast.Compare, ast.UnaryOp, ast.BoolOp, ast.If,
)
_FUNC_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _dotted(node: ast.AST) -> Optional[str]:
    """Return 'a.b.c' for Name/Attribute chains, else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _complexity(fn: ast.AST) -> int:
    """McCabe-style cyclomatic complexity of one function (nested defs excluded)."""
    total = 1

    def visit(node: ast.AST) -> None:
        nonlocal total
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (*_FUNC_TYPES, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)):
                total += 1
            elif isinstance(child, ast.BoolOp):
                total += len(child.values) - 1
            elif isinstance(child, ast.comprehension):
                total += 1 + len(child.ifs)
            elif hasattr(ast, "match_case") and isinstance(child, ast.match_case):
                total += 1
            visit(child)

    visit(fn)
    return total


class _PyChecker:
    """AST rules. Findings are only raised for lines that were *added* by the PR."""

    def __init__(self, tree: ast.AST, line_map: dict[int, int], added: set[int], emit: _Emitter):
        self.tree, self.line_map, self.added, self.emit = tree, line_map, added, emit
        self.parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
        self.async_names = {n.name for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)}
        self._scope_cache: dict[Any, tuple[set[str], set[str]]] = {}

    # ---- helpers ----
    def ln(self, node: ast.AST) -> Optional[int]:
        return self.line_map.get(getattr(node, "lineno", -1))

    def added_node(self, node: ast.AST) -> bool:
        return self.ln(node) in self.added

    def ancestors(self, node: ast.AST):
        while node in self.parents:
            node = self.parents[node]
            yield node

    def func_of(self, node: ast.AST) -> Optional[ast.AST]:
        return next((a for a in self.ancestors(node) if isinstance(a, _FUNC_TYPES)), None)

    def in_async(self, node: ast.AST) -> bool:
        return isinstance(self.func_of(node), ast.AsyncFunctionDef)

    def loop_ancestors(self, node: ast.AST) -> list[ast.AST]:
        loops = []
        for a in self.ancestors(node):
            if isinstance(a, _FUNC_TYPES):
                break
            if isinstance(a, (ast.For, ast.AsyncFor, ast.While)):
                loops.append(a)
        return loops

    def scope_names(self, node: ast.AST) -> tuple[set[str], set[str]]:
        """(names initialised as str, names initialised as list) within the enclosing function."""
        scope = self.func_of(node) or self.tree
        if scope in self._scope_cache:
            return self._scope_cache[scope]
        strs: set[str] = set()
        lists: set[str] = set()
        for n in ast.walk(scope):
            if not isinstance(n, ast.Assign):
                continue
            v = n.value
            is_str = (isinstance(v, ast.Constant) and isinstance(v.value, str)) or isinstance(v, ast.JoinedStr)
            is_list = isinstance(v, (ast.List, ast.ListComp)) or (
                isinstance(v, ast.Call) and _dotted(v.func) == "list"
            )
            for t in n.targets:
                if isinstance(t, ast.Name):
                    if is_str:
                        strs.add(t.id)
                    elif is_list:
                        lists.add(t.id)
        self._scope_cache[scope] = (strs, lists)
        return strs, lists

    def run(self) -> None:
        for node in ast.walk(self.tree):
            if isinstance(node, _FUNC_TYPES):
                self.check_function(node)
            elif isinstance(node, ast.Call):
                self.check_call(node)
            elif isinstance(node, ast.ExceptHandler):
                self.check_handler(node)
            elif isinstance(node, ast.BinOp):
                self.check_binop(node)
            elif isinstance(node, ast.Compare):
                self.check_compare(node)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                self.check_loop(node)
            elif isinstance(node, ast.AugAssign):
                self.check_augassign(node)
            elif isinstance(node, ast.Assign):
                self.check_assign(node)

    # ---- function-level rules ----
    def check_function(self, fn: ast.AST) -> None:
        assert isinstance(fn, _FUNC_TYPES)
        def_line = self.ln(fn)
        def_added = def_line in self.added
        end = getattr(fn, "end_lineno", fn.lineno)
        touched = def_added or any(self.line_map.get(n) in self.added for n in range(fn.lineno, end + 1))

        defaults = list(fn.args.defaults) + [d for d in fn.args.kw_defaults if d is not None]
        for d in defaults:
            is_mutable = isinstance(d, (ast.List, ast.Dict, ast.Set)) or (
                isinstance(d, ast.Call) and _dotted(d.func) in {"list", "dict", "set"}
            )
            if is_mutable and self.added_node(d):
                self.emit("COR-MUTABLE-DEFAULT", self.ln(d), f"parameter default in `{fn.name}`")

        args = [a for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs) if a.arg not in ("self", "cls")]

        if def_added and not fn.name.startswith("__"):
            if not fn.name.startswith(("_", "test")) and ast.get_docstring(fn) is None:
                self.emit("QUA-DOCSTRING", def_line, f"`{fn.name}`")
            missing = [a.arg for a in args if a.annotation is None]
            if fn.returns is None:
                missing.append("return type")
            if missing:
                self.emit("QUA-TYPEHINT", def_line, f"`{fn.name}` is missing: {', '.join(missing)}")

        if touched and def_line is not None:
            if len(args) > 5:
                self.emit("QUA-PARAMS", def_line, f"`{fn.name}` takes {len(args)} parameters")
            cc = _complexity(fn)
            if cc > 10:
                self.emit("QUA-COMPLEXITY", def_line, f"`{fn.name}` has cyclomatic complexity {cc}")
            length = end - fn.lineno + 1
            if length > 50:
                self.emit("QUA-LONG-FUNC", def_line, f"`{fn.name}` is {length} lines long")

    # ---- call rules ----
    def check_call(self, node: ast.Call) -> None:
        if not self.added_node(node):
            return
        line = self.ln(node)
        name = _dotted(node.func) or ""
        kw = {k.arg: k.value for k in node.keywords if k.arg}
        has_kwargs_unpack = any(k.arg is None for k in node.keywords)

        # missing await
        is_coro = (isinstance(node.func, ast.Name) and node.func.id in self.async_names) or name in _ASYNC_STDLIB
        if is_coro and isinstance(self.parents.get(node), _AWAIT_FLAG_PARENTS):
            self.emit("COR-AWAIT", line, f"`{name}()` is never awaited")

        # blocking inside async
        if self.in_async(node) and name in _BLOCKING_CALLS:
            self.emit("COR-BLOCKING", line, f"`{name}` inside `async def`")

        # timeouts
        if name in _REQUESTS_CALLS and "timeout" not in kw and not has_kwargs_unpack:
            self.emit("COR-TIMEOUT", line, f"`{name}` has no `timeout=`")

        # shell
        shell_true = isinstance(kw.get("shell"), ast.Constant) and kw["shell"].value is True
        if name in {"os.system", "os.popen"} or (name.startswith("subprocess.") and shell_true):
            self.emit("SEC-SHELL", line, f"`{name}`")

        # weak hash / deserialization
        if name in {"hashlib.md5", "hashlib.sha1"}:
            self.emit("SEC-WEAK-HASH", line, f"`{name}`")
        if name in {"pickle.load", "pickle.loads", "cPickle.loads", "marshal.loads", "dill.loads"} or (
            name == "yaml.load" and "Loader" not in kw and len(node.args) < 2
        ):
            self.emit("SEC-DESERIALIZE", line, f"`{name}`")

        # SQL injection
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "executescript", "raw", "read_sql", "read_sql_query"}
            and node.args
            and self._is_dynamic_sql(node.args[0], node)
        ):
            self.emit("SEC-SQLI", line, f"`.{node.func.attr}()` receives a dynamically built query")

        # print
        if isinstance(node.func, ast.Name) and node.func.id == "print":
            self.emit("QUA-PRINT", line)

    def _dynamic_sql_expr(self, e: ast.AST) -> bool:
        if isinstance(e, ast.JoinedStr):
            has_fmt = any(isinstance(v, ast.FormattedValue) for v in e.values)
            text = "".join(v.value for v in e.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
            return has_fmt and bool(_SQL_RE.search(text))
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Add, ast.Mod)):
            if isinstance(e.left, ast.Constant) and isinstance(e.right, ast.Constant):
                return False
            text = " ".join(c.value for c in ast.walk(e) if isinstance(c, ast.Constant) and isinstance(c.value, str))
            return bool(_SQL_RE.search(text))
        if (
            isinstance(e, ast.Call)
            and isinstance(e.func, ast.Attribute)
            and e.func.attr == "format"
            and isinstance(e.func.value, ast.Constant)
            and isinstance(e.func.value.value, str)
        ):
            return bool(_SQL_RE.search(e.func.value.value)) and bool(e.args or e.keywords)
        return False

    def _is_dynamic_sql(self, expr: ast.AST, call: ast.AST) -> bool:
        if self._dynamic_sql_expr(expr):
            return True
        if isinstance(expr, ast.Name):  # light taint tracking: query = f"..."; cursor.execute(query)
            scope = self.func_of(call) or self.tree
            for n in ast.walk(scope):
                if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == expr.id for t in n.targets):
                    if self._dynamic_sql_expr(n.value):
                        return True
                if isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name) and n.target.id == expr.id:
                    if self._dynamic_sql_expr(n.value) or isinstance(n.value, ast.JoinedStr):
                        return True
        return False

    # ---- other node rules ----
    def check_handler(self, node: ast.ExceptHandler) -> None:
        if not self.added_node(node):
            return
        silent = all(
            isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
            for s in node.body
        )
        if node.type is None:
            self.emit("COR-BARE-EXCEPT", self.ln(node), "bare `except:`" + (" that silently passes" if silent else ""))
        elif isinstance(node.type, ast.Name) and node.type.id in {"Exception", "BaseException"} and silent:
            self.emit("COR-BARE-EXCEPT", self.ln(node), f"`except {node.type.id}` that silently passes")

    def check_binop(self, node: ast.BinOp) -> None:
        if not isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) or not self.added_node(node):
            return
        right = node.right
        if not (isinstance(right, ast.Call) and _dotted(right.func) == "len" and right.args):
            return
        names = {n.id for n in ast.walk(right.args[0]) if isinstance(n, ast.Name)}
        scope = self.func_of(node) or self.tree
        for n in ast.walk(scope):
            if isinstance(n, (ast.If, ast.IfExp, ast.While, ast.Assert)) and getattr(n, "lineno", 10**9) <= node.lineno:
                if names & {x.id for x in ast.walk(n.test) if isinstance(x, ast.Name)}:
                    return  # a guard on the same collection exists
        self.emit("COR-ZERO-DIV", self.ln(node), f"`len({ast.unparse(right.args[0])})` can be 0")

    def check_compare(self, node: ast.Compare) -> None:
        if not self.added_node(node):
            return
        left_none = isinstance(node.left, ast.Constant) and node.left.value is None
        for op, comp in zip(node.ops, node.comparators):
            right_none = isinstance(comp, ast.Constant) and comp.value is None
            if isinstance(op, (ast.Eq, ast.NotEq)) and (left_none or right_none):
                self.emit("QUA-NONE-CMP", self.ln(node))
            if isinstance(op, (ast.In, ast.NotIn)) and isinstance(comp, ast.Name) and self.loop_ancestors(node):
                _, lists = self.scope_names(node)
                if comp.id in lists:
                    self.emit("PERF-LIST-MEMBERSHIP", self.ln(node), f"`{comp.id}` is a list")

    def check_loop(self, node: ast.AST) -> None:
        if not self.added_node(node):
            return
        if self.loop_ancestors(node):
            self.emit("PERF-NESTED-LOOP", self.ln(node))
        if isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(node.iter, ast.Call):
            if _dotted(node.iter.func) == "range" and any(
                isinstance(a, ast.Call) and _dotted(a.func) == "len" for a in node.iter.args
            ):
                self.emit("PERF-RANGE-LEN", self.ln(node))

    def check_augassign(self, node: ast.AugAssign) -> None:
        if not isinstance(node.op, ast.Add) or not self.added_node(node) or not self.loop_ancestors(node):
            return
        strs, _ = self.scope_names(node)
        v = node.value
        is_str = (
            (isinstance(v, ast.Constant) and isinstance(v.value, str))
            or isinstance(v, ast.JoinedStr)
            or (isinstance(v, ast.Call) and _dotted(v.func) == "str")
            or (isinstance(node.target, ast.Name) and node.target.id in strs)
        )
        if is_str:
            self.emit("PERF-STR-CONCAT", self.ln(node))

    def check_assign(self, node: ast.Assign) -> None:
        if (
            isinstance(node.value, ast.Call)
            and _dotted(node.value.func) in {"open", "io.open"}
            and self.added_node(node)
        ):
            self.emit("COR-RESOURCE", self.ln(node))


def _best_parse(side: list[DiffLine]) -> Optional[tuple[ast.AST, dict[int, int]]]:
    """Parse the new-side of a hunk as Python.

    Hunks are fragments, so a plain ``ast.parse`` often fails. We try (a) the raw text, (b) wrapped in
    ``if True:`` for indented fragments, and (c) trimming context lines at the edges that cut a block in half.
    Returns the tree and a map {ast line number -> new-file line number}.
    """
    n = len(side)
    max_lead = 0
    while max_lead < min(8, n) and side[max_lead].kind == "ctx":
        max_lead += 1
    max_trail = 0
    while max_trail < min(4, n) and side[n - 1 - max_trail].kind == "ctx":
        max_trail += 1
    for lead in range(max_lead + 1):
        for trail in range(max_trail + 1):
            seg = side[lead: n - trail]
            if not any(ln.kind == "add" for ln in seg):
                continue
            texts = [ln.text for ln in seg]
            nos = [ln.new_no for ln in seg]
            for wrap in (False, True):
                src = (["if True:"] + [("    " + t) if t.strip() else t for t in texts]) if wrap else texts
                try:
                    tree = ast.parse("\n".join(src))
                except (SyntaxError, ValueError, MemoryError, RecursionError):
                    continue
                offset = 1 if wrap else 0
                return tree, {i + 1 + offset: no for i, no in enumerate(nos) if no is not None}
    return None


def _analyze_python(fd: FileDiff, emit: _Emitter) -> set[int]:
    """Run AST rules over every hunk. Returns the new-file lines covered by a successful parse."""
    covered: set[int] = set()
    added = set(fd.added_lines)
    for hunk in fd.hunks:
        side = [ln for ln in hunk.lines if ln.kind != "del" and ln.new_no is not None]
        if not any(ln.kind == "add" for ln in side):
            continue
        parsed = _best_parse(side)
        if parsed is None:
            continue
        tree, line_map = parsed
        covered.update(line_map.values())
        _PyChecker(tree, line_map, added, emit).run()
    return covered


_PLACEHOLDER_RE = re.compile(r"(?i)(example|placeholder|changeme|change_me|your[_-]|xxxx|<[^>]+>|dummy|\*{4,})")
_ENV_RE = re.compile(r"(os\.environ|os\.getenv|getenv\(|process\.env|config\[|settings\.)")
_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)\b[\w.]*(api[_-]?key|secret|passwd|password|token|private[_-]?key|access[_-]?key)\w*["']?\s*[:=]\s*["'][^"'\s]{8,}["']"""
)
_SECRET_LITERAL_RE = re.compile(r"\b(AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9_\-]{16,}|ghp_[A-Za-z0-9]{30,}|xox[abp]-[A-Za-z0-9\-]{10,})")
_EVAL_RE = re.compile(r"(?<![\w.])(?:eval|exec)\s*\(")
_STRING_LITERAL_RE = re.compile(r"\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`")
_LOOSE_EQ_RE = re.compile(r"(?<![=!<>])(==|!=)(?!=)")
_JS_SQL_CALL_RE = re.compile(r"""(?i)\b(?:query|execute)\s*\(\s*(?:`[^`]*\$\{|"[^"\n]*"\s*\+|'[^'\n]*'\s*\+)""")
_SQL_KW = r"(?:select\s.+?\sfrom|insert\s+into|update\s+\S+\s+set|delete\s+from)"
_JS_SQL_STMT_RE = re.compile(rf"""(?i)\b{_SQL_KW}\b.*(?:\$\{{|["'`]\s*\+\s*\w)""")
_PY_SQL_FALLBACK_RES = [
    re.compile(rf"""(?i)\bf["'][^"']*\b{_SQL_KW}\b[^"']*\{{"""),
    re.compile(rf"""(?i)["'][^"']*\b{_SQL_KW}\b[^"']*["']\s*%\s*[\(\w]"""),
    re.compile(rf"""(?i)["'][^"']*\b{_SQL_KW}\b[^"']*["']\s*\.format\("""),
    re.compile(rf"""(?i)["'][^"']*\b{_SQL_KW}\b[^"']*["']\s*\+\s*\w"""),
]


def _analyze_regex(fd: FileDiff, emit: _Emitter, ast_covered: set[int]) -> None:
    lang = fd.language
    for no, text in sorted(fd.added_lines.items()):
        stripped = text.strip()
        is_comment = stripped.startswith("#") if lang == "python" else stripped.startswith(("//", "/*", "*"))

        if re.search(r"(#|//|/\*).*\b(TODO|FIXME|HACK|XXX)\b", text):
            emit("QUA-TODO", no)
        if len(text) > MAX_LINE_LENGTH:
            emit("QUA-LINE-LEN", no, f"{len(text)} characters")
        if is_comment or not stripped:
            continue

        if not _PLACEHOLDER_RE.search(text) and not _ENV_RE.search(text):
            if _SECRET_ASSIGN_RE.search(text) or _SECRET_LITERAL_RE.search(text):
                emit("SEC-SECRET", no)

        if lang in ("python", "javascript") and _EVAL_RE.search(text) and (
            lang == "python" or "eval" in text
        ):
            if lang == "python" or re.search(r"(?<![\w.])eval\s*\(", text):
                emit("SEC-EVAL", no)

        if lang == "python" and no not in ast_covered:  # AST unavailable for this hunk -> regex fallback
            if any(r.search(text) for r in _PY_SQL_FALLBACK_RES):
                emit("SEC-SQLI", no, "dynamically built SQL string")

        if lang == "javascript":
            no_str = _STRING_LITERAL_RE.sub('""', text)
            if re.match(r"\s*var\s+\w", text):
                emit("JS-VAR", no)
            if _LOOSE_EQ_RE.search(no_str):
                emit("JS-LOOSE-EQ", no)
            if re.search(r"\bconsole\.(log|debug)\s*\(", text):
                emit("JS-CONSOLE", no)
            if re.search(r"\.innerHTML\s*=|document\.write(ln)?\s*\(|dangerouslySetInnerHTML", text):
                emit("SEC-XSS", no)
            if re.search(r"\bnew\s+Function\s*\(", text):
                emit("SEC-EVAL", no)
            if re.search(r"catch\s*(\(\s*\w*\s*\))?\s*\{\s*\}", text):
                emit("COR-BARE-EXCEPT", no, "empty `catch` block")
            if _JS_SQL_CALL_RE.search(text) or _JS_SQL_STMT_RE.search(text):
                emit("SEC-SQLI", no, "SQL assembled with string concatenation / template literal")


def run_static_analysis(files: list[FileDiff]) -> list[Finding]:
    """Run all deterministic checks and return findings sorted by file, line and severity."""
    sink: dict[tuple, Finding] = {}
    for fd in files:
        emit = _Emitter(fd.path, sink)
        covered = _analyze_python(fd, emit) if fd.language == "python" else set()
        _analyze_regex(fd, emit, covered)
        visible = fd.visible_lines
        for f in sink.values():
            if f.file == fd.path and not f.code:
                f.code = visible.get(f.line, "").strip()
    return sorted(sink.values(), key=lambda f: (f.file, f.line, SEVERITIES.index(f.severity), f.rule_id))


# --------------------------------------------------------------------------------------
# RAG: lightweight TF-IDF retriever over the BitElevate coding standards
# --------------------------------------------------------------------------------------
@dataclass
class Standard:
    id: str
    title: str
    severity: str
    applies_to: list[str]
    keywords: list[str]
    rule: str
    why: str
    hint: str
    pinned: bool
    text: str


_STD_HEAD_RE = re.compile(r"^##\s+(STD-[A-Z]+-\d+)\s*[\u00b7\-\u2013:]\s*(.+?)\s*$", re.M)
_STOPWORDS = frozenset(
    "a an and are as at be by for from has have in is it its of on or that the this to use with your you "
    "not do does into than then them they their which when what who why how can will should must never "
    "every each all any only one two more most".split()
)


def _field(body: str, name: str) -> str:
    m = re.search(rf"\*\*{re.escape(name)}:\*\*\s*(.+)", body)
    return m.group(1).strip() if m else ""


def load_standards(path: Path | str = DEFAULT_STANDARDS_PATH) -> list[Standard]:
    """Chunk the rulebook: one ``## STD-...`` section per rule."""
    text = Path(path).read_text(encoding="utf-8")
    matches = list(_STD_HEAD_RE.finditer(text))
    standards: list[Standard] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end].strip()
        standards.append(
            Standard(
                id=m.group(1),
                title=m.group(2),
                severity=_field(body, "Severity").lower() or "info",
                applies_to=[s.strip().lower() for s in _field(body, "Applies to").split(",") if s.strip()] or ["all"],
                keywords=_field(body, "Keywords").split(),
                rule=_field(body, "Rule"),
                why=_field(body, "Why"),
                hint=_field(body, "Mentor hint"),
                pinned=_field(body, "Pinned").lower() == "true",
                text=body,
            )
        )
    if not standards:
        raise ValueError(f"No '## STD-XXX-NN' sections found in {path}")
    return standards


class StandardsIndex:
    """Sparse TF-IDF + cosine similarity. No model download, no vector DB - deterministic and offline.

    The interface (``search``) is deliberately the same shape an embedding retriever would expose, so
    swapping in sentence-transformers / pgvector later is a one-class change.
    """

    def __init__(self, standards: list[Standard]):
        self.standards = standards
        self.by_id = {s.id: s for s in standards}
        docs = [self._tokens(f"{s.title} {' '.join(s.keywords)} {' '.join(s.keywords)} {s.text}") for s in standards]
        df: Counter[str] = Counter()
        for toks in docs:
            df.update(set(toks))
        n = len(docs)
        self.idf = {t: math.log((1 + n) / (1 + c)) + 1.0 for t, c in df.items()}
        self.vectors = [self._vector(toks) for toks in docs]

    @staticmethod
    def _tokens(text: str) -> list[str]:
        return [t for t in re.findall(r"[a-z][a-z0-9_]+", text.lower()) if t not in _STOPWORDS]

    def _vector(self, toks: list[str]) -> dict[str, float]:
        tf = Counter(toks)
        vec = {t: (1 + math.log(c)) * self.idf[t] for t, c in tf.items() if t in self.idf}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items()}

    def search(
        self, query: str, k: int = 4, languages: Optional[set[str]] = None,
        boost_ids: frozenset[str] | set[str] = frozenset(),
    ) -> list[tuple[Standard, float, str]]:
        """Return up to ``k`` (standard, score, reason). Pinned standards are excluded (added separately)."""
        q = self._vector(self._tokens(query))
        scored: list[tuple[Standard, float, str]] = []
        for std, vec in zip(self.standards, self.vectors):
            if std.pinned:
                continue
            if languages and "all" not in std.applies_to and not (set(std.applies_to) & languages):
                continue
            sim = sum(w * vec.get(t, 0.0) for t, w in q.items())
            reason = "semantic match"
            if std.id in boost_ids:
                sim += 1.0
                reason = "violated by a static finding"
            if sim > 0:
                scored.append((std, round(sim, 3), reason))
        scored.sort(key=lambda x: (-x[1], x[0].id))
        return scored[:k]


@lru_cache(maxsize=8)
def _load_index_cached(path: str, mtime: float) -> StandardsIndex:
    return StandardsIndex(load_standards(path))


def get_standards_index(path: Path | str = DEFAULT_STANDARDS_PATH) -> StandardsIndex:
    p = Path(path)
    return _load_index_cached(str(p), p.stat().st_mtime)


def retrieve_standards(
    files: list[FileDiff], findings: list[Finding], index: StandardsIndex, k: int = 4
) -> list[dict[str, Any]]:
    """Build the retrieval query from the diff + static findings, then fetch top-k rules (+ pinned)."""
    code = "\n".join(t for f in files for t in f.added_lines.values())[:8000]
    query = " ".join(
        [code]
        + [f"{f.title} {f.rule_id} {f.standard}" for f in findings]
        + [f.path for f in files]
    )
    languages = {f.language for f in files if f.language != "text"}
    boost = {f.standard for f in findings if f.standard}
    hits = index.search(query, k=k, languages=languages or None, boost_ids=boost)
    out = [
        {"id": s.id, "title": s.title, "severity": s.severity, "score": score, "reason": reason,
         "rule": s.rule, "why": s.why, "hint": s.hint, "pinned": False}
        for s, score, reason in hits
    ]
    out += [
        {"id": s.id, "title": s.title, "severity": s.severity, "score": 1.0, "reason": "always applied",
         "rule": s.rule, "why": s.why, "hint": s.hint, "pinned": True}
        for s in index.standards if s.pinned
    ]
    return out


# --------------------------------------------------------------------------------------
# LLM stage: prompts, provider adapters, validation / grounding
# --------------------------------------------------------------------------------------
PROVIDERS: dict[str, dict[str, str]] = {
    "openai": {"label": "OpenAI", "env_key": "OPENAI_API_KEY", "env_model": "OPENAI_MODEL", "default_model": "gpt-4o-mini"},
    "groq": {"label": "Groq", "env_key": "GROQ_API_KEY", "env_model": "GROQ_MODEL", "default_model": "llama-3.3-70b-versatile"},
    "gemini": {"label": "Google Gemini", "env_key": "GEMINI_API_KEY", "env_model": "GEMINI_MODEL", "default_model": "gemini-2.0-flash"},
}


class LLMError(RuntimeError):
    """Raised for any provider/network/parsing failure; the pipeline falls back to Demo Mode."""


@dataclass
class LLMResponse:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0


SYSTEM_PROMPT = """You are the BitElevate PR Co-Pilot, an expert senior engineer reviewing a learner's pull request.
You act as an LLM-as-a-Judge with a fixed rubric and then as a kind, rigorous mentor.

RUBRIC (score each dimension 0-100; 90+ = merge-ready, 70-89 = minor fixes, 40-69 = real problems, <40 = unsafe/broken):
1. correctness - logic errors, unhandled edge cases (empty/None/zero), async/concurrency mistakes, wrong API usage.
2. security - injection, secrets, unsafe deserialization, weak crypto, XSS, missing validation.
3. quality - readability, naming, structure, complexity, performance, tests, adherence to the supplied standards.

HARD RULES
- Only comment on lines that appear in the diff, and use the exact `L<number>` shown (new-file line numbers).
  If you cannot point to a specific shown line, do not write the comment.
- The "STATIC FINDINGS" section is ground truth produced by deterministic tools. Do NOT repeat them.
  Add only NEW issues that static analysis cannot see (logic bugs, missing edge-case handling, design problems).
- Prefer citing the supplied BitElevate standards (by ID) when they apply. Never invent standards.
- Mentor tone: the learner is early-career. Give a hint, a guiding question or a pointer to documentation
  before the fix. Do NOT paste a full corrected solution. Be specific, kind and brief.
- If the code is good, say so; return an empty "comments" list rather than inventing problems.
- Output ONLY one JSON object matching the schema. No markdown fences, no prose outside the JSON.

SCHEMA
{
  "summary": "2-3 sentence overall assessment",
  "dimension_scores": {"correctness": 0-100, "security": 0-100, "quality": 0-100},
  "comments": [
    {"file": "path exactly as shown", "line": <int from an L-number>, "dimension": "correctness|security|quality",
     "severity": "critical|high|medium|low|info", "title": "short title",
     "comment": "what is wrong and why it matters", "hint": "guiding question or pointer, not the full fix"}
  ],
  "mentor_feedback": {
    "strengths": ["specific things done well"],
    "hints": ["up to 3 guiding questions or pointers for the learner"],
    "next_steps": ["ordered, actionable"],
    "encouragement": "one sentence"
  }
}

EXAMPLE
Input diff excerpt:
### FILE: utils.py (python)
L   1 + def average(xs):
L   2 +     return sum(xs) / len(xs)
L   3 + def first_word(text):
L   4 +     return text.split()[0]
Example output:
{"summary": "Two small helpers that work for the happy path but both fail on empty input.",
 "dimension_scores": {"correctness": 55, "security": 100, "quality": 80},
 "comments": [
  {"file": "utils.py", "line": 4, "dimension": "correctness", "severity": "medium", "title": "IndexError on empty text",
   "comment": "`split()` returns an empty list for blank strings, so `[0]` raises IndexError.",
   "hint": "What should first_word('') return? Write that test first and see where it fails."}],
 "mentor_feedback": {"strengths": ["Small, single-purpose functions"],
  "hints": ["Try calling each helper with an empty input and read the traceback."],
  "next_steps": ["Decide the contract for empty input", "Add one test per edge case"],
  "encouragement": "Good instincts on structure - edge cases are the next skill to sharpen."}}
"""


def build_user_prompt(
    files: list[FileDiff], findings: list[Finding], standards: list[dict[str, Any]],
    max_chars: int = MAX_DIFF_CHARS,
) -> tuple[str, dict[str, set[int]], bool]:
    """Return (prompt, {file: lines the model may cite}, truncated?)."""
    valid: dict[str, set[int]] = {}
    chunks: list[str] = []
    used = 0
    truncated = False
    for fd in files:
        header = f"### FILE: {fd.path} ({fd.language})"
        chunks.append(header)
        used += len(header)
        valid[fd.path] = set()
        for hunk in fd.hunks:
            chunks.append(hunk.header)
            for ln in hunk.lines:
                if ln.kind == "del":
                    row = f"      - {ln.text}"
                else:
                    row = f"L{ln.new_no:>4} {'+' if ln.kind == 'add' else ' '} {ln.text}"
                if used + len(row) > max_chars:
                    truncated = True
                    break
                chunks.append(row)
                used += len(row) + 1
                if ln.kind != "del" and ln.new_no is not None:
                    valid[fd.path].add(ln.new_no)
            if truncated:
                break
        if truncated:
            chunks.append("[diff truncated to fit the context budget]")
            break

    static_txt = "\n".join(
        f"- [{f.severity.upper()}] {f.file}:L{f.line} {f.rule_id} - {f.title}" for f in findings
    ) or "- (none)"
    std_txt = "\n\n".join(
        f"{s['id']} - {s['title']} (severity: {s['severity']})\nRule: {s['rule']}\nMentor hint style: {s['hint']}"
        for s in standards
    )
    prompt = (
        "## PULL REQUEST DIFF\n"
        "Legend: `L<n> +` added line, `L<n>  ` unchanged context, `-` removed line (not citable).\n\n"
        + "\n".join(chunks)
        + "\n\n## STATIC FINDINGS (ground truth, do not repeat)\n" + static_txt
        + "\n\n## BITELEVATE STANDARDS RETRIEVED FOR THIS PR\n" + std_txt
        + "\n\n## TASK\nReview the PR following the rubric and hard rules. Return the JSON object only."
    )
    return prompt, valid, truncated


def _safe(text: str, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", text)[:limit]


def _post_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int, retries: int = 2) -> dict:
    last: Optional[LLMError] = None
    for attempt in range(retries + 1):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            last = LLMError(f"network error ({exc.__class__.__name__})")
            time.sleep(1.5 * (attempt + 1))
            continue
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
            last = LLMError(f"HTTP {resp.status_code}: {_safe(resp.text, 120)}")
            time.sleep(1.5 * (attempt + 1))
            continue
        if resp.status_code >= 400:
            raise LLMError(f"HTTP {resp.status_code}: {_safe(resp.text)}")
        try:
            return resp.json()
        except ValueError as exc:
            raise LLMError("provider returned a non-JSON response") from exc
    raise last or LLMError("unknown provider error")


def call_llm(provider: str, api_key: str, model: str, system: str, user: str, timeout: int = 90) -> LLMResponse:
    """Single provider-agnostic entry point. Plain HTTPS (no SDKs) keeps the dependency set tiny."""
    if provider in ("openai", "groq"):
        base = (
            os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
            if provider == "openai" else "https://api.groq.com/openai/v1"
        )
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
        }
        if not re.match(r"^(gpt-5|o\d)", model):  # reasoning models reject a custom temperature
            payload["temperature"] = 0.2
        data = _post_json(f"{base}/chat/completions", {"Authorization": f"Bearer {api_key}"}, payload, timeout)
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("unexpected response shape from provider") from exc
        usage = data.get("usage") or {}
        return LLMResponse(text, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)))

    if provider == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        }
        data = _post_json(url, {"x-goog-api-key": api_key}, payload, timeout)
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("unexpected response shape from Gemini (possibly blocked or empty)") from exc
        usage = data.get("usageMetadata") or {}
        return LLMResponse(text, int(usage.get("promptTokenCount", 0)), int(usage.get("candidatesTokenCount", 0)))

    raise LLMError(f"unknown provider '{provider}'")


def extract_json(text: str) -> dict[str, Any]:
    """Tolerant JSON extraction: strips markdown fences and surrounding prose."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise LLMError("model did not return JSON")
        try:
            data = json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError("model returned malformed JSON") from exc
    if not isinstance(data, dict):
        raise LLMError("model JSON was not an object")
    return data


def _clip(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _str_list(value: Any, cap: int = 5, limit: int = 300) -> list[str]:
    if not isinstance(value, list):
        return []
    return [_clip(v, limit) for v in value if str(v or "").strip()][:cap]


def validate_llm_output(data: dict[str, Any], valid_lines: dict[str, set[int]]) -> tuple[dict[str, Any], int]:
    """Normalise the model output and enforce grounding.

    A comment survives only if (file, line) is a real new-side line of the submitted diff. Everything else is
    dropped and counted - the number is surfaced in the report as a hallucination metric.
    """
    dropped = 0
    comments: list[dict[str, Any]] = []
    paths = list(valid_lines)
    for c in data.get("comments") or []:
        if not isinstance(c, dict):
            dropped += 1
            continue
        raw_file = str(c.get("file", "")).strip()
        file = next((p for p in paths if p == raw_file or p.endswith("/" + raw_file) or raw_file.endswith("/" + p)), None)
        if file is None and not raw_file and len(paths) == 1:  # model omitted the file in a single-file PR
            file = paths[0]
        try:
            line = int(str(c.get("line", "")).lstrip("Ll").strip())
        except (TypeError, ValueError):
            dropped += 1
            continue
        if file is None or line not in valid_lines.get(file, set()):
            dropped += 1
            continue
        dim = str(c.get("dimension", "quality")).lower().strip()
        dim = dim if dim in DIMENSIONS else "quality"
        sev = str(c.get("severity", "medium")).lower().strip()
        sev = sev if sev in SEVERITIES else "medium"
        comment = _clip(c.get("comment"), 600)
        if not comment:
            dropped += 1
            continue
        comments.append({
            "file": file, "line": line, "dimension": dim, "severity": sev,
            "title": _clip(c.get("title"), 120) or "Review comment", "comment": comment, "hint": _clip(c.get("hint"), 400),
        })

    scores: dict[str, Optional[int]] = {}
    raw_scores = data.get("dimension_scores") if isinstance(data.get("dimension_scores"), dict) else {}
    for d in DIMENSIONS:
        try:
            scores[d] = max(0, min(100, int(round(float(raw_scores.get(d))))))
        except (TypeError, ValueError):
            scores[d] = None

    mentor = data.get("mentor_feedback") if isinstance(data.get("mentor_feedback"), dict) else {}
    return {
        "summary": _clip(data.get("summary"), 800),
        "dimension_scores": scores,
        "comments": comments,
        "mentor_feedback": {
            "strengths": _str_list(mentor.get("strengths")),
            "hints": _str_list(mentor.get("hints"), cap=3),
            "next_steps": _str_list(mentor.get("next_steps"), cap=5),
            "encouragement": _clip(mentor.get("encouragement"), 300),
        },
    }, dropped


def run_llm_stage(
    provider: str, api_key: str, model: str, files: list[FileDiff],
    findings: list[Finding], standards: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call the model (one repair retry on bad JSON) and return (validated output, stats)."""
    prompt, valid, truncated = build_user_prompt(files, findings, standards)
    tokens_in = tokens_out = 0
    data: Optional[dict[str, Any]] = None
    last_err: Optional[LLMError] = None
    user_prompt = prompt
    for attempt in range(2):
        resp = call_llm(provider, api_key, model, SYSTEM_PROMPT, user_prompt)
        tokens_in += resp.prompt_tokens
        tokens_out += resp.completion_tokens
        try:
            data = extract_json(resp.text)
            break
        except LLMError as exc:
            last_err = exc
            user_prompt = prompt + "\n\nYour previous reply was not valid JSON. Reply with ONLY the JSON object."
    if data is None:
        raise last_err or LLMError("no usable response")
    validated, dropped = validate_llm_output(data, valid)
    return validated, {
        "prompt_tokens": tokens_in, "completion_tokens": tokens_out,
        "dropped_comments": dropped, "truncated": truncated, "prompt_chars": len(prompt),
    }


# --------------------------------------------------------------------------------------
# Scoring, merging, Demo Mode
# --------------------------------------------------------------------------------------
def compute_scores(findings: list[Finding]) -> dict[str, Any]:
    """Deterministic readiness score. Repeats of the same rule are discounted (1, .5, .25, .25 ...) so one
    pattern repeated ten times cannot drown out everything else."""
    seen: Counter[str] = Counter()
    dim_pen = {d: 0.0 for d in DIMENSIONS}
    for f in sorted(findings, key=lambda x: -SEVERITY_WEIGHT[x.severity]):
        mult = 1.0 if seen[f.rule_id] == 0 else 0.5 if seen[f.rule_id] == 1 else 0.25
        seen[f.rule_id] += 1
        dim_pen[f.dimension] += SEVERITY_WEIGHT[f.severity] * mult
    dims = {d: max(0, round(100 - p)) for d, p in dim_pen.items()}
    # Overall = half the weakest dimension + half the mean: one terrible dimension cannot be averaged away,
    # but a single bad area does not zero out the whole PR either.
    overall = round(0.5 * min(dims.values()) + 0.5 * (sum(dims.values()) / len(dims)))
    return {"overall": overall, "dimensions": dims, "has_critical": any(f.severity == "critical" for f in findings)}


def verdict_for(score: int, blocking: bool) -> str:
    if blocking:
        return "Blocked - fix critical/high issues first"
    if score >= 85:
        return "Ready to merge"
    if score >= 65:
        return "Needs minor changes"
    if score >= 40:
        return "Needs work"
    return "Not ready - major issues"


def merge_findings(static: list[Finding], llm_comments: list[dict[str, Any]]) -> list[Finding]:
    """Static findings stay authoritative; LLM comments add new issues or enrich an existing one."""
    out = list(static)
    for c in llm_comments:
        near = [f for f in static if f.file == c["file"] and f.line == c["line"] and f.dimension == c["dimension"]]
        if near:
            if not near[0].mentor_note:
                near[0].mentor_note = (c["comment"] + (" " + c["hint"] if c["hint"] else "")).strip()
            continue
        out.append(Finding(
            rule_id="LLM-REVIEW", file=c["file"], line=c["line"], severity=c["severity"], dimension=c["dimension"],
            title=c["title"], message=c["comment"], hint=c["hint"], standard="", source="llm",
        ))
    return out


_STRENGTH_PATTERNS: list[tuple[str, str, Optional[str]]] = [
    (r"\bwith\s+open\(", "Opens files with a context manager, so resources are released even on errors.", "COR-RESOURCE"),
    (r"\.execute\(\s*[^,()]+,\s*[\(\[\{]|\bexecute\(\s*[\"'][^\"']*(\?|%s)", "Passes query values as bound parameters - exactly the instinct that prevents SQL injection.", "SEC-SQLI"),
    (r"\btimeout\s*=", "Sets explicit timeouts on network calls.", "COR-TIMEOUT"),
    (r"\b(logger|logging)\.\w+\(", "Uses the logging module instead of print statements.", "QUA-PRINT"),
    (r"->\s*[\w\[\], |.]+:", "Adds return type hints to functions.", "QUA-TYPEHINT"),
    (r"\bawait\b", "Uses async/await in the service layer.", "COR-AWAIT"),
    (r"\b(def test_|pytest|unittest|describe\(|\bit\()", "Ships tests alongside the change.", None),
]


def demo_review(files: list[FileDiff], findings: list[Finding]) -> dict[str, Any]:
    """Deterministic stand-in for the LLM stage, producing the same schema as ``validate_llm_output``.

    It lets evaluators try the whole product with no API key. Mentor text is composed from the rule catalog
    (guiding questions, never full solutions) and from patterns found in the added code.
    """
    added_text = "\n".join(t for f in files for t in f.added_lines.values())
    present = {f.rule_id for f in findings}
    scores = compute_scores(findings)
    n_added = sum(len(f.added_lines) for f in files)
    by_sev = Counter(f.severity for f in findings)

    strengths = [msg for pat, msg, bad_rule in _STRENGTH_PATTERNS
                 if re.search(pat, added_text) and (bad_rule is None or bad_rule not in present)][:3]
    if not any(f.dimension == "security" for f in findings):
        strengths.append("No security red flags detected in the added lines.")
    if n_added <= 150:
        strengths.append(f"Focused, reviewable change: {n_added} added lines across {len(files)} file(s).")
    strengths = strengths[:4] or ["You submitted a PR early - that is how feedback loops get short."]

    ranked = sorted(findings, key=lambda f: (SEVERITIES.index(f.severity), f.file, f.line))
    hints: list[str] = []
    seen_rules: set[str] = set()
    for f in ranked:
        if f.rule_id in seen_rules or f.severity == "info":
            continue
        seen_rules.add(f.rule_id)
        hints.append(f"`{f.file}:{f.line}` - {f.hint}")
        if len(hints) == 3:
            break

    steps: list[str] = []
    crit = [f for f in findings if f.severity == "critical"]
    high = [f for f in findings if f.severity == "high"]
    rest = [f for f in findings if f.severity in ("medium", "low")]
    if crit:
        steps.append(f"Fix the {len(crit)} critical issue(s) first ({', '.join(sorted({f.rule_id for f in crit}))}); they block merging.")
    if high:
        steps.append(f"Then resolve the {len(high)} high-severity issue(s) ({', '.join(sorted({f.rule_id for f in high}))}).")
    if rest:
        steps.append(f"Tidy up the {len(rest)} smaller correctness/quality item(s) before requesting re-review.")
    if any(f.dimension == "correctness" for f in findings):
        steps.append("Add a test for each edge case you fix (empty input, None, zero) so it cannot regress.")
    steps.append("Push your changes and re-run the review to watch the readiness score move.")

    overall = scores["overall"]
    if not findings:
        encouragement = "Clean work - nothing for the static checks to flag. A mentor can now focus on design and naming."
    elif crit or high:
        encouragement = "Every engineer ships these bugs early on. Fix the top items one at a time and you'll learn the pattern for good."
    elif overall >= 85:
        encouragement = "Very close - a couple of small polish items and this is ready for a human review."
    else:
        encouragement = "Solid foundation. Work through the hints above and the next version will be much stronger."

    sev_txt = ", ".join(f"{by_sev[s]} {s}" for s in SEVERITIES if by_sev[s]) or "no issues"
    summary = (
        f"Reviewed {len(files)} file(s) and {n_added} added line(s) with deterministic checks and retrieved BitElevate "
        f"standards. Found {len(findings)} issue(s): {sev_txt}."
    )
    return {
        "summary": summary,
        "dimension_scores": {d: None for d in DIMENSIONS},
        "comments": [],
        "mentor_feedback": {"strengths": strengths, "hints": hints, "next_steps": steps[:5], "encouragement": encouragement},
    }


# --------------------------------------------------------------------------------------
# Public pipeline
# --------------------------------------------------------------------------------------
def load_sample(label: str) -> tuple[str, str]:
    """Return (text, file name) for a bundled sample PR."""
    name = SAMPLES[label]
    return (SAMPLES_DIR / name).read_text(encoding="utf-8"), name


def review_pull_request(
    text: str,
    *,
    mode: str = "demo",
    provider: str = "openai",
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    standards_path: Path | str = DEFAULT_STANDARDS_PATH,
    top_k: int = 4,
    filename_hint: Optional[str] = None,
) -> dict[str, Any]:
    """Run the full pipeline and return a JSON-serialisable report.

    ``mode='demo'`` is fully offline and deterministic. ``mode='live'`` calls the chosen provider and silently
    degrades to Demo Mode (with a warning in ``meta.warnings``) if the key is missing or the call fails.
    """
    timings: dict[str, int] = {}
    warnings: list[str] = []
    t_start = time.perf_counter()

    def lap(name: str, since: float) -> float:
        now = time.perf_counter()
        timings[name] = int((now - since) * 1000)
        return now

    t = time.perf_counter()
    files = parse_input(text, filename_hint)
    t = lap("parse", t)

    static = run_static_analysis(files)
    t = lap("static", t)

    index = get_standards_index(standards_path)
    retrieved = retrieve_standards(files, static, index, k=max(1, int(top_k)))
    t = lap("retrieval", t)

    cfg = PROVIDERS.get(provider, PROVIDERS["openai"])
    model_name = model or os.getenv(cfg["env_model"], cfg["default_model"])
    mode_used = "demo"
    llm_out: Optional[dict[str, Any]] = None
    llm_stats = {"prompt_tokens": 0, "completion_tokens": 0, "dropped_comments": 0, "truncated": False, "prompt_chars": 0}

    if mode == "live":
        key = api_key or os.getenv(cfg["env_key"], "")
        if not key:
            warnings.append(f"No {cfg['label']} API key provided - used Demo Mode instead.")
        else:
            try:
                llm_out, llm_stats = run_llm_stage(provider, key, model_name, files, static, retrieved)
                mode_used = "live"
            except LLMError as exc:
                warnings.append(f"{cfg['label']} call failed ({exc}); used Demo Mode instead.")
    if llm_stats["truncated"]:
        warnings.append("The diff was truncated to fit the model context budget; only the first part was sent to the LLM.")

    if llm_out is None:
        findings = list(static)
        stage = demo_review(files, findings)
    else:
        findings = merge_findings(static, llm_out["comments"])
        stage = llm_out
    lap("llm" if mode_used == "live" else "demo_review", t)

    for f in findings:
        if not f.code:
            vis = next((fd.visible_lines for fd in files if fd.path == f.file), {})
            f.code = vis.get(f.line, "").strip()
    findings.sort(key=lambda f: (f.file, f.line, SEVERITIES.index(f.severity), f.rule_id))

    det = compute_scores(findings)
    llm_dims = {d: s for d, s in stage["dimension_scores"].items() if s is not None}
    breakdown = {}
    for d in DIMENSIONS:
        breakdown[d] = round(0.75 * det["dimensions"][d] + 0.25 * llm_dims[d]) if d in llm_dims else det["dimensions"][d]
    overall = det["overall"]
    if llm_dims:
        overall = round(0.75 * det["overall"] + 0.25 * (sum(llm_dims.values()) / len(llm_dims)))
    blocking = any(f.severity in ("critical",) for f in findings)
    if blocking:
        overall = min(overall, 49)
    blocking_high = blocking or any(f.severity == "high" for f in findings)
    overall = max(0, min(100, overall))

    violations = Counter(f.standard for f in findings if f.standard)
    total_ms = int((time.perf_counter() - t_start) * 1000)
    timings["total"] = total_ms
    summary = stage["summary"] or demo_review(files, findings)["summary"]

    return {
        "meta": {
            "tool": "BitElevate PR Co-Pilot", "version": __version__,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "mode": mode_used, "provider": provider if mode_used == "live" else None,
            "model": model_name if mode_used == "live" else "deterministic-demo",
            "latency_ms": timings,
            "tokens": {"prompt": llm_stats["prompt_tokens"], "completion": llm_stats["completion_tokens"]},
            "dropped_llm_comments": llm_stats["dropped_comments"],
            "files": [{"path": f.path, "language": f.language, "added": len(f.added_lines), "deleted": f.deleted_count} for f in files],
            "added_lines": sum(len(f.added_lines) for f in files),
            "warnings": warnings,
        },
        "readiness": {
            "score": overall,
            "verdict": verdict_for(overall, blocking_high),
            "blocking": blocking_high,
            "breakdown": breakdown,
        },
        "summary": summary,
        "comments": [asdict(f) for f in findings],
        "mentor_feedback": stage["mentor_feedback"],
        "standards": {
            "retrieved": retrieved,
            "violations": [
                {"id": sid, "title": index.by_id[sid].title if sid in index.by_id else sid, "count": n}
                for sid, n in violations.most_common()
            ],
        },
        "diff": [asdict(f) for f in files],
    }


def export_json(report: dict[str, Any], include_diff: bool = False) -> str:
    data = report if include_diff else {k: v for k, v in report.items() if k != "diff"}
    return json.dumps(data, indent=2, ensure_ascii=False)


# --------------------------------------------------------------------------------------
# Markdown export
# --------------------------------------------------------------------------------------
_SEV_ICON = {"critical": "\U0001F7E5", "high": "\U0001F7E7", "medium": "\U0001F7E8", "low": "\U0001F7E6", "info": "\u2B1C"}


def to_markdown(report: dict[str, Any]) -> str:
    """Render the downloadable review summary (paste-able as a GitHub PR comment)."""
    r, meta = report["readiness"], report["meta"]
    comments = report["comments"]
    counts = Counter(c["severity"] for c in comments)
    lines = [
        "# BitElevate PR Review",
        "",
        f"**Readiness: {r['score']}/100 - {r['verdict']}**",
        "",
        report["summary"],
        "",
        "| Dimension | Score |",
        "|---|---|",
    ]
    lines += [f"| {DIMENSION_LABELS[d]} | {r['breakdown'][d]}/100 |" for d in DIMENSIONS]
    lines += ["", "**Findings:** " + (", ".join(f"{counts[s]} {s}" for s in SEVERITIES if counts[s]) or "none"), ""]

    blockers = [c for c in comments if c["severity"] in ("critical", "high")]
    if blockers:
        lines += ["## Must fix before merge", ""]
        lines += [f"- {_SEV_ICON[c['severity']]} `{c['file']}:{c['line']}` **{c['title']}** ({c['rule_id']})" for c in blockers]
        lines.append("")

    lines += ["## Inline comments", ""]
    if not comments:
        lines += ["No issues found.", ""]
    for c in comments:
        lines.append(f"### {_SEV_ICON[c['severity']]} `{c['file']}:{c['line']}` - {c['title']}")
        lines.append(f"*{DIMENSION_LABELS[c['dimension']]} - {c['severity']} - {c['rule_id']}" + (f" - {c['standard']}" if c["standard"] else "") + "*")
        lines.append("")
        if c["code"]:
            lines += ["```", c["code"], "```", ""]
        lines.append(c["message"])
        if c["hint"]:
            lines += ["", f"> Hint: {c['hint']}"]
        if c["mentor_note"]:
            lines += ["", f"> Mentor note: {c['mentor_note']}"]
        lines.append("")

    mf = report["mentor_feedback"]
    lines += ["## Mentor feedback", ""]
    for title, key in (("What you did well", "strengths"), ("Hints to try", "hints"), ("Next steps", "next_steps")):
        if mf.get(key):
            lines += [f"**{title}**", ""]
            lines += [f"- {item}" for item in mf[key]]
            lines.append("")
    if mf.get("encouragement"):
        lines += [f"_{mf['encouragement']}_", ""]

    std = report["standards"]
    lines += ["## BitElevate standards referenced", ""]
    for s in std["retrieved"]:
        lines.append(f"- **{s['id']}** - {s['title']}: {s['rule']}")
    lines += [
        "",
        "---",
        f"_Generated {meta['generated_at']} by BitElevate PR Co-Pilot v{meta['version']} - mode: {meta['mode']}, "
        f"model: {meta['model']}, latency: {meta['latency_ms']['total']} ms, "
        f"tokens: {meta['tokens']['prompt']} in / {meta['tokens']['completion']} out._",
    ]
    return "\n".join(lines) + "\n"
