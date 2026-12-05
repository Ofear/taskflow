"""Tests for taskflow. Run: cd ~/.agents/taskflow && python3 -m unittest test_taskflow.py"""
import contextlib
import io
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import gates  # noqa: E402
import hook  # noqa: E402
import taskflow  # noqa: E402

SESSION = "test-session-1"
STATE_NAME = taskflow.STATE_FILE
LONG_NOTE = "Did the step and checked the result by hand."
REASON = "The user moved this session to another bug."
PR = "https://github.com/acme/shop/pull/12"
GREEN_VIEW = {"state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "reviewDecision": "APPROVED"}
GREEN_CHECKS = [{"name": "build", "bucket": "pass"}, {"name": "docs", "bucket": "skipping"}]


def write(task_dir, name, text):
    path = os.path.join(task_dir, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return path


def read(task_dir, name):
    with open(os.path.join(task_dir, name)) as f:
        return f.read()


def fake_gh(view=GREEN_VIEW, checks=GREEN_CHECKS, checks_error="", author="me", me="me"):
    """A stand-in for gates.gh_json. view=None means gh cannot read the PR."""
    def answer(args):
        if args[:2] == ["api", "user"]:
            return {"login": me}, ""
        if args[:2] == ["pr", "view"]:
            if view is None:
                return None, "HTTP 502"
            return ({"state": view["state"], "author": {"login": author}}, "") if "author" in args[-1] else (view, "")
        return checks, checks_error
    return answer


HANDOFF_INTAKE = """# Label Move
## The task in one line
Move the price label under the product title on the shop page.
## Sources
https://example.com/thread/1
## Done means
- The label is under the title on desktop and mobile.
"""
HANDOFF_RESEARCH = HANDOFF_INTAKE + """## What exists today
The label is rendered in ProductCard.tsx line 40, above the title. Checked: read the file on master.
The mobile layout uses the same component. Verified in the live site at 375 px wide.
"""
OPEN_POINTS = """## Open points
| # | Point | Searched | Status | Answer or next |
|---|---|---|---|---|
| 1 | Is the label used in the cart? | Slack #shop and the repo | answered | No, only the product card uses it |
| 2 | Does the old theme break? | Slack #shop, docs | test | Run the story with the old theme |
"""
CLOSE_SECTIONS = """## Result
The label is under the title on desktop and mobile. Proof: evidence/compare.md and the PR.
## Not done, on purpose
The cart page: it does not use the label.
## Open for the user
Click Merge on the PR.
"""
PLAN_TODO = """# Plan
## Steps
| # | Step | Status | Note |
|---|---|---|---|
| 1 | Move the label | todo | |
| 2 | Add a test for the new place | todo | |
## Impact
| Part | Why it is touched | Found by |
|---|---|---|
| Product card on the shop page | It holds the label | Read ProductCard.tsx |
| Search page | It uses the same card | gh search code ProductCard |
## Owner plan
Move the label under the title. Risk: the card wraps on small screens. I suggest one line max, and the PM agreed.
## Dates
| What | Date | Status | Note |
|---|---|---|---|
| Ready for QA | 2026-12-01 | on track | |
## Places
| Place | Touched? | Checked by |
|---|---|---|
| Dashboard | no | gh search code ProductCard |
| Live site | yes | Read ProductCard.tsx |
| Availability | no | The card shows no slots |
| Mobile app | no | Other repo, no ProductCard |
| POS | no | Other repo, no ProductCard |
| Roles | no | No permission check in the card |
| Server checks | no | Pure layout |
| Old sites and old data | yes | Same card for all sites |
| Emails and notifications | no | No card in emails |
| Localization, all languages | no | No new text |
| BI events | no | No new event |
| Preview build | yes | Preview link in LOG.md |
| Other teams' code | no | Only our repo |
## Tech review
https://acme.slack.com/archives/C1/p2 (TL read the plan)
## PM OK
https://acme.slack.com/archives/C1/p1 (the PM wrote OK)
## Toggles
Not needed, because it is a pure layout change.
## Before / after checks
Unit tests of the card, screenshots at 1440 and 375 px wide.
## Not in scope
The cart page.
"""
PLAN_DONE = PLAN_TODO.replace("| todo |", "| done |")
COMPARE = """## Compare
| Check | Before | After | Same? | Note |
|---|---|---|---|---|
| Unit tests | 40 pass | 41 pass | on purpose | One new test for the label place |
| Cart page | same | same | yes | |
"""
FINDINGS = """## Findings
| # | Finding | From | Status | Proof |
|---|---|---|---|---|
| 1 | Label overlaps on 320 px | blind | fixed | test_label_wraps_on_small_screens |
"""
QA_HEAD = "Roles: O, FD\n\n| # | Part | O | FD | Note |\n|---|---|---|---|---|\n"
QA_MATRIX = QA_HEAD + "| 1 | Card | pass | n/a | |\n| 2 | Search | pass | gap (PM decides) | was fail, fixed |\n"
REPORT = "The checker read the diff and the tests. " * 8
RELEASE = """## Toggle
None, because it is a pure layout change.
## Release checks
| # | Check | Status | Proof |
|---|---|---|---|
| 1 | Toggle off = today | n/a | No toggle, pure layout |
| 2 | Audience = PM ask | n/a | No toggle |
| 3 | Exposure read live | n/a | No toggle |
| 4 | Shows on the PM site | pass | screenshot pm-site.png |
| 5 | Places rows passed in QA | pass | QA-MATRIX.md rows 1-2 |
| 6 | QA report sent | pass | messages/qa-report.md |
| 7 | Keys sent to localization | n/a | No new text |
| 8 | All languages, not EN only | n/a | No new text |
| 9 | BI events fire live | n/a | No new event |
| 10 | Preview build | pass | preview link in LOG.md |
| 11 | Designer OK | pass | https://acme.slack.com/archives/C1/p3 |
## Day 1-2 check
Clicks on the card in the BI dashboard, read on day 2, compared with the week before.
"""


class TempTasks(unittest.TestCase):
    """Each test gets its own tasks folder, state folder, home folder and session.

    The home folder is a temp one too: a test that names "~" must never reach the real home, also when the code is broken.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="taskflow-test-")
        self.state_dir = os.path.join(self.root, "state")
        self.env = mock.patch.dict(os.environ, {
            "TASKFLOW_TASKS_DIR": os.path.join(self.root, "tasks"),
            "TASKFLOW_STATE_DIR": self.state_dir,
            "CLAUDE_CODE_SESSION_ID": SESSION,
            "HOME": os.path.join(self.root, "home"),
        })
        self.env.start()
        os.makedirs(os.environ["HOME"])
        os.makedirs(os.environ["TASKFLOW_TASKS_DIR"])
        self.task_dir = os.path.join(os.environ["TASKFLOW_TASKS_DIR"], "Label Move")

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.root)

    def run_cli(self, *argv, gh=None):
        """(exit code, all printed text)."""
        out, code = io.StringIO(), 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(gates, "gh_json", side_effect=gh or fake_gh()):
            try:
                taskflow.main(list(argv))
            except SystemExit as error:
                code = error.code or 0
        return code, out.getvalue()

    def ok(self, *argv, gh=None):
        code, out = self.run_cli(*argv, gh=gh)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, *argv, gh=None):
        code, out = self.run_cli(*argv, gh=gh)
        self.assertEqual(code, 1, out)
        return out

    def start(self):
        self.ok("start", "Label Move", "--source", "https://example.com/thread/1")

    def state(self):
        return taskflow.read_state(self.task_dir)

    def current(self):
        step = taskflow.current_step(self.state(), taskflow.load_workflow())
        return step["id"] if step else None

    def done(self):
        return self.ok("done", self.current(), "--note", LONG_NOTE)

    def fill(self, step_id):
        """Write the files of one step the way an agent does."""
        if step_id == "after":
            write(self.task_dir, "evidence/after/tests.txt", "41 pass")
        if step_id == "review":
            write(self.task_dir, "review/with-context.md", REPORT)
            write(self.task_dir, "review/blind.md", REPORT)
        if step_id == "pr":
            self.ok("pr", "add", PR)
        if step_id == "qa":
            write(self.task_dir, "RELEASE.md", RELEASE)
        files = {
            "intake": ("HANDOFF.md", HANDOFF_INTAKE),
            "research": ("HANDOFF.md", HANDOFF_RESEARCH),
            "open-points": ("HANDOFF.md", HANDOFF_RESEARCH + OPEN_POINTS),
            "plan": ("PLAN.md", PLAN_TODO),
            "before": ("evidence/before/tests.txt", "40 pass"),
            "build": ("PLAN.md", PLAN_DONE),
            "after": ("evidence/compare.md", COMPARE),
            "review": ("review/findings.md", FINDINGS),
            "qa": ("QA-MATRIX.md", QA_MATRIX),
            "close": ("HANDOFF.md", HANDOFF_RESEARCH + OPEN_POINTS + CLOSE_SECTIONS),
        }
        if step_id in files:
            write(self.task_dir, *files[step_id])

    def walk_to(self, step_id):
        """Fill and close each step until step_id is the current one. None walks to the end."""
        self.start()
        while self.current() != step_id:
            self.fill(self.current())
            self.done()


# ---------- gates ----------

class GateSection(TempTasks):
    CHECK = {"type": "section", "file": "HANDOFF.md", "heading": "Done means", "min_chars": 30}

    def problems(self, text, check=None):
        os.makedirs(self.task_dir, exist_ok=True)
        write(self.task_dir, "HANDOFF.md", text)
        return gates.check_section(check or self.CHECK, self.task_dir, {})

    def test_filled_section_passes(self):
        self.assertEqual(self.problems(HANDOFF_INTAKE), [])

    def test_missing_file(self):
        os.makedirs(self.task_dir)
        self.assertIn("is missing", gates.check_section(self.CHECK, self.task_dir, {})[0])

    def test_missing_heading(self):
        self.assertIn('no "## Done means" heading', self.problems("# Task\n## Sources\nhttps://x.y\n")[0])

    def test_placeholder_fails_even_with_long_text(self):
        text = "## Done means\n(fill) " + "A long line of my own text about the task. " * 5
        self.assertIn("still has (fill)", self.problems(text)[0])

    def test_short_text_fails(self):
        self.assertIn("too short", self.problems("## Done means\nIt works.\n")[0])

    def test_section_ends_at_the_next_heading_of_the_same_level(self):
        text = "## Done means\nShort.\n## Other\n" + "This long text belongs to another section. " * 3
        self.assertIn("too short", self.problems(text)[0])

    def test_sub_headings_belong_to_the_section(self):
        text = "## Done means\n### Desktop\nThe label is under the title on desktop.\n### Mobile\nSame on mobile.\n"
        self.assertEqual(self.problems(text), [])

    def test_heading_inside_a_code_block_is_not_a_heading(self):
        text = "```\n## Done means\n" + "This is only an example inside a code block. " * 2 + "\n```\n"
        self.assertIn("heading", self.problems(text)[0])

    def test_heading_with_a_bracket_bold_or_a_number_matches(self):
        body = "\nThe label is under the title on desktop and mobile.\n"
        for heading in ("## Done means (agreed with the PM)", "## **Done means**", "## 3. Done means", "### Done means: v2"):
            self.assertEqual(self.problems(heading + body), [], heading)

    def test_a_longer_heading_is_another_section(self):
        """Found by both checkers: '### Result of the search' was read as the Result section."""
        check = {"type": "section", "file": "HANDOFF.md", "heading": "Result", "min_chars": 20}
        text = ("### Result of the code search\nThe search found three callers in two repos.\n"
                "## Results\nMany words here that are not the result section at all.\n## Result\n(fill)\n")
        self.assertIn("still has (fill)", self.problems(text, check)[0])

    def test_the_heading_with_the_exact_name_wins(self):
        """Found by both checkers in round 2: '### Result: code search' above '## Result' passed the close gate."""
        check = {"type": "section", "file": "HANDOFF.md", "heading": "Result", "min_chars": 20}
        text = "### Result: code search\n" + "The search found three callers in two repos. " * 2 + "\n## Result\n(fill)\n"
        self.assertIn("still has (fill)", self.problems(text, check)[0])
        same_level = text.replace("### Result: code search", "## Result: code search")
        self.assertIn("still has (fill)", self.problems(same_level, check)[0])

    def test_the_heading_nearest_to_the_top_level_wins(self):
        """Found by the blind checker in round 3: a '### Result' higher in the file passed, '## Result' had (fill)."""
        check = {"type": "section", "file": "HANDOFF.md", "heading": "Result", "min_chars": 20}
        text = "## What exists today\n### Result\n" + "The search found three callers in two repos. " * 2 + "\n## Result\n(fill)\n"
        self.assertIn("still has (fill)", self.problems(text, check)[0])

    def test_text_in_a_code_block_is_your_own_text(self):
        """Found by the blind checker in round 3: a section that is one fenced list had '0 characters'."""
        text = "## Done means\n```\n1. The label is under the title on desktop.\n2. The same on mobile.\n```\n"
        self.assertEqual(self.problems(text), [])
        text = "## Done means\n```\n## only an example\n```\nThe label is under the title on desktop and mobile.\n"
        self.assertEqual(self.problems(text), [], "a heading inside a code block does not end the section")

    def test_the_page_title_is_not_a_section(self):
        check = {"type": "section", "file": "HANDOFF.md", "heading": "Sources", "min_chars": 10}
        text = "# Sources cleanup\nStarted today.\n\n## Sources\nhttps://example.com/thread/1\n"
        self.assertEqual(self.problems(text, check), [])
        self.assertIn("heading", self.problems("# Sources\nhttps://example.com/thread/1 and more text\n", check)[0])

    def test_template_help_text_is_not_your_own_text(self):
        """Found by both checkers: deleting only the word (fill) left the help line, and it passed."""
        check = {"type": "section", "file": "HANDOFF.md", "heading": "Sources", "min_chars": 10}
        self.assertIn("0 characters of your own text", self.problems("## Sources\n\nLinks to the message, the thread and the docs.\n", check)[0])

    def test_facts_must_name_a_check(self):
        check = {"type": "section", "file": "HANDOFF.md", "heading": "What exists today", "min_chars": 20,
                 "must_contain_any": ["checked", "verified"]}
        self.assertIn("how each fact was checked", self.problems("## What exists today\nThe label is above the title today.\n", check)[0])
        self.assertEqual(self.problems(HANDOFF_RESEARCH, check), [])


class GateTable(TempTasks):
    CHECK = {"type": "table", "file": "HANDOFF.md", "heading": "Open points", "column": "Status",
             "allowed": ["answered", "test", "asked", "decided", "dropped"], "filled": ["Point"],
             "needs": {"answered": ["Searched", "Answer or next"], "asked": ["Searched", "Answer or next"]},
             "allow_empty": True}
    HEAD = "| # | Point | Searched | Status | Answer or next |\n|---|---|---|---|---|\n"

    def problems(self, rows, check=None, intro="", state=None):
        os.makedirs(self.task_dir, exist_ok=True)
        write(self.task_dir, "HANDOFF.md", "## Open points\n" + intro + self.HEAD + rows)
        return gates.check_table(check or self.CHECK, self.task_dir, state or {})

    def test_good_rows_pass(self):
        self.assertEqual(self.problems("| 1 | Cart? | Slack #shop | answered | No, only the card |\n"), [])

    def test_status_that_is_not_allowed(self):
        self.assertIn('Status is "open"', self.problems("| 1 | Cart? | Slack | open | later |\n")[0])

    def test_asked_without_a_search_fails(self):
        problems = self.problems("| 1 | Cart? | | asked | Only Dana knows the plan |\n")
        self.assertEqual(problems, ['HANDOFF.md > "Open points" row 1: status "asked" needs "Searched" (8+ characters)'])

    def test_a_three_letter_answer_is_not_an_answer(self):
        self.assertIn('needs "Answer or next"', self.problems("| 1 | Cart? | Slack #shop | answered | hmm |\n")[0])
        self.assertIn('needs "Answer or next"', self.problems("| 1 | Cart? | Slack #shop | answered | N/A |\n")[0])

    def test_a_row_must_say_what_it_is_about(self):
        for empty in ("", "(fill)"):
            problems = self.problems(f"| 1 | {empty} | Slack #shop | answered | No, only the card |\n")
            self.assertTrue(problems and ("is empty" in problems[0] or "(fill)" in problems[0]), empty)

    def test_any_real_value_is_a_filled_cell(self):
        """Found live and by both checkers: '0', '34', 'none', 'n/a' and an emoji were refused as empty."""
        check = {"type": "table", "file": "HANDOFF.md", "heading": "Open points", "column": "Status",
                 "allowed": ["answered"], "filled": ["Point", "Searched"]}
        for before, after in (("0", "34"), ("none", "none"), ("n/a", "-"), ("✅", "?")):
            self.assertEqual(self.problems(f"| 1 | {before} | {after} | answered | |\n", check), [], before)

    def test_a_status_is_the_word_alone_or_with_a_note_in_brackets(self):
        """Found by the blind checker: 'pass?' and 'pass/fail' counted as 'pass'."""
        for status in ("answered?", "answered/asked", "answered - later", "answeredx"):
            problems = self.problems(f"| 1 | Cart? | Slack #shop | {status} | No, only the card |\n")
            self.assertIn("Status is", problems[0], status)

    def test_status_with_a_date_bold_or_an_emoji(self):
        for status in ("**answered** (Nov 22)", "✅ answered", "`answered`", "answered ✅", "answered (Nov 22) ✅"):
            self.assertEqual(self.problems(f"| 1 | Cart? | Slack #shop | {status} | No, only the card |\n"), [], status)

    def test_a_longer_word_is_not_the_status(self):
        check = {**self.CHECK, "allowed": ["yes", "no"], "needs": {}}
        self.assertIn('Status is "not sure"', self.problems("| 1 | a b c | b | not sure | c |\n", check)[0])

    def test_empty_table_needs_a_none_line(self):
        self.assertIn("no rows", self.problems("")[0])
        for line in ("None. I read the thread and the doc, nothing is open.", "- None, because the thread answers it all.",
                     "**None**: the doc covers every point."):
            self.assertEqual(self.problems("", intro=line + "\n\n"), [], line)

    def test_template_help_text_is_not_a_none_line(self):
        intro = "Order for each point: search, then try a test, only then ask.\n\n"
        self.assertIn("no rows", self.problems("", intro=intro)[0])

    def test_empty_table_fails_when_rows_are_needed(self):
        check = {**self.CHECK, "allow_empty": False, "min_rows": 1}
        self.assertIn("no rows", self.problems("", check, intro="None. Nothing to do here at all.\n\n")[0])

    def test_a_missing_column_is_named_once_with_the_columns_of_its_table(self):
        """Found by the context checker in round 4 on a real task file: the header "Open point" gave '"Point" is empty',
        one line for each row."""
        os.makedirs(self.task_dir, exist_ok=True)
        rows = "| 1 | Cart? | Slack #shop | answered | No, only the card |\n| 2 | Theme? | Slack #shop, docs | answered | No change is needed |\n"
        for name in ("Open point", "Topic"):
            header = f"| # | {name} | Searched | Status | Answer or next |"
            write(self.task_dir, "HANDOFF.md", "## Open points\n" + header + "\n|---|---|---|---|---|\n" + rows)
            wanted = (f'HANDOFF.md > "Open points": the table with the columns "# | {name} | Searched | Status | Answer or next" '
                      'has no column that starts with "Point"')
            self.assertEqual(gates.check_table(self.CHECK, self.task_dir, {}), [wanted])
        header = "| # | Points | Searched | Status | Answer or next |"
        write(self.task_dir, "HANDOFF.md", "## Open points\n" + header + "\n|---|---|---|---|---|\n" + rows)
        self.assertEqual(gates.check_table(self.CHECK, self.task_dir, {}), [])

    def test_a_column_is_found_by_the_start_of_its_header_and_a_sign_in_the_middle_is_no_status(self):
        """Found by the 2 diff checks: a looser reading of headers and statuses let wrong tables and wrong cells pass."""
        self.assertTrue(gates.has_proof("PR ✅ #12"))
        self.assertEqual(gates.column_index(["#", "Finding", "From", "Fix status", "Status", "Proof"], "Status"), 4)
        self.assertEqual(gates.column_index(["# of step", "Step", "Status", "Note"], "Step"), 1)
        self.assertIsNone(gates.column_index(["#", "Open point", "Status"], "Point"), "a status column is found by its start only")
        self.assertIsNone(gates.column_index(["#", "Finding", "Source", "Status", "Proof (from the test)"], "From"))
        self.assertTrue(gates.has_proof("UI → API"))
        self.assertIsNone(gates.cell_status("pass ❌ (fails on FD)", ["pass", "n/a", "gap"]))
        self.assertIsNone(gates.cell_status("done ✅ (PR 12)", ["todo", "done"]), "README: put the emoji at the end")

    def test_a_second_table_with_the_word_status_in_a_header_is_not_a_table_of_the_check(self):
        """Found by the checker with context of the last diff: the word match also picked tables the old tool ignored."""
        steps = {"type": "table", "file": "PLAN.md", "heading": "Steps", "column": "Status", "allowed": ["todo", "done"],
                 "filled": ["Step"]}
        reviews = "\nReviews:\n\n| PR | Review status |\n|---|---|\n| 12 | waiting for Dana |\n"
        write(self.task_dir, "PLAN.md", "## Steps\n| # | Step | Status |\n|---|---|---|\n| 1 | Move the label | done |\n" + reviews)
        self.assertEqual(gates.check_table(steps, self.task_dir, {}), [])

    def test_missing_column(self):
        check = {**self.CHECK, "column": "State", "filled": ["State"]}
        self.assertIn('no table has a "State" column', self.problems("| 1 | a | b | answered | c |\n", check)[0])

    def test_every_table_of_the_section_is_checked(self):
        """Found by the blind checker: a bad row in a second table passed."""
        second = "\nMore points:\n\n" + self.HEAD + "| 2 | Old theme? | | open | |\n"
        problems = self.problems("| 1 | Cart? | Slack #shop | answered | No, only the card |\n" + second)
        self.assertIn('row 2: Status is "open"', problems[0])

    def test_table_lines_without_a_separator_line_fail(self):
        """Found by the blind checker: rows with no |---| line were not seen, and a 'None ...' line passed."""
        os.makedirs(self.task_dir, exist_ok=True)
        text = "## Open points\nNone of these is answered yet, we still wait.\n\n| # | Point | Status |\n| 1 | Cart? | open |\n"
        write(self.task_dir, "HANDOFF.md", text)
        self.assertIn("not in a table", gates.check_table(self.CHECK, self.task_dir, {})[0])

    def test_a_table_inside_a_code_block_is_only_an_example(self):
        example = "```\n| # | Point | Status |\n|---|---|---|\n| 9 | an example row | open |\n```\n\n"
        self.assertEqual(self.problems("| 1 | Cart? | Slack #shop | answered | No, only the card |\n", intro=example), [])

    def test_escaped_pipe_and_a_row_without_the_last_pipe(self):
        self.assertEqual(self.problems("| 1 | a \\| b? | Slack #shop | answered | No, only the card |\n"), [])
        self.assertEqual(self.problems("| 1 | Cart? | Slack #shop | answered | No, only the card\n"), [])

    def test_a_table_with_no_status_column_checks_the_filled_cells(self):
        check = {"type": "table", "file": "PLAN.md", "heading": "Impact", "filled": ["Part", "Found by"], "min_rows": 1}
        os.makedirs(self.task_dir, exist_ok=True)
        head = "## Impact\n| Part | Why it is touched | Found by |\n|---|---|---|\n"
        write(self.task_dir, "PLAN.md", head + "| Product card | holds the label | gh search code ProductCard |\n")
        self.assertEqual(gates.check_table(check, self.task_dir, {}), [])
        write(self.task_dir, "PLAN.md", head + "| Product card | holds the label | |\n")
        self.assertIn('"Found by" is empty', gates.check_table(check, self.task_dir, {})[0])
        write(self.task_dir, "PLAN.md", "## Impact\nThe product card and the search page.\n")
        self.assertIn("no rows", gates.check_table(check, self.task_dir, {})[0])

    def test_rows_cannot_be_deleted_after_an_earlier_step_counted_them(self):
        """Found by the context checker: a plan cut from 5 rows to 1 passed the build gate."""
        check = {**self.CHECK, "rows_at_least_step": "plan"}
        state = {"steps": {"plan": {"table_rows": {gates.table_key(check): 3}}}}
        problems = self.problems("| 1 | Cart? | Slack #shop | answered | No, only the card |\n", check, state=state)
        self.assertIn("1 rows, needs 3", problems[0])

    def test_many_problems_are_cut_to_a_short_list(self):
        rows = "".join(f"| {n} | Point {n} | | open | |\n" for n in range(1, 30))
        problems = self.problems(rows)
        self.assertEqual(len(problems), gates.MAX_PROBLEMS + 1)
        self.assertIn("and 19 more", problems[-1])


class GateFilesAndMatrix(TempTasks):
    MATRIX = {"type": "matrix", "file": "QA-MATRIX.md", "allowed": ["pass", "n/a", "gap"], "min_rows": 1}

    def setUp(self):
        super().setUp()
        os.makedirs(self.task_dir)

    def matrix(self, text):
        write(self.task_dir, "QA-MATRIX.md", text)
        return gates.check_matrix(self.MATRIX, self.task_dir, {})

    def test_folder_needs_a_file_with_content(self):
        check = {"type": "files", "dir": "evidence/before", "min": 1}
        self.assertIn("has 0 files", gates.check_files(check, self.task_dir, {})[0])
        write(self.task_dir, "evidence/before/empty.txt", "")
        os.symlink("/nowhere/missing.txt", os.path.join(self.task_dir, "evidence/before/broken-link"))
        self.assertIn("has 0 files", gates.check_files(check, self.task_dir, {})[0])
        write(self.task_dir, "evidence/before/sub/tests.txt", "40 pass")
        self.assertEqual(gates.check_files(check, self.task_dir, {}), [])

    def test_file_must_exist_and_have_content(self):
        check = {"type": "file", "path": "review/blind.md", "min_bytes": 200}
        self.assertIn("is missing", gates.check_file(check, self.task_dir, {})[0])
        write(self.task_dir, "review/blind.md", "ok")
        self.assertIn("too small", gates.check_file(check, self.task_dir, {})[0])
        write(self.task_dir, "review/blind.md", REPORT)
        self.assertEqual(gates.check_file(check, self.task_dir, {}), [])

    def test_a_report_from_before_the_last_result_fails_even_when_touched(self):
        """Found by both checkers: a `touch` on the old report passed, because only the file time was read."""
        check = {"type": "file", "path": "review/blind.md", "min_bytes": 10, "after_step": "after"}
        path = write(self.task_dir, "review/blind.md", REPORT)
        state = {"steps": {"after": {"status": "done", "seen": {"review/blind.md": gates.file_sha(path)}}}}
        os.utime(path, (time.time() + 60, time.time() + 60))
        self.assertIn('same file as when step "after" was closed', gates.check_file(check, self.task_dir, state)[0])
        self.assertIn("written before the result was final", gates.check_file(check, self.task_dir, state)[0])
        write(self.task_dir, "review/blind.md", REPORT + "Round 2: read the new diff.")
        self.assertEqual(gates.check_file(check, self.task_dir, state), [])

    def test_matrix_passes_with_allowed_values_only(self):
        self.assertEqual(self.matrix("Notes: pass / fail / todo are cell values.\n\n" + QA_MATRIX), [])

    def test_matrix_refuses_every_kind_of_open_cell(self):
        """Found by both checkers: 'fail (bug 12)', 'FAILED', 'pass?', 'pass/fail' and empty cells passed."""
        for cell in ("todo", "TODO", "blocked", "fail", "fail (bug 12)", "FAILED", "todo: later", "blocked by login",
                     "not tested", "", "pass?", "pass/fail"):
            problems = self.matrix(QA_HEAD + f"| 1 | Card | pass | {cell} | |\n")
            self.assertEqual(len(problems), 1, cell)
            self.assertIn("row 1, column FD", problems[0])

    def test_matrix_names_its_role_columns_in_a_roles_line(self):
        """Found by the context checker: on a real QA matrix the columns PR and URL were read as roles."""
        real_header = "| # | Component | PR | Where on screen | O | FD |\n|---|---|---|---|---|---|\n"
        row = "| C1 | Calendar | 8412, 8411 | Day view | pass | pass |\n"
        self.assertEqual(self.matrix("**Roles:** O, FD\n\n" + real_header + row), [])
        self.assertIn('add a line like "Roles: O, FD"', self.matrix(real_header + row)[0])
        self.assertIn("no table column for the role: bm", self.matrix("Roles: O, FD, BM\n\n" + real_header + row)[0])

    def test_a_role_column_with_an_emoji_at_the_end_is_still_that_role(self):
        header = "| # | Part | O ✅ | FD | Note |\n|---|---|---|---|---|\n"
        self.assertEqual(self.matrix("Roles: O, FD\n\n" + header + "| 1 | Card | pass | n/a | |\n"), [])

    def test_matrix_needs_a_row_and_no_row_outside_the_table(self):
        self.assertIn("is missing", gates.check_matrix(self.MATRIX, self.task_dir, {})[0])
        self.assertIn("the role table has no rows", self.matrix(QA_HEAD)[0])
        after_a_blank_line = QA_HEAD + "| 1 | Card | pass | pass | |\n\n| 2 | Cart | fail | fail | |\n"
        self.assertIn("not in a table", self.matrix(after_a_blank_line)[0])

    def test_a_reopened_step_needs_changed_files(self):
        step = {"id": "after", "gate": [{"type": "files", "dir": "evidence/after", "min": 1},
                                        {"type": "table", "file": "evidence/compare.md", "heading": "Compare", "column": "Same?",
                                         "allowed": ["yes", "no"]}]}
        write(self.task_dir, "evidence/after/tests.txt", "41 pass")
        write(self.task_dir, "evidence/compare.md", COMPARE)
        state = {"steps": {"after": {"status": "todo", "reopened_sha": gates.files_sha(step, self.task_dir)}}}
        self.assertIn('opened again by "back"', gates.reopened_problem(step, self.task_dir, state)[0])
        self.assertIn("add a dated line that says so", gates.reopened_problem(step, self.task_dir, state)[0])
        write(self.task_dir, "evidence/after/tests.txt", "42 pass")
        self.assertEqual(gates.reopened_problem(step, self.task_dir, state), [])
        self.assertIsNone(gates.files_sha({"id": "pr", "gate": [{"type": "prs", "min": 1}]}, self.task_dir))


class GatePrs(unittest.TestCase):
    CHECK = {"type": "prs", "min": 1}

    def problems(self, check=None, **gh):
        with mock.patch.object(gates, "gh_json", side_effect=fake_gh(**gh)):
            return gates.check_prs(check or self.CHECK, "", {"prs": [PR]})

    def test_no_pr_recorded(self):
        self.assertIn("No PR is recorded", gates.check_prs(self.CHECK, "", {"prs": []})[0])
        self.assertEqual(gates.check_prs({"type": "prs", "min": 0}, "", {"prs": []}), [])

    def test_green_pr_passes(self):
        self.assertEqual(self.problems(), [])
        self.assertEqual(self.problems({"type": "prs", "min": 0}), [])

    def test_merged_pr_passes_without_reading_checks(self):
        self.assertEqual(self.problems(view={**GREEN_VIEW, "state": "MERGED"}, checks=None, checks_error="boom"), [])

    def test_draft_conflict_and_change_request_fail(self):
        view = {"state": "OPEN", "isDraft": True, "mergeable": "CONFLICTING", "reviewDecision": "CHANGES_REQUESTED"}
        problems = " ".join(self.problems(view=view))
        for words in ("still a draft", "has merge conflicts", "asked for changes"):
            self.assertIn(words, problems)

    def test_failing_and_pending_checks_fail(self):
        checks = [{"name": "ci", "bucket": "fail"}, {"name": "e2e", "bucket": "pending"}, {"name": "lint", "bucket": "pass"}]
        self.assertIn("2 checks are not green: ci, e2e", self.problems(checks=checks)[0])
        self.assertIn("2 checks are not green", self.problems({"type": "prs", "min": 0}, checks=checks)[0])

    def test_closed_pr_fails(self):
        self.assertIn("closed and not merged", self.problems(view={**GREEN_VIEW, "state": "CLOSED"})[0])

    def test_gh_failure_is_not_a_pass(self):
        self.assertIn("could not read the PR", self.problems(view=None)[0])
        self.assertIn("could not read the checks", self.problems(checks=None, checks_error="HTTP 502")[0])

    def test_pr_with_no_checks_at_all_passes(self):
        self.assertEqual(self.problems(checks=None, checks_error="no checks reported on the 'x' branch"), [])

    def test_who_owns_an_open_pr(self):
        for gh, expected in ((fake_gh(), True), (fake_gh(author="dana"), False),
                             (fake_gh(view={**GREEN_VIEW, "state": "CLOSED"}), False), (fake_gh(view=None), None)):
            with mock.patch.object(gates, "gh_json", side_effect=gh):
                self.assertEqual(gates.is_my_open_pr(PR)[0], expected)


# ---------- the flow ----------

class Flow(TempTasks):
    def test_start_makes_the_folder_and_binds_the_session(self):
        self.start()
        for name in ("HANDOFF.md", "PLAN.md", "LOG.md", STATE_NAME, "storyboard.html", "evidence/compare.md", "review/findings.md"):
            self.assertTrue(os.path.exists(os.path.join(self.task_dir, name)), name)
        self.assertFalse(os.path.exists(os.path.join(self.task_dir, "QA-MATRIX.md")), "an open QA matrix would trip the guard")
        self.assertIn("Label Move", read(self.task_dir, "HANDOFF.md"))
        self.assertEqual(taskflow.bound_task_dir(), self.task_dir)
        self.assertEqual(self.current(), "intake")

    def test_done_is_refused_while_the_gate_fails(self):
        self.start()
        self.assertIn("still has (fill)", self.refused("done", "intake", "--note", LONG_NOTE))
        self.assertEqual(self.current(), "intake")

    def test_done_needs_a_real_note(self):
        self.start()
        self.fill("intake")
        self.assertIn("--note needs real text", self.refused("done", "intake", "--note", "ok"))
        self.assertEqual(self.current(), "intake")

    def test_done_moves_to_the_next_step_and_writes_the_log(self):
        self.walk_to("research")
        self.assertEqual(self.state()["steps"]["intake"]["note"], LONG_NOTE)
        self.assertIn("[workflow] done: step 1 of 11: Read the task", read(self.task_dir, "LOG.md"))

    def test_done_names_its_step_so_a_second_done_cannot_close_the_next_one(self):
        """Found by the context checker: two sessions ran `done`, and the second one closed the next step."""
        self.start()
        self.fill("intake")
        self.fill("research")
        self.ok("done", "intake", "--note", LONG_NOTE)
        out = self.refused("done", "intake", "--note", LONG_NOTE)
        self.assertIn('The current step is "research"', out)
        self.assertEqual(self.current(), "research")

    def test_a_later_step_cannot_be_closed_first(self):
        self.start()
        write(self.task_dir, "PLAN.md", PLAN_DONE)
        self.assertIn('The current step is "intake"', self.refused("done", "build", "--note", LONG_NOTE))

    def test_skip_is_refused_for_a_step_that_must_run(self):
        self.start()
        self.assertIn('Step "intake" cannot be skipped', self.refused("skip", "intake", "--reason", "I want to move faster on this task."))

    def test_skip_needs_a_reason_is_logged_and_clears_waiting(self):
        self.walk_to("pr")
        self.refused("skip", "pr", "--reason", "no")
        self.ok("wait", "--on", "user", "--what", "Is there a PR for this task at all?")
        self.ok("skip", "pr", "--reason", "No PR: the change is a local script.")
        state = self.state()
        self.assertEqual(state["steps"]["pr"]["status"], "skipped")
        self.assertIsNone(state["waiting"], "a skip that leaves 'waiting' on would silence the Stop hook")
        self.assertIn("[workflow] skip:", read(self.task_dir, "LOG.md"))
        self.assertEqual(self.current(), "qa")

    def test_pr_step_cannot_be_skipped_when_a_pr_is_recorded(self):
        self.walk_to("pr")
        self.fill("pr")
        self.assertIn("cannot be skipped", self.refused("skip", "pr", "--reason", "The checks are slow, I skip them."))

    def test_my_own_open_pr_cannot_be_removed_to_get_around_the_gate(self):
        """Found by both checkers: pr remove, then skip, walked around the PR gate."""
        self.walk_to("pr")
        self.fill("pr")
        out = self.refused("pr", "remove", PR, "--reason", "The checks fail, I take it out.")
        self.assertIn("your own open PR", out)
        self.assertIn("the user removes it in a terminal", out)
        self.assertIn("Could not read the PR", self.refused("pr", "remove", PR, "--reason", "The checks fail, I take it out.", gh=fake_gh(view=None)))
        self.assertEqual(self.state()["prs"], [PR])
        self.ok("pr", "remove", PR, "--reason", "Wrong link: it belongs to Dana's task.", gh=fake_gh(author="dana"))
        self.assertEqual(self.state()["prs"], [])
        self.assertIn("[workflow] pr remove:", read(self.task_dir, "LOG.md"))

    def test_the_user_can_take_any_pr_out_so_a_wrong_link_is_never_stuck(self):
        """Found by the blind checker in round 3 (high): a wrong link to my own other open PR blocked pr and close."""
        self.walk_to("pr")
        self.fill("pr")
        with mock.patch.object(taskflow, "run_in_a_terminal", return_value=True):
            self.ok("pr", "remove", PR, "--reason", "Wrong link: this PR belongs to my other task.", gh=fake_gh(view=None))
        self.assertEqual(self.state()["prs"], [])
        self.ok("skip", "pr", "--reason", "No PR: the change is a local script.")

    def test_a_pr_added_after_the_pr_step_opens_that_step_again(self):
        """Found by both checkers: skip with no PR, then pr add, and the PR was never checked."""
        self.walk_to("pr")
        self.ok("skip", "pr", "--reason", "No PR: the change is a local script.")
        self.fill("qa")
        self.done()
        self.assertEqual(self.current(), "close")
        self.ok("pr", "add", PR)
        self.assertEqual(self.current(), "pr")
        red = fake_gh(checks=[{"name": "ci", "bucket": "fail"}])
        self.assertIn("1 checks are not green: ci", self.refused("done", "pr", "--note", LONG_NOTE, gh=red))
        self.done()
        self.assertEqual(self.current(), "close")

    def test_a_pr_that_turned_red_blocks_the_close(self):
        self.walk_to("close")
        self.fill("close")
        red = fake_gh(checks=[{"name": "ci", "bucket": "fail"}])
        self.assertIn("1 checks are not green: ci", self.refused("done", "close", "--note", LONG_NOTE, gh=red))

    def test_back_opens_the_step_and_all_later_steps(self):
        self.walk_to("review")
        self.ok("back", "build", "--reason", "The blind checker found a real bug in the card.")
        self.assertEqual(self.current(), "build")
        state = self.state()
        self.assertEqual([state["steps"][s]["status"] for s in ("plan", "build", "after")], ["done", "todo", "todo"])

    def test_back_on_a_finished_task_takes_a_free_session(self):
        """Found by the blind checker in round 3: `--task X back qa` opened steps, but no hook drove the task."""
        self.walk_to(None)
        self.assertIsNone(taskflow.read_session())
        self.ok("--task", "Label Move", "back", "qa", "--reason", "The user found a QA row that was not tested.")
        self.assertEqual(taskflow.bound_task_dir(), self.task_dir)

    def test_back_to_a_step_that_is_not_done_is_refused(self):
        self.walk_to("plan")
        self.refused("back", "qa", "--reason", "I want to jump ahead to the QA step.")
        self.refused("back", "nope", "--reason", "This step name does not exist.")

    def test_after_back_a_step_cannot_close_on_its_old_files(self):
        """Found by both checkers: after `back build`, `done` and `done` passed with no file changed."""
        self.walk_to("review")
        self.ok("back", "build", "--reason", "The blind checker found a real bug in the card.")
        self.assertIn('opened again by "back"', self.refused("done", "build", "--note", LONG_NOTE))
        write(self.task_dir, "PLAN.md", PLAN_DONE.replace("## Impact", "| 3 | Fix the overlap on 320 px | done | |\n## Impact"))
        self.done()
        self.assertIn('opened again by "back"', self.refused("done", "after", "--note", LONG_NOTE))
        write(self.task_dir, "evidence/after/tests.txt", "42 pass")
        self.done()
        self.assertEqual(self.current(), "review")

    def test_old_checker_reports_do_not_pass_after_going_back(self):
        self.walk_to("pr")
        self.ok("back", "build", "--reason", "QA found a real bug in the card on small screens.")
        write(self.task_dir, "PLAN.md", PLAN_DONE.replace("## Impact", "| 3 | Fix the overlap on 320 px | done | |\n## Impact"))
        self.done()
        write(self.task_dir, "evidence/after/tests.txt", "42 pass")
        self.done()
        self.assertIn('same file as when step "after" was closed', self.refused("done", "review", "--note", LONG_NOTE))
        for name in ("review/with-context.md", "review/blind.md"):
            os.utime(os.path.join(self.task_dir, name), (time.time() + 60, time.time() + 60))
        self.assertIn('same file as when step "after" was closed', self.refused("done", "review", "--note", LONG_NOTE))
        write(self.task_dir, "review/with-context.md", REPORT + "Round 2.")
        write(self.task_dir, "review/blind.md", REPORT + "Round 2.")
        self.done()
        self.assertEqual(self.current(), "pr")

    def test_back_keeps_the_before_proof_and_asks_new_work_from_the_result_steps(self):
        """Found by both checkers in round 2: after `back plan`, the honest before files were refused as 'the same'."""
        self.walk_to("build")
        self.ok("back", "plan", "--reason", "The plan missed the search page, found while I worked.")
        self.assertIn('opened again by "back"', self.refused("done", "plan", "--note", LONG_NOTE))
        write(self.task_dir, "PLAN.md", PLAN_TODO.replace("## Impact", "| 3 | Fix the search page too | todo | |\n## Impact"))
        self.done()
        self.done()
        self.assertEqual(self.current(), "build")
        flagged = [step["id"] for step in taskflow.load_workflow()["steps"] if step.get("new_work_after_back")]
        self.assertEqual(flagged, ["build", "after", "review", "qa", "close"])

    def test_plan_rows_cannot_be_deleted_before_the_build_gate(self):
        self.walk_to("build")
        one_row = PLAN_DONE.replace("| 2 | Add a test for the new place | done | |\n", "")
        write(self.task_dir, "PLAN.md", one_row)
        self.assertIn("1 rows, needs 2", self.refused("done", "build", "--note", LONG_NOTE))

    def test_wait_and_resume(self):
        self.walk_to("plan")
        self.refused("wait", "--on", "user", "--what", "short")
        self.ok("wait", "--on", "user", "--what", "Can I make a new test site in your account?")
        self.assertEqual(self.state()["waiting"]["on"], "user")
        self.assertIn("step 4 of 11", self.ok("resume"))
        self.assertIsNone(self.state()["waiting"])

    def test_resume_shows_the_question_the_task_was_waiting_on(self):
        """Found by the context checker in round 4: a second session ended the wait and never saw the question."""
        self.walk_to("plan")
        self.ok("wait", "--on", "user", "--what", "Can I make a new test site in your account?")
        self.assertIn("This task was waiting on user: Can I make a new test site in your account?", self.ok("resume"))

    def test_changed_gates_name_the_closed_steps_that_no_longer_pass(self):
        """Found by the context checker in round 4: a step closed under an old gate failed only at the last step."""
        self.walk_to("research")
        state = self.state()
        state["workflow_sha"] = "an-older-id"
        taskflow.write_state(self.task_dir, state)
        write(self.task_dir, "HANDOFF.md", HANDOFF_RESEARCH.replace("## Done means", "## Done"))
        out = self.ok("done", "research", "--note", LONG_NOTE)
        self.assertIn("These closed steps do not pass now", out)
        self.assertIn('intake: HANDOFF.md > "Done means"', out)
        self.assertIn("[workflow] closed steps to repair: intake:", read(self.task_dir, "LOG.md"))

    def test_a_source_with_a_byte_that_is_not_text(self):
        self.ok("start", "Byte Task", "--source", "a\udcffb")
        self.assertIn("a?b", read(os.path.join(os.environ["TASKFLOW_TASKS_DIR"], "Byte Task"), "HANDOFF.md"))
        self.ok("pause", "--reason", REASON)
        self.ok("start", "Byte\udcffName")
        self.assertIn("# Byte?Name", read(os.path.join(os.environ["TASKFLOW_TASKS_DIR"], "Byte?Name"), "HANDOFF.md"))

    def test_done_clears_waiting(self):
        self.walk_to("plan")
        self.ok("wait", "--on", "external", "--what", "The CI build of the PR runs now.")
        self.fill("plan")
        self.done()
        self.assertIsNone(self.state()["waiting"])

    def test_start_refuses_a_folder_with_files(self):
        os.makedirs(self.task_dir)
        write(self.task_dir, "HANDOFF.md", "my own notes")
        self.assertIn("taskflow adopt", self.refused("start", "Label Move"))
        self.assertEqual(read(self.task_dir, "HANDOFF.md"), "my own notes")

    def test_adopt_keeps_the_files_that_exist(self):
        os.makedirs(self.task_dir)
        write(self.task_dir, "HANDOFF.md", "my own notes")
        self.ok("adopt", "Label Move")
        self.assertEqual(read(self.task_dir, "HANDOFF.md"), "my own notes")
        self.assertTrue(os.path.exists(os.path.join(self.task_dir, "PLAN.md")))
        self.assertEqual(self.current(), "intake")

    def test_adopt_never_replaces_a_hand_made_storyboard(self):
        """Found by the blind checker: adopt wrote over a storyboard.html that was there. Data loss."""
        os.makedirs(self.task_dir)
        write(self.task_dir, "storyboard.html", "<h1>my own page</h1>")
        self.ok("adopt", "Label Move")
        self.fill("intake")
        self.done()
        self.assertEqual(read(self.task_dir, "storyboard.html"), "<h1>my own page</h1>")
        self.assertIn("Step 2 of 11", read(self.task_dir, "taskflow-storyboard.html"))

    def test_a_page_that_cannot_be_written_does_not_fail_the_step(self):
        if os.geteuid() == 0:
            self.skipTest("root can write a read-only file")
        self.start()
        self.fill("intake")
        os.chmod(os.path.join(self.task_dir, "storyboard.html"), 0o444)
        out = self.ok("done", "intake", "--note", LONG_NOTE)
        self.assertIn("progress page was not written", out)
        self.assertEqual(self.current(), "research")

    def test_start_twice_is_refused(self):
        self.start()
        self.assertIn("taskflow resume", self.refused("start", "Label Move"))

    def test_odd_task_names_are_refused(self):
        for name in ("", "  ", ".NET upgrade", "CI/CD cleanup"):
            for command in ("start", "adopt"):
                self.refused(command, name)
        self.assertEqual(os.listdir(os.environ["TASKFLOW_TASKS_DIR"]), [])
        self.ok("start", os.path.join(self.root, "elsewhere", "My Task"))
        self.assertTrue(os.path.exists(os.path.join(self.root, "elsewhere", "My Task", STATE_NAME)))

    def test_pause_needs_a_reason_and_is_written_in_the_log(self):
        """Found by the context checker: pause was a free exit with no reason and no trace."""
        self.start()
        self.refused("pause")
        self.ok("pause", "--reason", REASON)
        self.assertIn(f"[workflow] pause: this session stops driving the task. Reason: {REASON}", read(self.task_dir, "LOG.md"))
        self.assertIsNone(taskflow.bound_task_dir())
        self.assertEqual(taskflow.read_session()["paused"]["reason"], REASON)
        self.assertIn("No task for this session", self.refused("next"))
        self.assertIn("step 1 of 11", self.ok("resume"))
        self.assertEqual(taskflow.bound_task_dir(), self.task_dir)
        self.assertIn("[workflow] resume: was paused", read(self.task_dir, "LOG.md"))

    def test_a_session_does_not_switch_tasks_in_silence(self):
        """Found by both checkers: a checker agent shares the session id, so its `start` moved the parent's task."""
        self.start()
        self.assertIn('This session drives task "Label Move"', self.refused("start", "Other Task"))
        self.assertEqual(taskflow.bound_task_dir(), self.task_dir)
        self.ok("pause", "--reason", REASON)
        self.ok("start", "Other Task")
        self.assertTrue(taskflow.bound_task_dir().endswith("Other Task"))
        self.assertIn('This session drives task "Other Task"', self.refused("resume", "Label Move"))

    def test_pr_add_checks_the_link(self):
        self.start()
        self.refused("pr", "add", "not-a-link")
        self.assertIn("gh cannot read this PR", self.refused("pr", "add", PR, gh=fake_gh(view=None)),
                      "found by the blind checker: a wrong link that gh cannot read was stuck in the list for good")
        self.assertEqual(self.state()["prs"], [])
        self.ok("pr", "add", PR)
        self.ok("pr", "add", PR)
        self.assertEqual(self.state()["prs"], [PR])
        self.refused("pr", "remove", PR)

    def test_a_pr_link_with_a_tail_is_cut_to_the_pr(self):
        """Found by the blind checker in round 4: a link copied from the Files tab was refused."""
        self.start()
        for tail in ("/", "/files", "?w=1", "#issuecomment-1", "/files#diff-abc"):
            self.ok("pr", "add", PR + tail)
        self.assertEqual(self.state()["prs"], [PR])
        self.refused("pr", "add", PR + "abc")
        self.refused("pr", "add", PR.replace("/pull/", "/issues/"))

    def test_the_last_check_names_the_way_out_when_the_pr_list_is_empty(self):
        """Found by the blind checker in round 4: the only PR was closed and removed, and the close showed no way out."""
        self.walk_to("close")
        self.fill("close")
        self.ok("pr", "remove", PR, "--reason", "The PR was closed without a merge.", gh=fake_gh(author="dana"))
        out = self.refused("done", "close", "--note", LONG_NOTE)
        self.assertIn("pr: No PR is recorded", out)
        self.assertIn("With a new PR: taskflow pr add <url>.", out)
        self.assertIn('With no PR at all: taskflow back pr --reason "<why>", then taskflow skip pr --reason "<why>". '
                      "The steps after it are open again then.", out)

    def test_after_back_the_close_needs_a_new_handoff_and_not_only_a_new_plan(self):
        """Found by the blind checker of the last diff: PLAN.md became a proof file of step 11, and step 6 changes it."""
        self.walk_to("close")
        self.fill("close")
        self.ok("back", "qa", "--reason", "QA row 2 was tested on the wrong build.")
        write(self.task_dir, "QA-MATRIX.md", QA_MATRIX + "| 3 | Cart | pass | n/a | |\n")
        self.done()
        write(self.task_dir, "PLAN.md", PLAN_DONE + "\nRound 2 is done.\n")
        self.assertIn('opened again by "back"', self.refused("done", "close", "--note", LONG_NOTE))
        write(self.task_dir, "HANDOFF.md", read(self.task_dir, "HANDOFF.md") + "\nRound 2: QA row 2 passes on the right build.\n")
        self.ok("done", "close", "--note", LONG_NOTE)

    def test_skip_also_notes_a_gate_change(self):
        self.walk_to("pr")
        state = self.state()
        state["workflow_sha"] = "an-older-id"
        taskflow.write_state(self.task_dir, state)
        self.ok("skip", "pr", "--reason", "No PR: the change is a local script.")
        self.assertIn("[workflow] gates changed", read(self.task_dir, "LOG.md"))

    def test_changed_gates_do_not_ask_github_and_do_not_name_the_step_that_back_opens(self):
        """Found by the blind checker of the last diff: with gh down, "these closed steps do not pass now" was not true."""
        self.walk_to("close")
        state = self.state()
        state["workflow_sha"] = "an-older-id"
        taskflow.write_state(self.task_dir, state)
        os.remove(os.path.join(self.task_dir, "QA-MATRIX.md"))
        out = self.ok("back", "qa", "--reason", "The QA matrix was lost, I make it again.", gh=fake_gh(view=None))
        self.assertNotIn("do not pass now", out)
        log = read(self.task_dir, "LOG.md")
        self.assertIn("[workflow] gates changed", log)
        self.assertNotIn("closed steps to repair", log)

    def test_the_close_gate_and_the_guard_use_the_same_patterns(self):
        real_home = pwd.getpwuid(os.getuid()).pw_dir  # each test has a temp HOME
        guard_file = os.path.join(real_home, ".agents/hooks/guard/guard.py")
        if not os.path.exists(guard_file):
            self.skipTest("no guard on this computer")
        with open(guard_file) as f:
            guard_text = f.read()
        with open(gates.__file__) as f:
            gates_text = f.read()

        def block(text):
            start = text.index("GIVES_THE_USER_A_STEP = [")
            return text[start:text.index("\n\n\n", text.index("def gives_the_user_a_step", start))].strip()
        self.assertEqual(block(gates_text), block(guard_text))

    def test_the_close_refuses_work_for_the_user(self):
        """User, 2026-11-23: "I'm not going to use anything". The report hands the user no command and no step."""
        self.walk_to("close")
        handoff = HANDOFF_RESEARCH + OPEN_POINTS + CLOSE_SECTIONS.replace("Click Merge on the PR.\n", "")
        for bad in ("Delete one file.\n```shell\nrm ~/x.json\n```\n", "Run it in your terminal: `taskflow trust`.\n",
                    "You need to do the dark mode check.\n", "Command: python3 install.py --remove\n",
                    "One file is left for you to delete.\n", "5 QA points need a person.\n", "You should run install.py.\n",
                    "Could you run install.py?\n", "You need to run install.py, it is not done yet.\n", "Delete ~/x.json.\n",
                    "Run python3 install.py.\n"):
            write(self.task_dir, "HANDOFF.md", handoff + bad)
            out = self.refused("done", "close", "--note", LONG_NOTE)
            self.assertIn('HANDOFF.md > "Open for the user": "', out, bad)
            self.assertIn("The user gives the task and does nothing else", out, bad)
        for good in ("Can I merge PR 12 now?", "Can I run this migration on the test site now?",
                     "Nothing. I reran this check myself in a terminal.", "Nothing. I fixed the `Command:` label bug.",
                     "The command: python3 x ran and passed.", "OK to send the draft to Dana?",
                     "Only you can accept the changed state file: it changed outside taskflow.",
                     "Only you can accept the changed state file. Please run the trust command with a reason.",
                     'The rule says "you need to run" is not allowed here.',
                     "Please sign in to Slack in Chrome, then I send the draft.", "Nothing. All steps are done."):
            write(self.task_dir, "HANDOFF.md", handoff + good + "\n")
            self.assertEqual(self.run_cli("check")[0], 0, good)
        self.ok("done", "close", "--note", LONG_NOTE)

    def test_a_fill_left_in_a_section_with_no_gate_stops_the_close(self):
        """Found by the blind checker in round 4: "People" is in no gate, so a complete task still had its (fill)."""
        self.walk_to("close")
        self.fill("close")
        handoff = read(self.task_dir, "HANDOFF.md")
        write(self.task_dir, "HANDOFF.md", handoff + "## People\n(fill) Who gave the task. Who owns what.\n")
        lines = len(handoff.splitlines())
        refused = self.refused("done", "close", "--note", LONG_NOTE)
        self.assertIn(f"HANDOFF.md: still has (fill) at line {lines + 2}. In a section that no gate reads, the word in `backticks` is fine.", refused)
        write(self.task_dir, "HANDOFF.md", handoff + "## People\n" + "(fill) a line\n" * 8)
        self.assertIn(" and 3 more", self.refused("done", "close", "--note", LONG_NOTE))
        people = "## People\nDana gave the task. Alex owns the card.\n"
        write(self.task_dir, "HANDOFF.md", handoff + people + "```\n(fill) a code block that never closes\n")
        self.assertIn("still has (fill)", self.refused("done", "close", "--note", LONG_NOTE), "a code block hides nothing")
        write(self.task_dir, "HANDOFF.md", handoff + people + "The gate refuses the text `(fill)`, also as ``(fill)``.\n")
        self.ok("done", "close", "--note", LONG_NOTE)

    def test_every_fill_line_of_every_template_is_refused_before_the_task_is_complete(self):
        self.walk_to("close")
        self.fill("close")
        for name in taskflow.template_files():
            filled, heading = read(self.task_dir, name), ""
            for line in read(taskflow.TEMPLATES_DIR, name).splitlines():
                heading = line if line.startswith("#") else heading
                if gates.PLACEHOLDER not in line:
                    continue
                under_its_heading = filled.replace(heading, heading + "\n" + line, 1)
                write(self.task_dir, name, under_its_heading if heading in filled else f"{filled}\n{heading}\n{line}\n")
                self.refused("done", "close", "--note", LONG_NOTE)
                write(self.task_dir, name, filled)
        self.ok("done", "close", "--note", LONG_NOTE)

    def test_a_late_pr_takes_a_free_session_back(self):
        self.walk_to(None)
        self.assertIsNone(taskflow.read_session())
        self.ok("--task", "Label Move", "pr", "add", "https://github.com/acme/shop/pull/13")
        self.assertEqual(taskflow.bound_task_dir(), self.task_dir)
        self.assertEqual(self.current(), "pr")

    def test_a_session_can_leave_a_task_that_cannot_be_read(self):
        """Found by the context checker in round 2: with a refused state, pause, start and resume all failed."""
        self.start()
        with open(os.path.join(self.task_dir, STATE_NAME), "w") as f:
            f.write("{not json")
        self.assertIn("its state cannot be read", self.refused("start", "Other Task"))
        self.assertIn("the task log was not written", self.ok("pause", "--reason", REASON))
        self.ok("start", "Other Task")

    def test_a_session_gets_free_when_its_task_folder_is_gone(self):
        """Found by the blind checker in round 3: no command freed a session after its task folder was deleted."""
        self.start()
        self.ok("pause", "--reason", REASON)
        shutil.rmtree(self.task_dir)
        self.assertIn("This session is free now", self.ok("pause", "--reason", REASON))
        self.assertIsNone(taskflow.read_session())

    def test_a_note_with_a_byte_that_is_not_text(self):
        self.start()
        self.fill("intake")
        self.ok("done", "intake", "--note", "Read the thread \udcff and checked every link in it.")

    def test_pause_and_resume_write_in_the_right_task_log(self):
        """Found by both checkers in round 2: the pause reason of one task went into the log of another."""
        self.start()
        self.assertIn("pause works on the task of this session", self.refused("--task", "Other Task", "pause", "--reason", REASON))
        self.ok("pause", "--reason", "Reason of the first task, the label move.")
        self.ok("start", "Other Task")
        self.ok("pause", "--reason", "Reason of the second task, the other one.")
        self.refused("pause", "--reason", REASON)
        self.ok("resume", "Label Move")
        self.assertNotIn("second task", read(self.task_dir, "LOG.md"))

    def test_a_file_a_missing_session_id_and_the_tasks_root(self):
        write(os.environ["TASKFLOW_TASKS_DIR"], "notes.txt", "a file")
        out = self.refused("start", os.path.join(os.environ["TASKFLOW_TASKS_DIR"], "notes.txt"))
        self.assertIn("is a file, not a folder", out)
        self.assertNotIn("Traceback", out)
        for name in ("~", "~/", os.environ["TASKFLOW_TASKS_DIR"]):
            self.assertNotIn("Traceback", self.refused("adopt", name))
        self.assertIn("holds task folders", self.refused("adopt", "~/"))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.assertIn("No session id here", self.ok("start", "Unbound Task"))

    def test_a_change_of_the_gates_is_written_in_the_log(self):
        self.walk_to("research")
        state = self.state()
        state["workflow_sha"] = "an-older-id"
        taskflow.write_state(self.task_dir, state)
        self.fill("research")
        self.done()
        self.assertIn("[workflow] gates changed", read(self.task_dir, "LOG.md"))

    def test_the_gate_id_changes_with_a_gate_and_not_with_a_rule_text(self):
        workflow = taskflow.load_workflow()
        before = taskflow.workflow_sha()
        workflow["steps"][0]["rules"].append("A new lesson from a task.")
        with mock.patch.object(taskflow, "load_workflow", return_value=workflow):
            self.assertEqual(taskflow.workflow_sha(), before)
            workflow["steps"][0]["gate"][0]["min_chars"] = 1
            self.assertNotEqual(taskflow.workflow_sha(), before)

    def test_a_template_edit_changes_the_gate_id(self):
        """Found by the context checker in round 2: a shorter template made a gate weaker, with no log line."""
        before = taskflow.workflow_sha()
        copy = os.path.join(self.root, "templates")
        shutil.copytree(taskflow.TEMPLATES_DIR, copy)
        write(copy, "PLAN.md", "# Plan\n")
        with mock.patch.object(taskflow, "TEMPLATES_DIR", copy):
            self.assertNotEqual(taskflow.workflow_sha(), before)

    def test_status_shows_every_step(self):
        self.walk_to("research")
        out = self.ok("status")
        self.assertIn("[x]  1 Read the task", out)
        self.assertIn("[>]  2 Check what exists today", out)
        self.assertEqual(out.count("\n["), 11)

    def test_six_processes_close_one_step_and_only_one_wins(self):
        """The blind checker saw that the task lock had no test. Two sessions on one task is a real case (a fork)."""
        self.start()
        self.fill("intake")
        command = [sys.executable, taskflow.__file__, "--task", "Label Move", "done", "intake", "--note", LONG_NOTE]
        runs = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(6)]
        results = [(run.wait(), run.stdout.read() + run.stderr.read()) for run in runs]
        for run in runs:
            run.stdout.close()
            run.stderr.close()
        self.assertEqual(sorted(code for code, _ in results), [0, 1, 1, 1, 1, 1])
        for code, out in results:
            self.assertNotIn("Traceback", out)
            if code:
                self.assertIn('The current step is "research"', out)
        self.assertEqual(self.current(), "research")
        self.assertEqual(read(self.task_dir, "LOG.md").count("[workflow] done:"), 1)

    def test_whole_flow_ends_complete_and_frees_the_session(self):
        self.walk_to(None)
        state = self.state()
        self.assertTrue(all(step["status"] == "done" for step in state["steps"].values()))
        page = read(self.task_dir, "storyboard.html")
        self.assertIn("Complete. All steps are done.", page)
        self.assertIn(PR, page)
        self.assertEqual(read(self.task_dir, "LOG.md").count("[workflow] done:"), 11)
        self.assertIsNone(taskflow.read_session(), "a finished task must not hold the session")
        self.assertIn("All steps are done already", self.refused("--task", "Label Move", "done", "close", "--note", LONG_NOTE))


class StateFile(TempTasks):
    def hand_edit(self, text):
        with open(os.path.join(self.task_dir, STATE_NAME), "w") as f:
            f.write(text)

    def test_a_state_changed_outside_taskflow_is_refused_until_the_user_trusts_it(self):
        """Found by both checkers: the hook cannot see every write. So the engine checks a hash of its own file."""
        self.walk_to("research")
        state = self.state()
        for step in taskflow.load_workflow()["steps"]:
            state["steps"][step["id"]] = {"status": "done"}
        self.hand_edit(json.dumps(state))
        for command in (("next",), ("status",), ("check",), ("done", "research", "--note", LONG_NOTE)):
            self.assertIn("was changed outside taskflow", self.refused(*command))
        self.assertIn("cannot be read", self.ok("status", "--all"))
        trust = ("trust", "--reason", "I restored the file from git after a wrong stash.")
        with mock.patch.object(taskflow, "run_in_a_terminal", return_value=False):
            self.assertIn("only in the user's own terminal", self.refused(*trust), "found live: a script file could run trust")
        with mock.patch.object(taskflow, "run_in_a_terminal", return_value=True):
            self.refused("trust")
            self.ok(*trust)
        self.assertIn("[workflow] trust: the user accepted", read(self.task_dir, "LOG.md"))
        self.ok("status")

    def test_broken_json_gives_a_clear_message_and_other_tasks_still_list(self):
        self.start()
        self.ok("pause", "--reason", REASON)
        self.ok("start", "Second Task")
        for broken in ("{not json", "[]", '{"steps": []}'):
            self.hand_edit(broken)
            out = self.refused("--task", "Label Move", "status")
            self.assertTrue("is not valid JSON" in out or "does not hold a task state" in out, broken)
            self.assertNotIn("Traceback", out)
        listing = self.ok("status", "--all")
        self.assertIn("Label Move: cannot be read", listing)
        self.assertIn("Second Task: step 1 of 11", listing)

    def test_a_state_with_no_seal_is_refused(self):
        """Found by both checkers in round 2: with no hash file there was no check at all (fail open)."""
        os.makedirs(self.task_dir)
        self.hand_edit(json.dumps({"task": "Label Move", "steps": {"intake": {"status": "done"}}}))
        self.assertIn("has no seal", self.refused("--task", "Label Move", "status"))
        self.assertIn("Label Move: cannot be read (WORKFLOW.json has no seal)", self.ok("status", "--all"))

    def test_an_older_state_that_comes_back_is_refused(self):
        """Found by the context checker in round 3: a copy from before `back` passed, and the `back` was gone."""
        self.walk_to("review")
        old_state = read(self.task_dir, STATE_NAME)
        self.ok("back", "build", "--reason", "The blind checker found a real bug in the card.")
        self.hand_edit(old_state)
        out = self.refused("status")
        self.assertIn("is an older state of this task", out)
        self.assertIn("Putting the newer file back also works", out)
        self.assertIn("trust", out)
        with mock.patch.object(taskflow, "run_in_a_terminal", return_value=True):
            self.ok("trust", "--reason", "I put the old file back on purpose, after a wrong back.")
        self.assertEqual(self.current(), "review")

    def test_trust_in_the_same_folder_keeps_the_id_so_the_state_from_before_the_trust_stays_refused(self):
        """Found by the blind checker of the last diff: every trust gave a new id, and the old id's record let the
        state from before the trust come back with no question."""
        self.walk_to("research")
        older = read(self.task_dir, STATE_NAME)
        self.fill("research")
        self.done()
        newest = read(self.task_dir, STATE_NAME)
        self.hand_edit(older)
        self.assertIn("is an older state of this task", self.refused("status"))
        with mock.patch.object(taskflow, "run_in_a_terminal", return_value=True):
            self.ok("trust", "--reason", "I restored the file from git after a wrong stash.")
        self.assertEqual(self.state()["id"], json.loads(older)["id"])
        self.hand_edit(newest)
        self.assertIn("is an older state of this task", self.refused("status"))

    def test_the_hint_for_another_task_shows_where_the_task_name_goes(self):
        """Found by the context checker in round 3: the hint said 'Add --task', and `next --task X` then failed."""
        self.start()
        self.ok("pause", "--reason", REASON)
        self.assertIn('taskflow --task "<name>" <command>', self.refused("next"))

    def test_the_seal_moves_with_the_folder_but_not_to_another_engine(self):
        self.walk_to("research")
        moved = os.path.join(self.root, "moved", "Label Move")
        os.makedirs(os.path.dirname(moved))
        os.rename(self.task_dir, moved)
        self.assertIn("[>]  2 Check what exists today", self.ok("--task", moved, "status"))
        with mock.patch.dict(os.environ, {"TASKFLOW_STATE_DIR": os.path.join(self.root, "other-state")}):
            self.assertIn("was changed outside taskflow", self.refused("--task", moved, "status"))

    def test_a_state_with_missing_keys_or_an_unknown_status_still_works(self):
        os.makedirs(self.task_dir)
        write(self.task_dir, "LOG.md", "")
        taskflow.write_state(self.task_dir, {"task": "Label Move", "steps": {"intake": {"status": "weird"}}})
        self.assertIn("[>]  1 Read the task", self.ok("--task", "Label Move", "status"))
        self.ok("--task", "Label Move", "pr", "add", PR)
        self.assertIn("Step 1 of 11", read(self.task_dir, "storyboard.html"))

    def test_a_renamed_folder_and_a_reused_name_are_not_older_states(self):
        """Found by the blind checker in round 3: rename, work, rename back gave 'an older state'."""
        self.walk_to("research")
        moved = os.path.join(os.environ["TASKFLOW_TASKS_DIR"], "Label Move 2")
        os.rename(self.task_dir, moved)
        write(moved, "HANDOFF.md", HANDOFF_RESEARCH)
        self.ok("--task", "Label Move 2", "done", "research", "--note", LONG_NOTE)
        os.rename(moved, self.task_dir)
        self.assertIn("[>]  3 Close the open points", self.ok("--task", "Label Move", "status"))
        shutil.rmtree(self.task_dir)
        self.ok("pause", "--reason", REASON)
        self.ok("start", "Label Move")
        self.assertEqual(self.current(), "intake")

    def test_a_hand_repair_with_a_wrong_inner_shape_is_refused_before_it_is_sealed(self):
        """Found by the blind checker in round 3: such a file crashed later commands, also after `trust`."""
        self.start()
        good = self.state()
        for wrong in ({"steps": {"intake": "done"}}, {"waiting": "user"}, {"history": ["text"]}, {"prs": [1]},
                      {"waiting": {"on": "user"}}):
            self.hand_edit(json.dumps({**good, **wrong}))
            with mock.patch.object(taskflow, "run_in_a_terminal", return_value=True):
                out = self.refused("trust", "--reason", "I repaired the file by hand, please accept it.")
            self.assertIn("does not hold a task state", out, wrong)
            self.assertIn("It needs: steps (name to object)", out)
            self.assertNotIn("Traceback", out)

    def test_a_typo_in_the_steps_file_gives_one_clear_line(self):
        workflow = taskflow.load_workflow()
        self.assertEqual(taskflow.workflow_problem(workflow), "")
        del workflow["steps"][0]["do"]
        self.assertIn('a step has no "do"', taskflow.workflow_problem(workflow))
        workflow = taskflow.load_workflow()
        workflow["steps"][2]["gate"].append({"type": "magic"})
        self.assertIn("unknown type: magic", taskflow.workflow_problem(workflow))
        self.assertIn('a "steps" list', taskflow.workflow_problem({"steps": {}}))
        typo = taskflow.load_workflow()
        typo["steps"][0]["gate"][0]["headng"] = typo["steps"][0]["gate"][0].pop("heading")
        self.assertIn('step "intake": a "section" gate has no "heading"', taskflow.workflow_problem(typo))
        typo = taskflow.load_workflow()
        table = next(check for step in typo["steps"] for check in step["gate"] if "column" in check)
        table["colum"] = table.pop("column")
        self.assertIn('a "table" gate has an unknown key "colum"', taskflow.workflow_problem(typo))
        del table["colum"], table["filled"]
        self.assertIn('a "table" gate needs "column" or "filled"', taskflow.workflow_problem(typo))
        table["filled"] = []
        self.assertIn('"filled" in a "table" gate must be a list with at least one value', taskflow.workflow_problem(typo))
        del table["filled"]
        table["column"] = "Status"
        del table["allowed"]
        self.assertIn('a "table" gate with "column" needs "allowed"', taskflow.workflow_problem(typo))
        typo = taskflow.load_workflow()
        no_fill = next(check for step in typo["steps"] for check in step["gate"] if check["type"] == "no_placeholder")
        no_fill["files"] = "HANDOFF.md"
        self.assertIn('"files" in a "no_placeholder" gate must be a list', taskflow.workflow_problem(typo))
        typo = taskflow.load_workflow()
        report = next(check for step in typo["steps"] for check in step["gate"] if "after_step" in check)
        report["after_step"] = "afterr"
        self.assertIn('"after_step" names a step that is not in the file: afterr', taskflow.workflow_problem(typo))
        self.start()
        del workflow["steps"][2]["gate"][-1]
        del workflow["steps"][0]["goal"]
        broken = os.path.join(self.root, "workflow.json")
        with open(broken, "w") as f:
            json.dump(workflow, f)
        with mock.patch.object(taskflow, "WORKFLOW_FILE", broken):
            out = self.refused("next")
        self.assertIn('is not right: a step has no "goal"', out)
        self.assertNotIn("Traceback", out)

    def test_the_last_check_finds_a_step_that_was_skipped_by_force(self):
        self.walk_to("close")
        state = self.state()
        state["steps"]["intake"] = {"status": "skipped", "reason": "forced"}
        taskflow.write_state(self.task_dir, state)
        self.assertIn("intake: is marked skipped, but this step cannot be skipped", self.refused("audit"))

    def test_a_copied_task_folder_gets_its_own_id_when_the_user_trusts_it(self):
        """Found by the context checker in round 4: a copy and its original refused each other, again and again."""
        self.walk_to("research")
        copy = self.task_dir + " Copy"
        shutil.copytree(self.task_dir, copy)
        self.fill("research")
        self.done()
        self.assertIn("is an older state of this task", self.refused("--task", "Label Move Copy", "status"))
        with mock.patch.object(taskflow, "run_in_a_terminal", return_value=True):
            self.ok("--task", "Label Move Copy", "trust", "--reason", "This copy is a new task of its own.")
        self.assertIn("[>]  2 Check what exists today", self.ok("--task", "Label Move Copy", "status"))
        self.assertIn("[>]  3 Close the open points", self.ok("status"))
        self.fill("open-points")
        self.done()
        self.assertIn("[>]  2 Check what exists today", self.ok("--task", "Label Move Copy", "status"))

    def test_a_copy_whose_original_is_gone_keeps_its_id(self):
        self.walk_to("research")
        copy = self.task_dir + " Copy"
        shutil.copytree(self.task_dir, copy)
        self.fill("research")
        self.done()
        shutil.rmtree(self.task_dir)
        with mock.patch.object(taskflow, "run_in_a_terminal", return_value=True):
            self.ok("--task", "Label Move Copy", "trust", "--reason", "The first folder is deleted. This one is the task now.")
        self.assertEqual(taskflow.read_state(copy)["id"], json.loads(read(copy, STATE_NAME))["id"])
        self.assertEqual(len(os.listdir(os.path.join(self.state_dir, "tasks"))), 2, "one seal file and one folder file: one id")

    def test_a_done_mark_with_no_proof_is_found_by_the_last_check(self):
        """Found by the blind checker in round 2: a script can import the engine and save a forged, sealed state."""
        self.start()
        state = self.state()
        for step in taskflow.load_workflow()["steps"][:-1]:
            state["steps"][step["id"]] = {"status": "done"}
        taskflow.write_state(self.task_dir, state)
        self.fill("close")
        write(self.task_dir, "PLAN.md", read(self.task_dir, "PLAN.md").replace(gates.PLACEHOLDER, ""))
        self.assertEqual(self.current(), "close")
        out = self.refused("done", "close", "--note", LONG_NOTE)
        self.assertIn("The last check failed", out)
        for step_id in ("plan:", "before:", "review:", "pr:", "qa:"):
            self.assertIn(step_id, out)
        self.assertIn("NOT PASSED", self.refused("audit"))

    def test_the_last_check_passes_on_honest_work(self):
        self.walk_to("close")
        self.assertIn("PASS", self.ok("audit"))

    def test_a_broken_steps_file_gives_a_clear_message(self):
        self.start()
        broken = os.path.join(self.root, "workflow.json")
        with open(broken, "w") as f:
            f.write('{"steps": [')
        with mock.patch.object(taskflow, "WORKFLOW_FILE", broken):
            out = self.refused("status")
            self.assertIn("steps file", out)
            self.assertNotIn("Traceback", out)
            kind, text = hook.describe_session(SESSION)
            self.assertEqual(kind, "problem")
            self.assertIn("steps file", hook.stop({"hook_event_name": "Stop", "session_id": SESSION}))


class Board(TempTasks):
    def test_page_shows_the_step_the_wait_and_escapes_text(self):
        self.walk_to("plan")
        self.ok("wait", "--on", "user", "--what", "Is <b>this</b> plan OK for the shop & cart?")
        page = read(self.task_dir, "storyboard.html")
        self.assertIn("Step 4 of 11: Write the plan", page)
        self.assertIn("Waiting for you: Is &lt;b&gt;this&lt;/b&gt; plan OK for the shop &amp; cart?", page)
        self.assertEqual(page.count('class="chip done"'), 3)
        self.assertEqual(page.count('class="chip now"'), 1)


# ---------- the hook ----------

class Hook(TempTasks):
    def event(self, name, **more):
        return {"hook_event_name": name, "session_id": SESSION, **more}

    def prompt(self, text):
        return hook.user_prompt_submit(self.event("UserPromptSubmit", prompt=text))

    def test_prompt_reminds_the_step(self):
        self.walk_to("research")
        text = self.prompt("continue")
        self.assertIn('Task "Label Move" is on step 2 of 11: Check what exists today', text)
        self.assertIn("taskflow done <step>", text)

    def test_prompt_says_what_the_task_waits_for(self):
        self.walk_to("research")
        self.ok("wait", "--on", "user", "--what", "Which test site should I use for this?")
        text = self.prompt("use the demo site")
        self.assertIn("waits on user: Which test site should I use for this?", text)
        self.assertIn("taskflow resume", text)

    def test_prompt_keeps_reminding_a_paused_task(self):
        self.start()
        self.ok("pause", "--reason", REASON)
        text = self.prompt("what is next?")
        self.assertIn(f'Task "Label Move" is paused in this session: {REASON}', text)
        self.assertIn(hook.NEW_TASK_HINT, self.prompt("We have a new task from Dana"))

    def test_new_task_words_give_a_start_hint(self):
        self.assertEqual(self.prompt("We have a new Task, We got it from Sam"), hook.NEW_TASK_HINT)
        self.assertEqual(self.prompt("I have 2 new tasks for you"), hook.NEW_TASK_HINT)
        for text in ("thanks", "use the demo site", "what time is it?", "<task-notification>new task done</task-notification>",
                     "<system-reminder>fix the build</system-reminder>"):
            self.assertIsNone(self.prompt(text), text)

    def test_any_work_request_in_a_free_session_gives_the_start_hint(self):
        """User, 2026-11-23: "I want to give you a task and you will do all of the above and more." No magic words."""
        for text in ("fix the typo please", "https://acme.slack.com/archives/C1/p123", "Add a filter to the orders list",
                     "We need to fix the checkout", "I want you to fix the checkout",
                     "Review PR 8480", "Please investigate why the checkout button is broken", "can you build the export?"):
            self.assertEqual(self.prompt(text), hook.NEW_TASK_HINT, text)
        for text in ("what did you change?", "why did the build fail?", "is the fix in?", "where is the build log?",
                     "Change of plans", "what is the task status?", "yes, add it", "thanks, can you update me?",
                     "This session is being continued from a previous conversation. Please fix https://x.y/1",
                     "<!-- fix the build -->", "I logged in https://grafana.x/1",
                     "Make sure the tests cover it", "Test", "https://github.com/a/b/pull/1 Can I merge this?"):
            self.assertIsNone(self.prompt(text), text)
        self.start()
        self.assertNotIn("first `taskflow pause", self.prompt("fix the typo please"), "a work word alone is no new task")

    def test_a_new_task_while_one_is_open_says_pause_first(self):
        self.start()
        text = self.prompt("We have a new task from Dana")
        self.assertIn('Task "Label Move" is on step 1 of 11', text)
        self.assertIn("first `taskflow pause --reason", text)

    def test_a_finished_task_gives_the_hint_again(self):
        """Found by the context checker: a session bound to a complete task got no hint for the next task."""
        self.walk_to(None)
        self.assertEqual(self.prompt("We have a new task from Dana"), hook.NEW_TASK_HINT)
        self.assertIsNone(self.prompt("thanks"))

    def test_a_moved_task_folder_is_told_not_hidden(self):
        """Found by the blind checker: a renamed task folder made the hook go quiet."""
        self.start()
        os.rename(self.task_dir, self.task_dir + " old")
        self.assertIn(f"has no {STATE_NAME} now", self.prompt("continue"))
        self.assertIn(f"has no {STATE_NAME} now", hook.stop(self.event("Stop")))

    def test_a_state_changed_outside_is_told_to_the_agent(self):
        self.start()
        state = self.state()
        state["steps"]["intake"] = {"status": "done"}
        with open(os.path.join(self.task_dir, STATE_NAME), "w") as f:
            json.dump(state, f)
        self.assertIn("was changed outside taskflow", self.prompt("continue"))
        self.assertIn("Tell the user", hook.stop(self.event("Stop")))

    def test_stop_is_blocked_while_a_step_is_open(self):
        self.walk_to("plan")
        reason = hook.stop(self.event("Stop"))
        self.assertIn('Task "Label Move" is on step 4 of 11: Write the plan. The task is not complete.', reason)

    def test_stop_passes_the_second_time(self):
        self.walk_to("plan")
        self.assertIsNone(hook.stop(self.event("Stop", stop_hook_active=True)))

    def test_stop_passes_when_waiting_paused_or_another_session(self):
        self.walk_to("plan")
        self.assertIsNone(hook.stop({"hook_event_name": "Stop", "session_id": "another-session"}))
        self.ok("wait", "--on", "user", "--what", "Can I turn the toggle on for the test site?")
        self.assertIsNone(hook.stop(self.event("Stop")))
        self.ok("resume")
        self.assertIsNotNone(hook.stop(self.event("Stop")))
        self.ok("pause", "--reason", REASON)
        self.assertIsNone(hook.stop(self.event("Stop")))

    def test_stop_passes_when_the_workflow_is_complete(self):
        self.walk_to(None)
        self.assertIsNone(hook.stop(self.event("Stop")))

    def test_answer_has_the_shape_claude_code_reads(self):
        self.walk_to("plan")
        self.assertEqual(hook.answer(self.event("Stop"))["decision"], "block")
        out = hook.answer(self.event("UserPromptSubmit", prompt="hi"))["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "UserPromptSubmit")
        self.assertTrue(out["additionalContext"].startswith("[taskflow] "))
        target = os.path.join(self.task_dir, STATE_NAME)
        deny = hook.answer(self.event("PreToolUse", tool_name="Write", tool_input={"file_path": target}))
        self.assertEqual(deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(hook.answer(self.event("PostToolUse")))

    def run_hook(self, script, event):
        result = subprocess.run([sys.executable, script], input=json.dumps(event), capture_output=True, text=True)
        return result.returncode, result.stdout

    def test_a_broken_state_file_does_not_trap_the_session(self):
        self.start()
        with open(os.path.join(self.task_dir, STATE_NAME), "w") as f:
            f.write("{not json")
        code, out = self.run_hook(hook.__file__, self.event("Stop"))
        self.assertEqual(code, 0)
        self.assertIn("Tell the user", json.loads(out)["reason"])
        self.assertEqual(self.run_hook(hook.__file__, self.event("Stop", stop_hook_active=True)), (0, ""))

    def test_a_broken_engine_says_so_and_never_fails_a_tool_call(self):
        """Found by the context checker: a syntax error in gates.py gave exit 1 on every hook call."""
        copy = os.path.join(self.root, "engine")
        shutil.copytree(taskflow.ENGINE_DIR, copy, ignore=shutil.ignore_patterns("state", "__pycache__"))
        with open(os.path.join(copy, "gates.py"), "w") as f:
            f.write("def broken(:\n")
        script = os.path.join(copy, "hook.py")
        code, out = self.run_hook(script, self.event("UserPromptSubmit", prompt="hi"))
        self.assertEqual(code, 0)
        self.assertIn("engine", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        for name in ("PreToolUse", "Stop"):
            self.assertEqual(self.run_hook(script, self.event(name, tool_name="Bash", tool_input={"command": "ls"})), (0, ""))


class StateProtection(TempTasks):
    CWD = "/home/u/Projects"

    def problem(self, command):
        return hook.bash_problem(command, self.CWD)

    def test_writes_to_the_state_are_denied(self):
        """The first block is the old list. The second block is what the 2 checkers got through."""
        state = self.state_dir
        for command in (
            'echo "{}" > ' + STATE_NAME,
            "jq '.steps.qa.status=\"done\"' " + STATE_NAME + " > t && mv t " + STATE_NAME,
            'rm "Tasks/My Task/' + STATE_NAME + '"',
            "sed -i 's/todo/done/' Tasks/X/" + STATE_NAME,
            "cp /tmp/fake.json Tasks/X/" + STATE_NAME,
            "cd Tasks/X && git checkout -- " + STATE_NAME,
            "python3 fix.py | tee " + STATE_NAME,
            f"rm -rf {state}/sessions",
            f"rm -rf {os.path.dirname(state)}",
            f"cd {os.path.dirname(state)} && rm -rf {os.path.basename(state)}",
            "cat a.json >> ./" + STATE_NAME,

            "echo '{}' > \"Tasks/Login Role/" + STATE_NAME + '"',
            "cd Tasks/X && echo '{}' >" + STATE_NAME,
            "perl -pi -e 's/todo/done/' Tasks/X/" + STATE_NAME,
            "sed -Ei 's/todo/done/' Tasks/X/" + STATE_NAME,
            "python3 -c \"open('Tasks/X/" + STATE_NAME + "','w').write('{}')\"",
            "python3 - <<'EOF'\nopen('" + STATE_NAME + "', 'w').write('{}')\nEOF",
            "FOO=1 rm " + STATE_NAME,
            "LC_ALL=C rm Tasks/X/" + STATE_NAME,
            "if true; then rm " + STATE_NAME + "; fi",
            "git stash push -- Tasks/X/" + STATE_NAME,
            "truncate -s 0 Tasks/X/" + STATE_NAME,
            'bash -c "cat x > Tasks/X/' + STATE_NAME + '"',
            "python3 fix.py Tasks/X/" + STATE_NAME,
            "node -e \"require('fs').writeFileSync('" + STATE_NAME + "', '{}')\"",
        ):
            self.assertEqual(self.problem(command), hook.STATE_DENY, command)

    def test_round_2_writes_are_denied(self):
        """What the 2 checkers got through in round 2: comments, loose exemptions, glued redirects, pipes into a shell."""
        for command in (
            "# clean up\nrm Tasks/X/" + STATE_NAME,
            "echo a#b; rm Tasks/X/" + STATE_NAME,
            "python3 -c \"open('Tasks/X/" + STATE_NAME + "','w')\" unittest",
            "python3.12 -c \"open('Tasks/X/" + STATE_NAME + "','w')\"",
            "env python3 -c \"open('Tasks/X/" + STATE_NAME + "','w')\"",
            "python3 /tmp/other/taskflow.py Tasks/X/" + STATE_NAME,
            "cat f>Tasks/X/" + STATE_NAME,
            "echo '{}' >| Tasks/X/" + STATE_NAME,
            "echo '{}'>'Tasks/X/" + STATE_NAME + "'",
            "sort -o Tasks/X/" + STATE_NAME + " f",
            "sed --in-place=.bak s/a/b/ Tasks/X/" + STATE_NAME,
            "echo Tasks/X/" + STATE_NAME + " | xargs rm",
            "cat <<EOF | sh\nrm Tasks/X/" + STATE_NAME + "\nEOF",
            "taskflow status > Tasks/X/" + STATE_NAME,
            "echo `rm Tasks/X/" + STATE_NAME + "`",
        ):
            self.assertEqual(self.problem(command), hook.STATE_DENY, command)

    def test_wildcards_links_and_a_cd_in_brackets_are_followed_to_the_real_file(self):
        self.start()
        tasks, state = os.environ["TASKFLOW_TASKS_DIR"], self.state_dir
        link = os.path.join(self.root, "link")
        os.symlink(os.path.join(self.task_dir, STATE_NAME), link)
        for command in (
            f"rm {tasks}/Label*/WORKFLOW.jso?",
            f"rm {tasks}/Label*/WORK*",
            f"rm {os.path.dirname(state)}/stat?/seal.key",
            f"echo x > {link}",
            f"(cd /tmp && ls); rm -rf {os.path.basename(state)}",
        ):
            self.assertEqual(hook.bash_problem(command, os.path.dirname(state)), hook.STATE_DENY, command)
        self.assertIsNone(hook.bash_problem(f"rm {tasks}/Label*/PLAN*", self.root))
        self.assertIsNone(hook.bash_problem(f"cd /tmp && (cd {os.path.dirname(state)} && ls); rm -rf state", "/"),
                          "the cd inside the brackets ends at the closing bracket")
        self.assertIsNone(hook.bash_problem(f"cp {self.task_dir}/{STATE_NAME} /tmp/backup.json", self.root))
        self.assertIsNone(hook.bash_problem(f"cp {self.task_dir}/{STATE_NAME} {self.root}", self.root), "a backup copy")
        os.makedirs(os.path.join(tasks, "New Task"))
        for command in (f'cp "Label Move/{STATE_NAME}" "New Task/"', f"cp 'Label Move/{STATE_NAME}' ."):
            self.assertEqual(hook.bash_problem(command, tasks), hook.STATE_DENY,
                             "a copy into a folder under the tasks root makes a state file there")

    def test_round_2_normal_commands_pass(self):
        """What the 2 checkers found denied by mistake in round 2. The first one hit every session."""
        home = os.path.expanduser("~")
        for command, cwd in (
            ("mv /tmp/report.html ~", "/tmp"),
            ("mv x .", home),
            ("mv x ..", os.path.join(home, ".agents")),
            ("if [ -f Tasks/X/" + STATE_NAME + " ]; then echo yes; fi", home),
            ("if true; then cat Tasks/X/" + STATE_NAME + "; fi", home),
            ("[[ -f Tasks/X/" + STATE_NAME + " ]] && echo yes", home),
            ("for f in Tasks/*/" + STATE_NAME + "; do jq .task $f; done", home),
            ("time cat Tasks/X/" + STATE_NAME, home),
            ('gh pr comment 12 --body "' + STATE_NAME + ' is the state file."', home),
            ("echo a#b; ls", home),
            ("# this line only names Tasks/X/" + STATE_NAME + "\nls", home),
            ("tar czf /tmp/x.tgz ~/.agents/taskflow", home),
            ("npm test 2>&1 | tail -5", home),
        ):
            self.assertIsNone(hook.bash_problem(command, cwd), command)

    def test_round_3_normal_commands_pass(self):
        """What the context checker found denied by mistake in round 3."""
        home = os.path.expanduser("~")
        for command in (
            "mkdir -p /tmp/x/taskflow/state && python3 --version",
            "node -v && jq .task " + STATE_NAME,
            "bash -e ./build.sh && cat " + STATE_NAME,
            "ls src/taskflow/statements | xargs -n1 echo",
            'curl -s -d "{\\"q\\": \\"x\\"}" https://example.com && jq .task ' + STATE_NAME,
            "[[ -f HANDOFF.md && -f " + STATE_NAME + " ]] && echo both",
            'while read -r l; do echo "$l"; done < ' + STATE_NAME,
            "tar czf /tmp/t.tgz Tasks/X/" + STATE_NAME,
            "bash -c 'cd ~/.agents/taskflow && grep -n trust hook.py'",
            "timeout 60 python3 -m unittest discover -s ~/.agents/taskflow -k trust",
            "ls -la /proc/1/cwd",
            "git log --format=%h->%s -3",
        ):
            self.assertIsNone(hook.bash_problem(command, home), command)

    def test_round_3_writes_are_denied(self):
        for command in (
            'echo "say \\"hi\\"" && rm ' + STATE_NAME,
            'echo "a \\" b" && rm ' + STATE_NAME,
            "tar --extract -f backup.tgz Tasks/X/" + STATE_NAME,
            "tar xzf backup.tgz Tasks/X/" + STATE_NAME,
            "echo \"open('" + STATE_NAME + "','w')\" | python3",
            "perl -pe 's/todo/done/' -i Tasks/X/" + STATE_NAME,
            "bash -ec \"rm Tasks/X/" + STATE_NAME + '"',
        ):
            self.assertEqual(self.problem(command), hook.STATE_DENY, command)

    def test_work_in_a_task_folder_and_in_the_tool_folder_is_not_denied(self):
        """Found by the blind checker in round 3: 22 of 185 normal commands near the state were denied."""
        self.start()
        tool_folder = os.path.dirname(self.state_dir)
        for command, cwd in (
            ("zip -r t.zip *", self.task_dir),
            ("cp -r * /tmp/b/", self.task_dir),
            ("chmod 644 *", self.task_dir),
            ('find . -name "*.json" -exec wc -l {} +', self.task_dir),
            ("python3 -m json.tool " + STATE_NAME, self.task_dir),
            ("awk '{print $1}' " + STATE_NAME, self.task_dir),
            ("sort " + STATE_NAME, self.task_dir),
            ("base64 " + STATE_NAME, self.task_dir),
            ("cp " + STATE_NAME + " /tmp/", self.task_dir),
            ("git rm --cached " + STATE_NAME, self.task_dir),
            ("rsync --exclude " + STATE_NAME + " a/ b/", self.task_dir),
            ("tar --exclude=" + STATE_NAME + " -czf t.tgz dir", self.task_dir),
            ("sed -i 's/STATE.json/" + STATE_NAME + "/' README.md", self.task_dir),
            ("python3 -m pytest -k state", tool_folder),
            ('git stash push -m "state"', tool_folder),
            ('git -C "' + self.task_dir + '" status', "/tmp"),
        ):
            self.assertIsNone(hook.bash_problem(command, cwd), command)
        for command, cwd in (
            ("date -r " + STATE_NAME, self.task_dir),
            ("bat " + STATE_NAME, self.task_dir),
            ("shasum " + STATE_NAME, self.task_dir),
            ('export STATE="$PWD/' + STATE_NAME + '"', self.task_dir),
        ):
            self.assertIsNone(hook.bash_problem(command, cwd), command)
        for command, cwd in (
            ("perl -pi -e 's/a/b/' *.json", self.task_dir),
            ("dd if=/tmp/x.json of=" + STATE_NAME, self.task_dir),
            ("timeout 5 rm " + STATE_NAME, self.task_dir),
            ("rm *", self.task_dir),
            ("mv * /tmp/x/", self.task_dir),
            ("sed -i s/todo/done/ *", self.task_dir),
            ("sort -o " + STATE_NAME + " f", self.task_dir),
            ("rm -rf state", tool_folder),
            ('git -C "' + self.task_dir + '" checkout -- ' + STATE_NAME, "/tmp"),
        ):
            self.assertEqual(hook.bash_problem(command, cwd), hook.STATE_DENY, command)

    def test_mv_into_a_folder_above_the_state_is_fine_and_moving_that_folder_away_is_not(self):
        """The blind checker saw that the old test ran with the state folder in /tmp, so it tested nothing."""
        self.start()
        above = os.path.dirname(self.state_dir)
        self.assertIsNone(hook.bash_problem(f"mv /tmp/report.html {above}", "/tmp"))
        self.assertIsNone(hook.bash_problem("mv /tmp/report.html .", above))
        self.assertEqual(hook.bash_problem(f"mv {above} /tmp/elsewhere", "/tmp"), hook.STATE_DENY)
        self.assertEqual(hook.bash_problem(f"rm -rf {above}", "/tmp"), hook.STATE_DENY)

    def test_a_very_long_line_with_no_state_in_it_is_not_read_word_by_word(self):
        """Found by the blind checker in round 3: one 500 KB word took 5 seconds, 1 MB took 23 (the limit is 10)."""
        started = time.time()
        self.assertIsNone(hook.bash_problem("echo '" + "QUJD" * 300_000 + "' | base64 -d > /tmp/f", "/tmp"))
        self.assertLess(time.time() - started, 1.0)
        long_and_bad = "echo '" + "QUJD" * 20_000 + "' > Tasks/X/" + STATE_NAME
        self.assertEqual(hook.bash_problem(long_and_bad, "/tmp"), hook.STATE_DENY)

    def test_round_4_reads_and_work_in_another_folder_pass(self):
        """What the blind checker found denied by mistake in round 4."""
        self.start()
        for command in (
            "# what's the step?\nls; cat " + STATE_NAME,
            "(cd /tmp && ls)# it's done\ncat " + STATE_NAME,
            "(ls)#rm " + STATE_NAME,
            "read -r first < " + STATE_NAME,
            "sha512sum " + STATE_NAME,
            "cksum " + STATE_NAME,
            "awk '{print $1}' " + STATE_NAME,
            "zip backup.zip " + STATE_NAME,
            "cat \\\n  " + STATE_NAME,
            "'node\n' build.js",
            "node\\\n build.js",
            'cd "$SCRATCH" && python3 ' + hook.ENGINE_FILE + " status",
            "perl -MList::Util=sum -ne 'print' *.json",
            "perl -Ilib -ne 'print' *.json",
        ):
            self.assertIsNone(hook.bash_problem(command, self.task_dir), command)

    def test_round_4_writes_are_denied(self):
        """What the blind checker got through in round 4, and what I found when I read the fix again."""
        self.start()
        for command in (
            "# it's stale\ncd . && rm " + STATE_NAME,
            'cd "$TASK" && rm ' + STATE_NAME,
            'cd "$SCRATCH" && rm -rf ' + self.state_dir,
            "[[ -f " + STATE_NAME + " ]] && rm " + STATE_NAME,
            "echo [[ && rm " + STATE_NAME,
            'echo "[[" && rm ' + STATE_NAME,
            "echo ${#files[@]}; rm " + STATE_NAME,
            "(ls)# don't\nsed -i 's/ORIG/NEW/' " + STATE_NAME + " # it's fixed",
            "(echo a)#b'\nrm " + STATE_NAME + "\n#'",
            "if (true)#'\nthen rm " + STATE_NAME + "\nfi #'",
            "case x in x)#'\nrm " + STATE_NAME + "\n#'\n;; esac",
            "echo \\ #b; rm " + STATE_NAME,
            "echo a #b\\\nrm " + STATE_NAME,
            "awk -i inplace '1' " + STATE_NAME,
            "zip -m old.zip " + STATE_NAME,
            "zip -rm old.zip " + STATE_NAME,
            "zip --move old.zip " + STATE_NAME,
            "rm WORK\\\nFLOW.json",
            "rm \\\n  " + STATE_NAME,
            "timeout -k 5 10 rm " + STATE_NAME,
            'timeout "$T" truncate -s 0 ' + STATE_NAME,
            "timeout $LIMIT shred -n 3 " + STATE_NAME,
            "zip -rm /tmp/old.zip *",
            'cd "$TASK" && sort --output=' + STATE_NAME + " /tmp/forged.json",
            "cd - && sort --output=" + STATE_NAME + " /tmp/forged.json",
            'cd "$X" && curl -s https://example.com/x --output=' + STATE_NAME,
            'cd "$TASK" && dd if=/tmp/forged.json of=' + STATE_NAME,
            'cd "$X" && cp /tmp/' + STATE_NAME + " .",
            "[[ -f x ]]>/dev/null && rm " + STATE_NAME,
            "[[ -f x ]]>>log && rm " + STATE_NAME,
            "if [[ -f x ]]</dev/null && rm " + STATE_NAME + "; then echo gone; fi",
            'python3 -m json.tool "<" ' + STATE_NAME,
            "python3 -m json.tool \\< " + STATE_NAME,
            "awk -iinplace '1' " + STATE_NAME,
            "awk --include=inplace '1' " + STATE_NAME,
        ):
            self.assertEqual(hook.bash_problem(command, self.task_dir), hook.STATE_DENY, command)
        tool_folder, name = os.path.dirname(self.state_dir), os.path.basename(self.state_dir)
        self.assertEqual(hook.bash_problem(f"zip -rm /tmp/s.zip {name}", tool_folder), hook.STATE_DENY)
        tasks = os.environ["TASKFLOW_TASKS_DIR"]
        for command in ("perl -pi -e 's/a/b/' Label*/*.json", "zip -m /tmp/x.zip Label*/*", "sed -i s/a/b/ Label*/W*"):
            self.assertEqual(hook.bash_problem(command, tasks), hook.STATE_DENY, command)
        self.assertIsNone(hook.bash_problem("tee /tmp/copy.log < hook.log", self.state_dir), "tee reads hook.log here")
        split_over_two_lines = 'taskflow \\\n  trust --reason "it is fine now"'
        self.assertEqual(hook.bash_problem(split_over_two_lines, self.task_dir), hook.TRUST_DENY)

    def test_harmless_lines_that_the_readme_lists_as_denied(self):
        """Known gaps. When one of them is fixed, take its line out here and out of the README."""
        self.start()
        for command in (
            "timeout 5 cat " + STATE_NAME,
            "python3 -m json.tool < " + STATE_NAME,
            "if [[ -f HANDOFF.md && -f " + STATE_NAME + " ]]; then echo ok; fi",
            'cd "$SCRATCH" && rm -rf *',
        ):
            self.assertEqual(hook.bash_problem(command, self.task_dir), hook.STATE_DENY, command)

    def test_pushd_is_followed_like_cd(self):
        self.start()
        folder, name = os.path.dirname(self.state_dir), os.path.basename(self.state_dir)
        self.assertIsNone(hook.bash_problem(f"pushd /tmp && rm -rf {name}", folder))
        self.assertEqual(hook.bash_problem(f"pushd {folder} && rm -rf {name}", "/tmp"), hook.STATE_DENY)

    def test_plain_words_are_not_files_when_the_shell_stands_in_the_state_folder(self):
        """Found live: in the state folder, `awk '{print $4}'` was denied, because any word is 'inside' it."""
        self.start()
        state = self.state_dir
        self.assertIsNone(hook.bash_problem("grep PreToolUse hook.log | awk '{print $4}' | sort | uniq -c", state))
        self.assertIsNone(hook.bash_problem("touch notes-for-later", state))
        for command in ("rm seal.key", "rm -rf sessions", "echo x > sessions/new.json"):
            self.assertEqual(hook.bash_problem(command, state), hook.STATE_DENY, command)

    def test_the_hook_and_the_engine_use_the_same_state_file_name(self):
        self.assertEqual(hook.STATE_FILE_NAME, taskflow.STATE_FILE)

    def test_reads_and_normal_commands_pass(self):
        """The second block is what the 2 checkers found denied by mistake."""
        for command in (
            "cat Tasks/X/" + STATE_NAME,
            "jq .steps Tasks/X/" + STATE_NAME + " 2>&1 | head -20",
            "cp Tasks/X/" + STATE_NAME + " /tmp/backup.json",
            'taskflow done close --note "Closed the step, ' + STATE_NAME + ' shows it."',
            "grep -c todo " + STATE_NAME + " > /tmp/count.txt",
            "git status && git diff " + STATE_NAME,
            "rm /tmp/other.json; ls Tasks/X/" + STATE_NAME,
            f"ls {self.state_dir}",
            "echo hello > notes.txt",
            "sed -n '1,5p' Tasks/X/" + STATE_NAME,
            "find Tasks -name " + STATE_NAME,
            "python3 -m unittest test_taskflow.py",
            "python3 ~/.agents/taskflow/taskflow.py --task X status",

            'git commit -m "state -> Tasks/X/' + STATE_NAME + '"',
            'git add "Tasks/My Task/' + STATE_NAME + '" && git commit -m "task state; rm nothing"',
            'grep -rn "=> Tasks/X/' + STATE_NAME + '" docs/',
            "cat > notes.md <<'EOF'\nrm " + STATE_NAME + " is denied\nEOF",
            "git restore --staged Tasks/X/" + STATE_NAME,
            "git log --grep reset -- Tasks/X/" + STATE_NAME,
            "rm /tmp/taskflow/statement.txt",
            "grep trust ~/.agents/taskflow/taskflow.py",
            "LC_ALL=C grep -c todo Tasks/X/" + STATE_NAME,
            "cat > README.md <<'EOF'\nThe state is " + STATE_NAME + ".\nEOF\npython3 install.py | head -4",  # found live
        ):
            self.assertIsNone(self.problem(command), command)

    def test_only_the_user_runs_trust(self):
        for command in ('taskflow --task X trust --reason "the file looks right to me"',
                        'timeout -k 5 10 taskflow trust --reason "the file is fine"',
                        'timeout --kill-after 5 10 taskflow trust --reason "the file is fine"',
                        'timeout 10 taskflow trust --reason "the file is fine"',
                        'cd Tasks && python3 ~/.agents/taskflow/taskflow.py trust --reason "it is fine now"',
                        'FOO=1 taskflow trust --reason "the file looks right to me"',
                        "# ok\ntaskflow --task X trust --reason 'it is fine now, I looked'",
                        'script -qc "taskflow trust --reason fine" /dev/null',
                        'bash -c "taskflow --task X trust --reason fine"'):
            self.assertEqual(self.problem(command), hook.TRUST_DENY, command)
        for command in ('taskflow done close --note "I trust this result after the check."',
                        "taskflow start trust",
                        'git commit -m "docs: taskflow trust is for the user"'):
            self.assertIsNone(self.problem(command), command)

    def test_file_tools_on_the_state_are_denied(self):
        for tool in hook.FILE_TOOLS:
            for path in ("/home/u/Tasks/X/" + STATE_NAME, os.path.join(self.state_dir, "sessions", "a.json")):
                for key in ("file_path", "notebook_path"):
                    event = {"tool_name": tool, "tool_input": {key: path}}
                    self.assertEqual(hook.pre_tool_use(event), hook.STATE_DENY, f"{tool} {key} {path}")
        for path in ("/home/u/Tasks/X/HANDOFF.md", "/home/u/src/taskflow/state.ts"):
            self.assertIsNone(hook.pre_tool_use({"tool_name": "Edit", "tool_input": {"file_path": path}}), path)
        self.assertIsNone(hook.pre_tool_use({"tool_name": "Read", "tool_input": {"file_path": "/x/" + STATE_NAME}}))


# ---------- the steps file we ship ----------

class ShippedWorkflow(unittest.TestCase):
    def setUp(self):
        self.workflow = taskflow.load_workflow()
        self.steps = self.workflow["steps"]
        self.ids = [step["id"] for step in self.steps]

    def test_every_step_is_complete(self):
        phases = {phase["id"] for phase in self.workflow["phases"]}
        for step in self.steps:
            for key in ("id", "phase", "title", "goal", "do", "gate"):
                self.assertTrue(step.get(key), f'{step.get("id")}: {key}')
            self.assertIn(step["phase"], phases)
            if step.get("can_skip"):
                self.assertTrue(step.get("skip_when"), step["id"])
        self.assertEqual(len(self.ids), len(set(self.ids)))

    def test_every_gate_check_is_known_and_points_back(self):
        for step in self.steps:
            for check in step["gate"]:
                self.assertIn(check["type"], gates.CHECKS)
                self.assertTrue(gates.describe(check))
                for key in ("after_step", "rows_at_least_step"):
                    if check.get(key):
                        self.assertLess(self.ids.index(check[key]), self.ids.index(step["id"]))
                if check["type"] == "table":
                    self.assertTrue(check.get("filled"), f'{step["id"]}: a table row must name its subject')
        with self.assertRaises(KeyError):
            gates.describe({"type": "unknown"})

    def new_task_folder(self, state):
        root = tempfile.mkdtemp(prefix="taskflow-test-")
        self.addCleanup(shutil.rmtree, root)
        for name in taskflow.template_files():
            taskflow.copy_template(name, root, state)
        return root

    def test_templates_do_not_pass_any_gate_as_they_are(self):
        """A new task folder must fail every gate until someone fills it."""
        state = {"task": "T", "created": "2026-01-01 00:00:00", "source": "s", "steps": {}, "prs": []}
        root = self.new_task_folder(state)
        for step in self.steps:
            self.assertTrue(gates.gate_problems(step, root, state), f'{step["id"]} passes on an empty template')

    def test_templates_do_not_pass_when_only_the_placeholder_is_deleted(self):
        state = {"task": "T", "created": "2026-01-01 00:00:00", "source": "s", "steps": {}, "prs": []}
        root = self.new_task_folder(state)
        for name in taskflow.template_files():
            text = read(root, name)
            write(root, name, text.replace(gates.PLACEHOLDER, ""))
        for step in self.steps:
            self.assertTrue(gates.gate_problems(step, root, state), f'{step["id"]} passes on help text only')

    def test_the_compare_and_findings_templates_fail_their_own_checks(self):
        """The blind checker saw that these two templates were never the reason a step failed in the tests above."""
        state = {"task": "T", "created": "2026-01-01 00:00:00", "source": "s", "steps": {}, "prs": []}
        root = self.new_task_folder(state)
        checks = [check for step in self.steps for check in step["gate"]
                  if check.get("file") in ("evidence/compare.md", "review/findings.md")]
        self.assertEqual(len(checks), 2)
        for name in ("evidence/compare.md", "review/findings.md"):
            for text in (read(root, name), read(root, name).replace(gates.PLACEHOLDER, "")):
                write(root, name, text)
                for check in checks:
                    if check["file"] == name:
                        self.assertTrue(gates.check_table(check, root, state), name)

    def test_the_lessons_of_an_earlier_task_are_in_the_steps(self):
        text = json.dumps(self.steps)
        for lesson in ("Check Slack before you raise a question", "Try before asking", "Code search is not proof", "official path"):
            self.assertIn(lesson, text)

    def test_the_qa_gate_allows_only_closed_cells_and_prs_are_checked_at_close(self):
        qa = next(step for step in self.steps if step["id"] == "qa")
        self.assertEqual(qa["gate"][0]["allowed"], ["pass", "n/a", "gap"])
        close = next(step for step in self.steps if step["id"] == "close")
        self.assertIn({"type": "prs", "min": 0}, close["gate"])



class OwnershipGates(TempTasks):
    """Ownership gates: status pushed not pulled, the owner leads, fewer release bugs, no forgotten place."""

    def close_plan_with(self, plan):
        self.walk_to("plan")
        write(self.task_dir, "PLAN.md", plan)
        return self.refused("done", "plan", "--note", LONG_NOTE)

    def test_a_deleted_place_row_is_refused(self):
        plan = PLAN_TODO.replace("| Availability | no | The card shows no slots |\n", "")
        self.assertIn("Places", self.close_plan_with(plan))

    def test_a_place_without_yes_or_no_is_refused(self):
        plan = PLAN_TODO.replace("| Availability | no |", "| Availability | maybe |")
        self.assertIn("Touched?", self.close_plan_with(plan))

    def test_pm_ok_needs_a_link_or_a_reason(self):
        plan = PLAN_TODO.replace("https://acme.slack.com/archives/C1/p1 (the PM wrote OK)", "The PM said it is fine in a call.")
        self.assertIn("PM OK", self.close_plan_with(plan))

    def test_pm_ok_not_needed_with_a_reason_passes(self):
        self.walk_to("plan")
        plan = PLAN_TODO.replace("https://acme.slack.com/archives/C1/p1 (the PM wrote OK)", "Not needed, because it is a local tool.")
        write(self.task_dir, "PLAN.md", plan)
        self.ok("done", "plan", "--note", LONG_NOTE)

    def test_a_date_with_an_unknown_status_is_refused(self):
        plan = PLAN_TODO.replace("| on track |", "| soon |")
        self.assertIn("Dates", self.close_plan_with(plan))

    def test_the_plan_template_does_not_pass(self):
        self.walk_to("plan")
        out = self.refused("done", "plan", "--note", LONG_NOTE)
        self.assertIn("Owner plan", out)

    def test_release_file_is_not_made_at_start(self):
        self.start()
        self.assertFalse(os.path.exists(os.path.join(self.task_dir, "RELEASE.md")), "an open release gate would trip the guard")

    def test_qa_step_names_the_release_template(self):
        self.walk_to("qa")
        self.assertIn("templates/RELEASE.md", self.ok("next"))

    def test_an_open_release_check_blocks_qa(self):
        self.walk_to("qa")
        write(self.task_dir, "QA-MATRIX.md", QA_MATRIX)
        write(self.task_dir, "RELEASE.md", RELEASE.replace("| 4 | Shows on the PM site | pass |", "| 4 | Shows on the PM site | todo |"))
        self.assertIn("Release checks", self.refused("done", "qa", "--note", LONG_NOTE))

    def test_a_missing_localization_row_is_refused(self):
        self.walk_to("qa")
        write(self.task_dir, "QA-MATRIX.md", QA_MATRIX)
        write(self.task_dir, "RELEASE.md", RELEASE.replace("| 8 | All languages, not EN only | n/a | No new text |\n", ""))
        self.assertIn("Release checks", self.refused("done", "qa", "--note", LONG_NOTE))

    def test_a_renamed_live_site_row_is_refused(self):
        plan = PLAN_TODO.replace("| Live site | yes |", "| Customer page | yes |")
        self.assertIn("live site", self.close_plan_with(plan))

    def test_a_place_name_inside_another_word_does_not_count(self):
        plan = PLAN_TODO.replace("| POS | no |", "| Composer | no |")
        self.assertIn("pos", self.close_plan_with(plan))

    def test_toggle_name_needs_backticks(self):
        self.walk_to("qa")
        write(self.task_dir, "QA-MATRIX.md", QA_MATRIX)
        write(self.task_dir, "RELEASE.md", RELEASE.replace("None, because it is a pure layout change.", "pushTheAppToggle"))
        self.assertIn("Toggle", self.refused("done", "qa", "--note", LONG_NOTE))

    def test_plan_needs_a_tech_review_link(self):
        plan = PLAN_TODO.replace("https://acme.slack.com/archives/C1/p2 (TL read the plan)", "Will ask the TL later.")
        self.assertIn("Tech review", self.close_plan_with(plan))

    def test_release_needs_the_designer_row(self):
        self.walk_to("qa")
        write(self.task_dir, "QA-MATRIX.md", QA_MATRIX)
        write(self.task_dir, "RELEASE.md", RELEASE.replace("| 11 | Designer OK | pass | https://acme.slack.com/archives/C1/p3 |\n", ""))
        self.assertIn("Release checks", self.refused("done", "qa", "--note", LONG_NOTE))

    def test_pm_ok_not_needed_yet_is_refused(self):
        plan = PLAN_TODO.replace("https://acme.slack.com/archives/C1/p1 (the PM wrote OK)", "Not needed yet, I will ask the PM tomorrow.")
        self.assertIn("PM OK", self.close_plan_with(plan))

    def test_plan_template_has_localization_bi_and_preview_build_rows(self):
        with open(os.path.join(taskflow.TEMPLATES_DIR, "PLAN.md")) as f:
            text = f.read()
        for row in ("localization", "not EN only", "BI events", "Preview build"):
            self.assertIn(row, text)

    def test_qa_without_a_day_two_plan_is_refused(self):
        self.walk_to("qa")
        write(self.task_dir, "QA-MATRIX.md", QA_MATRIX)
        write(self.task_dir, "RELEASE.md", RELEASE.split("## Day 1-2 check")[0])
        self.assertIn("Day 1-2 check", self.refused("done", "qa", "--note", LONG_NOTE))

if __name__ == "__main__":
    unittest.main()
