# taskflow: a task workflow that a script checks

You give a task to a coding agent (Claude Code). The agent walks it through 11 fixed steps until it is complete.
Each step has a **gate**. A script checks the gate. A step cannot be closed without its proof.

- Plain Python 3, no packages to install.
- A CLI (`taskflow`), the gate checks (`gates.py`), a progress page (`board.py`) and Claude Code hooks (`hook.py`).
- A Claude Code skill in `skill/SKILL.md` tells the agent how to use it.
- The steps and gates live in one file: `workflow.json`. Change it to fit your own team.

**Status:** I use it every day for my own work. It is a personal tool, not a polished product.
The default steps fit web product work (PRs, feature toggles, QA on a test site). Expect to edit `workflow.json`.

## Quick start

```bash
git clone <this repo> ~/.agents/taskflow
python3 ~/.agents/taskflow/install.py     # Claude Code hooks, skill link, `taskflow` command in ~/.local/bin
cd ~/.agents/taskflow && python3 -m unittest test_taskflow.py test_install.py
```

The installer needs the folder at `~/.agents/taskflow`. It backs up `~/.claude/settings.json` before it changes it.

## The steps (`workflow.json`)

| # | Phase | Step | The gate checks |
|---|---|---|---|
| 1 | Understand | Read the task | `HANDOFF.md`: the task in one line, sources, done means |
| 2 | Understand | Check what exists today | `HANDOFF.md`: facts, each with its check |
| 3 | Understand | Close the open points | Table: every point is answered / test / asked / decided / dropped. "asked" needs what was searched |
| 4 | Understand | Write the plan | `PLAN.md`: steps table, impact table with "Found by", owner plan, dates (on track / at risk / moved / done), the 13 fixed places (yes / no + how checked, incl. other teams' code), a TL / API review link before code, the PM's written OK (a Slack link or "Not needed, because"), toggles, before / after checks, not in scope |
| 5 | Do | Save the before state | `evidence/before/` has files |
| 6 | Do | Do the work | Every plan step is done or dropped (with a note). No plan row was deleted |
| 7 | Do | Save the after state and compare | `evidence/after/` has files. `evidence/compare.md`: every row yes / no / on purpose |
| 8 | Check | Two checkers | 2 reports, made after step 7 was closed. Every finding is fixed / not real / will not fix, with proof |
| 9 | Check | PRs green and ready | Every recorded PR: no draft, no conflict, no change request, all checks green (read from `gh`). Skip only with no PR |
| 10 | Check | Full QA | `QA-MATRIX.md`: a line `Roles: O, FD` names the role columns; every cell in them is pass / n/a / gap. `RELEASE.md`: the toggle name, 11+ release checks pass / n/a with proof (incl. localization in all languages, BI, a preview build, the designer's OK), and a day 1-2 check plan. Skip only with a reason |
| 11 | Close | Report and hand off | `HANDOFF.md`: result, not done on purpose, open for the user. PRs are checked again. Then the last check: every closed step must still pass its gate |

## Commands

```bash
taskflow start "<Task Name>" --source "<link>"     # new task folder, bound to this session
taskflow adopt "<folder name>"                     # add the workflow to a folder that exists
taskflow next                                      # the current step: Do, Rules, Gate
taskflow check                                     # what the gate still misses
taskflow done <step> --note "<what I did, how I checked>"
taskflow back <step> --reason "<the finding>"      # a fail path
taskflow wait --on user --what "<the question>"    # or --on external
taskflow resume ["<name>"]                         # continue, and bind this session
taskflow skip <step> --reason "<why>"              # only steps 9 and 10
taskflow pr add <url>                              # also: pr list, pr remove <url> --reason "..."
taskflow status [--all]
taskflow audit                                     # check the gates of all closed steps again
taskflow pause --reason "<why>"                    # this session stops driving the task
taskflow board                                     # make the progress page again
taskflow --task "<name>" trust --reason "<why>"    # USER ONLY, in a terminal: accept a state file changed outside taskflow
```

Tasks live in `~/Tasks/<Task Name>/`.
Set `TASKFLOW_TASKS_DIR` to use another folder. A name with `/`, or one that starts with a dot or `~`, is refused; a full path works.

## What makes it deterministic

- **Order:** `taskflow done <step>` works only on the first open step, and the step must be named.
- **Gates:** `gates.py` reads the task files. Template text `(fill)` and the template's help lines never pass. Step 11 also refuses a `(fill)` left anywhere in `HANDOFF.md` or `PLAN.md`, also in a section that no gate reads (there, the word inside backticks does not count).
- **State:** `WORKFLOW.json` in the task folder. The engine signs the file it writes: the seal is inside the file, and its key is in the engine's `state/` folder. A file with no seal or a wrong seal (changed by hand or by a script) is refused. The engine also remembers the seal of the newest state it wrote, so an older state file that comes back (git stash, git checkout, a backup) is refused too. Only the **user** can accept such a file: `taskflow trust` in a terminal.
- **No work for the user:** step 11 refuses an "Open for the user" section that hands the user a command or a step to do. A session with no task gets the start hint on a work request (a link, or a message that starts with a word like fix, build, add, review), not only on "new task". A question in that section ("Can I merge PR 12?"), a login and a password pass.
- **Last check:** closing step 11 runs the gates of all closed steps again. A step that was marked done with no proof behind it stops there. `taskflow audit` runs the same check at any time.
- **Fresh proof:** after `back <step>`, that step and the result steps (6, 7, 8, 10, 11) close only when their files changed. Checker reports must differ from the ones that existed when step 7 was closed.
- **PRs:** `pr add` asks `gh` if the PR exists. A PR added late opens step 9 again. Your own open PR cannot be removed from the list. PRs are checked again at step 11.
- **Hook** (`hook.py`, set in `~/.claude/settings.json` by `install.py`):
  - UserPromptSubmit: tells the agent the task and the step of this session, also when the task is paused, moved or cannot be read. "new task" in a message gives a start hint.
  - Stop: blocks the end of the turn once, while a step is open and the task is not waiting. It also blocks once when the task cannot be read, so the agent tells the user.
  - PreToolUse: denies hand writes to `WORKFLOW.json` and to `state/`, and denies `taskflow trust` for agents.
- **One task per session:** a session that drives an open task cannot start or resume another one without `taskflow pause --reason`. (A checker agent shares its parent's session id.)
- **Log:** every step change, pause, skip and PR change is a line in the task's `LOG.md`, and the progress page is made again.
- **Gate changes are seen:** when a gate in `workflow.json`, a template, `gates.py` or `taskflow.py` changes, a task gets a "gates changed" line in its log at its next `done`, `skip` or `back`. The command also names the closed steps that do not pass the new gates, so they are not a surprise at step 11. A new rule text does not count.

## Known gaps

- A gate checks that the proof **exists** and has the right shape, not that it is **true**. Junk text of the right shape passes, and so does one changed byte after `back`. Steps 7 and 8 (compare, two checkers) and the user cover that.
- The word check in step 2 ("checked" / "verified") passes a sentence like "I have not checked it".
- The hook's check of shell lines is a first wall, not the proof. It reads the line as text. A script file that writes the state, or `git checkout -- .`, is not seen by the hook. The seal and the last check catch the result.
- An agent with a shell can always cheat **on purpose**: it can edit the engine, write a script that makes a valid seal, or fake a terminal for `trust`. No local tool can stop that. What taskflow gives: no step is skipped by mistake or by habit, and a bend leaves a trace (the task log, the "gates changed" line, the commands in the chat).
- A checker agent shares the session id, so it can run `taskflow done` on the parent's task. The step text tells checkers to run no taskflow command.
- The hook denies a few harmless commands: `timeout 5 cat <state file>`, `python3 -m json.tool` with `<` or with a flag value (plain `python3 -m json.tool <state file>` is fine), `find ... -name WORKFLOW.json -exec ...`, `find . -name WORKFLOW.json | xargs cat`, code on the command line that names the state (`python3 -c ...`), and a command whose last words end with the path of a state file (for example a PR body). Read the state with `cat`, `jq` or `taskflow status`.
- The hook does not follow a `cd` to a folder it cannot know (`cd "$DIR"`, `cd $(mktemp -d)`). It reads the next words in the old folder. So `rm *` after such a `cd` is denied when the session's folder is a task folder.
- In the tool's own folder, `sed -i ... *` and `perl -pi ... *` are denied, because `*` matches the `state` folder.
- The hook does not see some writes over a wildcard: `tee *.json`, `awk -i inplace '...' *.json`. It sees them when the state file is named. A heredoc line that ends with a backslash, and a comment that has `<<EOF` in it, can hide the next line from the hook.
- More lines the hook reads wrong, all rare. Not seen: a write after a comment inside backticks (``x=`ls # list`; rm f``), a write after `$(cmd)#text;` (the hook takes `#text` for a comment), `zip -rm x.zip .` in a task folder, a path that sits in a variable (`F=./WORKFLOW.json; rm "$F"`). Denied by mistake: a perl script with its own `-i...` argument and a wildcard, `zip -P<password with an m>`, `of=<state file>` as an argument of a command that is not `dd`.
- The steps file is checked when it is read: a gate with a key the engine does not know is refused, so a typo cannot drop a check. Put a note into the step's `rules`, not into a gate. Values of a wrong kind (`"min_rows": "two"`) are not all caught.
- A table column is found by the start of its header: "Points" is the "Point" column, "Open point" is not. The message names the column to add. In a section that a gate reads, the placeholder text is refused also in backticks. A status with an emoji in the middle (`done ✅ (PR 12)`) is refused; put the emoji at the end.
- A test with `&&` inside `if [[ ... ]]` that names the state file is denied. Use `[ -f WORKFLOW.json ]` or `test -f`.
- A very unusual shell line (thousands of heredocs or wildcard words) can take the hook longer than its 10 seconds. The app then runs the command with no hook check.
- A lost `state/seal.key` makes a new key. Every task then needs `taskflow trust` once.
- The "newest state" record is per task id, so a task folder can move or get a new name. A **copy** of a task folder has the same id as its original: after the next change in one of them, the other is refused as "an older state". The user runs `taskflow trust` once on the copy. That gives the copy its own id, and the two are apart for good.
- The hook needs the session id (`CLAUDE_CODE_SESSION_ID`). Other agents (Codex) can use the command with `--task`, but no hook drives them.
- The Stop hook blocks once per turn. After that the agent can still end the turn. The next user message reminds it again.
- With a broken engine (an import error), only the message on each user prompt tells it. Stop and PreToolUse stay quiet.
- "new task" is a word match. It is only a hint.
- A PR with no checks at all passes the PR gate. A merged PR passes.
- The seal key is per computer. A task folder copied to another computer needs `taskflow trust` there once.
- The progress page is `storyboard.html`. When a hand-made `storyboard.html` is already there, the page is `taskflow-storyboard.html`.

## Tests

```bash
cd ~/.agents/taskflow && python3 -m unittest test_taskflow.py test_install.py
```

## Install, or turn it off

```bash
python3 ~/.agents/taskflow/install.py            # hooks (with a backup of settings.json), skill link, command link
python3 ~/.agents/taskflow/install.py --remove   # take the hooks out; the command still works
```

One session only: `taskflow pause --reason "<why>"`.
