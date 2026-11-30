"""就绪版本比较必须保留原类型、顺序及可变容器变更的区分。"""
from copy import deepcopy

import pytest

from voice_terminal.core.json_values import json_value_key, matches_json_key


@pytest.mark.parametrize("value", [None, False, 0, -0.0, 0.0, "中文 🧭\n", [], (), {},
    {"a": [False, 0, -0.0, "完整内容"], "b": {"strict": True}}, {False: "boolean key"}])
def test_unchanged_json_values_match_the_existing_key(value):
    assert matches_json_key(deepcopy(value), json_value_key(value))


@pytest.mark.parametrize("before,after", [
    (False, 0), (True, 1), (-0.0, 0.0), ([1], (1,)),
    ({False: "value"}, {0: "value"}),
    ({"first": 1, "second": 2}, {"second": 2, "first": 1}),
    ({"a": [False]}, {"a": [0]}), ({"a": []}, {"a": [None]}),
    ({"a": {"b": "old"}}, {"a": {"b": "new"}}),
    ({"a": 1}, {"a": 1, "b": 2}), ([1, 2], [2, 1])])
def test_json_types_order_and_nested_mutations_invalidate_the_key(before, after):
    assert not matches_json_key(after, json_value_key(before))


def test_mutating_source_after_preparation_does_not_mutate_the_version():
    source = {"schema": {"properties": ["first", "second"]}}
    original = deepcopy(source)
    key = json_value_key(source)
    source["schema"]["properties"][0] = "changed"
    assert matches_json_key(original, key)
    assert not matches_json_key(source, key)
