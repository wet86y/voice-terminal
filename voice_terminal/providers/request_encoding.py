"""请求 JSON 编码片段：就绪快照命中后只编码变化部分，保持标准编码字节。"""
from __future__ import annotations

from dataclasses import dataclass
import base64
import io
import json
from ..core.json_values import json_value_key, matches_json_key


def json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


class _JsonString(str):
    """已在生产者线程完成编码的不可变 JSON 字符串。"""
    def __new__(cls, value, encoded):
        instance = super().__new__(cls, value)
        object.__setattr__(instance, "encoded", encoded)
        return instance

    def __setattr__(self, name, value):
        raise AttributeError("prepared JSON strings are immutable")

    def __deepcopy__(self, memo):
        return self


class PreparedImage(str):
    """Base64 的兼容文字值，同时拥有同一原件的 URL 编码；随图片所有者释放。"""
    def __new__(cls, value, mime_type):
        instance = super().__new__(cls, value)
        object.__setattr__(instance, "mime_type", mime_type)
        object.__setattr__(instance, "encoded_url", json_bytes(f"data:{mime_type};base64,{value}"))
        object.__setattr__(instance, "base64_offset", len(json_bytes(f"data:{mime_type};base64,"))-1)
        return instance

    def __setattr__(self, name, value):
        raise AttributeError("prepared images are immutable")

    def __deepcopy__(self, memo):
        return self

    @property
    def prepared_bytes(self):
        return len(self) + len(self.encoded_url)

    def url(self, mime_type):
        value = f"data:{mime_type};base64,{self}"
        return _JsonString(value, self.encoded_url) if mime_type == self.mime_type else value


def prepare_image(data: bytes, mime_type="image/png") -> PreparedImage:
    """仅在图片生产者的已有后台准备节点调用。"""
    return PreparedImage(base64.b64encode(data).decode("ascii"), mime_type)


def image_url(data, mime_type):
    return data.url(mime_type) if isinstance(data, PreparedImage) else f"data:{mime_type};base64,{data}"


def image_prepared_size(raw_bytes, mime_type="image/png"):
    return 2 * ((raw_bytes + 2) // 3 * 4) + len(json_bytes(f"data:{mime_type};base64,"))


def prepared_size(value):
    return value.prepared_bytes if isinstance(value, PreparedImage) else len(value)


def _key(value):
    # 类型与成员顺序也属于编码版本，False/0、-0.0/0.0 不能错误复用。
    return json_value_key(value)


def _text_item_key(item):
    # 图片块各自携带生产者编码，不在供应商缓存中再保留一份大图。
    # 正式纯文本信封只有这两个有序字段，使用一个扁平键，避免每轮为历史重建嵌套对象图。
    if type(item) is not dict or len(item) != 2 or next(iter(item)) != "role" or "content" not in item:
        return None
    content = item.get("content")
    if type(item["role"]) is not str or type(content) is not list or len(content) != 1:
        return None
    part = content[0]
    if (type(part) is not dict or len(part) != 2 or next(iter(part)) != "type" or "text" not in part
            or type(part["type"]) is not str or part["type"] not in {"input_text", "output_text"}
            or type(part["text"]) is not str):
        return None
    return (item["role"], part["type"], part["text"])


def _write_fragment(stream, value, encode_leaf=None):
    encode_leaf = json_bytes if encode_leaf is None else encode_leaf
    if isinstance(value, _JsonString):
        stream.write(value.encoded)
    elif isinstance(value, PreparedImage):
        # 与 URL 共用已编码正文；归档 Base64 时不再次扫描整图，也不常驻第二份片段。
        stream.write(b'"')
        stream.write(memoryview(value.encoded_url)[value.base64_offset:-1])
        stream.write(b'"')
    elif isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            stream.write(encode_leaf(value))
            return
        stream.write(b"{")
        for index, (key, item) in enumerate(value.items()):
            if index:
                stream.write(b",")
            stream.write(encode_leaf(key))
            stream.write(b":")
            _write_fragment(stream, item, encode_leaf)
        stream.write(b"}")
    elif isinstance(value, (list, tuple)):
        stream.write(b"[")
        for index, item in enumerate(value):
            if index:
                stream.write(b",")
            _write_fragment(stream, item, encode_leaf)
        stream.write(b"]")
    else:
        stream.write(encode_leaf(value))


def prepared_json_bytes(value, *, encode_leaf=None):
    """复用图片拥有的编码；调用方保留原有标量 JSON 语义。"""
    stream = io.BytesIO()
    _write_fragment(stream, value, encode_leaf)
    return stream.getvalue()


def _fragment(value):
    stream = io.BytesIO()
    _write_fragment(stream, value)
    return stream.getvalue()


@dataclass(frozen=True)
class _Snapshot:
    fields: dict
    items: dict


class RequestBodyEncoder:
    """单供应商实例的就绪编码；快照只保留当前正文的稳定片段，有界且无锁等待。"""
    def __init__(self, max_cached_bytes):
        self.max_cached_bytes = max_cached_bytes
        self.version = 0
        self.snapshot = None

    def clear(self):
        self.version += 1
        self.snapshot = None

    def prepare(self, payload):
        """线程中准备；发布由调用方在已有会话代次仍有效时完成。"""
        _, snapshot = self._encode(payload, self.snapshot)
        return snapshot

    def publish(self, snapshot, version):
        if version == self.version:
            previous = self.snapshot
            fields = {**(previous.fields if previous else {}), **snapshot.fields}
            items = {**(previous.items if previous else {}), **snapshot.items}
            size = sum(len(value[1]) for value in fields.values())
            retained = {}
            for key, entry in items.items():
                encoded = entry[1]
                if size + len(encoded) <= self.max_cached_bytes:
                    retained[key] = entry
                    size += len(encoded)
            self.snapshot = _Snapshot(fields, retained)

    def encode(self, payload):
        snapshot = self.snapshot
        if snapshot is None:
            return json_bytes(payload)  # 尚未就绪时完全沿原编码路径，不等待生产者。
        body, updated = self._encode(payload, snapshot)
        self.snapshot = updated
        self.version += 1  # 较早的后台准备不能覆盖本轮已经更新的编码视图。
        return body

    def _encode(self, payload, snapshot):
        fields, items, cached_bytes = {}, {}, 0
        stream = io.BytesIO()
        stream.write(b"{")
        for index, (name, value) in enumerate(payload.items()):
            if index:
                stream.write(b",")
            stream.write(json_bytes(name))
            stream.write(b":")
            if name == "input":
                stream.write(b"[")
                for index, item in enumerate(value):
                    if index:
                        stream.write(b",")
                    key = _text_item_key(item)
                    if key is None:
                        _write_fragment(stream, item)
                        continue
                    entry = snapshot.items.get(key) if snapshot is not None else None
                    if entry is None:
                        encoded = _fragment(item)
                        entry = (key, encoded)
                    else:
                        key, encoded = entry
                    stream.write(encoded)
                    if key not in items and cached_bytes + len(encoded) <= self.max_cached_bytes:
                        items[key] = entry
                        cached_bytes += len(encoded)
                stream.write(b"]")
            else:
                previous = snapshot.fields.get(name) if snapshot is not None else None
                entry = previous if previous is not None and matches_json_key(value, previous[0]) else (_key(value), _fragment(value))
                encoded = entry[1]
                stream.write(encoded)
                if cached_bytes + len(encoded) <= self.max_cached_bytes:
                    fields[name] = entry
                    cached_bytes += len(encoded)
        stream.write(b"}")
        return stream.getvalue(), _Snapshot(fields, items)
