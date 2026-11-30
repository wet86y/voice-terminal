"""缺少供应商用量时的后台软预算估算；不参与请求准入。"""
from __future__ import annotations

from functools import cache
import json
import logging


logger = logging.getLogger(__name__)


@cache
def _encoding():
    try:
        import tiktoken
        from ..download_sources import seed_tokenizer_cache
        seed_tokenizer_cache()
        return tiktoken.get_encoding("o200k_base")
    except Exception as exc:
        logger.warning("agent.tokenizer_unavailable error=%s", str(exc)[:200])
        return None


def estimate_context(provider, messages, schema) -> int:
    """只在工作线程调用；图片只计元数据与既有的每张估算值。"""
    from ..screen_capture import image_summary

    image_tokens = sum(1024 for message in messages if isinstance(message.get("content"), list)
                       for part in message["content"] if part.get("type") in {"input_image", "image"})
    budget_messages = image_summary(messages)
    request_shape = {"messages": budget_messages, "tools": schema or [],
                     "thinking": {"type": "enabled"}, "reasoning_effort": "low"}
    payload_builder = getattr(provider, "_responses_payload", None)
    if callable(payload_builder) and getattr(provider, "transport", None) == "responses":
        request_shape = image_summary(payload_builder(budget_messages, model=provider.model,
            schema=schema, schema_name="voice_decision_v06", reasoning_effort="low",
            max_output_tokens=provider.max_output_tokens))
    serialized = json.dumps(request_shape, ensure_ascii=False)
    encoding = _encoding()
    if encoding is not None:
        try:
            return len(encoding.encode(serialized)) + image_tokens
        except Exception as exc:
            logger.warning("agent.tokenizer_estimate_failed error=%s", str(exc)[:200])
    ascii_chars = len(serialized.encode("ascii", "ignore"))
    return max(0, round(ascii_chars / 4 + (len(serialized) - ascii_chars) * 1.1)) + image_tokens
