#!/usr/bin/env python3
"""taskflow: walk a task through fixed steps. A script checks the gate of each step.

The steps and gates are in workflow.json. The state of a task is WORKFLOW.json in its folder.
"""
import argparse
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import sys
import time

ENGINE_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, ENGINE_DIR)
import board  # noqa: E402
import gates  # noqa: E402

WORKFLOW_FILE = os.path.join(ENGINE_DIR, "workflow.json")
TEMPLATES_DIR = os.path.join(ENGINE_DIR, "templates")
STATE_FILE = "WORKFLOW.json"
LOG_FILE = "LOG.md"
SEAL_KEY_FILE = "seal.key"
LAZY_TEMPLATES = {"QA-MATRIX.md", "RELEASE.md"}
OPEN, DONE, SKIPPED = "todo", "done", "skipped"
MIN_NOTE = 20
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
PR_URL = re.compile(r"^(https://github\.com/[\w.-]+/[\w.-]+/pull/\d+)(?:[/?#].*)?$")  # /files, ?w=1, #comment are cut
PATH_PREFIXES = ("/", "~/", "./", "../")


class Problem(Exception):
    """A message for the person or agent who ran the command. Exit code 1."""


# ---------- places ----------

def state_dir():
    return os.environ.get("TASKFLOW_STATE_DIR") or os.path.join(ENGINE_DIR, "state")


def tasks_root():
    if os.environ.get("TASKFLOW_TASKS_DIR"):
        return os.environ["TASKFLOW_TASKS_DIR"]
    return os.path.expanduser("~/Tasks")


def same_folder(one, other):
    return bool(one) and bool(other) and os.path.realpath(one) == os.path.realpath(other)


def task_dir_from(name):
    """A task name is a folder under the tasks root. A path that starts with / ~/ ./ ../ is used as it is."""
    name = (name or "").strip()
    if not name:
        raise Problem("Give a task name.")
    if name.startswith(PATH_PREFIXES):
        path = os.path.abspath(os.path.expanduser(name))
    elif "/" in name or name.startswith((".", "~")):
        raise Problem('A task name cannot have "/" or start with a dot or "~". For another folder give its full path.')
    else:
        path = os.path.join(tasks_root(), name)
    if same_folder(path, tasks_root()) or same_folder(path, os.path.expanduser("~")):
        raise Problem(f"{path} holds task folders. It cannot be a task itself.")
    return path


def path_id(path):
    return hashlib.sha1(os.path.realpath(path).encode()).hexdigest()[:16]


def now():
    return time.strftime(TIME_FORMAT)


# ---------- the steps file ----------

def workflow_problem(workflow):
    """What is wrong with the steps file, in one line. Empty text when it is fine."""
    if not isinstance(workflow, dict) or not isinstance(workflow.get("steps"), list) or not isinstance(workflow.get("phases"), list):
        return 'it needs a "phases" list and a "steps" list'
    step_ids = [step.get("id") for step in workflow["steps"] if isinstance(step, dict)]
    for step in workflow["steps"]:
        missing = [key for key in ("id", "phase", "title", "goal", "do", "gate") if not isinstance(step, dict) or key not in step]
        if missing:
            return f'a step has no "{missing[0]}"'
        unknown = [check.get("type") for check in step["gate"] if check.get("type") not in gates.CHECKS]
        if unknown:
            return f'step "{step["id"]}" has a gate of an unknown type: {unknown[0]}'
        for check in step["gate"]:
            if gates.gate_problem(check):
                return f'step "{step["id"]}": {gates.gate_problem(check)}'
            no_such_step = [key for key in ("after_step", "rows_at_least_step") if key in check and check[key] not in step_ids]
            if no_such_step:
                return f'step "{step["id"]}": "{no_such_step[0]}" names a step that is not in the file: {check[no_such_step[0]]}'
    return ""


def load_workflow():
    try:
        with open(WORKFLOW_FILE) as f:
            workflow = json.load(f)
    except (OSError, ValueError) as error:
        raise Problem(f"The steps file {WORKFLOW_FILE} cannot be read: {error}. Fix it first.")
    if workflow_problem(workflow):
        raise Problem(f"The steps file {WORKFLOW_FILE} is not right: {workflow_problem(workflow)}. Fix it first.")
    return workflow


def template_files():
    paths = []
    for root, _, names in os.walk(TEMPLATES_DIR):
        paths += [os.path.relpath(os.path.join(root, name), TEMPLATES_DIR) for name in names]
    return sorted(paths)


def workflow_sha():
    """One short id for everything that decides a gate: the gates in workflow.json, the templates, gates.py, this file."""
    digest = hashlib.sha256()
    gate_parts = [(step["id"], step.get("gate"), step.get("can_skip"), step.get("new_work_after_back"))
                  for step in load_workflow()["steps"]]
    digest.update(json.dumps(gate_parts, sort_keys=True).encode())
    code_files = [gates.__file__, os.path.join(ENGINE_DIR, "taskflow.py")]
    for path in code_files + [os.path.join(TEMPLATES_DIR, name) for name in template_files()]:
        with open(path, "rb") as f:
            digest.update(f.read())
    return digest.hexdigest()[:12]


def step_number(workflow, step_id):
    return [step["id"] for step in workflow["steps"]].index(step_id) + 1


def step_label(workflow, step):
    return f'step {step_number(workflow, step["id"])} of {len(workflow["steps"])}: {step["title"]}'


# ---------- which task this session works on ----------

def session_id():
    return os.environ.get("CLAUDE_CODE_SESSION_ID", "")


def session_file(session):
    return os.path.join(state_dir(), "sessions", re.sub(r"[^\w-]", "_", session) + ".json")


def read_session(session=None):
    """What the session file says: {task_dir, paused}. None when the session has no file."""
    session = session or session_id()
    if not session or not os.path.exists(session_file(session)):
        return None
    try:
        with open(session_file(session)) as f:
            info = json.load(f)
    except ValueError:
        return None
    return info if isinstance(info, dict) else None


def write_session(info, session=None):
    session = session or session_id()
    if not session:
        return False
    os.makedirs(os.path.dirname(session_file(session)), exist_ok=True)
    with open(session_file(session), "w") as f:
        json.dump(info, f)
    return True


def bind_session(task_dir, session=None):
    return write_session({"task_dir": task_dir, "bound_at": now(), "paused": None}, session)


def unbind_session(session=None):
    path = session_file(session or session_id())
    if os.path.exists(path):
        os.remove(path)


def bound_task_dir(session=None):
    """The task folder this session drives now. None when there is none, it is paused, or the folder is gone."""
    info = read_session(session)
    if not info or info.get("paused"):
        return None
    task_dir = info.get("task_dir")
    return task_dir if task_dir and os.path.exists(os.path.join(task_dir, STATE_FILE)) else None


def chosen_task_dir(args):
    if getattr(args, "task", None):
        return task_dir_from(args.task)
    task_dir = bound_task_dir()
    if not task_dir:
        raise Problem('No task for this session. Name the task before the command: taskflow --task "<name>" <command>. '
                      'Or bind it: taskflow resume "<name>"')
    return task_dir


def refuse_to_leave_an_open_task(new_task_dir, workflow):
    """A session drives one task. A checker agent shares its parent's session, so a silent switch is refused."""
    old = bound_task_dir()
    if not old or same_folder(old, new_task_dir):
        return
    pause_first = 'If the user moved this session to another task, run first: taskflow pause --reason "<why>"'
    try:
        state = read_state(old)
    except Problem:
        raise Problem(f"This session drives the task in {old}, and its state cannot be read. {pause_first}")
    step = current_step(state, workflow)
    if step:
        raise Problem(f'This session drives task "{state["task"]}" ({step_label(workflow, step)}). {pause_first}')


# ---------- the state of one task ----------

def seal_key():
    """A secret in the engine's state folder. A state file counts only with a seal made from this key."""
    path = os.path.join(state_dir(), SEAL_KEY_FILE)
    if not os.path.exists(path):
        os.makedirs(state_dir(), exist_ok=True)
        draft = f"{path}.{os.getpid()}"
        with open(draft, "w") as f:
            f.write(os.urandom(32).hex())
        os.chmod(draft, 0o600)
        with contextlib.suppress(FileExistsError):  # another process made the key first: use that one
            os.link(draft, path)
        os.remove(draft)
    with open(path) as f:
        return f.read().strip().encode()


def seal_of(state):
    """The engine signs the state it writes. A file changed by hand, by git or by a script has a wrong seal."""
    body = json.dumps({key: value for key, value in state.items() if key != "seal"}, sort_keys=True)
    return hmac.new(seal_key(), body.encode(), hashlib.sha256).hexdigest()


def has_the_shape_of_a_state(state):
    """A dict with: steps (name -> dict), prs (links), history (events), waiting (nothing, or on / what / since)."""
    if not isinstance(state, dict):
        return False
    steps, prs, history, waiting = state.get("steps", {}), state.get("prs", []), state.get("history", []), state.get("waiting")
    if not isinstance(steps, dict) or not all(isinstance(info, dict) for info in steps.values()):
        return False
    if not isinstance(prs, list) or not all(isinstance(url, str) for url in prs):
        return False
    if not isinstance(history, list) or not all(isinstance(event, dict) for event in history):
        return False
    waiting_is_right = isinstance(waiting, dict) and all(isinstance(waiting.get(key), str) for key in ("on", "what", "since"))
    return waiting is None or waiting_is_right


def load_state_file(task_dir):
    """The state exactly as it is on disk: no seal check, no missing keys added."""
    path = os.path.join(task_dir, STATE_FILE)
    if not os.path.exists(path):
        raise Problem(f'{task_dir} has no {STATE_FILE}. Run: taskflow start "<name>" or taskflow adopt "<name>"')
    try:
        with open(path) as f:
            state = json.load(f)
    except ValueError as error:
        raise Problem(f"{path} is not valid JSON ({error}). The user repairs it by hand, then runs taskflow trust.")
    if not has_the_shape_of_a_state(state):
        raise Problem(f"{path} does not hold a task state. It needs: steps (name to object), prs (list of links), "
                      "history (list of events), waiting (null, or on / what / since). "
                      "The user repairs it by hand, then runs taskflow trust.")
    return state


def with_missing_keys(state, task_dir):
    """An old or small state file can lack keys. The rest of the engine expects them all."""
    defaults = {"task": os.path.basename(task_dir), "steps": {}, "prs": [], "history": [], "waiting": None}
    return {**defaults, **state}


def newest_seal_file(state):
    return os.path.join(state_dir(), "tasks", re.sub(r"[^\w-]", "_", str(state["id"])) + ".seal")


def is_the_newest_state(state):
    """The engine remembers the seal of the last state it wrote for each task id.

    An older state file that comes back (git stash, git checkout, a backup) has a good seal, but not this one.
    The id is inside the state, so a renamed or moved task folder keeps its record.
    A state with no id (written by an older engine) or with no record on this computer is taken as the newest.
    """
    if "id" not in state or not os.path.exists(newest_seal_file(state)):
        return True
    with open(newest_seal_file(state)) as f:
        return f.read().strip() == state.get("seal")


def newest_folder_file(state):
    """Next to the newest seal: the task folder that wrote it."""
    return os.path.splitext(newest_seal_file(state))[0] + ".folder"


def is_a_copy_of_another_task_folder(task_dir, state):
    """Another folder holds a state with the same task id, and the engine wrote that one last."""
    if "id" not in state or not os.path.exists(newest_folder_file(state)):
        return False
    with open(newest_folder_file(state)) as f:
        folder = f.read().strip()
    if same_folder(folder, task_dir):
        return False
    try:
        return load_state_file(folder).get("id") == state["id"]
    except Problem:
        return False


def refuse_a_wrong_state(task_dir, state):
    """Raise a Problem that says what is wrong with the state file, and that only the user can accept it."""
    path = os.path.join(task_dir, STATE_FILE)
    if "seal" not in state:
        what = f"{path} has no seal. This taskflow did not write it (an older version, another computer, or a hand edit)"
    elif state["seal"] != seal_of(state):
        what = f"{path} was changed outside taskflow, or the seal key of this computer is new"
    elif not is_the_newest_state(state):
        what = (f"{path} is an older state of this task. A newer one was written after it (git or a backup brought "
                "the old file back). Putting the newer file back also works")
    else:
        return
    raise Problem(f"{what}. An agent cannot fix this. The user accepts the file as it is, in a terminal: "
                  f'taskflow --task "{task_dir}" trust --reason "<why>"')


def read_state(task_dir):
    """The state, only when it carries the engine's seal and is the newest one the engine wrote."""
    for _ in range(2):  # a writer may be between the state file and its newest-seal record for a moment
        state = load_state_file(task_dir)
        if state.get("seal") == seal_of(state) and is_the_newest_state(state):
            return with_missing_keys(state, task_dir)
        time.sleep(0.05)
    state = load_state_file(task_dir)
    refuse_a_wrong_state(task_dir, state)
    return with_missing_keys(state, task_dir)


def write_in_one_step(path, text):
    with open(path + ".tmp", "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def write_state(task_dir, state):
    """The seal is inside the file, so the state and its seal change in one step. Then the seal is remembered as the newest."""
    state.setdefault("id", os.urandom(8).hex())
    state["seal"] = seal_of(state)
    write_in_one_step(os.path.join(task_dir, STATE_FILE), json.dumps(state, indent=2) + "\n")
    os.makedirs(os.path.dirname(newest_seal_file(state)), exist_ok=True)
    write_in_one_step(newest_seal_file(state), state["seal"])
    write_in_one_step(newest_folder_file(state), os.path.realpath(task_dir))


@contextlib.contextmanager
def task_lock(task_dir):
    """Two sessions can work on one task. Only one changes the state at a time."""
    os.makedirs(os.path.join(state_dir(), "locks"), exist_ok=True)
    with open(os.path.join(state_dir(), "locks", path_id(task_dir) + ".lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def new_state(task_name, source):
    return {
        "id": os.urandom(8).hex(),
        "task": task_name,
        "source": source,
        "created": now(),
        "workflow_sha": workflow_sha(),
        "waiting": None,
        "prs": [],
        "steps": {},
        "history": [],
    }


def step_status(state, step_id):
    """done, skipped, or todo. A status the engine does not know counts as todo."""
    info = state["steps"].get(step_id)
    status = info.get("status") if isinstance(info, dict) else None
    return status if status in (DONE, SKIPPED) else OPEN


def current_step(state, workflow):
    for step in workflow["steps"]:
        if step_status(state, step["id"]) == OPEN:
            return step
    return None


def named_current_step(state, workflow, step_id, command):
    """The caller names the step it closes. So a second `done` cannot close the next step by mistake."""
    step = current_step(state, workflow)
    if step is None:
        raise Problem("All steps are done already.")
    if step_id != step["id"]:
        raise Problem(f'The current step is "{step["id"]}" ({step_label(workflow, step)}), not "{step_id}". '
                      f'Run: taskflow {command} {step["id"]} ...')
    return step


def record(task_dir, state, event, text, step_id=None):
    """Add the event to the history and to LOG.md."""
    state["history"].append({"at": now(), "event": event, "step": step_id, "note": text})
    with open(os.path.join(task_dir, LOG_FILE), "a") as f:
        f.write(f"\n- {now()[:16]} [workflow] {event}: {text}\n")


def note_gate_change(task_dir, state, workflow):
    """A change in the gates or the engine can make a gate weaker or stricter. So the change is written in the log.

    Closed steps that do not pass the gates of today are named at once. The last step would refuse them anyway.
    """
    if state.get("workflow_sha") == workflow_sha():
        return
    record(task_dir, state, "gates changed",
           f'a gate in workflow.json, a template, gates.py or taskflow.py changed: was {state.get("workflow_sha")}, now {workflow_sha()}')
    state["workflow_sha"] = workflow_sha()
    problems = audit_problems(task_dir, state, workflow, read_prs=False)
    if problems:
        record(task_dir, state, "closed steps to repair", "; ".join(problems)[:600])
        print("taskflow: the gates changed. These closed steps do not pass now, and the last step will ask for them:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)


def save(task_dir, state, workflow):
    write_state(task_dir, state)
    try:
        board.write_board(task_dir, state, workflow, current_step(state, workflow))
    except OSError as error:
        print(f"taskflow: the state is saved, but the progress page was not written: {error}", file=sys.stderr)


def needs_a_pr(step):
    return any(check["type"] == "prs" and check.get("min", 1) for check in step.get("gate", []))


def audit_problems(task_dir, state, workflow, read_prs=True):
    """Check every closed step again. A "done" mark with no proof behind it is found here.

    read_prs=False leaves the PR checks out: they ask GitHub, and that can fail for a reason that is not the task's.
    """
    problems = []
    for step in workflow["steps"]:
        status = step_status(state, step["id"])
        if status == SKIPPED and not step.get("can_skip"):
            problems.append(f'{step["id"]}: is marked skipped, but this step cannot be skipped')
        if status == DONE:
            gate = [check for check in step["gate"] if read_prs or check["type"] != "prs"]
            found = gates.checks_problems({**step, "gate": gate}, task_dir, state)
            problems += [f'{step["id"]}: {problem}' for problem in found]
            if found and needs_a_pr(step) and not state["prs"]:
                problems.append(f'{step["id"]}: the PR list is empty now. With a new PR: taskflow pr add <url>. '
                                f'With no PR at all: taskflow back {step["id"]} --reason "<why>", then taskflow skip {step["id"]} --reason "<why>". '
                                "The steps after it are open again then.")
    return problems


# ---------- new task folder ----------

def copy_template(relative, task_dir, state):
    """Copy one template into the task folder. A file that exists is never replaced."""
    target = os.path.join(task_dir, relative)
    if os.path.exists(target):
        return False
    with open(os.path.join(TEMPLATES_DIR, relative)) as f:
        text = f.read()
    for key, value in (("{task}", state["task"]), ("{date}", state["created"][:10]), ("{source}", state["source"])):
        text = text.replace(key, value)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w") as f:
        f.write(text)
    return True


def refuse_a_wrong_folder(task_dir, name, adopt):
    if os.path.exists(os.path.join(task_dir, STATE_FILE)):
        raise Problem(f'This task has a workflow already. Run: taskflow resume "{name}"')
    if os.path.exists(task_dir) and not os.path.isdir(task_dir):
        raise Problem(f"{task_dir} is a file, not a folder.")
    if os.path.isdir(task_dir) and os.listdir(task_dir) and not adopt:
        raise Problem(f'{task_dir} has files. To keep them and add the workflow, run: taskflow adopt "{name}"')
    if adopt and not os.path.isdir(task_dir):
        raise Problem(f"{task_dir} is not a folder. For a new task run: taskflow start")


def create_task(name, source, adopt):
    name, source = only_text(name), only_text(source)
    workflow, task_dir = load_workflow(), task_dir_from(name)
    refuse_a_wrong_folder(task_dir, name, adopt)
    refuse_to_leave_an_open_task(task_dir, workflow)
    os.makedirs(task_dir, exist_ok=True)
    state, made = new_state(os.path.basename(task_dir), source or "not given"), []
    with task_lock(task_dir):
        for path in template_files():
            if path not in LAZY_TEMPLATES and copy_template(path, task_dir, state):
                made.append(path)
        for folder in ("evidence/before", "evidence/after", "messages"):
            os.makedirs(os.path.join(task_dir, folder), exist_ok=True)
        record(task_dir, state, "adopt" if adopt else "start", f"source: {state['source']}")
        save(task_dir, state, workflow)
    print(f'Task "{state["task"]}" is ready: {task_dir}')
    print(f"New files: {', '.join(made) or 'none (all were there)'}")
    print(f"Progress page: {board.board_path(task_dir)}")
    if not bind_session(task_dir):
        print('No session id here, so no hook drives this task. Name it before each command: taskflow --task "<name>" <command>')
    print_step(current_step(state, workflow), workflow, task_dir)


# ---------- printing ----------

def print_step(step, workflow, task_dir):
    if step is None:
        print("All steps are done. The workflow is complete.")
        return
    print(f'\nNow: {step_label(workflow, step)}   [{step["id"]}]')
    print(f'Goal: {step["goal"]}')
    print("Do:")
    for line in step["do"]:
        print(f"  - {line}")
    print("Rules:")
    for line in step.get("rules", []):
        print(f"  - {line}")
    print("Gate (taskflow done checks it):")
    for check in step.get("gate", []):
        print(f"  - {gates.describe(check)}")
    if step.get("can_skip"):
        print(f'Skip only when: {step["skip_when"]}  ->  taskflow skip {step["id"]} --reason "<why>"')
    for name in sorted(LAZY_TEMPLATES):
        if name in json.dumps(step.get("gate", [])):
            print(f"Template: {os.path.join(TEMPLATES_DIR, name)}")
    print(f"Task folder: {task_dir}")
    print(f'When the gate passes: taskflow done {step["id"]} --note "<what I did and how I checked it>"')


def status_line(workflow, state, step):
    info = state["steps"].get(step["id"], {})
    status = step_status(state, step["id"])
    current = current_step(state, workflow)
    if current and current["id"] == step["id"]:
        mark, status = ">", "now"
    else:
        mark = {DONE: "x", SKIPPED: "-"}.get(status, " ")
    detail = info.get("note") or info.get("reason") or ""
    when = (info.get("done_at") or "")[:16]
    return f'[{mark}] {step_number(workflow, step["id"]):>2} {step["title"]:<34} {status:<8} {when} {detail}'.rstrip()


def print_status(task_dir, state, workflow):
    print(f'Task: {state["task"]}   ({task_dir})')
    waiting = state.get("waiting")
    if waiting:
        print(f'WAITING on {waiting["on"]} since {waiting["since"][:16]}: {waiting["what"]}')
    for step in workflow["steps"]:
        print(status_line(workflow, state, step))
    for url in state["prs"]:
        print(f"PR: {url}")


def one_line_status(task_dir, workflow):
    try:
        state = read_state(task_dir)
    except Problem as problem:
        first_sentence = str(problem).replace(os.path.join(task_dir, STATE_FILE), STATE_FILE).split(". ")[0]
        return f"cannot be read ({first_sentence})"
    step = current_step(state, workflow)
    waiting = f'  (waiting on {state["waiting"]["on"]})' if state.get("waiting") else ""
    return (step_label(workflow, step) if step else "complete") + waiting


def print_all_tasks(workflow):
    root = tasks_root()
    names = sorted(n for n in os.listdir(root) if os.path.exists(os.path.join(root, n, STATE_FILE))) if os.path.isdir(root) else []
    if not names:
        print(f"No task with a workflow in {root}.")
    for name in names:
        print(f"{name}: {one_line_status(os.path.join(root, name), workflow)}")


# ---------- commands ----------

def cmd_start(args):
    create_task(args.name, args.source, adopt=False)


def cmd_adopt(args):
    create_task(args.name, args.source, adopt=True)


def cmd_status(args):
    workflow = load_workflow()
    if args.all or not (args.task or bound_task_dir()):
        print_all_tasks(workflow)
        return
    task_dir = chosen_task_dir(args)
    print_status(task_dir, read_state(task_dir), workflow)


def cmd_next(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    state = read_state(task_dir)
    waiting = state.get("waiting")
    if waiting:
        print(f'WAITING on {waiting["on"]}: {waiting["what"]}  (when it is answered: taskflow resume)')
    print_step(current_step(state, workflow), workflow, task_dir)


def print_problems(title, problems):
    print(f"{title}: {'PASS' if not problems else 'NOT PASSED'}")
    for problem in problems:
        print(f"  - {problem}")
    if problems:
        sys.exit(1)


def cmd_check(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    state = read_state(task_dir)
    step = current_step(state, workflow)
    if step is None:
        print("All steps are done.")
        return
    print_problems(f"Gate of {step_label(workflow, step)}", gates.gate_problems(step, task_dir, state))


def cmd_audit(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    print_problems("Check of all closed steps", audit_problems(task_dir, read_state(task_dir), workflow))


def only_text(value):
    """The value as text that can be written to a file: a byte that is not text becomes "?"."""
    return (value or "").encode("utf-8", "replace").decode("utf-8")


def need_text(value, name, example):
    value = only_text(value)
    if len(" ".join(value.split())) < MIN_NOTE:
        raise Problem(f'{name} needs real text ({MIN_NOTE}+ characters). Example: {name} "{example}"')
    return " ".join(value.split())


def reports_as_they_are_now(workflow, task_dir, step_id):
    """A later gate can ask for a file 'made after this step'. So remember the hash of such files at this moment."""
    hashes = {}
    later_checks = [check for step in workflow["steps"] for check in step.get("gate", [])]
    for check in later_checks:
        if check.get("after_step") == step_id and gates.file_sha(os.path.join(task_dir, check["path"])):
            hashes[check["path"]] = gates.file_sha(os.path.join(task_dir, check["path"]))
    return hashes


def table_rows_now(step, task_dir):
    return {gates.table_key(check): gates.count_table_rows(check, task_dir)
            for check in step.get("gate", []) if check["type"] == "table"}


def refuse_an_open_gate(step, task_dir, state, workflow):
    problems = gates.gate_problems(step, task_dir, state)
    title = f"The gate of {step_label(workflow, step)} is not passed"
    is_last_step = [s["id"] for s in workflow["steps"] if step_status(state, s["id"]) == OPEN] == [step["id"]]
    if not problems and is_last_step:
        problems = audit_problems(task_dir, state, workflow)
        title = "The last check failed: a closed step does not pass its gate now"
    if problems:
        lines = "\n".join(f"  - {problem}" for problem in problems)
        raise Problem(f"{title}:\n{lines}\nFix these, then run taskflow done again.")


def cmd_done(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    note = need_text(args.note, "--note", "Read the thread and the RFC. Checked: 5 links opened.")
    with task_lock(task_dir):
        state = read_state(task_dir)
        step = named_current_step(state, workflow, args.step, "done")
        refuse_an_open_gate(step, task_dir, state, workflow)
        note_gate_change(task_dir, state, workflow)
        state["steps"][step["id"]] = {
            "status": DONE, "done_at": now(), "note": note,
            "seen": reports_as_they_are_now(workflow, task_dir, step["id"]),
            "table_rows": table_rows_now(step, task_dir),
        }
        state["waiting"] = None
        record(task_dir, state, "done", f"{step_label(workflow, step)}. {note}", step["id"])
        save(task_dir, state, workflow)
    print(f"Done: {step_label(workflow, step)}")
    next_step = current_step(state, workflow)
    print_step(next_step, workflow, task_dir)
    if next_step is None and same_folder(bound_task_dir(), task_dir):
        unbind_session()
        print("This session is free for a new task.")


def cmd_skip(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    reason = need_text(args.reason, "--reason", "No PR: the change is a local script outside a repo.")
    with task_lock(task_dir):
        state = read_state(task_dir)
        step = named_current_step(state, workflow, args.step, "skip")
        if not step.get("can_skip"):
            raise Problem(f'Step "{step["id"]}" cannot be skipped. Do it, or tell the user why it is blocked.')
        if state["prs"] and any(check["type"] == "prs" for check in step.get("gate", [])):
            raise Problem("This task has PRs recorded. The PR step cannot be skipped.")
        note_gate_change(task_dir, state, workflow)
        state["steps"][step["id"]] = {"status": SKIPPED, "done_at": now(), "reason": reason}
        state["waiting"] = None
        record(task_dir, state, "skip", f"{step_label(workflow, step)}. Reason: {reason}", step["id"])
        save(task_dir, state, workflow)
    print(f"Skipped: {step_label(workflow, step)}")
    print_step(current_step(state, workflow), workflow, task_dir)


def reopened(step, task_dir, is_the_target):
    """The step `back` names, and the later steps that show the result, must come with new work."""
    needs_new_work = is_the_target or step.get("new_work_after_back")
    return {"status": OPEN, "reopened_sha": gates.files_sha(step, task_dir) if needs_new_work else None}


def cmd_back(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    reason = need_text(args.reason, "--reason", "QA row C12 fails: the Save button sends the old flag.")
    steps = {step["id"]: step for step in workflow["steps"]}
    if args.step not in steps:
        raise Problem(f'No step "{args.step}". Steps: {", ".join(steps)}')
    with task_lock(task_dir):
        state = read_state(task_dir)
        if step_status(state, args.step) == OPEN:
            raise Problem(f'Step "{args.step}" is not done yet. Back goes to a step that was done or skipped.')
        ids = list(steps)
        for step_id in ids[ids.index(args.step):]:
            state["steps"][step_id] = reopened(steps[step_id], task_dir, step_id == args.step)
        note_gate_change(task_dir, state, workflow)
        state["waiting"] = None
        step = current_step(state, workflow)
        record(task_dir, state, "back", f"to {step_label(workflow, step)}. Reason: {reason}", step["id"])
        save(task_dir, state, workflow)
    if not read_session():
        bind_session(task_dir)
    print(f"Back at: {step_label(workflow, step)}. This step and the later ones are open again.")
    print_step(step, workflow, task_dir)


def cmd_wait(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    what = need_text(args.what, "--what", "Can I make a new test site in your account?")
    with task_lock(task_dir):
        state = read_state(task_dir)
        state["waiting"] = {"on": args.on, "what": what, "since": now()}
        record(task_dir, state, "wait", f"on {args.on}: {what}")
        save(task_dir, state, workflow)
    print(f"Waiting on {args.on}: {what}")
    print("The turn can end now. When it is answered: taskflow resume")


def task_dir_to_resume(args):
    if args.name:
        return task_dir_from(args.name)
    if getattr(args, "task", None):
        return task_dir_from(args.task)
    info = read_session()
    if not info or not info.get("task_dir"):
        raise Problem('No task for this session. Run: taskflow resume "<name>"')
    return info["task_dir"]


def cmd_resume(args):
    workflow, task_dir = load_workflow(), task_dir_to_resume(args)
    refuse_to_leave_an_open_task(task_dir, workflow)
    info = read_session() or {}
    was_paused = info.get("paused") if same_folder(info.get("task_dir"), task_dir) else None
    with task_lock(task_dir):
        state = read_state(task_dir)
        waiting = state.get("waiting")
        if waiting:
            record(task_dir, state, "resume", f'was waiting on {waiting["on"]}: {waiting["what"]}')
            print(f'This task was waiting on {waiting["on"]}: {waiting["what"]}')
            state["waiting"] = None
        if was_paused:
            record(task_dir, state, "resume", f'was paused: {was_paused["reason"]}')
        if waiting or was_paused:
            save(task_dir, state, workflow)
    bound = bind_session(task_dir)
    print(f'Task "{state["task"]}"{" is bound to this session" if bound else ""}.')
    print_step(current_step(state, workflow), workflow, task_dir)


def write_pause_in_the_task_log(task_dir, reason):
    """Best effort: a session must be able to leave a task even when its state cannot be read."""
    try:
        workflow = load_workflow()
        with task_lock(task_dir):
            state = read_state(task_dir)
            record(task_dir, state, "pause", f"this session stops driving the task. Reason: {reason}")
            save(task_dir, state, workflow)
    except (Problem, OSError) as problem:
        print(f"taskflow: paused, but the task log was not written: {problem}", file=sys.stderr)


def cmd_pause(args):
    reason = need_text(args.reason, "--reason", "The user moved this session to the login bug.")
    info = read_session()
    if info and info.get("task_dir") and not os.path.exists(os.path.join(info["task_dir"], STATE_FILE)):
        unbind_session()
        print(f'The task folder {info["task_dir"]} is gone. This session is free now.')
        return
    if not info or info.get("paused") or not info.get("task_dir"):
        raise Problem("This session drives no task now, so there is nothing to pause.")
    if getattr(args, "task", None) and not same_folder(task_dir_from(args.task), info["task_dir"]):
        raise Problem(f'This session drives the task in {info["task_dir"]}, not "{args.task}". pause works on the task of this session.')
    write_session({**info, "paused": {"reason": reason, "at": now()}})
    write_pause_in_the_task_log(info["task_dir"], reason)
    print(f'Task "{os.path.basename(info["task_dir"])}" is paused in this session. Its state is kept.')
    print("To continue: taskflow resume")


def run_in_a_terminal():
    """A person types in a terminal. An agent's shell, and a script it starts, have no terminal on stdin."""
    return sys.stdin.isatty()


def cmd_trust(args):
    """Only the user runs this (the hook denies it for agents): accept a state file that was changed outside taskflow."""
    if not run_in_a_terminal():
        raise Problem("taskflow trust is for the user. It runs only in the user's own terminal. Tell the user what happened.")
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    reason = need_text(args.reason, "--reason", "I restored the file from git after a wrong stash.")
    with task_lock(task_dir):
        state = with_missing_keys(load_state_file(task_dir), task_dir)
        if is_a_copy_of_another_task_folder(task_dir, state):
            state["id"] = os.urandom(8).hex()  # the copy becomes its own task, and no longer fights its original
        record(task_dir, state, "trust", f"the user accepted a state file that was changed outside taskflow. Reason: {reason}")
        save(task_dir, state, workflow)
    print(f'The state of "{state["task"]}" is accepted as it is now.')
    print_status(task_dir, state, workflow)


def reopen_the_pr_step(task_dir, state, workflow):
    """A PR added after the PR step was closed must still pass the PR gate. A free session takes the task again."""
    for step in workflow["steps"]:
        if needs_a_pr(step) and step_status(state, step["id"]) != OPEN:
            state["steps"][step["id"]] = {"status": OPEN}
            record(task_dir, state, "step opened again", f"{step_label(workflow, step)}: a PR was added after it was closed", step["id"])
            if not read_session():
                bind_session(task_dir)


def add_pr(task_dir, state, workflow, url):
    if url in state["prs"]:
        return
    error = gates.pr_read_error(url)
    if error:
        raise Problem(f"gh cannot read this PR ({error}). Check the link. Not added.")
    state["prs"].append(url)
    record(task_dir, state, "pr add", url)
    reopen_the_pr_step(task_dir, state, workflow)


def refuse_to_drop_my_open_pr(task_dir, url):
    """An agent cannot take its own open PR out of the list to get around the PR gate. The user can."""
    mine_and_open, error = gates.is_my_open_pr(url)
    by_the_user = f'If the link is wrong, the user removes it in a terminal: taskflow --task "{task_dir}" pr remove {url} --reason "<why>"'
    if mine_and_open is None:
        raise Problem(f"Could not read the PR ({error}). Not removed. {by_the_user}")
    if mine_and_open:
        raise Problem(f"This is your own open PR. Make it green, or close it on GitHub. {by_the_user}")


def remove_pr(task_dir, state, url, reason):
    if url not in state["prs"]:
        raise Problem("This PR is not recorded.")
    if not run_in_a_terminal():
        refuse_to_drop_my_open_pr(task_dir, url)
    state["prs"].remove(url)
    record(task_dir, state, "pr remove", f"{url}. Reason: {reason}")


def cmd_pr(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    with task_lock(task_dir):
        state = read_state(task_dir)
        if args.action == "list":
            print("\n".join(state["prs"]) or "No PR is recorded.")
            return
        link = PR_URL.match(args.url or "")
        if not link:
            raise Problem("Give the PR link: https://github.com/<owner>/<repo>/pull/<number>")
        if args.action == "add":
            add_pr(task_dir, state, workflow, link.group(1))
        if args.action == "remove":
            remove_pr(task_dir, state, link.group(1), need_text(args.reason, "--reason", "Wrong link: this PR belongs to another task."))
        save(task_dir, state, workflow)
    print("\n".join(state["prs"]) or "No PR is recorded.")


def cmd_board(args):
    workflow, task_dir = load_workflow(), chosen_task_dir(args)
    state = read_state(task_dir)
    print(board.write_board(task_dir, state, workflow, current_step(state, workflow)))


def build_parser():
    parser = argparse.ArgumentParser(prog="taskflow", description="Walk a task through fixed steps with gates.")
    parser.add_argument("--task", help="task name or folder (default: the task of this session)")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, function, help_text):
        sub = commands.add_parser(name, help=help_text)
        sub.set_defaults(function=function)
        return sub

    for name, function, text in (("start", cmd_start, "new task folder with the workflow"),
                                 ("adopt", cmd_adopt, "add the workflow to a task folder that exists")):
        sub = add(name, function, text)
        sub.add_argument("name")
        sub.add_argument("--source", default="", help="link or short text: where the task came from")
    add("status", cmd_status, "all steps and their state").add_argument("--all", action="store_true")
    add("next", cmd_next, "the current step: what to do and its gate")
    add("check", cmd_check, "run the gate of the current step, change nothing")
    add("audit", cmd_audit, "check the gates of all closed steps again, change nothing")
    sub = add("done", cmd_done, "close the named step if it is the current one and its gate passes")
    sub.add_argument("step")
    sub.add_argument("--note", default="")
    sub = add("skip", cmd_skip, "skip the named step (only steps that allow it)")
    sub.add_argument("step")
    sub.add_argument("--reason", default="")
    sub = add("back", cmd_back, "go back to an earlier step (a fail path)")
    sub.add_argument("step")
    sub.add_argument("--reason", default="")
    sub = add("wait", cmd_wait, "the task waits on the user or on something outside")
    sub.add_argument("--on", choices=("user", "external"), required=True)
    sub.add_argument("--what", default="")
    add("resume", cmd_resume, "continue a task in this session").add_argument("name", nargs="?")
    add("pause", cmd_pause, "this session stops driving its task").add_argument("--reason", default="")
    add("trust", cmd_trust, "user only: accept a state file changed outside taskflow").add_argument("--reason", default="")
    sub = add("pr", cmd_pr, "record the PRs of the task")
    sub.add_argument("action", choices=("add", "remove", "list"))
    sub.add_argument("url", nargs="?")
    sub.add_argument("--reason", default="")
    add("board", cmd_board, "rebuild the progress page")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.function(args)
    except Problem as problem:
        print(f"taskflow: {problem}", file=sys.stderr)
        sys.exit(1)
    except OSError as error:
        print(f"taskflow: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
