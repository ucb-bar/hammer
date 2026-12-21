import pytest

import hammer.config as hammer_config

KEY = "lvs.pegasus.add_130a_primitives"


def _database(project):
    db = hammer_config.HammerDatabase()
    configs, types = hammer_config.load_config_from_defaults("hammer.technology.sky130", types=True)
    db.update_technology(configs, types)
    db.update_project([project])
    return db


def test_true_false_and_the_default_are_accepted():
    assert [_database(p).get_setting(KEY) for p in ({}, {KEY: True}, {KEY: False})] == [True, True, False]


@pytest.mark.parametrize("value", ["false", None, 0])
def test_any_other_value_is_rejected(value):
    with pytest.raises(TypeError):
        _database({KEY: value}).get_setting(KEY)
