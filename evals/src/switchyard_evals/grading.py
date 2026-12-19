"""A small web page for grading a suite's recorded answers by hand.

    switchyard-evals grade SUITE --grades GRADES.jsonl [--host 127.0.0.1] [--port 8899]

It shows one item at a time: the request, folded, then the answer to grade, and takes a
score from 1 to 5 by click or key, with an optional note. Each grade is appended to the grades
file the moment it is given, so closing the page loses nothing; the latest grade for an item
wins. The scale is the judge's own, so the two can be compared item by item.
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
from .suites import load_suite

MAX_BODY = 64 * 1024


class Grading:
    def __init__(self, suite_path: str | Path, grades_path: str | Path) -> None:
        self.suite = load_suite(suite_path)
        self.ids = {item.id for item in self.suite.items}
        self.grades_path = Path(grades_path)
        self._lock = threading.Lock()

    def items(self) -> dict[str, Any]:
        return {
            "suite": self.suite.name,
            "items": [
                {"id": i.id, "task": i.task, "messages": i.messages, "answer": i.answer}
                for i in self.suite.items
            ],
            "grades": read_grades(self.grades_path),
        }

    def grade(self, body: dict[str, Any]) -> dict[str, Any]:
        item_id = str(body.get("id", ""))
        score = body.get("score")
        if item_id not in self.ids:
            raise ValueError("no such item in this suite")
        if not isinstance(score, int) or not 1 <= score <= 5:
            raise ValueError("a score is a whole number from 1 to 5")
        grade = {
            "id": item_id,
            "score": score,
            "note": str(body.get("note") or "")[:2000],
            "graded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        with self._lock:
            self.grades_path.parent.mkdir(parents=True, exist_ok=True)
            with self.grades_path.open("a") as out:
                out.write(json.dumps(grade) + "\n")
            graded = len(read_grades(self.grades_path))
        return {"graded": graded, "grade": grade}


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
    suite: str, grades: str, host: str = "127.0.0.1", port: int = 8899
) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), handler_for(Grading(suite, grades)))


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Grade answers</title>
<style>
  :root { --ink:#1c1b19; --muted:#6b675f; --line:#dedad2; --paper:#faf9f6; --card:#fff;
          --accent:#2f5d50; --warn:#9a3b2e; }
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
  main { max-width:960px; margin:0 auto; padding:20px 24px 140px; }
  .meta { color:var(--muted); font-size:13px; margin-bottom:12px; }
  .meta code { color:var(--ink); }
  details, .answer { background:var(--card); border:1px solid var(--line); border-radius:8px;
                     margin-bottom:16px; }
  summary { cursor:pointer; padding:10px 14px; font-weight:600; }
  .msg { border-top:1px solid var(--line); padding:10px 14px; }
  .role { font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
  pre { white-space:pre-wrap; word-wrap:break-word; margin:6px 0 0;
        font:13px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; max-height:420px; overflow:auto; }
  .answer h2 { font-size:14px; margin:0; padding:10px 14px; border-bottom:1px solid var(--line); }
  .answer pre { padding:4px 14px 14px; max-height:none; }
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
  .score.on { border-color:var(--accent); background:#e8f0ed; }
  textarea { flex:1; min-width:200px; font:inherit; border:1px solid var(--line); border-radius:6px;
             padding:8px; height:42px; resize:vertical; }
  .nav { margin-left:auto; display:flex; gap:6px; }
  .status { color:var(--muted); font-size:13px; min-width:110px; }
  .status.err { color:var(--warn); }
  .scale { color:var(--muted); font-size:13px; margin:0 0 16px; }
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
      <button class="score" data-score="4"><b>4</b><span>good</span></button>
      <button class="score" data-score="5"><b>5</b><span>right</span></button>
    </div>
    <textarea id="note" placeholder="Note (optional)" aria-label="Note"></textarea>
    <span class="status" id="status" role="status"></span>
    <div class="nav">
      <button id="prev" aria-label="Previous item">&larr; Back</button>
      <button id="next" aria-label="Next ungraded item">Next &rarr;</button>
    </div>
  </div>
</footer>
<script>
const SCALE = "5 fully right, in the form asked; 4 right with small lapses; 3 partly right, " +
  "something real to fix; 2 mostly wrong or the wrong form; 1 wrong, empty or a refusal.";
let data = null, at = 0;
const $ = (id) => document.getElementById(id);
const esc = (s) => s.replace(/[&<>]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;"}[c]));

async function load() {
  const r = await fetch("/api/items");
  data = await r.json();
  $("title").textContent = "Grade answers: " + data.suite;
  at = firstUngraded(0);
  show();
}
function firstUngraded(from) {
  for (let i = 0; i < data.items.length; i++) {
    const j = (from + i) % data.items.length;
    if (!data.grades[data.items[j].id]) return j;
  }
  return Math.min(from, data.items.length - 1);
}
function show() {
  const total = data.items.length, done = Object.keys(data.grades).length;
  $("count").textContent = done + " of " + total + " graded";
  $("bar").style.width = (total ? 100 * done / total : 0) + "%";
  if (!total) { $("main").innerHTML = "<p>This suite has no items.</p>"; return; }
  const item = data.items[at], grade = data.grades[item.id];
  const msgs = item.messages.map((m) =>
    '<div class="msg"><div class="role">' + esc(m.role) + "</div><pre>" + esc(m.content) + "</pre></div>").join("");
  $("main").innerHTML =
    '<p class="meta">Item ' + (at + 1) + " of " + total + " &middot; <code>" + esc(item.id) + "</code>" +
    (item.task ? " &middot; <code>" + esc(item.task) + "</code>" : "") + "</p>" +
    '<p class="scale">' + SCALE + "</p>" +
    "<details><summary>The request</summary>" + msgs + "</details>" +
    '<section class="answer" aria-label="The answer to grade"><h2>The answer to grade</h2><pre>' +
    esc(item.answer || "(empty)") + "</pre></section>";
  document.querySelectorAll(".score").forEach((b) =>
    b.classList.toggle("on", !!grade && grade.score === Number(b.dataset.score)));
  $("note").value = grade ? grade.note : "";
  $("status").textContent = grade ? "Graded " + grade.score : "";
  $("status").classList.remove("err");
  window.scrollTo(0, 0);
}
async function give(score) {
  const item = data.items[at];
  const r = await fetch("/api/grade", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({id: item.id, score: score, note: $("note").value})});
  const out = await r.json();
  if (!r.ok) { $("status").textContent = out.error; $("status").classList.add("err"); return; }
  data.grades[item.id] = out.grade;
  at = firstUngraded(at + 1);
  show();
  $("status").textContent = "Saved";
}
document.querySelectorAll(".score").forEach((b) => b.addEventListener("click", () => give(Number(b.dataset.score))));
$("prev").addEventListener("click", () => { at = Math.max(0, at - 1); show(); });
$("next").addEventListener("click", () => { at = firstUngraded(at + 1); show(); });
document.addEventListener("keydown", (e) => {
  if (e.target === $("note") || e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key >= "1" && e.key <= "5") give(Number(e.key));
  else if (e.key === "ArrowLeft") $("prev").click();
  else if (e.key === "ArrowRight") $("next").click();
});
load();
</script>
</body>
</html>
"""
