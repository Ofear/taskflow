"""Tests for install.py. Run: cd ~/.agents/taskflow && python3 -m unittest test_install.py"""
import contextlib
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import install  # noqa: E402

GUARD = {"type": "command", "command": 'python3 "$HOME/.agents/hooks/guard/guard.py"', "timeout": 10}
SOUND = {"type": "command", "command": "/home/u/.claude/hooks/peon-ping/peon.sh"}
OTHER_TOOL = {"type": "command", "command": "python3 /opt/acme-taskflow/hook.py"}


def settings():
    return {"model": "x", "note": "שלום", "hooks": {
        "Stop": [{"matcher": "", "hooks": [SOUND]}, {"matcher": "", "hooks": [GUARD]}, {"matcher": "", "hooks": [OTHER_TOOL]}],
        "SessionEnd": [{"matcher": "", "hooks": [SOUND]}],
    }}


def specs():
    with open(os.path.join(install.ENGINE_DIR, "hooks.json")) as f:
        return json.load(f)


def quiet(function, *args):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        function(*args)
    return out.getvalue()


class InstallHooks(unittest.TestCase):
    def test_add_keeps_every_other_hook(self):
        before, after = settings(), settings()
        changed = install.add_hooks(after, specs())
        self.assertEqual(sorted(changed), ["PreToolUse", "Stop", "UserPromptSubmit"])
        self.assertEqual(after["hooks"]["Stop"][:3], before["hooks"]["Stop"])
        self.assertEqual(after["hooks"]["SessionEnd"], before["hooks"]["SessionEnd"])
        self.assertEqual(after["model"], "x")
        self.assertEqual(after["hooks"]["Stop"][3]["hooks"][0]["command"], install.HOOK_COMMAND)

    def test_add_twice_changes_nothing(self):
        once = settings()
        install.add_hooks(once, specs())
        twice = copy.deepcopy(once)
        self.assertEqual(install.add_hooks(twice, specs()), [])
        self.assertEqual(once, twice)

    def test_remove_gives_back_the_old_hooks(self):
        changed = settings()
        install.add_hooks(changed, specs())
        install.remove_hooks(changed)
        before = settings()
        before["hooks"].update({"UserPromptSubmit": [], "PreToolUse": []})
        self.assertEqual(changed, before)

    def test_remove_keeps_other_hooks_in_a_shared_entry(self):
        ours = {"type": "command", "command": install.HOOK_COMMAND, "timeout": 10}
        shared = {"hooks": {"Stop": [{"matcher": "", "hooks": [SOUND, ours]}]}}
        install.remove_hooks(shared)
        self.assertEqual(shared, {"hooks": {"Stop": [{"matcher": "", "hooks": [SOUND]}]}})

    def test_another_tool_with_taskflow_in_its_path_is_not_ours(self):
        other = {"hooks": {"Stop": [{"matcher": "", "hooks": [OTHER_TOOL]}]}}
        self.assertEqual(install.remove_hooks(other), [])
        self.assertEqual(other["hooks"]["Stop"][0]["hooks"], [OTHER_TOOL])

    def test_the_hook_spec_matches_what_the_hook_handles(self):
        self.assertEqual(sorted(specs()), ["PreToolUse", "Stop", "UserPromptSubmit"])
        for tool in ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit"):
            self.assertIn(tool, specs()["PreToolUse"]["matcher"].split("|"))


class SettingsFile(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="taskflow-install-test-")
        self.path = os.path.join(self.root, ".claude", "settings.json")
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump(settings(), f, indent=2, ensure_ascii=False)

    def tearDown(self):
        shutil.rmtree(self.root)

    def read(self):
        with open(self.path) as f:
            return f.read()

    def test_install_writes_a_backup_and_keeps_other_text_as_it_was(self):
        before = self.read()
        out = quiet(install.update_settings, False, self.path)
        self.assertIn("Backup:", out)
        backups = [name for name in os.listdir(os.path.dirname(self.path)) if ".bak-taskflow-" in name]
        self.assertEqual(len(backups), 1)
        with open(os.path.join(os.path.dirname(self.path), backups[0])) as f:
            self.assertEqual(f.read(), before)
        self.assertIn("שלום", self.read(), "non-English text must stay readable")
        stop_commands = [hook["command"] for entry in json.loads(self.read())["hooks"]["Stop"] for hook in entry["hooks"]]
        self.assertIn(install.HOOK_COMMAND, stop_commands)
        self.assertFalse(os.path.exists(self.path + ".tmp"))

    def test_install_then_remove_gives_the_same_settings(self):
        before = json.loads(self.read())
        quiet(install.update_settings, False, self.path)
        quiet(install.update_settings, True, self.path)
        after = json.loads(self.read())
        after["hooks"] = {event: entries for event, entries in after["hooks"].items() if entries}
        self.assertEqual(after, before)

    def test_second_install_changes_nothing(self):
        quiet(install.update_settings, False, self.path)
        once = self.read()
        self.assertIn("nothing to change", quiet(install.update_settings, False, self.path))
        self.assertEqual(self.read(), once)

    def test_a_broken_settings_file_is_left_as_it_is(self):
        """One clear line and no traceback, also for an empty file and a file that is not an object."""
        for broken in ("{broken", "", "[1, 2]"):
            with open(self.path, "w") as f:
                f.write(broken)
            with self.assertRaises(SystemExit) as stopped:
                quiet(install.update_settings, False, self.path)
            self.assertIn("Nothing was changed", str(stopped.exception.code))
            self.assertEqual(self.read(), broken)

    def test_an_event_with_an_empty_value(self):
        with open(self.path, "w") as f:
            json.dump({"hooks": {"PreToolUse": None, "Stop": []}}, f)
        quiet(install.update_settings, False, self.path)
        self.assertEqual(len(json.loads(self.read())["hooks"]["PreToolUse"]), 1)
        quiet(install.update_settings, True, self.path)

    def test_help_and_wrong_arguments_install_nothing(self):
        """main() is pointed at the temp settings file, so this test can see a wrong install."""
        before = self.read()
        with mock.patch.object(install, "SETTINGS_FILE", self.path), mock.patch.object(install, "LINKS", {}), \
                mock.patch.object(install, "HOME_OF_THE_TOOL", install.ENGINE_DIR):
            for argv in (["--help"], ["--nope"]):
                with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    install.main(argv)
            self.assertEqual(self.read(), before)
            quiet(install.main, [])
            self.assertNotEqual(self.read(), before, "main() with no argument installs into the same file")

    def test_a_linked_settings_file_stays_a_link_and_keeps_its_mode(self):
        """Found by both checkers in round 2: the swap made a link a plain file, and mode 600 became 664."""
        real = os.path.join(self.root, "dotfiles", "settings.json")
        os.makedirs(os.path.dirname(real))
        os.rename(self.path, real)
        os.chmod(real, 0o600)
        os.symlink(real, self.path)
        quiet(install.update_settings, False, self.path)
        self.assertTrue(os.path.islink(self.path))
        self.assertEqual(os.stat(real).st_mode & 0o777, 0o600)
        with open(real) as f:
            self.assertIn("taskflow/hook.py", f.read())

    def test_a_link_that_cannot_be_made_leaves_the_settings_as_they_were(self):
        """Found by the blind checker in round 3: the hooks were written, and then a link failed with "Not done"."""
        before = self.read()
        blocked = {os.path.join(self.root, "bin", "tool"): os.path.join(self.root, "no-such-target")}
        with mock.patch.object(install, "SETTINGS_FILE", self.path), mock.patch.object(install, "LINKS", blocked), \
                mock.patch.object(install, "HOME_OF_THE_TOOL", install.ENGINE_DIR):
            with self.assertRaises(SystemExit) as stopped, contextlib.redirect_stdout(io.StringIO()):
                install.main([])
        self.assertIn("The settings file was not changed", str(stopped.exception.code))
        self.assertEqual(self.read(), before)

    def test_settings_with_an_empty_hooks_value(self):
        with open(self.path, "w") as f:
            json.dump({"hooks": None}, f)
        quiet(install.update_settings, False, self.path)
        self.assertEqual(sorted(json.loads(self.read())["hooks"]), ["PreToolUse", "Stop", "UserPromptSubmit"])
        quiet(install.update_settings, True, self.path)

    def test_link_is_made_once_and_never_replaces_a_file(self):
        target = os.path.join(self.root, "target")
        link = os.path.join(self.root, "bin", "tool")
        os.makedirs(target)
        self.assertIn("->", quiet(install.make_link, link, target))
        self.assertIn("already set", quiet(install.make_link, link, target))
        other = os.path.join(self.root, "other")
        with open(other, "w") as f:
            f.write("mine")
        self.assertIn("not our link", quiet(install.make_link, other, target))
        with open(other) as f:
            self.assertEqual(f.read(), "mine")
        self.assertIn("is missing", quiet(install.make_link, link + "2", target + "-none"))


if __name__ == "__main__":
    unittest.main()
