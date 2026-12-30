"""The commands of the guide and the runbook, as they are printed.

Wave `u` runs what an operator would paste, so a wrong command in the documents fails here.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _goalkit as kit  # noqa: E402

GUIDE = kit.REPO_ROOT / "docs" / "SERVER-GUIDE.md"
RUNBOOK = kit.REPO_ROOT / "docs" / "RUNBOOK.md"


def section(doc: Path, heading: str, until: str) -> str:
    """The text from the line ``heading`` to the next line that starts with ``until``."""
    text = doc.read_text(encoding="utf-8")
    assert text.count(f"\n{heading}\n") == 1, f"{doc.name} must have one heading {heading!r}"
    return text.split(f"\n{heading}\n", 1)[1].split(f"\n{until}", 1)[0]


def kubernetes_guide() -> str:
    return section(GUIDE, "# Part 3 — Kubernetes", "# Part 4")


def kubernetes_runbook() -> str:
    return section(RUNBOOK, "### 3c. Kubernetes (DESIGN.md D24)", "## 4.")


def blocks(text: str) -> list[str]:
    """Every fenced block of ``text``, without the indentation or the quote marks the page
    gives it."""
    fences = re.findall(r"^([ >]*)```\w+\n(.*?)^\1```$", text, re.M | re.S)
    return [re.sub(rf"^{re.escape(prefix)}|^{re.escape(prefix.rstrip())}$", "", body, flags=re.M)
            for prefix, body in fences]


def block(text: str, containing: str) -> str:
    """The one block of ``text`` that has ``containing``."""
    found = [body for body in blocks(text) if containing in body]
    assert len(found) == 1, f"expected one printed block with {containing!r}, found {len(found)}"
    return found[0]
