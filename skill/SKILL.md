---
name: task-workflow
description: Run a work task end to end through the fixed taskflow steps (read the task, check what exists, close open points, plan, before state, do the work, after state and compare, two checkers, PRs, QA, report). A script checks the gate of each step, so no step can be skipped or called done without its proof. Use when the user gives a new task (a Slack link, a ticket, "we have a new task", "new task from X"), says "start the workflow", "run the workflow", "continue the task", asks where a task stands, when a `[taskflow]` hook line appears, or when the user wants to change the workflow steps.
---

# Task workflow

Goal: the user gives a task. You walk it through every step until it is complete.
The order and the gates are in a script, not in memory.

## What exists

- Engine: `~/.agents/taskflow/` (`taskflow.py`, `gates.py`, `board.py`, `hook.py`, README.md, tests).
- Steps and gates: `~/.agents/taskflow/workflow.json`. This is the one file to change the workflow.
- Command: `taskflow` (link in `~/.local/bin`).
- State of a task: `WORKFLOW.json` in the task folder (`~/Tasks/<Task name>/`, or `$TASKFLOW_TASKS_DIR`). Never edit it by hand. The hook denies it, and the engine refuses a file that does not carry its seal.
- Progress page: `storyboard.html` in the task folder (`taskflow-storyboard.html` when a hand-made storyboard is already there). The engine makes it again on each step change.
- Hook (`hook.py`): on each user message it tells you the task and the step. It blocks the end of the turn once while a step is open and the task is not waiting.

## The loop

1. New task: `taskflow start "<Short Task Name>" --source "<link or short text>"`.
   A task folder that exists already: `taskflow adopt "<folder name>"`. It keeps every file.
   Another session's task: `taskflow resume "<name>"`.
2. `taskflow next` prints the step: Do, Rules, Gate, and the exact `done` command. Do exactly that step.
3. Write the results into the task files the gate names (HANDOFF.md, PLAN.md, evidence/, review/, QA-MATRIX.md).
4. `taskflow check` shows what the gate still misses. Fix the work, not the gate.
5. `taskflow done <step> --note "<what I did and how I checked it>"`. The note is shown to the user on the progress page.
6. Repeat from 2 until it prints "The workflow is complete".

## Other commands

| Need | Command |
|---|---|
| Where does it stand? | `taskflow status` (`--all` for every task) |
| A finding sends the work back | `taskflow back <step> --reason "<the finding>"`. That step and the result steps (do the work, after, checkers, QA, close) then need new work: their files must change |
| Do all closed steps still pass? | `taskflow audit`. The close step runs the same check: a step marked done with no proof stops there |
| You need the user (a decision, an OK, a login) | `taskflow wait --on user --what "<the question>"`, then ask and end the turn |
| CI or another team must finish first | `taskflow wait --on external --what "<what and where>"` |
| The answer came | `taskflow resume` |
| A step does not apply (only `pr` and `qa`) | `taskflow skip <step> --reason "<why>"` |
| A PR was opened | `taskflow pr add <url>` (a PR added late opens the PR step again) |
| The user moved this session to other work | `taskflow pause --reason "<why>"` |
| Another task than this session's | `taskflow --task "<name>" status` |

## Rules

- Do not end the turn while a step is open. Keep going, or run `taskflow wait` with a real question.
- Wait for the user only for: paid things, outside messages, toggle on, permission system writes, a new site, missing access, a login, a product decision. Decide routine choices yourself.
- A gate that fails is a finding. Never bend it: no edit of `WORKFLOW.json`, no weaker `workflow.json` in the middle of a task, no fake evidence file, no empty checker report, no removed plan row.
- If a gate is wrong for this task, tell the user. A change of a gate is written into the task log by the engine.
- `taskflow trust` is for the user only. If the engine says the state "was changed outside taskflow" or "is an older state", tell the user what happened and give them the command. A copy of a task folder has the id of its original: after a change in one of them the other is refused, and the user runs `trust` once on the copy.
- A table column is found by the start of its header ("Point", "Status", "Step"): keep the header names of the templates.
- The gate checks that the proof exists. It cannot check that the proof is true. That is your job, and the two checkers' job in step 8.
- Checker agents share this session's id. Tell them: run no taskflow command.
- Use your other skills inside the steps when you have them (for example a PR follow-up skill, a feature-toggle check skill, a screenshot skill).
- While you wait for CI, do the next thing that does not depend on it.

## Change the workflow (the user asks, or a task taught a lesson)

1. Edit `~/.agents/taskflow/workflow.json`: a step's `do`, `rules` or `gate`. Say in the rule where the lesson came from (task, date).
2. A new kind of check goes into `gates.py` with tests (one case that is caught, one that passes).
3. Run: `cd ~/.agents/taskflow && python3 -m unittest test_taskflow.py test_install.py`.
4. Tell the user what changed. A gate change gives open tasks a "gates changed" line in their log. A new rule text does not.

Gate check types: `section` (a heading with your own text), `table` (every row has an allowed status, the cells that must be filled, and the cells that status needs), `files` (a folder has files), `file` (a file exists, and differs from the one that was there when an earlier step closed), `matrix` (a `Roles:` line names the role columns, and every cell in them has an allowed value), `prs` (every recorded PR is ready and green, read from `gh`), `no_placeholder` (no template placeholder is left anywhere in the named files; step 11 uses it for HANDOFF.md and PLAN.md).

A gate can only have the keys the engine knows: a key with a typo, or a note inside a gate, stops every command with one clear line. Put notes into the step's `rules`.

## Change the engine itself (`taskflow.py`, `gates.py`, `hook.py`)

Other sessions use the tool live. So: change a copy, run the tests and the hook checks on the copy, let 2 checker agents read the diff (old vs new) when logic changed, and copy the files over only then. Compare the old and the new hook on real shell lines before you make a check looser. (These lessons are also rules in `workflow.json`.)
