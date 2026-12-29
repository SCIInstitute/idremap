# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Every command in the documentation has to be one that idremap understands, and every link has to lead somewhere."""
import re
import shlex
import tomllib
from pathlib import Path

import pytest

from idremap.cli import _parser
from idremap.config import Config

ROOT = Path(__file__).resolve().parent.parent
DOCS = [ROOT / "README.md", ROOT / "AGENTS.md", *sorted((ROOT / "docs").glob("*.md"))]


def blocks(text, language=""):
    # All blocks at once, or the end of one in another language looks like the start of the next.
    found = re.findall(r"^ *```(\w*)\n(.*?)^ *```$", text, re.DOTALL | re.MULTILINE)
    return [block for lang, block in found if lang == language]


COMMANDS = [(doc.name, line.strip()) for doc in DOCS for block in blocks(doc.read_text())
            for line in block.replace("\\\n", " ").splitlines() if re.match(r"(sudo )?idremap ", line.strip())]


def test_there_is_a_guide():
    assert {"README.md", "guide.md", "lessons.md"} <= {d.name for d in DOCS} and len(COMMANDS) > 20


@pytest.mark.parametrize("doc, command", COMMANDS)
def test_commands_are_understood(doc, command):
    _parser().parse_args(shlex.split(command.partition(" > ")[0], comments=True)[1 + command.startswith("sudo "):])


@pytest.mark.parametrize("doc", DOCS, ids=lambda d: d.name)
def test_settings_exist(doc):
    for block in blocks(doc.read_text(), "toml"):
        assert set(tomllib.loads(block)) <= set(Config.__dataclass_fields__)


@pytest.mark.parametrize("doc", DOCS, ids=lambda d: d.name)
def test_links_lead_somewhere(doc):
    for target in re.findall(r"\]\(([^)\s]+)\)", doc.read_text()):
        if target.startswith("http"):
            continue
        name, _, anchor = target.partition("#")
        file = doc.parent / name if name else doc
        assert file.exists(), target
        titles = re.findall(r"^#+ (.+)$", file.read_text(), re.MULTILINE) if anchor else []
        assert not anchor or anchor in {re.sub(r"[^\w\- ]", "", t.lower()).replace(" ", "-") for t in titles}, target


def test_every_page_can_be_found_from_the_readme():
    text = (ROOT / "README.md").read_text()
    assert [d.name for d in DOCS if d.parent.name == "docs" and f"](docs/{d.name}" not in text] == []


def test_the_readme_stays_a_front_page():
    assert len((ROOT / "README.md").read_text().splitlines()) < 120


def test_the_program_is_called_by_its_name():
    assert [d.name for d in DOCS if "python3 -m idremap" in d.read_text()] == []
