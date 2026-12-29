# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
import pytest

from idremap.config import ConfigError, load_config


@pytest.fixture
def conf(tmp_path):
    def _conf(text):
        path = tmp_path / "idremap.toml"
        path.write_text(text)
        return str(path)
    return _conf


def test_defaults():
    c = load_config({}, {})
    assert (c.uid_map, c.gid_map, c.allow_merge, c.service) == (None, None, False, None)
    assert 1000 in c.valid_old_uids and 999 not in c.valid_old_uids
    assert 0 not in c.protected_uids


def test_flag_beats_environment_beats_file(conf):
    path = conf("allow_merge = false\nservice = 'file'\nuid_map = '/file.csv'\n")
    c = load_config({"config": path, "allow_merge": True},
                    {"IDREMAP_ALLOW_MERGE": "no", "IDREMAP_SERVICE": "env"})
    assert (c.allow_merge, c.service, c.uid_map) == (True, "env", "/file.csv")


def test_config_file_can_come_from_the_environment(conf):
    assert load_config({}, {"IDREMAP_CONFIG": conf("service = 'x'\n")}).service == "x"


@pytest.mark.parametrize("name", ["valid_old_uids", "valid_new_uids", "valid_old_gids", "valid_new_gids",
                                  "protected_uids", "protected_gids"])
def test_id_sets_from_file_environment_and_flag(conf, name):
    path = conf(f"{name} = '700, 1000-2000'\n")
    assert str(getattr(load_config({"config": path}, {}), name)) == "700, 1000-2000"
    env = {"IDREMAP_" + name.upper(): "5"}
    assert str(getattr(load_config({"config": path}, env), name)) == "5"
    assert str(getattr(load_config({"config": path, name: "6"}, env), name)) == "6"


def test_paths_in_the_file_are_relative_to_the_file(conf, tmp_path):
    assert load_config({"config": conf("uid_map = 'uids.csv'\n")}, {}).uid_map == str(tmp_path / "uids.csv")


def test_paths_in_flags_and_environment_are_left_alone():
    c = load_config({"uid_map": "u.csv"}, {"IDREMAP_GID_MAP": "g.csv"})
    assert (c.uid_map, c.gid_map) == ("u.csv", "g.csv")


def test_false_flag_still_beats_the_file(conf):
    assert load_config({"config": conf("allow_merge = true\n"), "allow_merge": False}, {}).allow_merge is False


@pytest.mark.parametrize("text,value", [("1", True), ("true", True), ("no", False), ("0", False)])
def test_yes_no_from_the_environment(text, value):
    assert load_config({}, {"IDREMAP_ALLOW_MERGE": text}).allow_merge is value


@pytest.mark.parametrize("text", ["valid_uids = '5'\n", "valid_old_uids = 5\n", "valid_old_uids = '9-5'\n",
                                  "valid_new_gids = ''\n", "allow_merge = 'yes'\n", "uid_map = 5\n", "not toml"])
def test_mistakes_in_the_file_are_errors(conf, text):
    with pytest.raises(ConfigError):
        load_config({"config": conf(text)}, {})


@pytest.mark.parametrize("env", [{"IDREMAP_VALID_OLD_UIDS": "x"}, {"IDREMAP_ALLOW_MERGE": "maybe"},
                                 {"IDREMAP_UID_MAP": ""}])
def test_mistakes_in_the_environment_are_errors(env):
    with pytest.raises(ConfigError, match=next(iter(env))):
        load_config({}, env)


def test_missing_config_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError):
        load_config({"config": str(tmp_path / "none.toml")}, {})
