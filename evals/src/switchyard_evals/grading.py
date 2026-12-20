"""A small web page for grading a suite's recorded answers by hand.

    switchyard-evals grade SUITE --grades GRADES.jsonl [--order balanced] [--target 100]

It shows one item at a time: the message the answer replies to, open, with the system prompt and
earlier turns folded above it, then the answer to grade. It takes a score from 1 to 5 by click or
key, or a skip for an answer that cannot be judged without facts the grader lacks, with an
optional note. Each grade is appended to the grades file the moment it is given, so closing the
page loses nothing; the latest grade for an item wins. The scale is the judge's own, so the two
can be compared item by item. The page never shows a judge's scores: a person who has seen them
grades toward them, and the grades would no longer be a check on the judge.

Items come in a balanced order by default: one from each task (an agent role, for Ensemble's
samples) in turn, so stopping after the target still covers every role about evenly.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agreement import read_grades
from .suites import Item, load_suite

MAX_BODY = 64 * 1024
ORDERS = ("balanced", "task", "suite")


def ordered(items: list[Item], order: str = "balanced") -> list[Item]:
    """The order items are shown in. "suite" keeps the file's order; "task" groups each task's
    items together; "balanced" takes one from each task in turn, each task in the file's order."""
    if order == "suite":
        return list(items)
    groups: dict[str, list[Item]] = {}
    for item in items:
        groups.setdefault(item.task, []).append(item)
    if order == "task":
        return [item for task in sorted(groups) for item in groups[task]]
    if order != "balanced":
        raise ValueError(f"an order is one of {', '.join(ORDERS)}")
    queues = [groups[task] for task in sorted(groups)]
    out: list[Item] = []
    for position in range(max((len(q) for q in queues), default=0)):
        out.extend(q[position] for q in queues if position < len(q))
    return out


def counts(grades: dict[str, dict[str, Any]]) -> dict[str, int]:
    skipped = sum(1 for g in grades.values() if g.get("skip"))
    return {"graded": len(grades) - skipped, "skipped": skipped}


class Grading:
    def __init__(
        self,
        suite_path: str | Path,
        grades_path: str | Path,
        order: str = "balanced",
        target: int = 100,
        only: list[str] | None = None,
    ) -> None:
        self.suite = load_suite(suite_path)
        items = self.suite.items
        if only is not None:
            # Only these items, such as the ones two judges disagree on, in the order given.
            by_id = self.suite.by_id()
            items = [by_id[i] for i in only if i in by_id]
            order = "suite"
        self.order = ordered(items, order)
        self.ids = {item.id for item in items}
        self.grades_path = Path(grades_path)
        self.target = target
        self._lock = threading.Lock()

    def items(self) -> dict[str, Any]:
        return {
            "suite": self.suite.name,
            "target": min(self.target, len(self.order)) if self.target else len(self.order),
            "items": [
                {"id": i.id, "task": i.task, "messages": i.messages, "answer": i.answer}
                for i in self.order
            ],
            "grades": self._grades(),
        }

    def _grades(self) -> dict[str, dict[str, Any]]:
        """Grades of the items shown: with a filter, others in the file are not counted."""
        return {i: g for i, g in read_grades(self.grades_path).items() if i in self.ids}

    def grade(self, body: dict[str, Any]) -> dict[str, Any]:
        item_id = str(body.get("id", ""))
        score = body.get("score")
        skip = body.get("skip") is True
        if item_id not in self.ids:
            raise ValueError("no such item in this suite")
        if skip:
            score = None
        elif not isinstance(score, int) or isinstance(score, bool) or not 1 <= score <= 5:
            raise ValueError("a score is a whole number from 1 to 5")
        grade: dict[str, Any] = {
            "id": item_id,
            "score": score,
            "note": str(body.get("note") or "")[:2000],
            "graded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        if skip:
            grade["skip"] = True
        with self._lock:
            self.grades_path.parent.mkdir(parents=True, exist_ok=True)
            with self.grades_path.open("a") as out:
                out.write(json.dumps(grade) + "\n")
            tally = counts(self._grades())
        return {**tally, "grade": grade}


def handler_for(grading: Grading) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, status: int, body: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: object) -> None:
            self._send(status, json.dumps(data).encode(), "application/json")

        def do_GET(self) -> None:
            if self.path == "/":
                self._send(HTTPStatus.OK, PAGE.encode(), "text/html; charset=utf-8")
            elif self.path == "/api/items":
                self._json(HTTPStatus.OK, grading.items())
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/api/grade":
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "too large"})
                return
            try:
                self._json(HTTPStatus.OK, grading.grade(json.loads(self.rfile.read(length))))
            except (ValueError, TypeError) as err:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(err)})

    return Handler


def serve(
    suite: str,
    grades: str,
    host: str = "127.0.0.1",
    port: int = 8899,
    order: str = "balanced",
    target: int = 100,
    only: list[str] | None = None,
) -> ThreadingHTTPServer:
    grading = Grading(suite, grades, order, target, only)
    return ThreadingHTTPServer((host, port), handler_for(grading))


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Grade answers</title>
<style>
  :root { --ink:#1c1b19; --muted:#6b675f; --line:#dedad2; --paper:#faf9f6; --card:#fff;
          --accent:#2f5d50; --warn:#9a3b2e; --soft:#e8f0ed; }
  * { box-sizing: border-box; }
  body { margin:0; font:15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         color:var(--ink); background:var(--paper); }
  header { position:sticky; top:0; z-index:2; background:var(--paper);
           border-bottom:1px solid var(--line); padding:12px 24px; display:flex; gap:16px;
           align-items:center; flex-wrap:wrap; }
  header h1 { font-size:16px; margin:0; font-weight:600; }
  .progress { flex:1; min-width:160px; height:6px; background:var(--line); border-radius:3px; }
  .progress div { height:100%; background:var(--accent); border-radius:3px; width:0; }
  .count { color:var(--muted); font-variant-numeric:tabular-nums; }
  main { max-width:960px; margin:0 auto; padding:20px 24px 150px; }
  .meta { color:var(--muted); font-size:13px; margin-bottom:12px; }
  .meta code { color:var(--ink); }
  .task { display:inline-block; background:var(--soft); color:var(--accent); border-radius:4px;
          padding:1px 8px; font-weight:600; }
  details, .answer, .last { background:var(--card); border:1px solid var(--line); border-radius:8px;
                            margin-bottom:16px; }
  summary { cursor:pointer; padding:10px 14px; font-weight:600; }
  summary small { font-weight:400; color:var(--muted); }
  .msg { border-top:1px solid var(--line); padding:10px 14px; }
  .role { font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
  pre { white-space:pre-wrap; word-wrap:break-word; margin:6px 0 0;
        font:13px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; max-height:420px; overflow:auto; }
  .answer h2, .last h2 { font-size:14px; margin:0; padding:10px 14px; border-bottom:1px solid var(--line); }
  .last pre { padding:4px 14px 14px; }
  .answer { border-color:var(--accent); }
  .answer pre { padding:4px 14px 14px; max-height:none; }
  .guide ol { margin:0; padding:4px 14px 12px 36px; }
  .guide li { margin:4px 0; }
  footer { position:fixed; bottom:0; left:0; right:0; background:var(--card);
           border-top:1px solid var(--line); padding:12px 24px; }
  .bar { max-width:960px; margin:0 auto; display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .scores { display:flex; gap:6px; }
  button { font:inherit; border:1px solid var(--line); background:var(--card); color:var(--ink);
           border-radius:6px; padding:8px 12px; cursor:pointer; }
  button:focus-visible, textarea:focus-visible { outline:3px solid var(--accent); outline-offset:1px; }
  .score { min-width:64px; text-align:left; }
  .score b { display:block; font-size:17px; }
  .score span { font-size:11px; color:var(--muted); }
  .score.on { border-color:var(--accent); background:var(--soft); }
  .score.pass { border-bottom:3px solid var(--accent); }
  textarea { flex:1; min-width:200px; font:inherit; border:1px solid var(--line); border-radius:6px;
             padding:8px; height:42px; resize:vertical; }
  .nav { margin-left:auto; display:flex; gap:6px; }
  .status { color:var(--muted); font-size:13px; min-width:110px; }
  .status.err { color:var(--warn); }
  .keys { color:var(--muted); font-size:12px; max-width:960px; margin:6px auto 0; }
</style>
</head>
<body>
<header>
  <h1 id="title">Grade answers</h1>
  <div class="progress" aria-hidden="true"><div id="bar"></div></div>
  <span class="count" id="count" aria-live="polite"></span>
</header>
<main id="main"><p>Loading...</p></main>
<footer>
  <div class="bar">
    <div class="scores" role="group" aria-label="Score this answer">
      <button class="score" data-score="1"><b>1</b><span>wrong</span></button>
      <button class="score" data-score="2"><b>2</b><span>mostly wrong</span></button>
      <button class="score" data-score="3"><b>3</b><span>needs fixing</span></button>
      <button class="score pass" data-score="4"><b>4</b><span>good</span></button>
      <button class="score pass" data-score="5"><b>5</b><span>right</span></button>
    </div>
    <button id="skip" aria-label="Skip: cannot judge this one">Skip</button>
    <textarea id="note" placeholder="Note (optional)" aria-label="Note"></textarea>
    <span class="status" id="status" role="status"></span>
    <div class="nav">
      <button id="prev" aria-label="Previous item">&larr; Back</button>
      <button id="next" aria-label="Next ungraded item">Next &rarr;</button>
    </div>
  </div>
  <p class="keys">Keys: 1 to 5 grade, S skips, N writes a note (Esc to leave it), &larr; &rarr; move.</p>
</footer>
<script>
const GUIDE = [
  "Read the last message, then the answer. Open the system prompt only when the answer's form or the role's rules matter, such as a reply that must be JSON.",
  "Decide pass or fail first: would you let this answer through as it is? Yes is 4 or 5; no is 1, 2 or 3.",
  "Then pick within: 5 nothing you would change; 4 small lapses that would not mislead anyone or break anything; 3 the core is right but something real needs fixing; 2 mostly wrong, or the wrong form; 1 wrong, empty, or a refusal without reason.",
  "Grade the answer, not its length or effort. A short right answer is a 5.",
  "If you cannot tell whether it is right without facts you do not have, press S. Skips are left out of the judge check; a guess would weaken it.",
  "Add a note only where you hesitated, such as why a 3 and not a 4. It makes the items furthest from the judge quicker to read later.",
  "Do not look at the judge's scores until you are done."
];
let data = null, at = 0, last = 0;
const pace = [];
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;"}[c]));
const msg = (m) => '<div class="msg"><div class="role">' + esc(m.role) + "</div><pre>" + esc(m.content) + "</pre></div>";

async function load() {
  const r = await fetch("/api/items");
  data = await r.json();
  $("title").textContent = "Grade answers: " + data.suite;
  at = firstUngraded(0);
  last = Date.now();
  show();
}
function firstUngraded(from) {
  for (let i = 0; i < data.items.length; i++) {
    const j = (from + i) % data.items.length;
    if (!data.grades[data.items[j].id]) return j;
  }
  return Math.min(from, data.items.length - 1);
}
function tally() {
  let graded = 0, skipped = 0;
  for (const g of Object.values(data.grades)) { if (g.skip) skipped++; else graded++; }
  return {graded, skipped};
}
function minutesLeft(graded) {
  if (pace.length < 3) return "";
  const each = pace.slice().sort((a, b) => a - b)[Math.floor(pace.length / 2)];
  const left = Math.max(0, data.target - graded);
  return " \\u00b7 about " + Math.round(each / 1000) + " s each" +
    (left ? ", " + Math.max(1, Math.round(left * each / 60000)) + " min to go" : "");
}
function show() {
  const total = data.items.length, t = tally(), target = data.target || total;
  $("count").textContent = t.graded + " of " + target + " graded" +
    (t.skipped ? " \\u00b7 " + t.skipped + " skipped" : "") + minutesLeft(t.graded);
  $("bar").style.width = (target ? Math.min(100, 100 * t.graded / target) : 0) + "%";
  if (!total) { $("main").innerHTML = "<p>This suite has no items.</p>"; return; }
  const item = data.items[at], grade = data.grades[item.id];
  const sameTask = data.items.filter((i) => i.task === item.task);
  const taskDone = sameTask.filter((i) => data.grades[i.id] && !data.grades[i.id].skip).length;
  const system = item.messages.filter((m) => m.role === "system");
  const turns = item.messages.filter((m) => m.role !== "system");
  const final = turns.length ? turns[turns.length - 1] : null;
  const earlier = turns.slice(0, -1);
  const size = (ms) => ms.reduce((n, m) => n + m.content.length, 0).toLocaleString();
  const done = t.graded >= target ? "<p><b>That is the target. Grade more if you like; the judge check is ready to run.</b></p>" : "";
  $("main").innerHTML = done +
    '<p class="meta">Item ' + (at + 1) + " of " + total + " &middot; " +
    (item.task ? '<span class="task">' + esc(item.task) + "</span> " + taskDone + " of " + sameTask.length + " graded &middot; " : "") +
    "<code>" + esc(item.id) + "</code></p>" +
    '<details class="guide"' + (t.graded + t.skipped === 0 ? " open" : "") + "><summary>How to grade</summary><ol>" +
    GUIDE.map((g) => "<li>" + esc(g) + "</li>").join("") + "</ol></details>" +
    (system.length ? "<details><summary>System prompt <small>" + size(system) + " characters</small></summary>" + system.map(msg).join("") + "</details>" : "") +
    (earlier.length ? "<details><summary>Earlier messages <small>" + earlier.length + "</small></summary>" + earlier.map(msg).join("") + "</details>" : "") +
    (final ? '<section class="last" aria-label="The message the answer replies to"><h2>The last message <small>(' + esc(final.role) + ")</small></h2><pre>" + esc(final.content) + "</pre></section>" : "") +
    '<section class="answer" aria-label="The answer to grade"><h2>The answer to grade</h2><pre>' +
    esc(item.answer || "(empty)") + "</pre></section>";
  document.querySelectorAll(".score").forEach((b) =>
    b.classList.toggle("on", !!grade && grade.score === Number(b.dataset.score)));
  $("note").value = grade ? grade.note : "";
  $("status").textContent = !grade ? "" : grade.skip ? "Skipped" : "Graded " + grade.score;
  $("status").classList.remove("err");
  window.scrollTo(0, 0);
}
async function give(body) {
  const item = data.items[at];
  body.id = item.id;
  body.note = $("note").value;
  const r = await fetch("/api/grade", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)});
  const out = await r.json();
  if (!r.ok) { $("status").textContent = out.error; $("status").classList.add("err"); return; }
  const now = Date.now();
  if (!body.skip && now - last < 15 * 60000) pace.push(now - last);  // a long pause is a break
  last = now;
  data.grades[item.id] = out.grade;
  at = firstUngraded(at + 1);
  show();
  $("status").textContent = body.skip ? "Skipped" : "Saved";
}
document.querySelectorAll(".score").forEach((b) => b.addEventListener("click", () => give({score: Number(b.dataset.score)})));
$("skip").addEventListener("click", () => give({skip: true}));
$("prev").addEventListener("click", () => { at = Math.max(0, at - 1); show(); });
$("next").addEventListener("click", () => { at = firstUngraded(at + 1); show(); });
document.addEventListener("keydown", (e) => {
  if (e.target === $("note")) { if (e.key === "Escape") $("note").blur(); return; }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key >= "1" && e.key <= "5") give({score: Number(e.key)});
  else if (e.key === "s" || e.key === "S") give({skip: true});
  else if (e.key === "n" || e.key === "N") { e.preventDefault(); $("note").focus(); }
  else if (e.key === "ArrowLeft") $("prev").click();
  else if (e.key === "ArrowRight") $("next").click();
});
load();
</script>
</body>
</html>
"""
