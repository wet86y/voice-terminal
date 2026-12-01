"""DSH context source and auxiliary Responses text projection."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

from .contracts import ShadowContextSnapshot, ShadowContextUpdate


class ShadowContextSource(Protocol):
    @property
    def shadow_input_revision(self) -> int: ...

    @property
    def shadow_context_epoch(self) -> int: ...

    def shadow_context_snapshot(self) -> ShadowContextSnapshot: ...

    def shadow_context_update(self, since_revision: int, *, epoch: int) -> ShadowContextUpdate | ShadowContextSnapshot: ...


def _text_from_output(output: Sequence[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in output:
        if item.get("type") != "message":
            continue
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") in {"output_text", "text"}:
                    value = block.get("text")
                    if isinstance(value, str):
                        parts.append(value)
    return "\n".join(part.strip() for part in parts if part.strip()).strip()
