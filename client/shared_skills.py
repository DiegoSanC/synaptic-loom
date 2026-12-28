#!/usr/bin/env python3
"""Opt-in: the `loom` and `loom-feedback` skills for agents that read ``~/.agents/skills``
(Codex and Google Antigravity CLI). DESIGN.md §7.

    python3 client/shared_skills.py install    # also updates an earlier install
    python3 client/shared_skills.py remove

The text comes from ``client/skills``, with the phrases that only Claude Code understands
replaced. It writes the two skill directories and nothing else: no hook, no scheduled job,
no agent setting. ``install.sh`` never runs it.

Both skills change, or neither does. A ``.synaptic-loom`` file next to each SKILL.md holds
its checksum: a directory without it, with other files, with an edited SKILL.md or behind a
link belongs to the person, and is refused.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "skills"
MARKER = ".synaptic-loom"
FEEDBACK = ("/loom-feedback", "the `loom-feedback` skill")

# (phrase of the original, phrase of the shared copy). Each must be there exactly once, so
# that an edit of the original cannot leave a phrase behind unseen. The rest is copied.
PHRASES = {
    "loom": [
        ("Use before planning, diagnosis or implementation work in a project where "
         "`loom check` answers `enabled`, and when reviewing PRs or inheriting a project.",
         "Use when the user asks to consult Loom or the team logbook, or asks what the team "
         "decided and why."),
        ("""answers `enabled` (the user-level
CLAUDE.md block runs that check at the start of a task; if you have not, run it first).
Anywhere else, do not consult Loom.
""", """answers `enabled`: run it first,
in the project's directory. On any other answer, or if it fails, do not consult Loom; tell
the user the answer, and never say that there is no prior knowledge. Enabling is the user's
decision: never run `loom enable` or `loom register`.
"""),
        ("Run `~/.loom/venv/bin/loom log $ARGUMENTS --source skill --limit 30`. Keep\n",
         """Run `~/.loom/venv/bin/loom log --source skill --limit 30` in the same directory, with no
project name. Never paste the user's request into the command: write the topic yourself, as
plain words inside the quotes of `--grep`, with no quote, `$`, backtick or backslash. If the
command fails, show the user the error. Keep
"""),
        FEEDBACK,
    ],
    "loom-feedback": [
        ("retrieved with /loom changed", "retrieved with the loom skill changed"),
        ("the ids the /loom output printed", "the ids that `loom log` printed"),
        ("Record nothing they did not confirm.\n",
         "Record nothing they did not confirm.\n"
         "   Write each note as plain words, with no secret, quote, `$`, backtick or backslash.\n"),
    ],
}
# Under HOME. Antigravity CLI prefers a skill of the same name here (docs/CLIENT-COMPATIBILITY.md).
ANTIGRAVITY_OWN = (".gemini/config/skills", ".gemini/antigravity-cli/skills", ".gemini/skills")
CLAUDE_ONLY = re.compile(r"claude|\$ARGUMENTS|(?<![\w.])/loom", re.IGNORECASE)

ENABLE_NOTICE = """\
The skills answer only in a project where `loom check` says `enabled`. This script enabled
nothing. Before you run `loom enable` or `loom register` in a project: they also authorize
the capture and upload of its Claude Code sessions wherever Loom's capture is installed on
this machine."""


class Refused(Exception):
    """Something here is not ours to change."""


def shared_text(name: str) -> str:
    text = (SOURCE / name / "SKILL.md").read_text(encoding="utf-8")
    for old, new in PHRASES[name]:
        if text.count(old) != 1:
            raise Refused(f"{SOURCE / name / 'SKILL.md'} no longer holds this phrase exactly "
                          f"once, so it cannot be converted: {old.strip()!r}")
        text = text.replace(old, new)
    left = CLAUDE_ONLY.search(text)
    if left:
        raise Refused(f"{SOURCE / name / 'SKILL.md'} has a phrase for Claude Code only that "
                      f"this script does not convert: {left[0]!r}")
    return text


def marker_for(skill: bytes) -> str:
    return f"{hashlib.sha256(skill).hexdigest()}  SKILL.md\n"     # `shasum -a 256 -c` reads it


def installed(target: Path) -> bytes | None:
    """The SKILL.md that this script put in ``target``, or ``None`` when nothing is there."""
    if not os.path.lexists(target):
        return None
    if target.is_symlink() or not target.is_dir():
        raise Refused(f"{target} is a link or a file, not a skill that this script installed.")
    files = sorted(target.iterdir())
    if [f.name for f in files] != [MARKER, "SKILL.md"] or any(
            f.is_symlink() or not f.is_file() for f in files):
        raise Refused(f"{target} was not installed by this script, or holds other files.")
    skill = (target / "SKILL.md").read_bytes()
    if (target / MARKER).read_bytes() != marker_for(skill).encode():
        raise Refused(f"{target} was edited after its installation.")
    return skill


def swap(root: Path, new: dict[str, bytes | None]) -> None:
    """Puts each skill of ``new`` in place (``None``: takes it away), all of them or none."""
    made = [d for d in (root.parent, root) if not d.exists()]
    done: list[tuple[Path, Path]] = []
    staging = None

    def move(src: Path, dst: Path) -> None:
        os.rename(src, dst)
        done.append((src, dst))

    try:
        root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".loom-skills-", dir=root.parent))
        for name, skill in new.items():
            if skill is not None:
                (staging / name).mkdir()
                (staging / name / "SKILL.md").write_bytes(skill)
                (staging / name / MARKER).write_text(marker_for(skill), encoding="utf-8")
        for name, skill in new.items():
            if (root / name).exists():
                move(root / name, staging / f"{name}.old")
            if skill is not None:
                move(staging / name, root / name)
    except BaseException:       # Ctrl-C too
        try:
            for src, dst in reversed(done):
                os.rename(dst, src)
        except OSError as exc:
            sys.exit(f"shared_skills.py: failed, and the undo failed too ({exc}). "
                     f"The earlier skills are in {staging}.")
        if staging:
            shutil.rmtree(staging, ignore_errors=True)
        for directory in reversed(made):
            if directory.exists():
                directory.rmdir()
        raise
    shutil.rmtree(staging, ignore_errors=True)
    if staging.exists():
        print(f"shared_skills.py: could not delete {staging}; delete it yourself.",
              file=sys.stderr)


def run(command: str) -> list[str]:
    home = Path.home()
    root = home / ".agents" / "skills"
    for directory in (root.parent, root):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise Refused(f"{directory} is a link or a file; the skills in {root} would be "
                          "written somewhere else.")
    old = {name: installed(root / name) for name in PHRASES}

    if command == "remove":
        new = {name: None for name in PHRASES if old[name] is not None}
        lines = [f"{'removed' if name in new else 'not installed'} {root / name}"
                 for name in PHRASES]
    else:
        loom = home / ".loom" / "venv" / "bin" / "loom"
        if not os.access(loom, os.X_OK):
            raise Refused(f"{loom} is not there, and the skills run it. Install the client "
                          "first (docs/USER-GUIDE.md).")
        for native in (home / directory / name for directory in ANTIGRAVITY_OWN
                       for name in PHRASES):
            if os.path.lexists(native):
                raise Refused(f"{native} exists, and Antigravity would use it instead of "
                              f"{root / native.name}. Move it away first.")
        wanted = {name: shared_text(name).encode() for name in PHRASES}
        new = {name: skill for name, skill in wanted.items() if skill != old[name]}
        lines = [f"{'unchanged' if name not in new else 'updated' if old[name] else 'installed'}"
                 f" {root / name}" for name in PHRASES] + ["", ENABLE_NOTICE]
    if new:
        swap(root, new)
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install, update or remove the shared loom and loom-feedback skills in "
                    "~/.agents/skills (Codex, Antigravity CLI).")
    parser.add_argument("command", choices=("install", "remove"),
                        help="install also updates an earlier install")
    try:
        lines = run(parser.parse_args().command)
    except (Refused, OSError) as exc:
        print(f"shared_skills.py: {exc}\nNothing was changed.", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
