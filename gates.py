"""Gate checks. Each check reads the task files and returns a list of problems. An empty list is a pass.

A gate checks that the proof exists and has the right shape. It cannot check that the proof is true.
"""
import hashlib
import json
import os
import re
import subprocess

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "templates")
PLACEHOLDER = "(fill)"
MIN_PROOF_CELL = 8  # a cell that holds a reason, an answer or a proof
MAX_PROBLEMS = 10
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
AFTER_HEADING_NAME = re.compile(r"\s*[(:,—–-]")
TABLE_SEPARATOR = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*$")
NONE_LINE = re.compile(r"(?im)^\s*(?:[-*+]\s+)?\**none\b\**[^\n]{10,}")
ROLES_LINE = re.compile(r"(?im)^\s*\**roles\**\s*:\s*(.+)$")
GREEN_BUCKETS = ("pass", "skipping")
INLINE_CODE = re.compile(r"`+[^`]*`+")
QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”')
# The same patterns as the guard's check_work_handed_to_user (user, 2026-11-23: the user gives the task and
# does nothing else). test_taskflow.py checks that the two copies stay the same.
GIVES_THE_USER_A_STEP = [
    r"\b(you need to|you have to|you must|you should|you'll need to|you'll want to|i need you to|could you|can you"
    r"|please,?|for you to|up to you to|next step for you:?)(\s+manually)?\s+(run|rerun|re-run|launch"
    r"|delete|remove|install|type|paste|execute|open a terminal|restart|reload|fill)(?![\w-])",
    r"\b(run|type|paste|execute)\b[^.?!\n]{0,40}\bin your (own )?(terminal|shell)\b",
    r"(^|:)\W*(just |go ahead and )?(run|rerun|launch|paste|execute|type|restart|reload|install)\s+(\S+\.(py|sh|js|ts)\b"
    r"|(rm|python3?|npm|yarn|git|taskflow|claude)\b|the (app|page|script|command)\b|this\b|these\b|it\b|once\b)",
    r"(^|:)\W*(delete|remove)\s+(?=[~/])|^\W*(commands?|run):(?!\s*(none\b|\d))",
    r"\b(to finish|then),? (run|execute|delete|type)\b|\bopen a terminal\b|\bneeds? a person\b|\byou need to do\b"
    r"|\b(could you|can you|please,?|you need to|you have to|you must)\s+open\b",
]
WORK_FOR_THE_USER = re.compile("|".join(GIVES_THE_USER_A_STEP), re.I)
ONLY_THE_USER_CAN = re.compile(  # the thing after the step verb: only the user may type a password or install an extension
    r"^\s*(in |into )?(the |your |a |an )?([\w.-]+ ){0,2}(password|passphrase|2fa code|one-time code|extension"
    r"|log ?in|sign ?in|claude)\b(?! script)"
    r"|^\s*/[a-z]", re.I)
NO_WORK_OR_MY_WORK = re.compile(
    r"\b(nothing|none|no (command|step|work)|n[o']t need|not needed|only (the user|you) can|approve)\b|\[you\]"
    r"|^\W*(i|i'll|i'm)\b(?!.*\byou\b)|^\W*(should|can|shall|may) i\b|^\W*(ok to|do you want me to)\b"
    r"|^(?!.*\b(you|please)\b).*\?\s*$|\b(blocked by|the (guard|hook) (denies|blocks|stops))\b", re.I)
ONLY_YOU_CAN = re.compile(r"\bonly (the user|you) can\b", re.I)  # said once, it covers the whole field


def gives_the_user_a_step(clause):
    """The step this sentence gives the user, or None. Not a step for the user: a password or an extension (only the
    user may), "nothing to do", my own work, my own question, a step that only the user can do or that a guard blocks."""
    match = WORK_FOR_THE_USER.search(clause)
    if not match or NO_WORK_OR_MY_WORK.search(clause) or ONLY_THE_USER_CAN.search(clause[match.end():]):
        return None
    return match.group(0).strip(" :")


# ---------- reading markdown ----------

def read_task_file(task_dir, name):
    path = os.path.join(task_dir, name)
    if not os.path.isfile(path):
        return None
    with open(path, errors="replace") as f:
        return f.read()


def without_code_blocks(text):
    """Lines inside ``` fences are examples, not content."""
    kept, in_code = [], False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
        elif not in_code:
            kept.append(line)
    return "\n".join(kept)


def heading_name(text):
    """'**2. Impact**' is 'impact'."""
    name = text.replace("*", "").replace("`", "").strip()
    return re.sub(r"^\d+[.)]\s*", "", name).lower()


def heading_matches(text, wanted, exact):
    """Exact: the same name. Not exact: also the name and then a bracket, colon, comma or dash."""
    name, wanted = heading_name(text), wanted.lower()
    if name == wanted:
        return True
    return not exact and name.startswith(wanted) and AFTER_HEADING_NAME.match(name[len(wanted):]) is not None


def lines_outside_code(lines):
    """The indexes of the lines that are not inside a ``` block. A heading in a code block is only an example."""
    outside, in_code = set(), False
    for index, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_code = not in_code
        elif not in_code:
            outside.add(index)
    return outside


def heading_line(lines, wanted, exact):
    """The index of the heading with this name. With several, the one nearest to the top level wins, then the first."""
    found = []
    for index in sorted(lines_outside_code(lines)):
        match = HEADING.match(lines[index])
        if match and len(match.group(1)) >= 2 and heading_matches(match.group(2), wanted, exact):
            found.append((len(match.group(1)), index))
    return min(found)[1] if found else None


def section_body(text, heading):
    """The text under the heading, up to the next heading of the same or a higher level. None when missing.

    A heading with the exact name wins over a longer one like 'Result: code search'.
    """
    lines = text.splitlines()
    start = heading_line(lines, heading, exact=True)
    if start is None:
        start = heading_line(lines, heading, exact=False)
    if start is None:
        return None
    level, body, outside = len(HEADING.match(lines[start]).group(1)), [], lines_outside_code(lines)
    for index in range(start + 1, len(lines)):
        match = HEADING.match(lines[index]) if index in outside else None
        if match and len(match.group(1)) <= level:
            break
        body.append(lines[index])
    return "\n".join(body)


def template_lines(file_name):
    """The help lines of the template. They are not the agent's own text."""
    path = os.path.join(TEMPLATES_DIR, file_name)
    if not os.path.isfile(path):
        return set()
    with open(path) as f:
        return {line.replace(PLACEHOLDER, "").strip() for line in f} - {""}


def own_text(body, file_name):
    """The body as one line, without the help lines that came with the template."""
    help_lines = template_lines(file_name)
    kept = [line for line in body.splitlines() if line.strip() not in help_lines]
    return " ".join(" ".join(kept).split())


def table_cells(line):
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|") and not inner.endswith("\\|"):
        inner = inner[:-1]
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", inner)]


def parse_tables(text):
    """(tables, loose). A table is (header cells, rows). loose counts | lines that are in no table with a |---| line."""
    lines, found, loose, i = text.splitlines(), [], 0, 0
    while i < len(lines):
        is_row = lines[i].strip().startswith("|")
        if is_row and i + 1 < len(lines) and TABLE_SEPARATOR.match(lines[i + 1]):
            rows, j = [], i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append(table_cells(lines[j]))
                j += 1
            found.append((table_cells(lines[i]), [row for row in rows if any(row)]))
            i = j
        else:
            loose += is_row
            i += 1
    return found, loose


def clean_cell(cell):
    """Lower case, without bold marks, code marks, and an emoji at the start or the end."""
    value = cell.replace("*", "").replace("`", "").strip().lower()
    value = re.sub(r"[^\w\x00-\x7F]+$", "", value).strip()  # an emoji at the end, but not a "?" or a ")"
    return re.sub(r"^[^\w(]+", "", value)


def cell_status(cell, allowed):
    """The allowed value in the cell: the word alone, or the word and a note in brackets, like 'done (Nov 22)'."""
    value = clean_cell(cell)
    for word in sorted(allowed, key=len, reverse=True):
        if value == word or value.startswith(word + " ("):
            return word
    return None


def has_text(cell):
    """The cell is not blank and is not the template placeholder. '0' and 'none' are values."""
    return bool(cell.strip()) and PLACEHOLDER not in cell


def has_proof(cell):
    """A reason, an answer or a proof needs some words: 'hmm' and 'n/a' are too short."""
    return len(clean_cell(cell)) >= MIN_PROOF_CELL and PLACEHOLDER not in cell


def column_index(header, name):
    """The first column whose header starts with the name: "Notes" is the "Note" column."""
    for index, cell in enumerate(header):
        if clean_cell(cell).startswith(name.lower()):
            return index
    return None


def cell_at(row, index):
    return row[index] if index is not None and index < len(row) else ""


def short_list(problems):
    """A long list of the same kind of problem hides the first ones."""
    if len(problems) <= MAX_PROBLEMS:
        return problems
    return problems[:MAX_PROBLEMS] + [f"... and {len(problems) - MAX_PROBLEMS} more"]


def loose_rows_problem(label, loose):
    return [f"{label}: {loose} table lines are not in a table. A table needs a |---| line under its header, and no empty line inside."]


# ---------- section ----------

def find_section(check, task_dir):
    """(body, label, problems). The body is None when there is a problem."""
    label = f'{check["file"]} > "{check["heading"]}"'
    text = read_task_file(task_dir, check["file"])
    if text is None:
        return None, label, [f'{check["file"]} is missing']
    body = section_body(text, check["heading"])
    if body is None:
        return None, label, [f'{label}: no "## {check["heading"]}" heading']
    if PLACEHOLDER in body:
        return None, label, [f"{label}: still has {PLACEHOLDER}"]
    return body, label, []


def check_section(check, task_dir, state):
    body, label, problems = find_section(check, task_dir)
    if body is None:
        return problems
    text, wanted = own_text(body, check["file"]), check.get("min_chars", 1)
    if len(text) < wanted:
        return [f"{label}: too short ({len(text)} characters of your own text, needs {wanted})"]
    words = check.get("must_contain_any")
    if words and not any(word in text.lower() for word in words):
        return [f"{label}: say how each fact was checked (use one of: {', '.join(words)})"]
    missing = [word for word in check.get("must_contain_all", []) if not re.search(rf"\b{re.escape(word)}\b", text.lower())]
    if missing:
        return [f"{label}: must name {', '.join(missing)} (a fixed row was deleted or renamed)"]
    step = check.get("no_work_for_the_user") and work_for_the_user(body)
    if step:
        return [f'{label}: "{step}" gives the user a step. The user gives the task and does nothing else: do it '
                "yourself, or ask one question for a decision, an OK or a login."]
    return []


def work_for_the_user(body):
    """The first text in the section that gives the user a command or a step to do. Empty when there is none."""
    if re.search(r"^\s*(```|~~~)", body, re.M):
        return "a code block"
    if ONLY_YOU_CAN.search(body):
        return ""
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+|,\s+and\s+", QUOTED.sub("", INLINE_CODE.sub("", body))):
        step = gives_the_user_a_step(sentence)
        if step:
            return step
    return ""


# ---------- table ----------

def key_column(check):
    """The column that tells which tables of the section the check is about."""
    return check.get("column") or check["filled"][0]


def table_key(check):
    return f'{check["file"]} > {check["heading"]}'


def rows_with_column(tables, name):
    """Every row of every table that has the column, each with its header."""
    return [(header, row) for header, rows in tables if column_index(header, name) is not None for row in rows]


def count_table_rows(check, task_dir):
    text = read_task_file(task_dir, check["file"])
    body = section_body(text, check["heading"]) if text else None
    return len(rows_with_column(parse_tables(without_code_blocks(body))[0], key_column(check))) if body else 0


def rows_when_step_closed(check, state):
    """How many rows this table had when an earlier step was closed. Rows must not be deleted after that."""
    earlier = state.get("steps", {}).get(check.get("rows_at_least_step"), {})
    return earlier.get("table_rows", {}).get(table_key(check), 0)


def row_count_problems(check, body, tables, rows, label, state):
    """Problems with the table as a whole: no such column, no rows, fewer rows than before."""
    if not rows and any(table_rows for _, table_rows in tables):
        return [f'{label}: no table has a "{key_column(check)}" column']
    for header, _ in rows:
        missing = [name for name in check.get("filled", []) if column_index(header, name) is None]
        if missing:
            columns = " | ".join(header)
            return [f'{label}: the table with the columns "{columns}" has no column that starts with "{missing[0]}"']
    if not rows and check.get("allow_empty") and NONE_LINE.search(body):
        return []
    if not rows:
        hint = ' Add rows, or write a line "None, because ...".' if check.get("allow_empty") else ""
        return [f"{label}: the table has no rows.{hint}"]
    wanted = max(check.get("min_rows", 0), rows_when_step_closed(check, state))
    if len(rows) < wanted:
        return [f"{label}: {len(rows)} rows, needs {wanted}. Do not delete a row: set its status and add a note."]
    return []


def row_problems(check, header, row, number, label):
    problems = [f'{label} row {number}: "{name}" is empty' for name in check.get("filled", [])
                if not has_text(cell_at(row, column_index(header, name)))]
    if "column" not in check:
        return problems
    cell = cell_at(row, column_index(header, check["column"]))
    status = cell_status(cell, check["allowed"])
    if status is None:
        return [f'{label} row {number}: {check["column"]} is "{cell}". Allowed: {" / ".join(check["allowed"])}']
    return problems + [f'{label} row {number}: status "{status}" needs "{name}" ({MIN_PROOF_CELL}+ characters)'
                       for name in check.get("needs", {}).get(status, [])
                       if not has_proof(cell_at(row, column_index(header, name)))]


def check_table(check, task_dir, state):
    body, label, problems = find_section(check, task_dir)
    if body is None:
        return problems
    body = without_code_blocks(body)
    tables, loose = parse_tables(body)
    if loose:
        return loose_rows_problem(label, loose)
    rows = rows_with_column(tables, key_column(check))
    problems = row_count_problems(check, body, tables, rows, label, state)
    if problems:
        return problems
    for number, (header, row) in enumerate(rows, 1):
        problems += row_problems(check, header, row, number, label)
    return short_list(problems)


# ---------- files ----------

def files_with_content(folder):
    paths = []
    for root, _, names in os.walk(folder):
        paths += [os.path.join(root, name) for name in names]
    return sorted(path for path in paths if os.path.isfile(path) and os.path.getsize(path) > 0)


def check_files(check, task_dir, state):
    count, wanted = len(files_with_content(os.path.join(task_dir, check["dir"]))), check.get("min", 1)
    return [] if count >= wanted else [f'{check["dir"]}/ has {count} files with content, needs {wanted}']


def file_sha(path):
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def check_file(check, task_dir, state):
    path = os.path.join(task_dir, check["path"])
    if not os.path.isfile(path):
        return [f'{check["path"]} is missing']
    size, wanted = os.path.getsize(path), check.get("min_bytes", 1)
    if size < wanted:
        return [f'{check["path"]} is too small ({size} bytes, needs {wanted})']
    earlier = check.get("after_step")
    seen = state.get("steps", {}).get(earlier, {}).get("seen", {}).get(check["path"]) if earlier else None
    if seen and seen == file_sha(path):
        return [f'{check["path"]} is the same file as when step "{earlier}" was closed. Make it again on the new result: '
                "a report that was written before the result was final cannot check it."]
    return []


def check_no_placeholder(check, task_dir, state):
    """A file that came from a template has no (fill) left in it, in any section. The word inside `backticks` does not count."""
    problems = []
    for name in check["files"]:
        lines = (read_task_file(task_dir, name) or "").splitlines()
        found = [str(number) for number, line in enumerate(lines, 1) if PLACEHOLDER in INLINE_CODE.sub("", line)]
        if found:
            more = f" and {len(found) - 5} more" if len(found) > 5 else ""
            problems.append(f'{name}: still has {PLACEHOLDER} at line {", ".join(found[:5])}{more}. '
                            "In a section that no gate reads, the word in `backticks` is fine.")
    return problems


# ---------- QA matrix ----------

def declared_roles(text):
    """The role names from the line 'Roles: O, FD'. The file says itself which columns are roles."""
    match = ROLES_LINE.search(text)
    return [clean_cell(name) for name in match.group(1).split(",") if clean_cell(name)] if match else []


def role_cell_problems(check, tables, roles):
    """(problems, roles that have a column, number of rows) for the cells in the role columns."""
    problems, found_roles, row_number = [], set(), 0
    for header, rows in tables:
        columns = [index for index, cell in enumerate(header) if clean_cell(cell) in roles]
        found_roles |= {clean_cell(header[index]) for index in columns}
        for row in rows if columns else []:
            row_number += 1
            problems += [f'{check["file"]} row {row_number}, column {header[index]}: "{cell_at(row, index)}". '
                         f'Allowed: {" / ".join(check["allowed"])}'
                         for index in columns if cell_status(cell_at(row, index), check["allowed"]) is None]
    return problems, found_roles, row_number


def check_matrix(check, task_dir, state):
    """Every cell in a role column has an allowed value. The role columns are named in a 'Roles:' line."""
    text = read_task_file(task_dir, check["file"])
    if text is None:
        return [f'{check["file"]} is missing']
    if PLACEHOLDER in text:
        return [f'{check["file"]}: still has {PLACEHOLDER}']
    text = without_code_blocks(text)
    roles = declared_roles(text)
    if not roles:
        return [f'{check["file"]}: add a line like "Roles: O, FD". It names the table columns that are roles.']
    tables, loose = parse_tables(text)
    if loose:
        return loose_rows_problem(check["file"], loose)
    problems, found_roles, row_number = role_cell_problems(check, tables, roles)
    missing = [role for role in roles if role not in found_roles]
    if missing:
        return [f'{check["file"]}: no table column for the role: {", ".join(missing)}']
    if row_number < check.get("min_rows", 1):
        return [f'{check["file"]}: the role table has no rows']
    return short_list(problems)


# ---------- what a step's gate reads (to see if a reopened step really changed) ----------

def gate_files(step, task_dir):
    paths = []
    for check in step.get("gate", []):
        if "dir" in check:
            paths += files_with_content(os.path.join(task_dir, check["dir"]))
        name = check.get("file") or check.get("path")
        if name:
            paths.append(os.path.join(task_dir, name))
    return sorted(set(paths))


def files_sha(step, task_dir):
    """One id for the content of all files the gate reads. None when the gate reads no file."""
    paths = gate_files(step, task_dir)
    if not paths:
        return None
    digest = hashlib.sha256()
    for path in paths:
        digest.update(f"{os.path.relpath(path, task_dir)}={file_sha(path)};".encode())
    return digest.hexdigest()


def reopened_problem(step, task_dir, state):
    """A step that `back` opened again for new work must show it: its files must differ from then."""
    then = state.get("steps", {}).get(step["id"], {}).get("reopened_sha")
    if not then or then != files_sha(step, task_dir):
        return []
    names = ", ".join(os.path.relpath(path, task_dir) for path in gate_files(step, task_dir)[:5])
    return [f'This step was opened again by "back", and its files are the same as then ({names}). '
            "Do the work again and write the new result. When the result is truly the same, add a dated line that says so."]


# ---------- pull requests ----------

def run_gh(args):
    try:
        result = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return "", str(error)
    return result.stdout, result.stderr


def gh_json(args):
    """(data, error text). A gh failure gives (None, why): not checked is never a pass."""
    out, err = run_gh(args)
    try:
        return json.loads(out), ""
    except ValueError:
        return None, " ".join((err or out or "no answer").split())[:200]


def pr_problems(url):
    info, error = gh_json(["pr", "view", url, "--json", "state,isDraft,mergeable,reviewDecision"])
    if info is None:
        return [f"{url}: could not read the PR ({error})"]
    if info.get("state") == "MERGED":
        return []
    if info.get("state") == "CLOSED":
        return [f"{url}: the PR is closed and not merged"]
    problems = [f"{url}: still a draft"] if info.get("isDraft") else []
    if info.get("mergeable") == "CONFLICTING":
        problems.append(f"{url}: has merge conflicts")
    if info.get("reviewDecision") == "CHANGES_REQUESTED":
        problems.append(f"{url}: a reviewer asked for changes")
    checks, error = gh_json(["pr", "checks", url, "--json", "name,bucket"])
    if checks is None and "no checks reported" in error:
        return problems
    if checks is None:
        return problems + [f"{url}: could not read the checks ({error})"]
    not_green = [check.get("name", "?") for check in checks if check.get("bucket") not in GREEN_BUCKETS]
    if not_green:
        problems.append(f"{url}: {len(not_green)} checks are not green: {', '.join(not_green[:5])}")
    return problems


def check_prs(check, task_dir, state):
    urls = state.get("prs", [])
    if len(urls) < check.get("min", 1):
        return ["No PR is recorded. Add it: taskflow pr add <url>"]
    problems = []
    for url in urls:
        problems += pr_problems(url)
    return problems


def pr_read_error(url):
    """Why gh cannot read this PR. Empty text when it can."""
    info, error = gh_json(["pr", "view", url, "--json", "state"])
    return "" if info is not None else (error or "no answer")


def is_my_open_pr(url):
    """(True/False, error). True when gh shows the PR open and written by the logged-in user."""
    info, error = gh_json(["pr", "view", url, "--json", "state,author"])
    me, error = gh_json(["api", "user"]) if info is not None else (None, error)
    if info is None or me is None:
        return None, error
    return info.get("state") == "OPEN" and (info.get("author") or {}).get("login") == me.get("login"), ""


# ---------- all checks ----------

CHECKS = {
    "section": check_section,
    "table": check_table,
    "files": check_files,
    "file": check_file,
    "matrix": check_matrix,
    "no_placeholder": check_no_placeholder,
    "prs": check_prs,
}


GATE_KEYS = {  # gate type: (the keys it needs, the keys it can have)
    "section": (("file", "heading"), ("min_chars", "must_contain_any", "must_contain_all", "no_work_for_the_user")),
    "table": (("file", "heading"), ("column", "allowed", "filled", "needs", "min_rows", "rows_at_least_step", "allow_empty")),
    "files": (("dir",), ("min",)),
    "file": (("path",), ("min_bytes", "after_step")),
    "matrix": (("file", "allowed"), ("min_rows",)),
    "no_placeholder": (("files",), ()),
    "prs": ((), ("min",)),
}


LIST_KEYS = ("files", "filled", "allowed", "must_contain_any", "must_contain_all")


def gate_problem(check):
    """What is wrong with one check in the steps file, in a few words. Empty text when it is fine."""
    kind = check["type"]
    needed, optional = GATE_KEYS[kind]
    missing = [key for key in needed if key not in check]
    unknown = [key for key in check if key not in ("type", *needed, *optional)]
    if missing:
        return f'a "{kind}" gate has no "{missing[0]}"'
    if unknown:
        return f'a "{kind}" gate has an unknown key "{unknown[0]}"'
    not_a_list = [key for key in LIST_KEYS if key in check and not (isinstance(check[key], list) and check[key])]
    if not_a_list:
        return f'"{not_a_list[0]}" in a "{kind}" gate must be a list with at least one value'
    if kind == "table" and "column" not in check and "filled" not in check:
        return 'a "table" gate needs "column" or "filled"'
    if "column" in check and "allowed" not in check:
        return 'a "table" gate with "column" needs "allowed"'
    return ""


def checks_problems(step, task_dir, state):
    """The problems of the step's own checks, without the 'opened again' rule."""
    problems = []
    for check in step.get("gate", []):
        problems += CHECKS[check["type"]](check, task_dir, state)
    return problems


def gate_problems(step, task_dir, state):
    return checks_problems(step, task_dir, state) + reopened_problem(step, task_dir, state)


def describe(check):
    kind = check["type"]
    if kind == "section" and check.get("no_work_for_the_user"):
        return f'{check["file"]}: section "{check["heading"]}" has your own text, and gives the user no step to do'
    if kind == "section":
        return f'{check["file"]}: section "{check["heading"]}" has your own text'
    if kind == "table" and "column" not in check:
        return f'{check["file"]}: table "{check["heading"]}", every row has {" and ".join(check["filled"])}'
    if kind == "table":
        return (f'{check["file"]}: table "{check["heading"]}", every row has {check["column"]} = '
                f'{" / ".join(check["allowed"])}')
    if kind == "files":
        return f'{check["dir"]}/ has at least {check.get("min", 1)} file'
    if kind == "file":
        fresh = f', made after step "{check["after_step"]}" was closed' if check.get("after_step") else ""
        return f'{check["path"]} exists{fresh}'
    if kind == "matrix":
        return f'{check["file"]}: a "Roles:" line names the role columns, and every cell in them is {" / ".join(check["allowed"])}'
    if kind == "no_placeholder":
        return f'{", ".join(check["files"])}: no {PLACEHOLDER} is left in any section'
    if kind == "prs":
        need = "at least one PR is recorded, and " if check.get("min", 1) else ""
        return f"{need}every recorded PR is ready: no draft, no conflict, no change request, all checks green (or merged)"
    raise KeyError(kind)
