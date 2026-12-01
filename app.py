"""Streamlit front end for the PDF -> flashcards / summary / key points pipeline.

Run from the project root:
    pip install streamlit
    streamlit run app.py

It is a thin layer over the existing scripts. For each run it calls the same two
commands run_pipeline.py chains, each as its own process:
    python3 generate.py --skill <skill> inbox/<file>.pdf
    python3 evaluator/evaluator.py --skill <skill> <output file>
so the evaluator still sees only the extracted text and the output, never the
generator's context. It then shows the output, the evaluator report and the timing
logged in evals/metrics.jsonl.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from config import (  # noqa: E402
    EVALS, EVALUATOR_MODEL, EXTRACTED, GEN_MODEL, INBOX, OUTPUT_FOLDERS, report_path,
)

METRICS_FILE = EVALS / "metrics.jsonl"
SKILL_LABELS = {
    "make-flashcards": "Flashcards",
    "make-summary": "Summary",
    "key-points": "Key points",
}
OUTPUT_GLOB = {"make-flashcards": "*.json", "make-summary": "*.md", "key-points": "*.md"}


# ----------------------------- helpers -----------------------------

def safe_name(name: str) -> str:
    """Keep uploaded file names simple: letters, digits, dot, dash, underscore."""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(name).stem).strip("_") or "upload"
    return f"{stem}.pdf"


def run_step(cmd: list[str], label: str | None = None) -> tuple[subprocess.CompletedProcess, float]:
    """Run one pipeline script as its own process. If a label is given, show a
    live elapsed-time line while it runs (the scripts only print at the end)."""
    start = time.time()
    proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = st.empty() if label else None
    while proc.poll() is None:
        if line is not None:
            line.markdown(f"⏳ {label} ({time.time() - start:.0f}s)")
        time.sleep(0.5)
    out, err = proc.communicate()
    elapsed = round(time.time() - start, 1)
    if line is not None:
        line.markdown(f"{'✅' if proc.returncode == 0 else '❌'} {label} ({elapsed}s)")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err), elapsed


def read_events() -> list[dict]:
    if not METRICS_FILE.exists():
        return []
    events = []
    for line in METRICS_FILE.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def find_event(kind: str, output: Path) -> dict:
    """Latest generate/evaluate event for this output file."""
    key = "output_file" if kind == "generate" else "output"
    for ev in reversed(read_events()):
        if ev.get("event") == kind and Path(str(ev.get(key, ""))).name == output.name:
            return ev
    return {}


def parse_flashcard_report(text: str) -> dict:
    """Card index -> {"status": "ok"|"FLAGGED", "issues": [...]} from the evaluator report."""
    cards: dict[int, dict] = {}
    current = None
    for line in text.splitlines():
        m = re.match(r"## Card (\d+) — (\w+)", line)
        if m:
            current = int(m.group(1))
            cards[current] = {"status": m.group(2), "issues": []}
        elif current is not None and line.startswith(("- Python issues:", "- LLM flags:")):
            cards[current]["issues"].append(line[2:])
    return cards


def report_header(text: str) -> tuple[str, str]:
    summary = re.search(r"\*\*Summary:\*\*\s*(.+)", text)
    uncovered = re.search(r"\*\*Uncovered pages\*\*[^:]*:\s*(.+)", text)
    return (summary.group(1).strip() if summary else ""), (uncovered.group(1).strip() if uncovered else "")


def page_text(pdf_stem: str, page: int) -> str:
    path = EXTRACTED / f"{pdf_stem}.json"
    try:
        for p in json.loads(path.read_text(encoding="utf-8"))["pages"]:
            if p.get("page") == page:
                return p.get("text", "")
    except (OSError, ValueError, KeyError):
        pass
    return ""


EXTRACT_SCRIPT = HERE / ".claude" / "skills" / "make-flashcards" / "scripts" / "extract.py"


def page_stats(extracted_json: Path) -> tuple[int, int]:
    """(page count, pages with almost no text) from extracted/<stem>.json."""
    try:
        pages = json.loads(extracted_json.read_text(encoding="utf-8"))["pages"]
    except (OSError, ValueError, KeyError):
        return 0, 0
    return len(pages), sum(1 for p in pages if len(p.get("text", "").strip()) < 30)


STOPWORDS = set("""
about above after again against along already also although always among another
because become been before being below between both cannot could different does doing
during each either every first following found from further given have having here
however include including into itself just later least less like made make many might
more most much must need never next only other otherwise over page please rather really
same section should since some something still such than that their them then there
these they thing things this those though through under until upon using very what
when where whether which while will with within without would your yours youre click
""".split())


def key_terms(extracted_json: Path, limit: int = 40) -> list[str]:
    """Most frequent meaningful words in the extracted text, for the waiting game."""
    try:
        pages = json.loads(extracted_json.read_text(encoding="utf-8"))["pages"]
    except (OSError, ValueError, KeyError):
        return []
    counts: dict[str, int] = {}
    for p in pages:
        for w in re.findall(r"[A-Za-z]{5,12}", p.get("text", "")):
            w = w.lower()
            if w not in STOPWORDS:
                counts[w] = counts.get(w, 0) + 1
    ranked = sorted(counts, key=lambda w: (-counts[w], w))
    return [w for w in ranked if counts[w] >= 2][:limit] or ranked[:limit]


GAME_HTML = """
<style>
  :root { --fg:#1f2328; --muted:#6b7280; --card:#f4f5f7; --line:#d0d4da; --accent:#e5484d; --ok:#2f9e5b; }
  @media (prefers-color-scheme: dark) {
    :root { --fg:#e8eaed; --muted:#9aa0a6; --card:#1e222a; --line:#3a3f48; --accent:#ff6b6f; --ok:#4cc38a; }
  }
  body { margin:0; font-family: "Source Sans Pro", system-ui, sans-serif; color:var(--fg); background:transparent; }
  .g { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
  .top { display:flex; justify-content:space-between; font-size:14px; color:var(--muted); }
  .word { font-size:30px; letter-spacing:6px; font-weight:700; margin:10px 0 4px; font-family: ui-monospace, Menlo, monospace; }
  .hint { font-size:13px; color:var(--muted); min-height:18px; }
  .row { display:flex; gap:8px; margin-top:8px; }
  input { flex:1; font-size:16px; padding:7px 10px; border-radius:8px; border:1px solid var(--line);
          background:transparent; color:var(--fg); text-transform:uppercase; }
  button { font-size:14px; padding:7px 12px; border-radius:8px; border:1px solid var(--line);
           background:transparent; color:var(--fg); cursor:pointer; }
  button.main { background:var(--accent); border-color:var(--accent); color:#fff; }
  .msg { font-size:14px; margin-top:8px; min-height:20px; }
  .ok { color:var(--ok); } .bad { color:var(--accent); }
</style>
<div class="g">
  <div class="top"><span>🧩 While you wait: unscramble words from your PDF</span>
    <span>Score <b id="score">0</b> · Streak <b id="streak">0</b> · Best <b id="best">0</b></span></div>
  <div class="word" id="word"></div>
  <div class="hint" id="hint"></div>
  <div class="row">
    <input id="guess" placeholder="Type the word and press Enter" autocomplete="off">
    <button class="main" id="check">Check</button><button id="hintBtn">Hint</button><button id="skip">Skip</button>
  </div>
  <div class="msg" id="msg"></div>
</div>
<script>
  const WORDS = __WORDS__;
  let pool = WORDS.slice().sort(() => Math.random() - 0.5), cur = "", hints = 0;
  let score = 0, streak = 0, best = 0;
  const $ = id => document.getElementById(id);
  function scramble(w) {
    if (new Set(w).size < 2) return w;
    let s = w;
    while (s === w) s = w.split("").sort(() => Math.random() - 0.5).join("");
    return s;
  }
  function next() {
    if (!pool.length) pool = WORDS.slice().sort(() => Math.random() - 0.5);
    cur = pool.pop(); hints = 0;
    $("word").textContent = scramble(cur).toUpperCase();
    $("hint").textContent = cur.length + " letters";
    $("guess").value = ""; $("guess").focus();
  }
  function stats() { $("score").textContent = score; $("streak").textContent = streak; $("best").textContent = best; }
  function check() {
    const g = $("guess").value.trim().toLowerCase();
    if (!g) return;
    if (g === cur) {
      score += Math.max(1, 3 - hints); streak += 1; best = Math.max(best, streak);
      $("msg").innerHTML = '<span class="ok">✓ ' + cur.toUpperCase() + '</span>'; stats(); next();
    } else { streak = 0; stats(); $("msg").innerHTML = '<span class="bad">Not quite, try again</span>'; }
  }
  $("check").onclick = check;
  $("guess").addEventListener("keydown", e => { if (e.key === "Enter") check(); });
  $("hintBtn").onclick = () => { hints = Math.min(cur.length - 1, hints + 1);
    $("hint").textContent = cur.length + " letters · starts with " + cur.slice(0, hints).toUpperCase(); };
  $("skip").onclick = () => { streak = 0; stats(); $("msg").textContent = "It was " + cur.toUpperCase(); next(); };
  if (WORDS.length) next(); else $("word").textContent = "No words found in this PDF";
</script>
"""


def show_word_game(words: list[str]) -> None:
    if words:
        components.html(GAME_HTML.replace("__WORDS__", json.dumps(words)), height=230)


def pdf_stem_of(output: Path) -> str:
    """Outputs are named <pdf_stem>_<YYYYMMDD>_<HHMMSS>.<ext>."""
    return re.sub(r"_\d{8}_\d{6}$", "", output.stem)


# ----------------------------- rendering -----------------------------

def show_metrics(output: Path, wall: dict | None = None) -> None:
    gen = find_event("generate", output)
    ev = find_event("evaluate", output)
    cols = st.columns(4)
    cols[0].metric("Items", ev.get("total", gen.get("item_count", "–")))
    cols[1].metric("Passed / flagged", f"{ev.get('passed', '–')} / {ev.get('flagged', '–')}")
    cols[2].metric("Generation", f"{gen['generation_sec']}s" if "generation_sec" in gen else "–")
    cols[3].metric("Evaluation", f"{ev['eval_sec']}s" if "eval_sec" in ev else "–")
    details = []
    if gen.get("model"):
        details.append(f"generator: `{gen['model']}`")
    if gen.get("input_tokens") is not None:
        details.append(f"gen tokens: {gen['input_tokens']} in / {gen.get('output_tokens')} out")
    if ev.get("input_tokens") is not None:
        details.append(f"eval tokens: {ev['input_tokens']} in / {ev.get('output_tokens')} out")
    if wall:
        details.append(f"wall time: generate {wall['generate']}s + evaluate {wall['evaluate']}s")
    if details:
        st.caption(" · ".join(details))


def show_flashcards(output: Path, report_text: str, key: str) -> None:
    cards = json.loads(output.read_text(encoding="utf-8"))
    status = parse_flashcard_report(report_text)
    stem = pdf_stem_of(output)

    only_flagged = st.toggle("Show only flagged cards", value=False, key=f"{key}_flagged")
    shown = 0
    for i, card in enumerate(cards):
        info = status.get(i, {"status": "?", "issues": []})
        flagged = info["status"] == "FLAGGED"
        if only_flagged and not flagged:
            continue
        shown += 1
        icon = "🚩" if flagged else "✅"
        with st.expander(f"{icon} {i + 1}. {card.get('question', '')}"):
            st.markdown(f"**Answer:** {card.get('answer', '')}")
            st.caption(f"Source: page {card.get('page', '?')}")
            for issue in info["issues"]:
                st.warning(issue)
            src = page_text(stem, card.get("page")) if isinstance(card.get("page"), int) else ""
            if src:
                with st.popover("Check against source page"):
                    st.text(src)
    if shown == 0:
        st.info("No flagged cards. Every card passed the evaluator.")


def show_result(skill: str, output: Path, key: str, wall: dict | None = None) -> None:
    rpt = report_path(output, skill)
    report_text = rpt.read_text(encoding="utf-8") if rpt.exists() else ""

    show_metrics(output, wall)
    summary, uncovered = report_header(report_text)
    if summary:
        flagged = re.search(r"(\d+) flagged", summary)
        (st.warning if flagged and int(flagged.group(1)) else st.success)(f"Evaluator: {summary}")
    if uncovered and uncovered != "none":
        st.caption(f"Pages with no coverage: {uncovered}")
    if not report_text:
        st.warning("No evaluator report found for this output.")

    tab_out, tab_report = st.tabs(["Output", "Evaluator report"])
    with tab_out:
        if skill == "make-flashcards":
            show_flashcards(output, report_text, key)
        else:
            st.markdown(output.read_text(encoding="utf-8"))
        st.download_button("Download output", output.read_bytes(), file_name=output.name, key=f"{key}_dl_out")
    with tab_report:
        if report_text:
            st.markdown(report_text)
            st.download_button("Download report", report_text, file_name=rpt.name, key=f"{key}_dl_rpt")


# ----------------------------- page -----------------------------

st.set_page_config(page_title="PDF Study Kit", page_icon="📚", layout="wide")
st.title("📚 PDF Study Kit")
st.caption("Lecture PDF → flashcards, summary or key points, each checked by a separate evaluator.")

with st.sidebar:
    st.header("Settings")
    skill = st.radio("What to make", list(SKILL_LABELS), format_func=SKILL_LABELS.get)
    st.divider()
    st.caption(f"Generator: `{GEN_MODEL}`")
    st.caption(f"Evaluator: `{EVALUATOR_MODEL}`")

tab_new, tab_history = st.tabs(["New run", "History"])

with tab_new:
    INBOX.mkdir(parents=True, exist_ok=True)
    existing = sorted(p.name for p in INBOX.glob("*.pdf"))
    source = st.radio("PDF", ["Upload a PDF", "Use a PDF already in inbox/"], horizontal=True,
                      index=0 if not existing else 1)

    pdf_path: Path | None = None
    if source == "Upload a PDF":
        up = st.file_uploader("Choose a PDF", type=["pdf"])
        if up is not None:
            target = INBOX / safe_name(up.name)
            if target.exists():
                st.info(f"`{target.name}` is already in inbox/. Using the existing file (inbox/ is never overwritten).")
            else:
                target.write_bytes(up.getvalue())
                st.success(f"Saved to inbox/{target.name}")
            pdf_path = target
    elif existing:
        pdf_path = INBOX / st.selectbox("Pick a PDF", existing)
    else:
        st.info("inbox/ is empty. Upload a PDF first.")

    run = st.button(f"Make {SKILL_LABELS[skill].lower()}", type="primary", disabled=pdf_path is None)

    if run and pdf_path is not None:
        rel_pdf = str(pdf_path.relative_to(HERE))
        with st.status("Running the pipeline…", expanded=True) as status:
            ext, _ = run_step([sys.executable, str(EXTRACT_SCRIPT), rel_pdf], "1/3 Extracting text from the PDF")
            if ext.returncode != 0:
                status.update(label="Extraction failed", state="error")
                st.code(ext.stderr or "extract.py failed", language="text")
                st.stop()
            n_pages, n_empty = page_stats(Path(ext.stdout.strip()))
            st.caption(f"{n_pages} pages extracted"
                       + (f" · {n_empty} with almost no text (scans or images, so pypdf can't read them)" if n_empty else ""))
            show_word_game(key_terms(Path(ext.stdout.strip())))

            gen, gen_wall = run_step([sys.executable, "generate.py", "--skill", skill, rel_pdf],
                                     f"2/3 Generating {SKILL_LABELS[skill].lower()} with `{GEN_MODEL}` (one API call)")
            output = Path(gen.stdout.strip()) if gen.returncode == 0 else None
            if output is None or not output.exists():
                status.update(label="Generation failed", state="error")
                st.code(gen.stderr or "generate.py produced no output file", language="text")
                st.stop()

            ev, ev_wall = run_step([sys.executable, "evaluator/evaluator.py", "--skill", skill, str(output)],
                                   f"3/3 Evaluating with `{EVALUATOR_MODEL}` in a separate process")
            if ev.returncode != 0:
                status.update(label="Evaluation failed", state="error")
                st.code(ev.stderr or "evaluator.py failed (see evals/errors.log)", language="text")
                st.stop()
            status.update(label=f"Done in {gen_wall + ev_wall:.1f}s", state="complete", expanded=False)

        st.session_state["last"] = (skill, str(output), {"generate": gen_wall, "evaluate": ev_wall})

    if "last" in st.session_state:
        last_skill, last_output, wall = st.session_state["last"]
        st.subheader(Path(last_output).name)
        show_result(last_skill, Path(last_output), "new", wall)

with tab_history:
    folder = OUTPUT_FOLDERS[skill]
    files = sorted(folder.glob(OUTPUT_GLOB[skill]), key=lambda p: p.stat().st_mtime, reverse=True) if folder.exists() else []
    if not files:
        st.info(f"No {SKILL_LABELS[skill].lower()} yet.")
    else:
        pick = st.selectbox("Past outputs (newest first)", [f.name for f in files])
        show_result(skill, folder / pick, "hist")
