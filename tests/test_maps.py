# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
import pytest

from idremap.ids import IdSet
from idremap.maps import MapError, load_map


@pytest.fixture
def load(tmp_path):
    def _load(text, **kw):
        path = tmp_path / "map.csv"
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        return load_map(path, **kw)
    return _load


def problems(load, text, **kw):
    with pytest.raises(MapError) as e:
        load(text, **kw)
    return "\n".join(e.value.problems)


def test_loads_rows_and_ignores_comments_and_blank_lines(load):
    m = load("# made by hand\nold,new,name\n\n30001,1200001,alice\n 30002 , 1200002 , bob \n")
    assert [(e.old, e.new, e.name) for e in m.entries] == [
        (30001, 1200001, "alice"), (30002, 1200002, "bob")]


def test_accepts_the_byte_order_mark_excel_adds(load):
    assert load(b"\xef\xbb\xbfold,new,name\r\n30001,1200001,alice\r\n").changes == {30001: 1200001}


def test_accepts_quoted_group_names(load):
    assert load('old,new,name\n30001,1200001,"lab, wet"\n').entries[0].name == "lab, wet"


def test_ids_that_stay_the_same_are_kept_but_are_not_changes(load):
    m = load("old,new,name\n30001,30001,alice\n30002,1200002,bob\n")
    assert len(m.entries) == 2
    assert m.changes == {30002: 1200002}


def test_header_is_required_so_swapped_columns_cannot_pass(load):
    assert "old,new,name" in problems(load, "30001,1200001,alice\n")
    assert "old,new,name" in problems(load, "new,old,name\n1200001,30001,alice\n")


@pytest.mark.parametrize("text", ["", "# nothing\n", "old,new,name\n"])
def test_empty_map_is_an_error_not_nothing_to_do(load, text):
    assert "no entries" in problems(load, text)


@pytest.mark.parametrize("bad", ["", "x", "-5", "1.5", "1_000_000", "\u0662\u0660\u0660\u0660\u0661"])
def test_id_must_be_plain_digits(load, bad):
    assert "line 2" in problems(load, f"old,new,name\n{bad},1200001,alice\n")


@pytest.mark.parametrize("row", ["30001,1200001", "30001,1200001,alice,extra"])
def test_wrong_number_of_columns(load, row):
    assert "3 columns" in problems(load, f"old,new,name\n{row}\n")


def test_name_is_required(load):
    assert "name" in problems(load, "old,new,name\n30001,1200001,\n")


def test_all_digit_name_is_refused_because_getent_reads_it_as_an_id(load):
    assert "all digits" in problems(load, "old,new,name\n30001,1200001,12345\n")


def test_duplicate_old_id(load):
    p = problems(load, "old,new,name\n30001,1200001,alice\n30001,1200002,bob\n")
    assert "old id 30001" in p and "line 2" in p and "line 3" in p


MERGE = "old,new,name\n30001,1200001,alice\n30002,1200001,alice\n"


def test_two_old_ids_to_one_new_id_is_refused(load):
    assert "new id 1200001" in problems(load, MERGE)


def test_two_old_ids_to_one_new_id_can_be_allowed(load):
    same = MERGE.replace("bob", "alice")
    assert load(same, allow_merge=True).changes == {30001: 1200001, 30002: 1200001}


def test_one_name_cannot_have_two_new_ids(load):
    assert "alice" in problems(load, "old,new,name\n30001,1200001,alice\n30002,1200002,alice\n",
                               allow_merge=True)


def test_chain_is_refused_even_when_merging_is_allowed(load):
    p = problems(load, "old,new,name\n30001,30002,alice\n30002,1200002,bob\n", allow_merge=True)
    assert "chain" in p and "alice" in p and "bob" in p


def test_swap_is_refused_as_a_chain(load):
    assert "chain" in problems(load, "old,new,name\n30001,30002,alice\n30002,30001,bob\n")


def test_merging_into_an_id_that_stays_is_not_a_chain(load):
    m = load("old,new,name\n30001,30002,alice\n30002,30002,alice\n", allow_merge=True)
    assert m.changes == {30001: 30002}


@pytest.mark.parametrize("row", ["999,1200001,alice", "30001,999,alice", "0,1200001,root"])
def test_low_ids_are_refused_by_default(load, row):
    assert "outside the valid" in problems(load, f"old,new,name\n{row}\n")


def test_old_and_new_ids_have_their_own_valid_ranges(load):
    ranges = {"valid_old": IdSet("700, 1000-65533"), "valid_new": IdSet("1200000-1299999")}
    assert load("old,new,name\n700,1200001,staff\n", **ranges).changes == {700: 1200001}
    assert "new id 1300000" in problems(load, "old,new,name\n30001,1300000,alice\n", **ranges)
    assert "old id 70000" in problems(load, "old,new,name\n70000,1200001,alice\n", **ranges)


def test_new_range_catches_swapped_columns(load):
    p = problems(load, "old,new,name\n1200001,30001,alice\n", valid_new=IdSet("1200000-1299999"))
    assert "new id 30001" in p


def test_protected_ids_are_refused_on_either_side(load):
    p = problems(load, "old,new,name\n30001,1200001,alice\n30002,1200002,bob\n",
                 protected=IdSet("30001, 1200002"))
    assert "old id 30001 is protected" in p and "new id 1200002 is protected" in p


@pytest.mark.parametrize("bad", [65534, 65535, 4294967294, 4294967295, 4294967296])
def test_reserved_ids(load, bad):
    assert "reserved" in problems(load, f"old,new,name\n{bad},1200001,alice\n")
    assert "reserved" in problems(load, f"old,new,name\n30001,{bad},alice\n")


def test_every_problem_is_reported_at_once(load):
    p = problems(load, "old,new,name\nx,1200001,alice\n30002,5,bob\n")
    assert "line 2" in p and "line 3" in p


def test_file_that_is_not_utf8_is_refused(load):
    assert "UTF-8" in problems(load, b"old,new,name\n30001,1200001,jos\xe9\n")


def test_unclosed_quote_is_refused(load):
    assert problems(load, 'old,new,name\n30001,1200001,"alice\n30002,1200002,bob\n')


def test_65535_must_be_listed_by_itself_not_just_inside_a_range(load):
    text = "old,new,name\n65535,1200001,scans\n"
    assert "by itself" in problems(load, text, valid_old=IdSet("1000-70000"))
    assert load(text, valid_old=IdSet("1000-70000, 65535")).changes == {65535: 1200001}


@pytest.mark.parametrize("bad", [0, 4294967295])
def test_root_and_minus_one_are_refused_even_if_listed(load, bad):
    assert problems(load, f"old,new,name\n{bad},1200001,alice\n", valid_old=IdSet(str(bad)))
