#!/usr/bin/env python3
"""Set up taskflow on this computer: the hooks, the skill link and the `taskflow` command. Safe to run again."""
import argparse
import json
import os
import shutil
import sys
import time

HOOK_COMMAND = 'python3 "$HOME/.agents/taskflow/hook.py"'
ENGINE_DIR = os.path.dirname(os.path.realpath(__file__))
SETTINGS_FILE = "~/.claude/settings.json"
HOME_OF_THE_TOOL = "~/.agents/taskflow"
LINKS = {
    "~/.claude/skills/task-workflow": "~/.agents/taskflow/skill",
    "~/.local/bin/taskflow": "~/.agents/taskflow/taskflow.py",
}


def is_our_hook(hook):
    return hook.get("command") == HOOK_COMMAND


def without_our_hooks(entries):
    """Remove only the taskflow hooks. Other hooks in the same entry stay."""
    kept = []
    for entry in entries:
        hooks = entry.get("hooks", [])
        others = [hook for hook in hooks if not is_our_hook(hook)]
        if others or not hooks:
            kept.append({**entry, "hooks": others} if len(others) != len(hooks) else entry)
    return kept


def hook_entry(spec):
    return {"matcher": spec["matcher"], "hooks": [{"type": "command", "command": HOOK_COMMAND, "timeout": spec["timeout"]}]}


def add_hooks(settings, specs):
    """Add one taskflow entry per event. Returns the events that changed."""
    changed = []
    if not isinstance(settings.get("hooks"), dict):
        settings["hooks"] = {}
    all_hooks = settings["hooks"]
    for event, spec in specs.items():
        entries = all_hooks.get(event) or []
        ours = [entry for entry in entries if any(is_our_hook(hook) for hook in entry.get("hooks", []))]
        if ours == [hook_entry(spec)]:
            continue
        all_hooks[event] = without_our_hooks(entries) + [hook_entry(spec)]
        changed.append(event)
    return changed


def remove_hooks(settings):
    changed = []
    all_hooks = settings.get("hooks") or {}
    for event, entries in all_hooks.items():
        kept = without_our_hooks(entries or [])
        if kept != (entries or []):
            all_hooks[event] = kept
            changed.append(event)
    return changed


def write_in_one_step(path, settings):
    """Write a temp file and swap it in, so a crash cannot leave half a settings file.

    A linked settings file stays a link, and the file keeps its mode.
    """
    path = os.path.realpath(path)
    with open(path + ".tmp", "w") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
        f.write("\n")
    if os.path.exists(path):
        shutil.copymode(path, path + ".tmp")
    os.replace(path + ".tmp", path)


def read_settings(path):
    """The settings as a dict. A file that is empty, broken or not a JSON object stops the install with one line."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            settings = json.load(f)
    except ValueError as error:
        sys.exit(f"{path} is not valid JSON ({error}). Nothing was changed.")
    if not isinstance(settings, dict):
        sys.exit(f"{path} does not hold a settings object. Nothing was changed.")
    return settings


def update_settings(remove, path=None):
    path = path or os.path.expanduser(SETTINGS_FILE)
    settings = read_settings(path)
    with open(os.path.join(ENGINE_DIR, "hooks.json")) as f:
        specs = json.load(f)
    changed = remove_hooks(settings) if remove else add_hooks(settings, specs)
    if not changed:
        print("Hooks: nothing to change.")
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        backup = f"{path}.bak-taskflow-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(path, backup)
        print(f"Backup: {backup}")
    write_in_one_step(path, settings)
    print(f"Hooks: {'removed from' if remove else 'set for'} {', '.join(changed)}.")


def make_link(link, target):
    link, target = os.path.expanduser(link), os.path.expanduser(target)
    if not os.path.exists(target):
        print(f"Link: {target} is missing. Not linked.")
        return False
    if os.path.islink(link) and os.path.realpath(link) == os.path.realpath(target):
        print(f"Link: {link} is already set.")
        return True
    if os.path.lexists(link):
        print(f"Link: {link} exists and is not our link. Not changed.")
        return False
    os.makedirs(os.path.dirname(link), exist_ok=True)
    os.symlink(target, link)
    print(f"Link: {link} -> {target}")
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="Set up taskflow: hooks, skill link, command link.")
    parser.add_argument("--remove", action="store_true", help="take the taskflow hooks out of settings.json")
    args = parser.parse_args(argv)
    if os.path.realpath(ENGINE_DIR) != os.path.realpath(os.path.expanduser(HOME_OF_THE_TOOL)):
        sys.exit(f"Put this folder at {HOME_OF_THE_TOOL} first (now at {ENGINE_DIR}).")
    if args.remove:
        update_settings(remove=True)
        print("The hooks are out. The taskflow command and the task files still work.")
        return
    os.chmod(os.path.join(ENGINE_DIR, "taskflow.py"), 0o755)
    if not all([make_link(link, target) for link, target in LINKS.items()]):
        sys.exit("Not done: a link is not set (see above). The settings file was not changed.")
    update_settings(remove=False)
    print("Done. New Claude sessions load the hooks.")


if __name__ == "__main__":
    main()
