# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Load and check an id map: a CSV file with the header old,new,name.

Every tool that changes something trusts the map completely, so a map with any problem is refused as a
whole. All problems are reported together, so they can be fixed in one go.
"""
import csv
import re
from collections import defaultdict
from dataclasses import dataclass

from .ids import IdSet
from .words import plural

HEADER = ["old", "new", "name"]
DEFAULT_VALID = IdSet("1000-4294967293")
NONE = IdSet("")

# 65534 is nobody, 65535 is -1 in 16 bits, and the top two are -2 and -1 in 32 bits.
# chown() takes -1 to mean "leave it alone".
RESERVED_16BIT = (65534, 65535)
RESERVED_FROM = 4294967294


class MapError(Exception):
    """The map can't be used. `problems` has one line for each reason."""

    def __init__(self, path, problems):
        self.path = path
        self.problems = problems
        super().__init__(f"{path}: {plural(len(problems), 'problem')}\n" + "\n".join(problems))


@dataclass(frozen=True)
class Entry:
    old: int
    new: int
    name: str
    line: int


@dataclass(frozen=True)
class IdMap:
    path: str
    entries: tuple

    @property
    def changes(self):
        """{old: new}, without the ids that stay the same."""
        return {e.old: e.new for e in self.entries if e.old != e.new}


def load_map(path, *, valid_old=DEFAULT_VALID, valid_new=DEFAULT_VALID, protected=NONE, allow_merge=False):
    """Return an IdMap, or raise MapError. OSError passes through if the file can't be read.

    valid_old and valid_new say which ids are plausible in each column. Protected ids are refused in both.
    """
    with open(path, "rb") as f:
        data = f.read()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise MapError(path, [f"not a UTF-8 text file ({e.reason} at byte {e.start})"]) from None

    entries, problems = _parse(text, valid_old, valid_new, protected)
    problems += _conflicts(entries, allow_merge)
    if not entries and not problems:
        problems = ["no entries: an empty map is treated as a mistake, not as nothing to do"]
    if problems:
        raise MapError(path, problems)
    return IdMap(str(path), tuple(entries))


def _parse(text, valid_old, valid_new, protected):
    entries, problems = [], []
    header_seen = False
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            # One line at a time, so an unclosed quote can't swallow the rows after it.
            fields = [f.strip() for f in next(csv.reader([line], strict=True))]
        except csv.Error as e:
            problems.append(f"line {number}: {e}")
            continue
        if not header_seen:
            if [f.lower() for f in fields] != HEADER:
                return [], [f"line {number}: the first line must be the header {','.join(HEADER)}"]
            header_seen = True
            continue
        if len(fields) != 3:
            problems.append(f"line {number}: expected 3 columns, found {len(fields)}")
            continue

        old, new, name = fields
        bad = _id_problems("old", old, valid_old, protected) + _id_problems("new", new, valid_new, protected)
        if not name:
            bad.append("the name is empty")
        elif re.fullmatch(r"[0-9]+", name):
            bad.append(f"the name {name} is all digits, so a lookup would treat it as an id")
        if bad:
            problems += [f"line {number}: {b}" for b in bad]
        else:
            entries.append(Entry(int(old), int(new), name, number))
    return entries, problems


def _id_problems(column, value, valid, protected):
    if not re.fullmatch(r"[0-9]+", value):
        return [f"{column} id {value!r} is not a whole number"]
    number = int(value)
    if number == 0:
        return [f"{column} id 0 is root, outside the valid {column} ids whatever the settings say"]
    if number >= RESERVED_FROM:
        return [f"{column} id {number} is reserved by the system"]
    if number in protected:
        return [f"{column} id {number} is protected"]
    if number in RESERVED_16BIT and not valid.names(number):
        return [f"{column} id {number} is usually reserved by the system. If it is really in use, list it by "
                f"itself in the valid {column} ids"]
    if number not in valid:
        return [f"{column} id {number} is outside the valid {column} ids ({valid})"]
    return []


def _conflicts(entries, allow_merge):
    by_old, by_new, by_name = defaultdict(list), defaultdict(list), defaultdict(list)
    for e in entries:
        by_old[e.old].append(e)
        by_new[e.new].append(e)
        by_name[e.name].append(e)

    problems = []
    for old, group in by_old.items():
        if len(group) > 1:
            problems.append(f"old id {old} is listed more than once: {_where(group)}")
    for new, group in by_new.items():
        if len({e.name for e in group}) > 1:             # also with allow_merge: one of them would get the other's files
            problems.append(f"new id {new} is given to more than one name: {_where(group)}")
        elif len({e.old for e in group}) > 1 and not allow_merge:
            problems.append(f"new id {new} is given to more than one old id: {_where(group)}")
    for name, group in by_name.items():
        if len({e.new for e in group}) > 1:
            problems.append(f"{name} has more than one new id: {_where(group)}")

    # If a new id is also an old id that changes, a second run would change the first person's files again
    # to the second person.
    for e in entries:
        moving_on = [n for n in by_old.get(e.new, []) if n.old != n.new]
        if e.old != e.new and moving_on:
            problems.append(f"chain: {e.new} is the new id for {e.name} (line {e.line}) and also the old "
                            f"id for {_where(moving_on)}")
    return problems


def _where(entries):
    return ", ".join(f"{e.name} (line {e.line})" for e in entries)
