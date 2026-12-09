# 🧭 BitElevate PR Co-Pilot

**An AI-assisted first-pass code reviewer for BitElevate's daily learner pull requests**: deterministic static analysis, retrieval over Cynbit's coding standards, and an LLM-as-a-Judge, combined into a grounded, mentor-style review with a 0–100 readiness score.

Built as the take-home assessment for the **AI/ML Engineer Intern** role at **Cynbit Technologies**.

| Deliverable | Where |
|---|---|
| 1. AI Opportunity Report | [`docs/AI_Opportunity_Report.md`](docs/AI_Opportunity_Report.md) |
| 2. Proof of Concept (Streamlit + Python) | `app.py`, `src/`, `data/`, `samples/`, `requirements.txt`, `.env.example` |
| 3. Technical Approach Report | [`docs/Technical_Approach.md`](docs/Technical_Approach.md) |

---

## Executive summary

BitElevate promises **daily line-by-line PR reviews from senior engineers**. That is its differentiator and its scaling bottleneck: review effort grows with every learner. Many of the comments are mechanical (a missing `await`, SQL built with an f-string, a mutable default argument) and arrive hours after the learner has moved on.

The Co-Pilot gives every PR an instant, consistent first pass so mentors can spend their time on design, judgement and growth:

- **Static analysis first.** 30 deterministic rules (Python AST + regex) are the ground truth for what can be *proven*. No hallucinations.
- **RAG over standards.** A rulebook of 22 BitElevate standards is retrieved per PR, so feedback cites rules like `STD-SEC-01`.
- **LLM-as-a-Judge second.** OpenAI, Groq or Gemini add what static analysis cannot see (logic, edge cases, design), and every comment is **validated against real diff line numbers**; invented lines are dropped and counted.
- **Mentor, not linter.** Strengths first, then hint-first guidance (guiding questions, not pasted solutions), prioritised next steps.
- **Runs without an API key.** **Demo Mode** executes the same pipeline with a deterministic evaluator, so anyone can try it in under a minute.

> Business case, impact-vs-feasibility matrix and why this is opportunity #1: [AI Opportunity Report](docs/AI_Opportunity_Report.md).

---

## Architecture overview

```mermaid
flowchart LR
    IN[Pasted diff / snippet<br/>or sample PR] --> DP[Diff Parser<br/>line-numbered hunks]
    DP --> SA[Static Analyzer<br/>AST · regex · complexity]
    SA --> RAG[RAG Retriever<br/>coding_standards.md]
    RAG --> LLM{Live LLM?}
    LLM -- yes --> J[LLM-as-a-Judge<br/>OpenAI · Groq · Gemini]
    LLM -- no / failure --> D[Demo evaluator<br/>deterministic]
    J --> V[Grounding validator<br/>drop invented lines]
    V --> S[Scorer + merger]
    D --> S
    S --> OUT[JSON report · inline comments<br/>readiness score · Markdown]
```

In production the same engine sits behind a GitHub App webhook (`GitHub Webhook → Diff Parser → Static Analyzer → RAG Retriever → LLM Evaluator → Structured Output`); that design, the model trade-offs, evaluation framework and rollout plan are in the [Technical Approach](docs/Technical_Approach.md).

---

## Quickstart

Requires **Python 3.10+**.

```bash
git clone <your-repo-url> bitelevate-pr-copilot
cd bitelevate-pr-copilot

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

streamlit run app.py
```

Open the URL Streamlit prints (usually <http://localhost:8501>). **No API key is needed**: Demo mode is the default.

### Optional: Live LLM mode

```bash
cp .env.example .env               # Windows: copy .env.example .env
# put ONE key in .env (OPENAI_API_KEY, GROQ_API_KEY or GEMINI_API_KEY)
streamlit run app.py
```

Then choose **Live LLM** in the sidebar, pick a provider and (optionally) edit the model name. You can also paste a key directly in the sidebar; it is kept only for the session. If a key is missing or a call fails, the app falls back to Demo mode and shows a warning rather than breaking.

| Provider | Env key | Default model (override with env var or sidebar) |
|---|---|---|
| OpenAI | `OPENAI_API_KEY` | `gpt-4o-mini` (`OPENAI_MODEL`; `OPENAI_BASE_URL` for compatible endpoints) |
| Groq | `GROQ_API_KEY` | `llama-3.3-70b-versatile` (`GROQ_MODEL`) |
| Google Gemini | `GEMINI_API_KEY` | `gemini-2.0-flash` (`GEMINI_MODEL`) |

> Model names and availability change over time. If a default is retired by the provider, set the corresponding `*_MODEL` variable to a current one.

### Run the tests

```bash
pip install -r requirements-dev.txt
pytest -q          # 28 tests, including a labelled precision/recall mini-benchmark
```

---

## Usage guide

```
┌ Sidebar ─────────┐  ┌ Main ─────────────────────────────────────────────────────────────┐
│ Review engine    │  │ 1 · Submit a pull request                                          │
│  ○ Demo (no key) │  │   [Load a sample PR ▾]  [upload file]   ┌─ paste diff / code ───┐  │
│  ○ Live LLM      │  │   [ 🔍 Review pull request ]            └────────────────────────┘ │
│ Provider / model │  │ 2 · Review                                                         │
│ API key          │  │   Readiness 49/100 · Verdict · Findings · Latency · Mode           │
│ RAG top-k        │  │   Correctness · Security · Quality scores   [⬇ .md] [⬇ .json]       │
└──────────────────┘  │   Tabs: Summary │ Inline comments │ By dimension │ Mentor │ RAG │ JSON │
                      └────────────────────────────────────────────────────────────────────┘
```

1. **Pick input.** Choose one of the four bundled sample PRs, upload a `.diff/.patch/.py/.js` file, or paste a `git diff` (or a bare snippet) into the text box.
2. **Click “Review pull request”.** Parsing, static checks and retrieval take milliseconds; in Live mode the LLM call adds a few seconds.
3. **Read the verdict.** The readiness score (0–100) and verdict appear with per-dimension scores. Any *critical* finding caps the score at 49 and blocks the PR.
4. **Inspect the tabs.**
   - **Inline comments**: the diff with each comment attached under its exact line, with severity, rule, standard ID and a 💡 hint.
   - **By dimension**: findings grouped as *Correctness & Edge Cases*, *Security & Best Practices*, *Code Quality & Maintainability*.
   - **Mentor feedback**: strengths, hints to try before looking up the answer, and ordered next steps.
   - **Standards (RAG)**: which BitElevate rules were retrieved and which the PR violated.
   - **JSON**: the full structured report, stage latencies and token counts.
5. **Download** the Markdown summary (ready to paste as a PR comment) or the JSON report.

### Bundled samples (Demo mode results)

| Sample | What it demonstrates | Score | Findings |
|---|---|:-:|:-:|
| Buggy async API (FastAPI) · `samples/sample_pr.diff` | missing `await`, blocking `requests`/`time.sleep` in `async def`, no timeout, mutable default, silent `except`, hard-coded key, unguarded `len()` division | 49 · Blocked | 16 |
| SQL injection refactor (Flask) · `samples/sql_injection.diff` | f-string/`%` SQL built across variables and files, MD5 password hashing, `!= None` | 49 · Blocked | 7 |
| Unoptimized loops · `samples/unoptimized_loop.diff` | nested loop, `range(len())`, list membership in a loop, `+=` string building, empty-list division | 81 · Needs minor changes | 9 |
| Express handler · `samples/express_handler.js` (snippet) | concatenated SQL, `eval`, `innerHTML`, `var`, `==`, empty `catch`, token literal | 49 · Blocked | 9 |

Review quality on these samples is covered by the benchmark in `tests/`.

---

## Repository structure

```
bitelevate-pr-copilot/
├── README.md
├── app.py                         # Streamlit UI
├── requirements.txt               # runtime deps (streamlit, requests, python-dotenv)
├── requirements-dev.txt           # + pytest
├── .env.example                   # provider keys / models (all optional)
├── .gitignore
├── data/
│   └── coding_standards.md        # 22 BitElevate rules, the RAG corpus
├── src/
│   ├── __init__.py
│   └── analyzer.py                # parser · static analysis · RAG · LLM · demo mode · scoring · Markdown
├── samples/
│   ├── sample_pr.diff             # buggy async FastAPI endpoint (new file)
│   ├── sql_injection.diff         # modified + new file, SQL injection
│   ├── unoptimized_loop.diff      # quadratic loops
│   └── express_handler.js         # raw JavaScript snippet
├── tests/
│   └── test_analyzer.py           # 28 tests + labelled mini-benchmark
└── docs/
    ├── AI_Opportunity_Report.md
    └── Technical_Approach.md
```

## Using the engine programmatically

```python
from src import analyzer as az

diff_text = open("samples/sql_injection.diff").read()
report = az.review_pull_request(diff_text, mode="demo")      # or mode="live", provider="groq", api_key="..."

print(report["readiness"]["score"], report["readiness"]["verdict"])
for c in report["comments"]:
    print(c["file"], c["line"], c["severity"], c["rule_id"], c["title"])
open("review.md", "w").write(az.to_markdown(report))
```

## Customising the standards

`data/coding_standards.md` is the single source of truth for the rulebook. Add a section like the existing ones (`## STD-XXX-NN · Title`, metadata bullets, **Rule**, **Why**, **Mentor hint**) and it is picked up automatically on the next run (the index reloads when the file changes). Static rules that should map to your new standard are declared in the `RULES` catalog in `src/analyzer.py`.

## Limitations (see the Technical Approach for the full list)

- Static rules are heuristics; deep AST analysis covers Python, while JavaScript uses regex rules.
- The analyzer sees the diff, not the whole repository.
- The retriever is TF-IDF (deliberately dependency-free); embeddings are the upgrade path.
- Not wired to GitHub webhooks in this PoC; the production design is documented.
- The labelled benchmark is small and self-authored; real-world precision and recall need the shadow-mode evaluation described in the docs.

## Tech stack

Python 3.10+ · Streamlit · `requests` · `python-dotenv` · standard-library `ast`, `re` and `math` · pytest
