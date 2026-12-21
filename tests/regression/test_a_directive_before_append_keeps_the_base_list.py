import json
from typing import Any, Dict

import pytest

from hammer.config import HammerDatabase, load_config_from_string


def _config(*layers: Dict[str, Any]) -> Dict[str, Any]:
    db = HammerDatabase()
    db.update_project([load_config_from_string(json.dumps(layer), is_yaml=False, path="/cfg") for layer in layers])
    return db.get_config()


BASE = {"word": "R", "list": ["old"], "other": ["x"]}


@pytest.mark.parametrize("value, directives, expected", [
    (["${word}/new"], ["subst", "append"], ["old", "R/new"]),
    (["${word}/new"], ["subst", "prepend"], ["R/new", "old"]),
    ("other", ["crossref", "append"], ["old", "x"]),
    ([{"p": "${word}"}], ["deepsubst", "append"], ["old", {"p": "R"}]),
    ('["new"]', ["json2list", "append"], ["old", "new"]),
    (["new"], ["prependlocal", "append"], ["old", "/cfg/new"]),
    (["${word}/new"], ["subst", "prependlocal", "append"], ["old", "/cfg/R/new"]),
    (["list", ["${word}"]], ["deepsubst", "crossappend"], ["old", "R"]),
    # These orders already worked.
    (["${word}/new"], ["append", "subst"], ["old", "R/new"]),
    (["${word}/new"], ["append", "lazysubst"], ["old", "R/new"]),
    (["${word}/new"], ["subst", "prependlocal"], ["/cfg/R/new"]),
])
def test_directives_apply_in_order_onto_the_base_list(value, directives, expected) -> None:
    config = _config(BASE, {"list": value, "list_meta": directives})
    assert config["list"] == expected
    assert config["other"] == ["x"]


def test_append_after_another_directive_creates_a_missing_list() -> None:
    assert _config({"word": "R"}, {"list": ["${word}"], "list_meta": ["subst", "append"]})["list"] == ["R"]


def test_each_layer_appends_once() -> None:
    more = [{"list": [f"${{word}}{i}"], "list_meta": ["subst", "append"]} for i in range(3)]
    assert _config(BASE, *more)["list"] == ["old", "R0", "R1", "R2"]


def test_appending_to_a_crossref_leaves_the_list_it_refers_to_alone() -> None:
    config = _config(BASE, {"list": "other", "list_meta": "crossref"}, {"list": ["new"], "list_meta": "append"})
    assert (config["list"], config["other"]) == (["x", "new"], ["x"])
