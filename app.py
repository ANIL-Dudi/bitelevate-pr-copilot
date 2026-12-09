"""BitElevate PR Co-Pilot - Streamlit UI.

Run:  streamlit run app.py
Works out of the box in Demo Mode (no API key). Add a key in the sidebar or in `.env` for Live LLM mode.
"""
from __future__ import annotations

import html
import os
from collections import defaultdict

import streamlit as st
from dotenv import load_dotenv

load_dotenv()

from src import analyzer as az  # noqa: E402  (after load_dotenv so env vars are visible to the engine)

st.set_page_config(page_title="BitElevate PR Co-Pilot", page_icon="🧭", layout="wide")

SEV_COLOR = {"critical": "#d1242f", "high": "#e16f24", "medium": "#bf8700", "low": "#1f6feb", "info": "#6e7781"}
SEV_ICON = {"critical": "🟥", "high": "🟧", "medium": "🟨", "low": "🟦", "info": "⬜"}
DIM_ICON = {"correctness": "🎯", "security": "🛡️", "quality": "🧹"}

DIFF_CSS = """
<style>
.pr-file{border:1px solid rgba(127,127,127,.35);border-radius:8px;margin:0 0 16px 0;overflow:hidden;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px}
.pr-file-h{padding:8px 12px;background:rgba(127,127,127,.15);font-weight:600}
.pr-lang{font-weight:400;opacity:.65;margin-left:8px;font-size:12px}
.pr-hunk{padding:3px 12px;background:rgba(56,139,253,.12);opacity:.85}
.pr-scroll{overflow-x:auto}
.pr-line{display:flex;white-space:pre;min-width:max-content}
.pr-line .no{width:42px;text-align:right;padding-right:8px;opacity:.5;flex:none;user-select:none}
.pr-line .sg{width:18px;text-align:center;flex:none;opacity:.8}
.pr-line code{background:none;padding:0;color:inherit;white-space:pre}
.pr-line.add{background:rgba(46,160,67,.16)}
.pr-line.del{background:rgba(248,81,73,.16)}
.pr-cm{margin:4px 12px 8px 62px;padding:8px 12px;border-left:4px solid var(--c);background:rgba(127,127,127,.12);border-radius:4px;font-family:system-ui,-apple-system,Segoe UI,sans-serif;font-size:13px;white-space:normal;max-width:900px}
.pr-badge{display:inline-block;padding:1px 8px;border-radius:10px;color:#fff;font-size:11px;font-weight:600;background:var(--c);margin-right:6px;text-transform:uppercase}
.pr-tag{opacity:.7;font-size:12px;margin-left:4px}
.pr-hint{margin-top:4px}
</style>
"""


def esc(text: str) -> str:
    return html.escape(str(text), quote=True)


def comment_html(c: dict) -> str:
    color = SEV_COLOR[c["severity"]]
    parts = [
        f'<div class="pr-cm" style="--c:{color}">',
        f'<span class="pr-badge" style="--c:{color}">{esc(c["severity"])}</span>',
        f'<b>{esc(c["title"])}</b>',
        f'<span class="pr-tag">{DIM_ICON[c["dimension"]]} {esc(az.DIMENSION_LABELS[c["dimension"]])} · {esc(c["rule_id"])}'
        + (f' · {esc(c["standard"])}' if c["standard"] else "")
        + (" · 🤖 LLM" if c["source"] == "llm" else "")
        + "</span>",
        f'<div>{esc(c["message"])}</div>',
    ]
    if c["hint"]:
        parts.append(f'<div class="pr-hint">💡 <i>{esc(c["hint"])}</i></div>')
    if c["mentor_note"]:
        parts.append(f'<div class="pr-hint">🧑‍🏫 {esc(c["mentor_note"])}</div>')
    parts.append("</div>")
    return "".join(parts)


def annotated_diff_html(report: dict) -> str:
    """Render the PR as a diff with each review comment attached directly under its line."""
    by_loc: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for c in report["comments"]:
        by_loc[(c["file"], c["line"])].append(c)

    out = [DIFF_CSS]
    for f in report["diff"]:
        out.append(f'<div class="pr-file"><div class="pr-file-h">{esc(f["path"])}<span class="pr-lang">{esc(f["language"])} · {esc(f["status"])}</span></div>')
        for h in f["hunks"]:
            out.append(f'<div class="pr-hunk">{esc(h["header"])}</div><div class="pr-scroll">')
            for ln in h["lines"]:
                sign = {"add": "+", "del": "-", "ctx": " "}[ln["kind"]]
                old = "" if ln["old_no"] is None else ln["old_no"]
                new = "" if ln["new_no"] is None else ln["new_no"]
                text = esc(ln["text"]) or "&nbsp;"
                out.append(
                    f'<div class="pr-line {ln["kind"]}"><span class="no">{old}</span><span class="no">{new}</span>'
                    f'<span class="sg">{sign}</span><code>{text}</code></div>'
                )
                if ln["kind"] != "del":
                    out.extend(comment_html(c) for c in by_loc.get((f["path"], ln["new_no"]), []))
            out.append("</div>")
        out.append("</div>")
    return "".join(out)


# --------------------------------------------------------------------------------------
# State & callbacks
# --------------------------------------------------------------------------------------
st.session_state.setdefault("input_text", "")
st.session_state.setdefault("filename_hint", None)
st.session_state.setdefault("report", None)


def load_sample_cb() -> None:
    label = st.session_state.get("sample_choice")
    if label in az.SAMPLES:
        text, name = az.load_sample(label)
        st.session_state.input_text = text
        st.session_state.filename_hint = name if name.endswith((".js", ".py")) else None
        st.session_state.report = None


# --------------------------------------------------------------------------------------
# Sidebar
# --------------------------------------------------------------------------------------
with st.sidebar:
    st.header("⚙️ Settings")
    engine = st.radio(
        "Review engine",
        ["Demo mode (no API key)", "Live LLM"],
        help="Demo mode runs the full static-analysis + RAG pipeline offline with a deterministic evaluator. "
        "Live mode adds an LLM-as-a-Judge pass from OpenAI, Groq or Gemini.",
    )
    live = engine.startswith("Live")
    provider, model, api_key = "openai", None, None
    if live:
        default_provider = os.getenv("LLM_PROVIDER", "openai").lower()
        names = list(az.PROVIDERS)
        provider = st.selectbox(
            "Provider", names, index=names.index(default_provider) if default_provider in names else 0,
            format_func=lambda p: az.PROVIDERS[p]["label"],
        )
        cfg = az.PROVIDERS[provider]
        model = st.text_input("Model", value=os.getenv(cfg["env_model"], cfg["default_model"]), key=f"model_{provider}")
        env_key = os.getenv(cfg["env_key"], "")
        typed = st.text_input(
            "API key", type="password", key=f"key_{provider}",
            placeholder="Using key from environment" if env_key else "Paste your API key",
            help="Never stored or logged. Used only for this session's requests.",
        )
        api_key = typed or env_key
        if not api_key:
            st.warning("No key found - the app will fall back to Demo mode.")
    top_k = st.slider("Standards retrieved (RAG top-k)", 1, 8, 4, help="How many coding-standard rules are retrieved per PR.")
    st.divider()
    st.caption("BitElevate PR Co-Pilot · static analysis + RAG over coding standards + LLM-as-a-Judge")

# --------------------------------------------------------------------------------------
# Header & input
# --------------------------------------------------------------------------------------
st.title("🧭 BitElevate PR Co-Pilot")
st.markdown(
    "Instant, mentor-style first-pass review for learner pull requests. "
    "It runs **deterministic checks**, retrieves the relevant **BitElevate standards**, and (optionally) asks an "
    "**LLM judge** for what static analysis cannot see - so senior engineers spend their time on design and growth."
)

st.subheader("1 · Submit a pull request")
left, right = st.columns([1, 2])
with left:
    st.selectbox(
        "Load a sample PR", ["Choose a sample…"] + list(az.SAMPLES), key="sample_choice", on_change=load_sample_cb,
    )
    upload = st.file_uploader("…or upload a .diff / .patch / .py / .js file", type=["diff", "patch", "py", "js", "ts", "txt"])
    if upload is not None:
        sig = (upload.name, upload.size)
        if st.session_state.get("_upload_sig") != sig:
            st.session_state["_upload_sig"] = sig
            st.session_state.input_text = upload.getvalue().decode("utf-8", errors="replace")
            st.session_state.filename_hint = upload.name
            st.session_state.report = None
with right:
    st.text_area(
        "Paste a unified diff (`git diff`) or a code snippet",
        key="input_text", height=300,
        placeholder="diff --git a/app.py b/app.py\n@@ -1,3 +1,5 @@\n...",
    )

run = st.button("🔍 Review pull request", type="primary")
if run:
    try:
        with st.spinner("Parsing diff → static checks → retrieving standards → evaluating…"):
            st.session_state.report = az.review_pull_request(
                st.session_state.input_text,
                mode="live" if live else "demo",
                provider=provider, api_key=api_key, model=model, top_k=top_k,
                filename_hint=st.session_state.filename_hint,
            )
    except ValueError as exc:
        st.session_state.report = None
        st.error(str(exc))

# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------
report = st.session_state.report
if report:
    r, meta, comments = report["readiness"], report["meta"], report["comments"]
    st.subheader("2 · Review")
    for w in meta["warnings"]:
        st.warning(w)

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Readiness score", f"{r['score']}/100")
    m2.metric("Verdict", r["verdict"].split(" - ")[0])
    m3.metric("Findings", len(comments))
    m4.metric("Latency", f"{meta['latency_ms']['total']} ms")
    m5.metric("Mode", "Live · " + meta["model"] if meta["mode"] == "live" else "Demo")
    st.progress(r["score"] / 100)

    d1, d2, d3 = st.columns(3)
    for col, dim in zip((d1, d2, d3), az.DIMENSIONS):
        col.metric(f"{DIM_ICON[dim]} {az.DIMENSION_LABELS[dim]}", f"{r['breakdown'][dim]}/100")

    b1, b2, _ = st.columns([1, 1, 3])
    b1.download_button("⬇️ Markdown summary", az.to_markdown(report), file_name="pr_review.md", mime="text/markdown")
    b2.download_button("⬇️ JSON report", az.export_json(report), file_name="pr_review.json", mime="application/json")

    tab_sum, tab_inline, tab_dim, tab_mentor, tab_std, tab_json = st.tabs(
        ["📝 Summary", "💬 Inline comments", "📊 By dimension", "🧑‍🏫 Mentor feedback", "📚 Standards (RAG)", "{ } JSON"]
    )

    with tab_sum:
        st.markdown(report["summary"])
        blockers = [c for c in comments if c["severity"] in ("critical", "high")]
        if blockers:
            st.markdown("**Must fix before merge**")
            for c in blockers:
                st.markdown(f"- {SEV_ICON[c['severity']]} `{c['file']}:{c['line']}` **{c['title']}** · {c['rule_id']}")
        else:
            st.success("No critical or high-severity issues found.")
        st.markdown("**Files reviewed**")
        for f in meta["files"]:
            st.markdown(f"- `{f['path']}` ({f['language']}) · +{f['added']} / -{f['deleted']}")

    with tab_inline:
        st.caption("Comments are attached to exact new-file line numbers; LLM comments pointing at lines that do not exist are discarded.")
        st.html(annotated_diff_html(report))

    with tab_dim:
        for dim in az.DIMENSIONS:
            items = [c for c in comments if c["dimension"] == dim]
            with st.expander(f"{DIM_ICON[dim]} {az.DIMENSION_LABELS[dim]} - {r['breakdown'][dim]}/100 · {len(items)} finding(s)", expanded=bool(items)):
                if not items:
                    st.write("Nothing flagged in this dimension.")
                for c in sorted(items, key=lambda x: (az.SEVERITIES.index(x["severity"]), x["file"], x["line"])):
                    st.markdown(f"{SEV_ICON[c['severity']]} **{c['title']}** · `{c['file']}:{c['line']}` · {c['rule_id']}")
                    if c["code"]:
                        st.code(c["code"], language=None)
                    st.markdown(c["message"])
                    if c["hint"]:
                        st.markdown(f"💡 *{c['hint']}*")

    with tab_mentor:
        mf = report["mentor_feedback"]
        if mf["strengths"]:
            st.markdown("#### ✅ What you did well")
            for s in mf["strengths"]:
                st.markdown(f"- {s}")
        if mf["hints"]:
            st.markdown("#### 💡 Hints to try (before looking up the answer)")
            for s in mf["hints"]:
                st.markdown(f"- {s}")
        if mf["next_steps"]:
            st.markdown("#### 🪜 Next steps")
            for i, s in enumerate(mf["next_steps"], 1):
                st.markdown(f"{i}. {s}")
        if mf["encouragement"]:
            st.info(mf["encouragement"])

    with tab_std:
        std = report["standards"]
        if std["violations"]:
            st.markdown("**Standards violated by this PR**")
            for v in std["violations"]:
                st.markdown(f"- `{v['id']}` {v['title']} - {v['count']} finding(s)")
        st.markdown("**Standards retrieved for this PR**")
        for s in std["retrieved"]:
            with st.expander(f"{s['id']} · {s['title']}  (score {s['score']}, {s['reason']})"):
                st.markdown(f"**Rule:** {s['rule']}")
                st.markdown(f"**Why:** {s['why']}")
                st.markdown(f"**Mentor hint style:** {s['hint']}")

    with tab_json:
        st.json({k: v for k, v in report.items() if k != "diff"}, expanded=1)
        st.caption(
            f"Stage latency (ms): {meta['latency_ms']} · tokens in/out: {meta['tokens']['prompt']}/{meta['tokens']['completion']} "
            f"· LLM comments dropped by grounding: {meta['dropped_llm_comments']}"
        )
