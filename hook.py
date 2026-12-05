#!/usr/bin/env python3
"""Claude Code hook for taskflow. It makes the workflow run without relying on the agent's memory.

- UserPromptSubmit: tell the agent which task and step this session is on, or what is wrong with its task.
  A "new task" message gets a start hint.
- Stop: block the end of the turn once, while the task has an open step and is not waiting, or cannot be read.
- PreToolUse: WORKFLOW.json (the state) is changed only by the taskflow command, and `taskflow trust` is for the user.

The PreToolUse check is a first wall, not a proof: it reads the shell line as text. The seal in the state file
and the last check at the close step are the proof (see taskflow.py).
"""
import glob
import json
import os
import re
import shlex
import sys
import time

ENGINE_DIR = os.path.dirname(os.path.realpath(__file__))
ENGINE_FILE = os.path.join(ENGINE_DIR, "taskflow.py")
sys.path.insert(0, ENGINE_DIR)
try:
    import taskflow
    ENGINE_ERROR = None
except Exception as error:  # a broken engine must not break every tool call; main() tells the agent instead
    taskflow, ENGINE_ERROR = None, error

STATE_FILE_NAME = "WORKFLOW.json"  # the hook's own copy: it must work when the engine cannot be imported
NEW_TASK = re.compile(r"\bnew tasks?\b|\btask workflow\b", re.IGNORECASE)
WORK_REQUEST = re.compile(r"^\W*https?://\S+(?![\s\S]*\?\s*$)|^\W*(please |pls |can you |could you |we need to |i want you to )?(fix"
                          r"|build|implement|add|create|migrate|review|deploy|investigate|refactor|support|debug|write|remove"
                          r"|delete|test)\b\s+\S", re.IGNORECASE)
NEW_TASK_HINT = ('This message may give a work task. If it does, the user wants it done end to end, with no work on '
                 'their side: use the task-workflow skill, run `taskflow start "<short task name>" --source "<link or '
                 'the user\'s words>"`, and do every step yourself until the workflow is complete. '
                 "If it is not a work task, ignore this line.")
KEEP_GOING = (" Run `taskflow next` for the step text. Work the steps in order: `taskflow done <step>` checks each "
              "gate. Keep going until the workflow is complete. Only `taskflow wait` lets the turn end before that.")
NOT_COMPLETE = (' The task is not complete. Continue: run `taskflow next` and do the step. If you need the user, or '
                'must wait for CI or another team, run `taskflow wait --on user --what "<what you need>"` (or '
                '`--on external`), then end the turn. If the user moved this session to other work, run '
                '`taskflow pause --reason "<why>"`.')
OTHER_TASK = ' If this message gives another task: first `taskflow pause --reason "<why>"`, then `taskflow start`.'
STATE_DENY = ("WORKFLOW.json is the workflow state. Change it only with the taskflow command (done, skip, back, "
              "wait, resume). To read it use cat, jq or `taskflow status`. If a gate is wrong for this task, tell the user.")
TRUST_DENY = ("Only the user runs `taskflow trust`. Tell the user in one or two sentences what happened to the state "
              "file, that only they can accept it, and the command (`taskflow --task \"<name>\" trust --reason \"<why>\"`).")
FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
HEREDOC_BODY = re.compile(r"(<<-?\s*(['\"]?)(\w+)\2[^\n]*)\n.*?\n[ \t]*\3[ \t]*(?=\n|$)", re.DOTALL)
ENV_PREFIX = re.compile(r"^\w+=")
INTERPRETER = re.compile(r"^(python[\d.]*|node|perl|ruby|php|bash|sh|zsh|dash)$")
# The flag that gives each interpreter its code on the command line. `bash -e` only means "stop on errors".
INLINE_CODE_FLAG = {
    "python": re.compile(r"^-[a-zA-Z]*c$"),
    "shell": re.compile(r"^-[a-zA-Z]*c$"),
    "node": re.compile(r"^(-[a-zA-Z]*[ep]|--eval|--print)$"),
    "perl": re.compile(r"^-[a-zA-Z]*[eE]$"),
    "ruby": re.compile(r"^-[a-zA-Z]*e$"),
    "php": re.compile(r"^-[a-zA-Z]*r$"),
}
TRUST_INSIDE = re.compile(r"""\btaskflow(?:\.py)?["']?\s+(?:--task(?:=|\s+)(?:"[^"]*"|'[^']*'|\S+)\s+)?trust\b""")
SHELL_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"}
WRAPPERS = {"env", "sudo", "nohup", "command", "exec", "nice"}
PERL_IN_PLACE_FLAG = re.compile(r"^-[^\WMmIeE]*i")  # -i, -pi, -pi.bak. Not -MList::Util and not -Ilib.
LAUNCHERS = {"script", "eval", "xargs", "parallel", "timeout", "setsid", "stdbuf", "watch", "tmux", "screen",
             "expect", "unbuffer", "su", "socat"}
READ_ONLY_COMMANDS = {
    "cat", "head", "tail", "less", "more", "jq", "grep", "egrep", "fgrep", "rg", "wc", "ls", "stat", "file", "diff",
    "cmp", "md5sum", "sha1sum", "sha256sum", "echo", "printf", "test", "[", "[[", "cd", "pwd", "du", "tree",
    "basename", "dirname", "realpath", "readlink", "true", "for", "done",
    "awk", "base64", "uniq", "cut", "tr", "nl", "column", "xxd", "od", "strings", "zip",
    "bat", "shasum", "date", "export", "read", "cksum", "b2sum", "sha224sum", "sha384sum", "sha512sum",
}
COMMANDS_THAT_WRITE_THE_LAST_PATH = {"cp", "ln", "install", "rsync"}
COMMANDS_THAT_REMOVE = {"rm", "rmdir", "shred"}
COMMANDS_THAT_DESTROY = COMMANDS_THAT_REMOVE | {"mv", "truncate", "dd"}
MAX_PARSED_LENGTH = 50_000  # a longer line takes the word reader more than the hook's 10 seconds
FIND_FLAGS_THAT_CHANGE = {"-delete", "-exec", "-execdir", "-ok"}
GIT_COMMANDS_THAT_CHANGE_FILES = {"checkout", "restore", "rm", "mv", "clean", "stash"}
GIT_FLAGS_WITH_A_VALUE = {"-C", "-c", "--git-dir", "--work-tree"}


def state_dir():
    return taskflow.state_dir() if taskflow else os.path.join(ENGINE_DIR, "state")


def log(message):
    try:
        os.makedirs(state_dir(), exist_ok=True)
        with open(os.path.join(state_dir(), "hook.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


# ---------- which task and step ----------

def describe_session(session):
    """(kind, text). kind: free, paused, problem, waiting or open."""
    info = taskflow.read_session(session)
    if not info:
        return "free", ""
    task_dir = info.get("task_dir") or ""
    name = os.path.basename(task_dir)
    if info.get("paused"):
        return "paused", f'Task "{name}" is paused in this session: {info["paused"]["reason"]} To continue it: `taskflow resume`.'
    if not os.path.exists(os.path.join(task_dir, STATE_FILE_NAME)):
        return "problem", (f'This session drives task "{name}", but {task_dir} has no {STATE_FILE_NAME} now. Tell the user. '
                           'If the folder moved: `taskflow pause --reason "<why>"`, then `taskflow resume "<its new full path>"`.')
    try:
        workflow, state = taskflow.load_workflow(), taskflow.read_state(task_dir)
    except taskflow.Problem as problem:
        return "problem", f"{problem} Tell the user."
    step = taskflow.current_step(state, workflow)
    if step is None:
        return "free", ""
    waiting = state.get("waiting")
    if waiting:
        return "waiting", (f'Task "{name}" waits on {waiting["on"]}: {waiting["what"]} '
                           "If this message answers it, run `taskflow resume`, then `taskflow next`.")
    return "open", f'Task "{name}" is on {taskflow.step_label(workflow, step)}.'


def user_prompt_submit(event):
    prompt = event.get("prompt") if isinstance(event.get("prompt"), str) else ""
    is_from_the_app = prompt.lstrip().startswith("<")  # <task-notification>, <system-reminder>: not the user's words
    gives_a_task = not is_from_the_app and bool(NEW_TASK.search(prompt))
    kind, text = describe_session(event.get("session_id") or "")
    if kind == "free":
        asks_for_work = not is_from_the_app and bool(WORK_REQUEST.search(prompt))
        return NEW_TASK_HINT if gives_a_task or asks_for_work else None
    if kind == "open":
        text += KEEP_GOING
    if gives_a_task and kind in ("open", "waiting"):
        text += OTHER_TASK
    if gives_a_task and kind == "paused":
        text += " " + NEW_TASK_HINT
    return text


def stop(event):
    """Block once per turn (stop_hook_active), so it cannot loop."""
    if event.get("stop_hook_active"):
        return None
    kind, text = describe_session(event.get("session_id") or "")
    if kind == "open":
        return text + NOT_COMPLETE
    return text if kind == "problem" else None


# ---------- read a shell line ----------

def shell_chars(text):
    """Each character of a shell line with a flag: True when it is text (inside quotes, or after a backslash).

    So the ; in "a;b" and the quote in \\" are text, and not shell syntax.
    Comments are left out. A backslash at the end of a line joins the two lines, as the shell does.
    """
    quote, after_backslash, in_comment, at_word_start = None, False, False, True
    for char in text:
        if in_comment and char != "\n":
            continue  # a comment runs to the end of its line
        in_comment = False
        if after_backslash:
            after_backslash = False
            if char != "\n":  # a backslash and a new line are both dropped: the two lines are one
                yield "\\", True
                yield char, True
                at_word_start = False
            continue
        if char == "\\" and quote != "'":
            after_backslash = True
            continue
        if char == "#" and at_word_start:
            in_comment = True
            continue
        opens_a_quote = quote is None and char in "'\""
        is_text = quote is not None or opens_a_quote
        if opens_a_quote:
            quote = char
        elif char == quote:
            quote = None
        at_word_start = not is_text and (char.isspace() or char in ";|&()`")
        yield char, is_text


def ends_a_part(char, current, next_char):
    """This character ends one simple command: ; | & a new line, a bracket or a backtick.

    Not inside [[ ... ]], and not when the & or | belongs to a redirect: 2>&1, &>file, >|file.
    """
    if char not in ";\n|&()`":
        return False
    inside_a_test = current.lstrip().startswith("[[") and "]]" not in current
    if inside_a_test and char in "&|":
        return False
    if char == "&":
        return not (current.rstrip().endswith(">") or next_char == ">")
    return not (char == "|" and current.endswith(">"))


def shell_pieces(command):
    """The command as a list of (kind, text, reads_a_pipe).

    kind is "part" (one simple command), "open" or "close" (a subshell). reads_a_pipe: the part comes after `|`.
    Heredoc text and comments are dropped.
    """
    chars = list(shell_chars(HEREDOC_BODY.sub(r"\1", command)))
    pieces, current, reads_a_pipe, index = [], "", False, 0
    while index < len(chars):
        char, is_text = chars[index]
        next_char = chars[index + 1][0] if index + 1 < len(chars) else ""
        if is_text or not ends_a_part(char, current, next_char):
            current += char
            index += 1
        else:
            pieces.append(("part", current, reads_a_pipe))
            if char in "()":
                pieces.append(("open" if char == "(" else "close", "", False))
            is_double = char in "|&" and next_char == char  # || and && are one sign
            current, reads_a_pipe = "", char == "|" and not is_double
            index += 2 if is_double else 1
    pieces.append(("part", current, reads_a_pipe))
    return [piece for piece in pieces if piece[0] != "part" or piece[1].strip()]


def shell_words(part):
    try:
        return shlex.split(part, comments=False, posix=True)
    except ValueError:
        return part.split()


def command_words(words):
    """The words from the command name on: no VAR=value, no shell keyword and no wrapper in front."""
    while words and (ENV_PREFIX.match(words[0]) or words[0] in SHELL_KEYWORDS or os.path.basename(words[0]) in WRAPPERS):
        words = words[1:]
    return words


def redirect_targets(part):
    """The files that > and >> write to, also in `f>file`, `>'a b'` and `>| file`. `2>&1` writes no file."""
    chars, targets = list(shell_chars(part)), []
    for index, (char, is_text) in enumerate(chars):
        arrow_starts_here = char == ">" and not is_text and (index == 0 or chars[index - 1] != (">", False))
        if not arrow_starts_here:
            continue
        after = "".join(c for c, _ in chars[index:]).lstrip(">|")
        copies_a_stream = re.match(r"&\d", after) is not None
        if not copies_a_stream:
            targets += shell_words(after.lstrip("&"))[:1]
    return targets


# ---------- which paths are the state ----------

def real_paths(word, cwd):
    """The real files a word stands for: a wildcard gives every match, a link gives its target."""
    if word.startswith("-"):
        word = word.split("=", 1)[1] if "=" in word else ""
    if word.startswith("of="):  # dd of=<file>
        word = word[3:]
    if not word:
        return []
    try:
        path = os.path.join(cwd, os.path.expanduser(word))
        matches = glob.glob(path) if any(char in word for char in "*?[") else [path]
        return [os.path.realpath(match) for match in matches]
    except (OSError, ValueError):  # a path we may not read, or a word that is no path at all
        return []


def is_state_path(word, cwd, loose=False):
    """The word names a state file, or points at the engine's state folder or into it.

    Strict (the default): the word itself must say so. `*` in a task folder and the bare word `state` do not count.
    Loose is for words that a command removes or writes over: a wildcard that matches such a file counts too,
    and so does a bare name like `state` or `seal.key` when that file exists.
    """
    if os.path.basename(word.rstrip("/")) == STATE_FILE_NAME:
        return True
    if not loose and any(char in word for char in "*?["):
        return False
    folder = os.path.realpath(state_dir())
    for path in real_paths(word, cwd):
        is_in_the_folder = path == folder or path.startswith(folder + os.sep)
        counts = "/" in word or (loose and (path == folder or os.path.lexists(path)))
        if os.path.basename(path) == STATE_FILE_NAME or (is_in_the_folder and counts):
            return True
    return False


def holds_the_state_folder(word, cwd):
    """Removing this path removes the engine's state folder with it."""
    folder = os.path.realpath(state_dir())
    return any(folder.startswith(path + os.sep) for path in real_paths(word, cwd))


def names_the_state(command):
    """The text of the command has the state file's name, or the path of the engine's state folder."""
    folder = os.path.realpath(state_dir())
    with_tilde = folder.replace(os.path.expanduser("~"), "~", 1)
    return STATE_FILE_NAME in command or folder in command or with_tilde in command


# ---------- what a command does ----------

def interpreter_family(name):
    if name.startswith("python"):
        return "python"
    return "shell" if name in ("bash", "sh", "zsh", "dash") else name


def first_plain_word(words):
    return next((word for word in words if not word.startswith("-")), "")


def has_inline_code(name, rest, reads_a_pipe):
    """The code comes with the command: a code flag (-c, -e), a heredoc, or a pipe with no file to run."""
    reads_stdin = "-" in rest or any(word.startswith("<<") for word in rest) or (reads_a_pipe and not first_plain_word(rest))
    return reads_stdin or any(INLINE_CODE_FLAG[interpreter_family(name)].match(word) for word in rest)


def taskflow_arguments(name, rest, cwd):
    """The arguments of a taskflow call: `taskflow ...` or `python3 <the real taskflow.py> ...`. None for other commands."""
    if name == "taskflow":
        return rest
    script = first_plain_word(rest)
    is_python = bool(INTERPRETER.fullmatch(name)) and interpreter_family(name) == "python"
    if not is_python or not script or has_inline_code(name, rest, False):
        return None
    is_the_engine = os.path.realpath(os.path.join(cwd, os.path.expanduser(script))) == ENGINE_FILE
    return rest[rest.index(script) + 1:] if is_the_engine else None


def taskflow_subcommand(arguments):
    words = list(arguments)
    while words and words[0].startswith("-"):
        words = words[2:] if words[0] == "--task" else words[1:]
    return words[0] if words else ""


def asks_for_trust(name, rest, part, cwd):
    arguments = taskflow_arguments(name, rest, cwd)
    if arguments is not None:
        return taskflow_subcommand(arguments) == "trust"
    starts_another_command = name in LAUNCHERS or bool(INTERPRETER.fullmatch(name))
    return starts_another_command and bool(TRUST_INSIDE.search(part))


def is_engine_command(name, rest, cwd):
    """taskflow itself, or its unit tests: they are allowed to work with the state."""
    runs_the_tests = bool(INTERPRETER.fullmatch(name)) and rest[:2] == ["-m", "unittest"]
    return taskflow_arguments(name, rest, cwd) is not None or runs_the_tests


def git_subcommand(rest):
    index = 0
    while index < len(rest) and rest[index].startswith("-"):
        index += 2 if rest[index] in GIT_FLAGS_WITH_A_VALUE else 1
    return (rest[index] if index < len(rest) else ""), rest[index + 1:]


def git_changes_files(rest):
    sub, args = git_subcommand(rest)
    only_unstages = sub == "restore" and "--staged" in args and not {"--worktree", "-W"} & set(args)
    only_untracks = sub == "rm" and "--cached" in args
    return sub in GIT_COMMANDS_THAT_CHANGE_FILES and not only_unstages and not only_untracks


def is_in_place_flag(word):
    return word.startswith("--in-place") or bool(re.match(r"^-[a-zA-Z]*i", word))


def writes_into(last, cwd):
    """cp, ln, install and rsync write their last path. A state file copied into a folder under the tasks root
    makes a state there. A copy to any other folder is only a backup."""
    if is_state_path(last, cwd):
        return True
    path = os.path.realpath(os.path.join(cwd, os.path.expanduser(last)))
    root = os.path.realpath(taskflow.tasks_root()) if taskflow else ""
    is_a_folder = last.endswith("/") or os.path.isdir(path)
    return is_a_folder and bool(root) and (path == root or path.startswith(root + os.sep))


def tar_only_reads(rest):
    """tar c... makes an archive and tar t... lists one. tar x... unpacks, and can write over files."""
    mode = rest[0] if rest else ""
    return "x" not in mode and ("c" in mode or "t" in mode)


def path_words(name, rest):
    """The words that can be files: not the value of --exclude, and not the script of sed."""
    words, is_a_value = [], False
    for word in rest:
        if not is_a_value and not word.startswith("--exclude"):
            words.append(word)
        is_a_value = word in ("--exclude", "--exclude-from")
    script = first_plain_word(words) if name == "sed" and not {"-e", "-f"} & set(rest) else ""
    return [word for word in words if word != script] if script else words


def only_reads(name, rest, cwd):
    """This command, with a state path among its words, only reads it."""
    if name == "sed":
        return not any(is_in_place_flag(word) for word in rest)
    if name == "sort":
        return not any(word == "-o" or word.startswith("--output") for word in rest)
    if name == "awk":
        return not {"inplace", "-iinplace", "--include=inplace"} & set(rest)  # awk -i inplace writes the file
    if name == "zip":
        return not zip_moves_its_files(rest)
    if name.startswith("python"):
        return rest[:2] == ["-m", "json.tool"] and len([word for word in rest if not word.startswith("-")]) == 2
    if name == "find":
        return not FIND_FLAGS_THAT_CHANGE & set(rest)
    if name == "git":
        return not git_changes_files(rest)
    if name == "tar":
        return tar_only_reads(rest)
    if name in COMMANDS_THAT_WRITE_THE_LAST_PATH:
        return not writes_into(rest[-1], cwd)
    return name in READ_ONLY_COMMANDS


def zip_moves_its_files(rest):
    return any(word == "--move" or re.match(r"^-\w*m", word) for word in rest)


def changes_the_files_it_gets(name, rest):
    """rm, mv and the like, and also sed -i, perl -i and zip -m. For these, a wildcard counts as each file it matches."""
    if name == "sed":
        return any(is_in_place_flag(word) for word in rest)
    if name == "perl":
        return any(PERL_IN_PLACE_FLAG.match(word) for word in rest)
    if name == "zip":
        return zip_moves_its_files(rest)
    return name in COMMANDS_THAT_DESTROY


def removes_the_state_folder(name, rest, cwd):
    """rm of a folder above the state folder, or mv of such a folder to another place."""
    paths = [word for word in rest if not word.startswith("-")]
    gone = paths if name in COMMANDS_THAT_REMOVE else paths[:-1] if name == "mv" else []
    return any(holds_the_state_folder(word, cwd) for word in gone)


def runs_code_we_cannot_read(name, rest, reads_a_pipe):
    """Code from -c, a heredoc or a pipe, and xargs: the command line does not show which files they write."""
    return name in ("xargs", "parallel") or (bool(INTERPRETER.fullmatch(name)) and has_inline_code(name, rest, reads_a_pipe))


def writes_the_state(words, cwd, whole_command, reads_a_pipe):
    if not words:
        return False
    name, rest = os.path.basename(words[0]), words[1:]
    if removes_the_state_folder(name, rest, cwd):
        return True
    if runs_code_we_cannot_read(name, rest, reads_a_pipe) and names_the_state(whole_command):
        return True
    loose = changes_the_files_it_gets(name, rest)
    names_a_state_path = any(is_state_path(word, cwd, loose) for word in path_words(name, rest))
    return names_a_state_path and not only_reads(name, rest, cwd)


def part_problem(part, cwd, whole_command, reads_a_pipe):
    """Why this one simple command is denied. None when it is fine."""
    if any(is_state_path(target, cwd, loose=True) for target in redirect_targets(part)):
        return STATE_DENY
    words = command_words(shell_words(part))
    name, rest = (os.path.basename(words[0]), words[1:]) if words else ("", [])
    if asks_for_trust(name, rest, part, cwd):
        return TRUST_DENY
    if is_engine_command(name, rest, cwd):
        return None
    return STATE_DENY if writes_the_state(words, cwd, whole_command, reads_a_pipe) else None


def folder_after(part, cwd):
    """Follow `cd <folder>` and `pushd <folder>`, so later paths are read from the right place."""
    words = command_words(shell_words(part))
    if len(words) > 1 and words[0] in ("cd", "pushd") and "$" not in words[1]:
        return os.path.join(cwd, os.path.expanduser(words[1]))
    return cwd


def bash_problem(command, cwd):
    if len(command) > MAX_PARSED_LENGTH and not names_the_state(command) and "taskflow" not in command:
        return None  # a very long line that names no state file: mostly one big block of data
    folders_outside = []  # a `cd` inside ( ... ) ends at the closing bracket
    for kind, part, reads_a_pipe in shell_pieces(command):
        if kind == "open":
            folders_outside.append(cwd)
        elif kind == "close":
            cwd = folders_outside.pop() if folders_outside else cwd
        else:
            problem = part_problem(part, cwd, command, reads_a_pipe)
            if problem:
                return problem
            cwd = folder_after(part, cwd)
    return None


def pre_tool_use(event):
    tool_name = event.get("tool_name") if isinstance(event.get("tool_name"), str) else ""
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    cwd = event.get("cwd") or os.getcwd()
    if tool_name in FILE_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        return STATE_DENY if path and is_state_path(path, cwd) else None
    if tool_name == "Bash":
        return bash_problem(tool_input.get("command") or "", cwd)
    return None


# ---------- hook entry ----------

def answer(event):
    """The JSON this hook prints for the event. None when it has nothing to say."""
    name = event.get("hook_event_name")
    if name == "UserPromptSubmit":
        context = user_prompt_submit(event)
        return context and {"hookSpecificOutput": {"hookEventName": name, "additionalContext": f"[taskflow] {context}"}}
    if name == "Stop":
        reason = stop(event)
        return reason and {"decision": "block", "reason": f"[taskflow] {reason}"}
    if name == "PreToolUse":
        reason = pre_tool_use(event)
        return reason and {"hookSpecificOutput": {
            "hookEventName": name, "permissionDecision": "deny", "permissionDecisionReason": f"[taskflow] {reason}"}}
    return None


def broken_engine_answer(event):
    """The engine cannot be loaded. Say it on each user message instead of failing in silence."""
    if event.get("hook_event_name") != "UserPromptSubmit":
        return None
    text = (f"[taskflow] The taskflow engine in {ENGINE_DIR} is broken ({type(ENGINE_ERROR).__name__}: {ENGINE_ERROR}). "
            "No workflow is driven now. Tell the user, and fix the engine before you go on with a task.")
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}


def main():
    event = json.load(sys.stdin)
    result = answer(event) if taskflow else broken_engine_answer(event)
    if result:
        log(f'{event.get("hook_event_name")} session={event.get("session_id")}: {json.dumps(result)[:200]}')
        print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # a broken hook must never break a tool call or trap a session
        log(f"ERROR {type(error).__name__}: {error}")
    sys.exit(0)
