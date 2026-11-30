"""JSON 资料的本地版本键；命中比较不重新分配整棵嵌套键。"""
from __future__ import annotations


def json_value_key(value):
    """保留已有键格式、JSON 类型及成员顺序，仅在版本变化时构造。"""
    if isinstance(value, dict):
        return (dict, tuple((json_value_key(key), json_value_key(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return (type(value), tuple(json_value_key(item) for item in value))
    return (type(value), repr(value) if isinstance(value, float) else value)


def matches_json_key(value, key):
    """沿旧版本键直接比较，不改变缓存准入或业务校验。"""
    kind, previous = key
    if isinstance(value, dict):
        if kind is not dict or len(value) != len(previous):
            return False
        for (name, item), (old_name, old_item) in zip(value.items(), previous):
            if not matches_json_key(name, old_name) or not matches_json_key(item, old_item):
                return False
        return True
    if isinstance(value, (list, tuple)):
        if kind is not type(value) or len(value) != len(previous):
            return False
        for item, old_item in zip(value, previous):
            if not matches_json_key(item, old_item):
                return False
        return True
    return kind is type(value) and (repr(value) if isinstance(value, float) else value) == previous
