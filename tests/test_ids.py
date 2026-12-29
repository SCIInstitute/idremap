# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
import pytest

from idremap.ids import IdSet


def test_single_ids_and_ranges():
    s = IdSet("700, 1000-2000")
    assert [n for n in (699, 700, 701, 999, 1000, 1500, 2000, 2001) if n in s] == [700, 1000, 1500, 2000]


def test_prints_the_way_it_was_written():
    assert str(IdSet("700,1000 - 2000")) == "700, 1000-2000"


def test_empty_set_contains_nothing():
    assert 5 not in IdSet("")


@pytest.mark.parametrize("bad", ["x", "5-", "-5", "10-5", "1,,2", "1-2-3", "4294967296", "\u0665"])
def test_mistakes_are_errors(bad):
    with pytest.raises(ValueError):
        IdSet(bad)


def test_names_tells_a_listed_id_from_one_inside_a_range():
    s = IdSet("1000-70000, 65535")
    assert s.names(65535) and not s.names(65534)
