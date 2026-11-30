"""官方视觉接口硬限制：只拒绝超量副本，不截断交互或删除未消费材料。"""
from __future__ import annotations

import json


MAX_BODY_BYTES = 48 * 1024 ** 2  # MAX_BODY_BYTES（JSON请求体字节上限）。
MAX_IMAGES = 600  # MAX_IMAGES（单次请求图片数量上限）。
MAX_IMAGE_BYTES = 64 * 1024 ** 2  # MAX_IMAGE_BYTES（附件单图字节上限）。
MAX_TOTAL_IMAGE_BYTES = 200 * 1024 ** 2  # MAX_TOTAL_IMAGE_BYTES（含附件的图片总字节上限）。


class RequestCapacityError(RuntimeError):
    """容量错误：原始材料保留；相同超量请求不能通过网络重试恢复。"""
    retryable = False
    error_layer = "context"
    error_code = "REQUEST_CAPACITY"


def image_usage(messages):
    """返回图片数量和已知原件字节数；附件引用继续携带其原件元数据。"""
    images = [part for message in messages if isinstance(message.get("content"), list)
              for part in message["content"] if part.get("type") == "image"]
    total = 0
    for part in images:
        size = part.get("bytes")
        data = part.get("data")
        if isinstance(data, str):
            size = max(0, len(data) * 3 // 4 - (len(data) - len(data.rstrip("="))))
        if type(size) is int and size >= 0:
            total += size
    return len(images), total


def validate_images(messages):
    """上传前检查图片数、已知字节与尺寸，避免为必然失败的请求上传附件。"""
    count, total = image_usage(messages)
    if count > MAX_IMAGES or total > MAX_TOTAL_IMAGE_BYTES:
        raise RequestCapacityError("图片请求超过官方数量或总字节限制，已保留全部材料等待压缩或分批")
    dimension = 4096 if count >= 15 else 8192
    for message in messages:
        if not isinstance(message.get("content"), list):
            continue
        for part in message["content"]:
            if part.get("type") != "image":
                continue
            _, size = image_usage([{"content": [part]}])
            if size > MAX_IMAGE_BYTES:
                raise RequestCapacityError("图片附件超过官方单图字节限制，已保留原件")
            if any(type(part.get(key)) is int and part[key] > dimension for key in ("width", "height")):
                raise RequestCapacityError("图片尺寸超过官方请求限制，已保留原件")


def validate_body(payload, *, encoder=None) -> bytes:
    """检查实际 UTF-8 请求正文并交给发送方复用，不再重新编码。"""
    body = (encoder.encode(payload) if encoder is not None else
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
    if len(body) > MAX_BODY_BYTES:
        raise RequestCapacityError("模型JSON请求体超过官方48 MiB（兆二进制字节）限制，已保留完整输入")
    return body
