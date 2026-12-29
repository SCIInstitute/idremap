# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Nothing should say "1 hosts", and every file says whose it is."""
import re
from pathlib import Path

from idremap.words import plural

SOURCE = Path(__file__).parent.parent / "idremap"
# A number put next to a word that is always plural, such as {len(hosts)} hosts or {count:,} more uids, or "name(s)".
# A limit that is never 1 is fine.
ALWAYS_PLURAL = re.compile(r"\{(?!limit\})(?:[^{}]*(?:len|sum)\([^{}]*|[^{}]*:,|days|seconds|minutes|count"
                           r"|[^{}]*timeout)\} "
                           r"(?:more )?(?:entries|[a-z]+[^s\W]s|are|\{kind\}s)\b|[a-z]\(s\) (?!for\b)")


def test_plural():
    assert [plural(n, "host") for n in (0, 1, 2, 1000)] == ["0 hosts", "1 host", "2 hosts", "1,000 hosts"]
    assert plural(1, "entry", "entries") == "1 entry" and plural(3, "entry", "entries") == "3 entries"


def test_the_source_never_assumes_many():
    found = [f"{p.name}:{n}: {line.strip()}" for p in sorted(SOURCE.rglob("*.py"))
             for n, line in enumerate(p.read_text().splitlines(), 1) if ALWAYS_PLURAL.search(line)]
    assert found == []


def test_maps(idremap):
    good, bad = "old,new,name\n30001,1200001,ann\n", "old,new,name\n30001,0,ann\n"
    assert "good, 1 entry, 1 id to change" in idremap("map", "check", uid=good).stdout
    assert "1 problem in" in idremap("map", "check", uid=bad).stdout
    assert "1 name:" in idremap("map", "verify", uid=good).stdout


def test_every_source_file_has_the_copyright_line():
    line = "# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah\n"
    files = [*SOURCE.rglob("*.py"), *Path(__file__).parent.glob("*.py")]
    assert [f.name for f in files if line + "# SPDX-License-Identifier: GPL-3.0-only\n" not in f.read_text()[:300]] == []


def test_nothing_is_said_to_move():
    """Files stay where they are and get another owner. "Moving files" sounds like mv."""
    root = SOURCE.parent
    files = [root / "README.md", root / "AGENTS.md", root / "pyproject.toml", *root.glob("docs/*.md"), *root.glob("examples/*"),
             *SOURCE.rglob("*.py")]
    found = [f"{f.name}:{n}: {line.strip()}" for f in files for n, line in enumerate(f.read_text().splitlines(), 1)
             if re.search(r"\bmov(e[sd]?|ing)\b", line, re.IGNORECASE) and "no heads to move" not in line]
    assert found == []
