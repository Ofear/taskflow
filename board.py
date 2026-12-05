"""Make storyboard.html: one page that shows where the task stands. It is made again on each step change."""
import html
import os
import time

BOARD_FILE = "storyboard.html"
OTHER_BOARD_FILE = "taskflow-storyboard.html"
MADE_BY_US = "Made by taskflow"
TASK_FILES = ("HANDOFF.md", "PLAN.md", "LOG.md", "evidence/compare.md", "review/findings.md", "QA-MATRIX.md")
STATUS_WORDS = {"done": "Done", "now": "Now", "todo": "Next", "skipped": "Skipped"}
HISTORY_ROWS = 15

STYLE = """
:root{--bg:#f7f7f5;--card:#fff;--text:#1c1c1a;--muted:#6b6b66;--line:#e3e3de;
--done:#1f7a4d;--done-bg:#e3f3ea;--now:#1d5fd1;--now-bg:#e2ecfc;--todo-bg:#f0f0ec;--wait:#8a5800;--wait-bg:#fdf1d8}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#1f1f1d;--text:#ecece8;--muted:#a3a39c;--line:#33332f;
--done:#6fd09b;--done-bg:#17352a;--now:#8db4ff;--now-bg:#1a2c4d;--todo-bg:#2a2a27;--wait:#f0c060;--wait-bg:#3a2c0c}}
*{box-sizing:border-box}
body{margin:0;padding:24px 16px 48px;background:var(--bg);color:var(--text);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:920px;margin:0 auto}
h1{font-size:24px;margin:0 0 4px}
h2{font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:28px 0 10px}
.sub{color:var(--muted);margin:0 0 16px}
.banner{padding:12px 14px;border-radius:10px;background:var(--wait-bg);color:var(--wait);margin:0 0 16px;font-weight:600}
.phase{display:flex;gap:10px;align-items:flex-start;margin:0 0 10px}
.phase-name{flex:0 0 96px;padding-top:9px;font-weight:600;color:var(--muted)}
.chips{display:flex;flex-wrap:wrap;gap:8px;flex:1}
.chip{border-radius:10px;padding:8px 12px;background:var(--todo-bg);border:1px solid var(--line);min-width:150px;flex:1 1 150px}
.chip b{display:block}
.chip span{font-size:12px;color:var(--muted)}
.chip.done{background:var(--done-bg);border-color:transparent}
.chip.done span{color:var(--done)}
.chip.now{background:var(--now-bg);border-color:var(--now)}
.chip.now span{color:var(--now);font-weight:600}
.chip.skipped{border-style:dashed}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow-x:auto}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--muted);font-weight:600}
tr:last-child td{border-bottom:0}
td.num,td.when{white-space:nowrap;color:var(--muted);font-variant-numeric:tabular-nums}
.note{color:var(--muted);font-size:13px;margin-top:2px}
.tag{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;font-weight:600;background:var(--todo-bg);color:var(--muted)}
.tag.done{background:var(--done-bg);color:var(--done)}
.tag.now{background:var(--now-bg);color:var(--now)}
ul{margin:0;padding:12px 14px 12px 32px}
a{color:var(--now)}
footer{color:var(--muted);font-size:12px;margin-top:28px}
@media (max-width:560px){.phase{flex-direction:column;gap:4px}.phase-name{flex:none;padding:0}
th,td{padding:8px}td.when{white-space:normal;font-size:12px}}
"""


def esc(text):
    return html.escape(str(text or ""))


def shown_status(state, step, current):
    if current and current["id"] == step["id"]:
        return "now"
    status = state["steps"].get(step["id"], {}).get("status")
    return status if status in STATUS_WORDS else "todo"


def headline(state, workflow, current):
    if current is None:
        return "Complete. All steps are done."
    number = workflow["steps"].index(current) + 1
    return f'Step {number} of {len(workflow["steps"])}: {current["title"]}'


def banner(state):
    waiting = state.get("waiting")
    if not waiting:
        return ""
    who = "you" if waiting["on"] == "user" else "something outside"
    return f'<p class="banner">Waiting for {who}: {esc(waiting["what"])}</p>'


def chip(state, workflow, step, current):
    status = shown_status(state, step, current)
    number = workflow["steps"].index(step) + 1
    return (f'<div class="chip {status}"><b>{number}. {esc(step["title"])}</b>'
            f"<span>{STATUS_WORDS[status]}</span></div>")


def flow(state, workflow, current):
    rows = []
    for phase in workflow["phases"]:
        chips = "".join(chip(state, workflow, step, current) for step in workflow["steps"] if step["phase"] == phase["id"])
        rows.append(f'<div class="phase"><div class="phase-name">{esc(phase["title"])}</div><div class="chips">{chips}</div></div>')
    return "".join(rows)


def step_row(state, workflow, step, current):
    info = state["steps"].get(step["id"], {})
    status = shown_status(state, step, current)
    note = info.get("note") or (f'Skipped: {info["reason"]}' if info.get("reason") else "")
    note_line = f'<div class="note">{esc(note)}</div>' if note else ""
    return (f'<tr><td class="num">{workflow["steps"].index(step) + 1}</td><td><b>{esc(step["title"])}</b>{note_line}</td>'
            f'<td><span class="tag {status}">{STATUS_WORDS[status]}</span></td>'
            f'<td class="when">{esc((info.get("done_at") or "")[:16])}</td></tr>')


def steps_table(state, workflow, current):
    rows = "".join(step_row(state, workflow, step, current) for step in workflow["steps"])
    return ('<div class="card"><table><tr><th>#</th><th>Step, what was done, and the check</th><th>Status</th>'
            f'<th class="when">When</th></tr>{rows}</table></div>')


def link_list(title, links):
    if not links:
        return ""
    items = "".join(f'<li><a href="{esc(href)}">{esc(text)}</a></li>' for href, text in links)
    return f'<h2>{title}</h2><div class="card"><ul>{items}</ul></div>'


def history_table(state):
    events = state.get("history", [])[-HISTORY_ROWS:][::-1]
    rows = "".join(f'<tr><td class="when">{esc(str(e.get("at", ""))[:16])}</td><td>{esc(e.get("event"))}</td>'
                   f'<td>{esc(e.get("note"))}</td></tr>' for e in events)
    return f'<div class="card"><table><tr><th>When</th><th>Event</th><th>Detail</th></tr>{rows}</table></div>'


def page(task_dir, state, workflow, current):
    files = [(name, name) for name in TASK_FILES if os.path.exists(os.path.join(task_dir, name))]
    prs = [(url, url) for url in state.get("prs", [])]
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(state["task"])}: progress</title><style>{STYLE}</style></head>
<body><main>
<h1>{esc(state["task"])}</h1>
<p class="sub">{esc(headline(state, workflow, current))}</p>
{banner(state)}
{flow(state, workflow, current)}
<h2>Steps</h2>
{steps_table(state, workflow, current)}
{link_list("Pull requests", prs)}
{link_list("Task files", files)}
<h2>Last events</h2>
{history_table(state)}
<footer>{MADE_BY_US} on {time.strftime("%Y-%m-%d %H:%M")}. Do not edit: each step change makes it again.</footer>
</main></body></html>
"""


def board_path(task_dir):
    """storyboard.html, or another name when a page with that name exists that taskflow did not make."""
    path = os.path.join(task_dir, BOARD_FILE)
    if not os.path.exists(path):
        return path
    with open(path, errors="replace") as f:
        made_by_us = MADE_BY_US in f.read()
    return path if made_by_us else os.path.join(task_dir, OTHER_BOARD_FILE)


def write_board(task_dir, state, workflow, current):
    """current is the step the task is on now, or None when all steps are done."""
    path = board_path(task_dir)
    with open(path, "w") as f:
        f.write(page(task_dir, state, workflow, current))
    return path
