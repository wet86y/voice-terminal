from __future__ import annotations

import json
import time
import logging
from contextlib import contextmanager, asynccontextmanager, aclosing, AsyncExitStack, ExitStack
from contextvars import ContextVar
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any
from uuid import uuid4

from ..session.context_frames import ContextFrame, ContextLane
from .. import request_audit

logger = logging.getLogger(__name__)


def _safe_error_body(body: str) -> str:
    """safe_error_body（错误正文脱敏）：接口回显图片时也不记录编码。"""
    from ..screen_capture import image_summary
    import re
    try:
        return json.dumps(image_summary(json.loads(body)), ensure_ascii=False)
    except (ValueError, TypeError):
        return re.sub(r"data:image/[^;\s]+;base64,[A-Za-z0-9+/=]+", "[图片编码]", body)

REASONING_EFFORTS = frozenset({"off", "low", "medium", "high", "max"})


def _canonical_reasoning_effort(value: str | None, *, default: str = "off") -> str:
    candidate = str(value or default).strip().lower()
    # ``none`` is the provider/native spelling used by the status observer;
    # the product-facing model policy uses ``off`` consistently.
    if candidate == "none":
        candidate = "off"
    if candidate not in REASONING_EFFORTS:
        raise ValueError(
            "reasoning_effort must be off, low, medium, high, or max"
        )
    return candidate


class DeepSeekError(RuntimeError):
    retryable = False
    error_layer = "provider"
    error_code = "PROVIDER_ERROR"


class DeepSeekHttpError(DeepSeekError):
    """HTTP failure with machine-readable retry policy."""

    error_layer = "transport"

    def __init__(self, status_code: int, body: str = "", *, retry_after: str | None = None) -> None:
        self.status_code = int(status_code)
        self.retry_after = retry_after
        self.retryable = self.status_code == 429 or 500 <= self.status_code < 600
        self.error_code = "RATE_LIMITED" if self.status_code == 429 else (
            "PROVIDER_5XX" if 500 <= self.status_code < 600 else "HTTP_ERROR"
        )
        self.body_preview = _safe_error_body(str(body))[:500]
        super().__init__(f"推理接口 HTTP {self.status_code}: {self.body_preview}")


class DeepSeekImageReferenceError(DeepSeekHttpError):
    """ImageReferenceError（图片引用失效）：保留逻辑历史，仅允许有界传输恢复。"""
    def __init__(self, status_code: int):
        super().__init__(status_code, "已上传的图片引用失效，将重建传输引用")
        self.retryable = True
        self.error_code = "IMAGE_REFERENCE_INVALID"


class DeepSeekTransportError(DeepSeekError):
    """Connection/timeout failure which preserves whether content arrived."""

    error_layer = "transport"

    def __init__(self, kind: str, *, received_content: bool = False) -> None:
        self.transport_kind = kind
        self.received_content = bool(received_content)
        self.retryable = not self.received_content
        self.error_code = {
            "timeout": "TRANSPORT_TIMEOUT",
            "connect": "TRANSPORT_CONNECT",
        }.get(kind, "TRANSPORT_FAILURE")
        super().__init__(
            f"推理接口传输失败: {kind}; received_content（已收到内容）={self.received_content}"
        )


class DeepSeekResponseTerminalError(DeepSeekError):
    """Structured non-success terminal from the Responses stream."""

    def __init__(self, kind: str, *, status: str | None = None,
                 reason: str | None = None, error_code: str | None = None,
                 stream_metrics: Mapping[str, Any] | None = None) -> None:
        self.terminal_kind = kind
        self.status = status
        self.reason = reason
        self.provider_error_code = error_code
        self.error_code = "RESPONSE_TERMINAL_FAILURE"
        self.stream_metrics = dict(stream_metrics or {})
        super().__init__(
            f"Responses terminal failure: {kind}/{status or 'unknown'}"
            f" reason={reason or 'unknown'} code={error_code or 'unknown'}"
        )


class DeepSeekClient:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        provider: str = "deepseek",
        api_key_env: str = "DEEPSEEK_API_KEY",
        session_id: str | None = None,
        timeout_ms: int = 30000,
        thinking: str = "disabled",
        reasoning_effort: str = "low",
        allowed_reasoning: Sequence[str] | None = None,
        transport: str = "chat_completions",
        max_output_tokens: int = 393216,
        protocol_recovery_limit: int = 1,
        transport_retry_limit: int = 2,
    ) -> None:
        if provider not in {"deepseek", "minimax", "opencode_go", "openai_compatible"}:
            raise ValueError("provider must be deepseek, opencode_go, or openai_compatible")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self._request_key = ContextVar("inference_request_key", default=None)  # 单请求凭据冻结，不记录正文。
        self.provider = provider
        self.api_key_env = api_key_env
        self.session_id = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
        self.user_agent = "voice-terminal-backend/0.6" if provider == "opencode_go" else None
        self.timeout_ms = timeout_ms
        self.thinking = thinking
        self.reasoning_effort = _canonical_reasoning_effort(reasoning_effort)
        raw_allowed = REASONING_EFFORTS if allowed_reasoning is None else allowed_reasoning
        normalized_allowed = tuple(dict.fromkeys(
            _canonical_reasoning_effort(value) for value in raw_allowed
        ))
        if not normalized_allowed:
            raise ValueError("allowed_reasoning must contain at least one effort")
        if self.reasoning_effort not in normalized_allowed:
            raise ValueError("reasoning_effort must be included in allowed_reasoning")
        self.allowed_reasoning = frozenset(normalized_allowed)
        if transport not in {"chat_completions", "responses"}:
            raise ValueError("transport must be chat_completions or responses")
        if max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be positive")
        self.transport = transport
        self.max_output_tokens = max_output_tokens
        self.protocol_recovery_limit = max(0, protocol_recovery_limit)
        self.transport_retry_limit = max(0, transport_retry_limit)
        self.supports_decision_schema = True
        from urllib.parse import urlsplit
        from ..inference import MODEL_CAPABILITIES
        self.capabilities = MODEL_CAPABILITIES.get(self.model, {})
        self.supports_images = bool(self.capabilities.get("images")) and (provider == "minimax" or urlsplit(self.base_url).hostname == "api.deepseek.com")
        self._client = None
        self._observation_files = None
        self._observation_file_root = None
        self.observation_file_error = None  # observation_file_error（周期附件组件故障，不阻断普通主语音）。
        self._observation_request = ContextVar("observation_request", default=None)
        self._upload_priority = ContextVar("image_upload_priority", default=0)
        from .image_uploads import PriorityUploads
        self._image_upload_limit = PriorityUploads(2, self._upload_priority.get)
        self._image_scope = None
        self._image_sources = {}
        self._image_seen = set()
        self._image_upload_tasks = {}
        from .request_encoding import RequestBodyEncoder
        from .request_limits import MAX_BODY_BYTES
        self._body_encoder = RequestBodyEncoder(MAX_BODY_BYTES)
        self._encoding_preparation = None
        self._history_encoding_preparation = None
        self._schema_encoding = None

    def set_session_id(self, session_id: str | None) -> None:
        """Bind subsequent provider requests to the current conversation."""
        value = session_id.strip() if isinstance(session_id, str) else ""
        value = value or None
        if value != self.session_id:
            self.clear_request_encoding()
        self.session_id = value

    def clear_request_encoding(self):
        self._body_encoder.clear()
        self._schema_encoding = None
        for task in (self._encoding_preparation, self._history_encoding_preparation):
            if task is not None and not task.done():
                task.cancel()

    def prepare_request_encoding(self, messages, schema):
        """监听准备节点提交稳定片段；请求只读就绪快照，不等待这个任务。"""
        if self.transport != "responses":
            return
        import asyncio
        from copy import deepcopy
        frozen_messages, frozen_schema = deepcopy(messages), deepcopy(schema)
        version = self._body_encoder.version
        model, maximum = self.model, self.max_output_tokens
        effort = self.capabilities.get("forced_effort") or (
            self.reasoning_effort if self.thinking != "disabled" else "off")
        previous = self._encoding_preparation
        if previous is not None and not previous.done():
            previous.cancel()

        def prepare():
            from .request_encoding import _key
            schema_encoding = (_key(frozen_schema), json.dumps(frozen_schema, ensure_ascii=False, separators=(",", ":")))
            payload = self._responses_payload(frozen_messages, model=model, schema=frozen_schema,
                schema_name="voice_decision_v06", reasoning_effort=effort, max_output_tokens=maximum,
                _schema_json=schema_encoding[1])
            return self._body_encoder.prepare(payload), schema_encoding

        async def publish():
            try:
                snapshot, schema_encoding = await asyncio.to_thread(prepare)
                self._body_encoder.publish(snapshot, version)
                if version == self._body_encoder.version and len(schema_encoding[1]) <= self._body_encoder.max_cached_bytes // 4:
                    self._schema_encoding = schema_encoding
            except Exception:
                logger.warning("inference.encoding_preparation_failed", exc_info=True)

        self._encoding_preparation = asyncio.create_task(publish(), name="voice-request-encoding")

    def prepare_history_encoding(self, messages):
        """历史编码独立发布，不等待人格、固定字段、图片或字幕准备。"""
        if self.transport != "responses":
            return
        import asyncio
        from copy import deepcopy
        frozen = deepcopy(messages)
        version = self._body_encoder.version
        previous = self._history_encoding_preparation
        if previous is not None and not previous.done():
            previous.cancel()

        def prepare():
            return self._body_encoder.prepare({"input": [self._responses_input(frame) for frame in frozen]})

        async def publish():
            try:
                snapshot = await asyncio.to_thread(prepare)
                self._body_encoder.publish(snapshot, version)
            except Exception:
                logger.warning("inference.history_encoding_preparation_failed", exc_info=True)

        self._history_encoding_preparation = asyncio.create_task(publish(), name="voice-history-encoding")

    def _request_schema_json(self, schema):
        from .request_encoding import _key, matches_json_key
        previous = self._schema_encoding
        if previous is not None and matches_json_key(schema, previous[0]):
            return previous[1]
        key = _key(schema)
        encoded = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        # 一份固定结构文字，不累计历史版本；超大结构沿原路径，不保留额外副本。
        if len(encoded) <= self._body_encoder.max_cached_bytes // 4:
            self._schema_encoding = (key, encoded)
        return encoded

    def supports_reasoning_effort(self, value: str | None) -> bool:
        return _canonical_reasoning_effort(value, default=self.reasoning_effort) in self.allowed_reasoning

    def _request_headers(self, *, streaming: bool = False) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._request_key.get() or self.api_key}"}
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        if self.session_id:
            headers["x-opencode-session"] = self.session_id
        if streaming:
            headers.update({
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            })
        return headers

    @contextmanager
    def credential_scope(self):
        """credential_scope（请求认证作用域）：图片上传及响应流共用请求开始时的密钥。"""
        token = self._request_key.set(self.api_key)
        request = {"cycles": set(), "stack": ExitStack()}
        image_token = self._observation_request.set(request)
        try:
            yield
        finally:
            request["stack"].close()
            for cycle in request["cycles"]:
                self._release_retired_image_cycle(cycle)
            self._observation_request.reset(image_token)
            self._request_key.reset(token)

    def configure_observation_files(self, root, *, existing=None):
        """配置周期回收位置；同凭据供应方切换时可继续使用既有周期管理器。"""
        from pathlib import Path
        import hashlib
        self._observation_file_root = Path(root)
        scope = self._image_scope_key()
        expected = self._observation_file_root / ("cloud-files-" + hashlib.sha256(scope.encode()).hexdigest() + ".json")
        if existing is not None and existing.scope == scope and existing.path == expected:
            self._observation_files = existing
            self._bind_observation_callbacks(existing)
        elif expected.exists():
            try:
                self._observation_store().schedule_cleanup()
            except Exception as exc:
                self.observation_file_error = type(exc).__name__
                logger.warning("deepseek.observation_cleanup_unavailable reason=%s", type(exc).__name__)

    def _observation_store(self):
        from ..screen_observation.files import CycleFiles
        if self._observation_file_root is None:
            raise DeepSeekError("尚未配置周期附件回收目录")
        scope = self._image_scope_key()
        if self._observation_files is None:
            # 回调在绑定时冻结凭据和服务地址，不从日志保存或恢复密钥。
            self._observation_files = CycleFiles(self._observation_file_root, scope,
                upload=None, delete=None)
            self._bind_observation_callbacks(self._observation_files)
        if self._observation_files.scope != scope:
            raise DeepSeekError("周期附件凭据作用域已变化，需要重新建立观察周期")
        return self._observation_files

    def _bind_observation_callbacks(self, store):
        import asyncio
        import hashlib
        key = self._request_key.get() or self.api_key
        endpoint = self.base_url
        headers = {"Authorization": f"Bearer {key}"}
        async def upload(data, mime):
            client = await self._http_client()
            digest = hashlib.sha256(data).hexdigest()
            async with self._audited_image_upload(data):
                response = await client.post(f"{endpoint}/files", headers=headers,
                    data={"purpose": "user_data", "expires_after[anchor]": "created_at", "expires_after[seconds]": "604800"},
                    files={"file": (f"{digest}.png", data, mime)})
                response.raise_for_status()
            return response.json()
        async def delete(identifier):
            client = await self._http_client()
            response = await client.delete(f"{endpoint}/files/{identifier}", headers=headers)
            if response.status_code != 404:
                response.raise_for_status()
        store.upload, store.delete = upload, delete

    def begin_observation_cycle(self, cycle_id):
        if not self.supports_images or self.capabilities.get("images") != "files":
            raise DeepSeekError("当前模型不支持官方图片附件观察")
        self._observation_store().start_cycle(cycle_id)

    def retire_observation_cycle(self, cycle_id):
        if self._observation_files is not None:
            self._observation_files.retire_cycle(cycle_id)
            self._release_retired_image_cycle(cycle_id)

    def _release_retired_image_cycle(self, cycle):
        store = self._observation_files
        if store is None or cycle not in store.retired or store.leases.get(cycle):
            return
        self._image_seen.difference_update([item for item in self._image_seen if item[0] == cycle])
        for key, row in list(self._image_sources.items()):
            if row.get("cycle_id") == cycle:
                self._image_sources.pop(key, None)

    async def _http_client(self):
        if self._client is None:
            try:
                import httpx  # type: ignore
            except ImportError as exc:
                raise DeepSeekError("缺少 httpx，请先运行 scripts\\setup.ps1。") from exc
            timeout = httpx.Timeout(self.timeout_ms / 1000, connect=min(5, self.timeout_ms / 1000))
            self._client = httpx.AsyncClient(timeout=timeout)
        return self._client

    async def close(self) -> None:
        import asyncio
        self.clear_request_encoding()
        await asyncio.gather(*(task for task in (self._encoding_preparation, self._history_encoding_preparation)
                               if task is not None), return_exceptions=True)
        self._encoding_preparation = self._history_encoding_preparation = None
        uploads = tuple(self._image_upload_tasks.values())
        for task in uploads:
            task.cancel()
        if uploads:
            await asyncio.gather(*uploads, return_exceptions=True)
        if self._observation_files is not None:
            import asyncio
            for cycle in tuple(self._observation_files.active):
                self._observation_files.retire_cycle(cycle)
            try:
                await asyncio.wait_for(self._observation_files.flush(), timeout=3)
            except TimeoutError:
                pending = tuple(self._observation_files.tasks)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @asynccontextmanager
    async def _audited_image_upload(self, data):
        """区分上传排队与实际上传；并发槽、优先级和重试策略保持原样。"""
        async with AsyncExitStack() as stack:
            with request_audit.phase("image_upload_wait"):
                await stack.enter_async_context(self._image_upload_limit)
            audit = request_audit.current()
            if audit is not None:
                audit.count("image_upload_attempts")
                audit.count("image_upload_bytes", len(data))
            with request_audit.phase("image_upload"):
                yield
            if audit is not None:
                audit.count("image_upload_successes")

    def _image_scope_key(self):
        import hashlib
        return hashlib.sha256(f"{self.base_url}\0{self._request_key.get() or self.api_key}".encode()).hexdigest()

    def _select_image_scope(self):
        scope = self._image_scope_key()
        if self._image_scope != scope:
            self._image_scope = scope
            self._image_sources = {}
            self._image_seen.clear()
        return self._image_sources

    @staticmethod
    def _image_key(part):
        import hashlib
        identity = part.get("attachment_id") or part.get("sha256") or part.get("data", "")
        return hashlib.sha256((str(part.get("observation_cycle", "")) + "\0" + identity).encode()).hexdigest()

    def upload_images(self, parts):
        """由持久截图或观察点生产者触发；临时拼图不上传。"""
        import asyncio
        if not self.supports_images or self.capabilities.get("images") != "files":
            return
        sources = self._select_image_scope()
        for part in parts:
            key = self._image_key(part)
            task_key = (self._image_scope, key)
            if task_key in self._image_upload_tasks or sources.get(key, {}).get("expires_at", 0) > time.time():
                continue
            with self.credential_scope():
                task = asyncio.create_task(self._upload_image(dict(part), key, sources), name="image-upload")
            self._image_upload_tasks[task_key] = task
            task.add_done_callback(lambda done, key=task_key: self._image_upload_tasks.pop(key, None))

    async def _upload_image(self, part, key, sources):
        import asyncio
        import base64
        cycle = part.get("observation_cycle")
        try:
            raw = await asyncio.to_thread(base64.b64decode, part["data"], validate=True)
            if cycle:
                store = self._observation_store()
                with store.lease(cycle):
                    identifier = await store.resolve(cycle, raw, part["mime_type"])
                    row = store.records[identifier]
                    expires = row["expires_at"]
                    if cycle not in store.active:
                        return
            else:
                client = await self._http_client()
                async with self._audited_image_upload(raw):
                    response = await client.post(f"{self.base_url}/files", headers=self._request_headers(),
                        data={"purpose": "user_data", "expires_after[anchor]": "created_at", "expires_after[seconds]": "604800"},
                        files={"file": (f"{key}.png", raw, part["mime_type"])})
                    response.raise_for_status()
                value = response.json()
                identifier = value["id"]
                if not isinstance(identifier, str) or not identifier.startswith("file-api-"):
                    raise ValueError("文件接口未返回有效图片标识")
                expires = value.get("expires_at")
                if isinstance(expires, bool) or not isinstance(expires, (int, float)) or expires <= time.time():
                    expires = time.time() + 604800
            sources[key] = {"file_id": identifier, "expires_at": expires, **({"cycle_id": cycle} if cycle else {})}
        except Exception as exc:
            logger.warning("deepseek.image_upload_failed reason=%s", type(exc).__name__)
        finally:
            if cycle:
                self._release_retired_image_cycle(cycle)

    def prepare_messages(self, messages):
        """只投影就绪传输形式；首次 Base64，后续可复用 file_id。"""
        prepared = []
        self._select_image_scope()
        request = self._observation_request.get()
        for frame in messages:
            if not isinstance(frame.get("content"), list):
                prepared.append(dict(frame))
                continue
            parts = []
            for original in frame["content"]:
                part = dict(original)
                if part.get("type") == "image":
                    cycle = part.get("observation_cycle")
                    if cycle:
                        if request is None:
                            raise DeepSeekError("周期图片必须在冻结请求作用域内准备")
                        if cycle not in request["cycles"]:
                            request["stack"].enter_context(self._observation_store().lease(cycle))
                            request["cycles"].add(cycle)
                    if "data" in part:
                        key = self._image_key(part)
                        source = self._image_sources.get(key)
                        if (cycle, key) in self._image_seen and source and source["expires_at"] > time.time():
                            part["file_id"] = source["file_id"]
                            part.pop("data")
                        self._image_seen.add((cycle, key))
                parts.append(part)
            prepared.append({**frame, "content": parts})
        return prepared

    def image_transport_snapshot(self):
        """image_transport_snapshot（图片传输检查点）：保存引用和有效期，不保存凭据或编码。"""
        scope = self._image_scope_key()
        return {"scope": scope, "sources": {key: dict(value) for key, value in self._image_sources.items()
            if scope == self._image_scope and "cycle_id" not in value}}

    def restore_image_transport(self, snapshot):
        if self._image_sources or not isinstance(snapshot, dict):
            return
        if snapshot.get("scope") != self.image_transport_snapshot()["scope"]:
            return
        rows = snapshot.get("sources")
        if not isinstance(rows, dict):
            return
        self._image_scope = snapshot["scope"]
        self._image_sources = {key: dict(value) for key, value in rows.items()
            if isinstance(key, str) and len(key) == 64 and isinstance(value, dict)
            and (not value or (isinstance(value.get("file_id"), str) and value["file_id"].startswith("file-api-")
                 and isinstance(value.get("expires_at"), (float, int))))}

    def _check_image_reference_error(self, messages, status, body):
        """图片被删除或失效时，重建所涉引用；逻辑消息及成品字节保持不变。"""
        text = body.casefold()
        if status not in {400, 404} or "file" not in text or not any(word in text for word in ("expired", "deleted", "not found", "not_found", "not exist", "invalid file")):
            return
        used = {part["file_id"] for message in messages if isinstance(message.get("content"), list)
                for part in message["content"] if isinstance(part, dict) and isinstance(part.get("file_id"), str)}
        if not used:
            return
        rejected = {identifier for identifier in used if identifier.casefold() in text} or used
        if self._observation_files is not None:
            self._observation_files.invalidate(rejected)
        self._image_sources = {key: source for key, source in getattr(self, "_image_sources", {}).items() if source.get("file_id") not in rejected}
        logger.warning("deepseek.image_reference_invalid count=%s cache_rebuild=true", len(rejected))
        raise DeepSeekImageReferenceError(status)

    async def prewarm(self) -> None:
        """Warm DNS/TCP/TLS/auth transport only; never starts inference."""
        if not self.api_key:
            return
        client = await self._http_client()
        response = await client.get(f"{self.base_url}/models", headers=self._request_headers())
        if response.status_code >= 400:
            raise DeepSeekError(f"DeepSeek 预热失败：HTTP {response.status_code}")
        logger.info("deepseek.prewarm_ok status=%d", response.status_code)

    def _request_payload(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": str(message.get("role") or "user"), "content": self._chat_content(message.get("content"))}
                for message in messages
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        effective_effort = _canonical_reasoning_effort(
            reasoning_effort, default=self.reasoning_effort,
        )
        if effective_effort not in self.allowed_reasoning:
            raise DeepSeekError(
                f"模型不支持思考等级 {effective_effort}；允许值为 "
                f"{', '.join(sorted(self.allowed_reasoning))}。"
            )
        thinking_enabled = effective_effort != "off" and (
            reasoning_effort is not None or self.thinking != "disabled"
        )
        payload["thinking"] = {"type": "enabled" if thinking_enabled else "disabled"}
        if thinking_enabled:
            payload["reasoning_effort"] = effective_effort
        return payload

    @staticmethod
    def _chat_content(content):
        """_chat_content（旧聊天接口图片格式）。"""
        if not isinstance(content, list):
            return str(content or "")
        from ..session.multimodal import responses_content
        result = []
        for part in responses_content(content):
            if part["type"] in {"input_text", "output_text"}:
                result.append({"type": "text", "text": part["text"]})
            elif "file_id" in part:
                result.append({"type": "file", "file_id": part["file_id"]})
            else:
                result.append({"type": "image_url", "image_url": {"url": part["image_url"], "detail": part.get("detail", "high")}})
        return result

    @staticmethod
    def _normalize_usage(usage: Mapping[str, Any]) -> dict[str, Any]:
        """Normalize official Responses and legacy relay cache accounting."""

        normalized = dict(usage)
        if isinstance(usage.get("input_tokens"), int):
            normalized["prompt_tokens"] = usage["input_tokens"]
        if isinstance(usage.get("output_tokens"), int):
            normalized["completion_tokens"] = usage["output_tokens"]
        details = usage.get("input_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, Mapping) else None
        if not isinstance(cached, int):
            cached = usage.get("prompt_cache_hit_tokens")
        if isinstance(cached, int):
            normalized["cached_tokens"] = cached
        missed = usage.get("prompt_cache_miss_tokens")
        if isinstance(missed, int):
            normalized["cache_miss_tokens"] = missed
        elif isinstance(normalized.get("prompt_tokens"), int) and isinstance(cached, int):
            normalized["cache_miss_tokens"] = max(0, normalized["prompt_tokens"] - cached)
        return normalized

    @staticmethod
    def _responses_input(message):
        from ..session.multimodal import responses_content
        content = message.get("content") or ""
        return {"role": str(message.get("role") or "user"),
                "content": responses_content(content) if isinstance(content, list) else [{"type": "input_text", "text": content}]}

    @staticmethod
    def _responses_payload(
        messages: Sequence[Mapping[str, Any]], *, model: str, schema: Mapping[str, Any],
        schema_name: str, reasoning_effort: str, max_output_tokens: int,
        voice_protocol: bool = True, _schema_json: str | None = None,
    ) -> dict[str, Any]:
        instructions: list[str] = []
        input_items: list[dict[str, Any]] = []
        for message in messages:
            role = str(message.get("role") or "user")
            content = message.get("content") or ""
            lane = ContextFrame.lane_of(dict(message))
            if lane == ContextLane.STATIC_INSTRUCTIONS:
                if role != "system":
                    raise ValueError("static instructions must use the system role")
                instructions.append(content)
                continue
            if lane not in {ContextLane.SUMMARY, ContextLane.HISTORY, ContextLane.REQUEST_TAIL}:
                raise ValueError("unsupported model context lane")
            input_items.append(DeepSeekClient._responses_input(message))
        compatibility = ('输出一个完整 JSON（结构化决策）：speak（语音决策）与 actions（动作列表）。'
            'wait（等待）时 text（文本）必须为空字符串。动作包装为 {"name":"动作名称","arguments":{自身参数}}；'
            '可包含多个不同动作，request_shadow（后台请求）每份输出最多一次。每个动作只填写自身参数，禁止跨工具占位。'
            '\nJSON Schema（结构定义）：\n' + (_schema_json if _schema_json is not None else
                json.dumps(schema, ensure_ascii=False, separators=(",", ":"))))
        if not voice_protocol:
            compatibility = ""  # 摘要请求只使用自身指令和严格结构，不混入主语音协议。
        return {
            "model": model,
            "instructions": "\n\n".join([*instructions, *([compatibility] if compatibility else [])]),
            "input": input_items,
            "reasoning": {
                "effort": "none" if _canonical_reasoning_effort(reasoning_effort) == "off"
                else _canonical_reasoning_effort(reasoning_effort),
            },
            "text": {"format": {
                "type": "json_schema", "name": schema_name,
                "strict": True, "schema": dict(schema),
            }},
            "stream": True,
            "max_output_tokens": max_output_tokens,
        }

    async def stream_chat(self, messages, *, cancel_event=None) -> AsyncIterator[str]:
        async with aclosing(self.stream_events(messages, cancel_event=cancel_event)) as stream:
            async for item in stream:
                if item["type"] == "content":
                    yield item["text"]

    async def summarize_context(self, messages) -> dict:
        parent = request_audit.current()
        audit = request_audit.RequestAudit(
            parent.conversation_id if parent else self.session_id,
            "summary-" + uuid4().hex,
            parent.turn_id if parent else None, "compaction",
            prompt_kind="context_summary", source_request_id=parent.request_id if parent else None)
        status, error = "completed", None
        try:
            with request_audit.bind(audit):
                return await self._summarize_context_scoped(messages)
        except BaseException as exc:
            error = type(exc).__name__
            status = "cancelled" if error in {"CancelledError", "GeneratorExit"} else "failed"
            raise
        finally:
            audit.finish(status, error)

    async def _summarize_context_scoped(self, messages) -> dict:
        """独立摘要请求：同一模型、低思考、共享图片附件缓存，不执行语音动作。"""
        if not self.api_key:
            raise DeepSeekError("未配置模型接口凭据，无法压缩上下文")
        if self.transport != "responses" or "low" not in self.allowed_reasoning:
            raise DeepSeekError("当前模型路由不支持独立低思考摘要请求")
        schema = {"type": "object", "additionalProperties": False,
                  "properties": {"interaction_summary": {"type": "string", "description": "交互摘要"},
                                 "observation_summary": {"type": "string", "description": "观察摘要"}},
                  "required": ["interaction_summary", "observation_summary"]}
        priority = self._upload_priority.set(1)
        try:
            with self.credential_scope():
                prepared = self.prepare_messages(messages)
                content = []
                async for event in self._stream_responses(prepared, schema=schema, schema_name="context_summary",
                        reasoning_effort="low", voice_protocol=False):
                    if event["type"] == "content":
                        content.append(event["text"])
                result = json.loads("".join(content))
        finally:
            self._upload_priority.reset(priority)
        if (not isinstance(result, dict) or set(result) != set(schema["required"])
                or any(not isinstance(value, str) for value in result.values())):
            raise DeepSeekError("摘要结构无效，保留旧上下文")
        return result

    async def stream_events(self, messages, *, cancel_event=None, json_mode=False, transport=None,
                            schema=None, schema_name="voice_decision_v06", reasoning_effort=None):
        selected = transport or self.transport
        stream = self._stream_events_scoped(messages, cancel_event=cancel_event, json_mode=json_mode,
            transport=transport, schema=schema, schema_name=schema_name, reasoning_effort=reasoning_effort)
        if selected == "responses":
            async with aclosing(stream):
                async for item in stream:
                    yield item
        else:
            with request_audit.model_attempt(self, selected) as attempt:
                async with aclosing(stream):
                    async for item in stream:
                        attempt.observe(item)
                        yield item

    async def _stream_events_scoped(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        cancel_event: Any = None,
        json_mode: bool = False,
        transport: str | None = None,
        schema: Mapping[str, Any] | None = None,
        schema_name: str = "voice_decision_v06",
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[dict]:
        # 所有入口统一执行能力策略，包括静默、唤醒和恢复请求。
        reasoning_effort = self.capabilities.get("forced_effort") or reasoning_effort
        if not self.api_key:
            raise DeepSeekError(f"未配置 {self.api_key_env}")
        try:
            import httpx  # type: ignore
        except ImportError as exc:
            raise DeepSeekError("缺少 httpx，请先运行 scripts\\setup.ps1。") from exc

        selected_transport = transport or self.transport
        if selected_transport == "responses":
            if schema is None:
                raise DeepSeekError("Responses transport requires a decision JSON Schema")
            selected_effort = _canonical_reasoning_effort(
                reasoning_effort,
                default=self.reasoning_effort if self.thinking != "disabled" else "off",
            )
            if selected_effort not in self.allowed_reasoning:
                raise DeepSeekError(
                    f"模型不支持思考等级 {selected_effort}；允许值为 "
                    f"{', '.join(sorted(self.allowed_reasoning))}。"
                )
            async with aclosing(self._stream_responses(
                messages, schema=schema, schema_name=schema_name,
                reasoning_effort=selected_effort,
                cancel_event=cancel_event,
            )) as stream:
                async for item in stream:
                    yield item
            return
        if selected_transport != "chat_completions":
            raise DeepSeekError(f"unsupported DeepSeek transport: {selected_transport}")

        headers = self._request_headers(streaming=True)
        timeout = httpx.Timeout(self.timeout_ms / 1000, connect=min(5, self.timeout_ms / 1000))
        logger.info(
            "deepseek.request_start model=%s messages=%d timeout_ms=%d",
            self.model,
            len(messages),
            self.timeout_ms,
        )
        delta_count = 0
        response_chars = 0
        payload = self._request_payload(messages, reasoning_effort=reasoning_effort)
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        finished = False
        try:
            client = await self._http_client()
            attempt = request_audit.current_attempt()
            if attempt is not None:
                attempt.sent()
            async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
            ) as response:
                attempt = request_audit.current_attempt()
                if attempt is not None:
                    import time
                    attempt.http_status, attempt.accepted_at = response.status_code, time.monotonic()
                logger.info("deepseek.response_status status=%d", response.status_code)
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", errors="replace")
                    self._check_image_reference_error(messages, response.status_code, body)
                    logger.error("deepseek.http_error status=%d body=%r", response.status_code, _safe_error_body(body)[:500])
                    raise DeepSeekHttpError(
                        response.status_code, body,
                        retry_after=getattr(response, "headers", {}).get("Retry-After"),
                    )
                if any(isinstance(m.get("content"), list) and any(p.get("type") in {"input_image", "image_url", "file"} for p in m["content"]) for m in payload.get("input", payload.get("messages", []))):
                    yield {"type": "accepted"}  # accepted（模型HTTP接口已接受）。
                async for line in response.aiter_lines():
                        if cancel_event is not None and cancel_event.is_set():
                            return
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            if not finished:
                                raise DeepSeekError("LLM stream ended without finish reason")
                            return
                        try:
                            parsed = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        usage = parsed.get("usage") if isinstance(parsed, dict) else None
                        if isinstance(usage, dict):
                            if attempt is not None:
                                attempt.note_usage(usage)
                            yield {"type": "usage", "usage": self._normalize_usage(usage)}
                        choices = parsed.get("choices") if isinstance(parsed, dict) else None
                        if not isinstance(choices, list) or not choices:
                            continue
                        delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                        reasoning = delta.get("reasoning_content") if isinstance(delta, dict) else None
                        if isinstance(reasoning, str) and reasoning:
                            yield {"type": "reasoning", "text": reasoning}
                        text = delta.get("content") if isinstance(delta, dict) else None
                        if isinstance(text, str) and text:
                            delta_count += 1
                            response_chars += len(text)
                            logger.debug(
                                "deepseek.delta count=%d response_chars=%d text=%r",
                                delta_count,
                                response_chars,
                                text[:120],
                            )
                            yield {"type": "content", "text": text}
                        reason = choices[0].get("finish_reason")
                        if reason is not None:
                            if reason != "stop":
                                raise DeepSeekError(f"LLM incomplete response: {reason}")
                            finished = True
                            yield {"type": "finish", "reason": reason}
                if not finished:
                    raise DeepSeekError("LLM stream disconnected before completion")
            logger.info("deepseek.request_done deltas=%d response_chars=%d", delta_count, response_chars)
        except DeepSeekError as exc:
            exc.provider = self.provider  # provider（错误所属供应方），不改变重试预算。
            exc.args = (f"{self.provider}（推理供应方）：{exc}",)
            raise
        except Exception as exc:
            logger.exception("deepseek.request_failed")
            kind = "timeout" if "timeout" in type(exc).__name__.casefold() else (
                "connect" if "connect" in type(exc).__name__.casefold() else "transport"
            )
            raise DeepSeekTransportError(kind, received_content=response_chars > 0) from exc

    async def _stream_responses(self, messages, *, schema, schema_name, reasoning_effort,
                                cancel_event=None, voice_protocol=True):
        with request_audit.model_attempt(self, "responses") as attempt:
            async with aclosing(self._stream_responses_scoped(messages, schema=schema, schema_name=schema_name,
                    reasoning_effort=reasoning_effort, cancel_event=cancel_event, voice_protocol=voice_protocol)) as stream:
                async for item in stream:
                    attempt.observe(item)
                    yield item

    async def _stream_responses_scoped(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        schema: Mapping[str, Any],
        schema_name: str,
        reasoning_effort: str,
        cancel_event: Any = None,
        voice_protocol: bool = True,
    ) -> AsyncIterator[dict]:
        logger.info("inference.request provider（供应方）=%s model（模型）=%s", self.provider, self.model)
        headers = self._request_headers(streaming=True)
        payload = self._responses_payload(
            messages, model=self.model, schema=schema, schema_name=schema_name,
            reasoning_effort=reasoning_effort, max_output_tokens=self.max_output_tokens,
            voice_protocol=voice_protocol, _schema_json=self._request_schema_json(schema) if voice_protocol else None,
        )
        from .request_limits import validate_body, validate_images
        validate_images(messages)
        encoded_body = validate_body(payload, encoder=self._body_encoder)
        terminal = False
        streamed_parts: list[str] = []
        completed_text: str | None = None
        stream_metrics: dict[str, Any] = {
            "sse_event_count": 0,
            "sse_malformed_count": 0,
            "sequence_missing_count": 0,
            "sequence_duplicate_count": 0,
            "sequence_non_increasing_count": 0,
            "sequence_jump_count": 0,
            "first_sequence": None,
            "last_sequence": None,
        }

        def observe_sequence(event: Mapping[str, Any]) -> None:
            stream_metrics["sse_event_count"] += 1
            sequence = event.get("sequence_number")
            if not isinstance(sequence, int) or isinstance(sequence, bool):
                stream_metrics["sequence_missing_count"] += 1
                return
            previous = stream_metrics["last_sequence"]
            if stream_metrics["first_sequence"] is None:
                stream_metrics["first_sequence"] = sequence
            if isinstance(previous, int):
                if sequence == previous:
                    stream_metrics["sequence_duplicate_count"] += 1
                elif sequence < previous:
                    stream_metrics["sequence_non_increasing_count"] += 1
                elif sequence > previous + 1:
                    # The provider documents monotonic increase, not strict
                    # contiguity. A jump is diagnostic and never fails audio.
                    stream_metrics["sequence_jump_count"] += 1
            stream_metrics["last_sequence"] = sequence

        def log_stream_metrics(*, terminal_kind: str) -> None:
            logger.info(
                "deepseek.responses_stream_integrity terminal=%s events=%d malformed=%d "
                "sequence_missing=%d sequence_duplicate=%d sequence_non_increasing=%d "
                "sequence_jump=%d first_sequence=%s last_sequence=%s",
                terminal_kind,
                stream_metrics["sse_event_count"], stream_metrics["sse_malformed_count"],
                stream_metrics["sequence_missing_count"], stream_metrics["sequence_duplicate_count"],
                stream_metrics["sequence_non_increasing_count"], stream_metrics["sequence_jump_count"],
                stream_metrics["first_sequence"], stream_metrics["last_sequence"],
            )

        def response_text(result: Any) -> str | None:
            if not isinstance(result, dict):
                return None
            parts: list[str] = []
            found = False
            output = result.get("output")
            if not isinstance(output, list):
                return None
            for item in output:
                content = item.get("content") if isinstance(item, dict) else None
                if not isinstance(content, list):
                    continue
                for part in content:
                    if not isinstance(part, dict) or part.get("type") != "output_text":
                        continue
                    text = part.get("text")
                    if isinstance(text, str):
                        found = True
                        parts.append(text)
            return "".join(parts) if found else None
        try:
            client = await self._http_client()
            attempt = request_audit.current_attempt()
            if attempt is not None:
                attempt.sent()
            async with client.stream(
                "POST", f"{self.base_url}/responses", headers=headers, content=encoded_body,
            ) as response:
                attempt = request_audit.current_attempt()
                if attempt is not None:
                    import time
                    attempt.http_status, attempt.accepted_at = response.status_code, time.monotonic()
                logger.info(
                    "deepseek.responses_status status=%d effort=%s",
                    response.status_code, reasoning_effort,
                )
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", errors="replace")
                    self._check_image_reference_error(messages, response.status_code, body)
                    raise DeepSeekHttpError(
                        response.status_code, body,
                        retry_after=getattr(response, "headers", {}).get("Retry-After"),
                    )
                if any(isinstance(m.get("content"), list) and any(p.get("type") in {"input_image", "image_url"} for p in m["content"]) for m in payload.get("input", payload.get("messages", []))):
                    yield {"type": "accepted"}  # accepted（模型HTTP接口已接受）。
                async for line in response.aiter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        stream_metrics["sse_malformed_count"] += 1
                        logger.warning("deepseek.responses_malformed_sse raw_chars=%d", len(raw))
                        continue
                    if not isinstance(event, dict):
                        stream_metrics["sse_malformed_count"] += 1
                        continue
                    observe_sequence(event)
                    kind = event.get("type")
                    if kind == "response.output_text.delta":
                        delta = event.get("delta")
                        if isinstance(delta, str) and delta:
                            streamed_parts.append(delta)
                            yield {"type": "content", "text": delta}
                    elif kind == "response.output_text.done":
                        text = event.get("text")
                        if isinstance(text, str):
                            completed_text = text
                    elif kind == "response.reasoning_text.delta":
                        delta = event.get("delta")
                        if isinstance(delta, str) and delta:
                            yield {"type": "reasoning", "text": delta}
                    elif kind == "response.completed":
                        result = event.get("response")
                        if attempt is not None and isinstance(result, dict) and isinstance(result.get("usage"), dict):
                            attempt.note_usage(result["usage"])
                        status = result.get("status") if isinstance(result, dict) else None
                        if status not in {None, "completed"}:
                            raise DeepSeekResponseTerminalError(
                                "response.completed", status=str(status),
                                reason="invalid_completed_status",
                            )
                        authoritative = completed_text
                        if authoritative is None:
                            authoritative = response_text(result)
                        streamed = "".join(streamed_parts)
                        logger.info(
                            "deepseek.responses_completed effort=%s streamed_chars=%d authoritative_chars=%s match=%s",
                            reasoning_effort, len(streamed),
                            len(authoritative) if authoritative is not None else None,
                            authoritative is None or authoritative == streamed,
                        )
                        if authoritative is not None and authoritative != streamed:
                            if authoritative.startswith(streamed):
                                suffix = authoritative[len(streamed):]
                                if suffix:
                                    yield {"type": "content", "text": suffix}
                            else:
                                raise DeepSeekResponseTerminalError(
                                    "response.completed", status="completed",
                                    reason="stream_final_mismatch",
                                )
                        usage = result.get("usage") if isinstance(result, dict) else None
                        if isinstance(usage, dict):
                            yield {"type": "usage", "usage": self._normalize_usage(usage)}
                        terminal = True
                        log_stream_metrics(terminal_kind="response.completed")
                        yield {"type": "finish", "reason": "completed", "stream_metrics": dict(stream_metrics)}
                        return
                    elif kind in {"response.incomplete", "response.failed"}:
                        result = event.get("response")
                        if attempt is not None and isinstance(result, dict) and isinstance(result.get("usage"), dict):
                            attempt.note_usage(result["usage"])
                        status = result.get("status") if isinstance(result, dict) else None
                        error = result.get("error") if isinstance(result, dict) else None
                        details = result.get("incomplete_details") if isinstance(result, dict) else None
                        reason = details.get("reason") if isinstance(details, dict) else None
                        error_code = error.get("code") if isinstance(error, dict) else None
                        log_stream_metrics(terminal_kind=str(kind))
                        raise DeepSeekResponseTerminalError(
                            str(kind), status=str(status) if status is not None else None,
                            reason=str(reason) if reason is not None else None,
                            error_code=str(error_code) if error_code is not None else None,
                            stream_metrics=stream_metrics,
                        )
            if not terminal:
                log_stream_metrics(terminal_kind="stream_disconnected")
                raise DeepSeekResponseTerminalError(
                    "stream_disconnected", reason="missing_terminal_event",
                    stream_metrics=stream_metrics,
                )
        except DeepSeekError as exc:
            exc.provider = self.provider
            exc.args = (f"{self.provider}（推理供应方）：{exc}",)
            raise
        except Exception as exc:
            logger.exception("deepseek.responses_failed")
            kind = "timeout" if "timeout" in type(exc).__name__.casefold() else (
                "connect" if "connect" in type(exc).__name__.casefold() else "transport"
            )
            error = DeepSeekTransportError(kind, received_content=bool(streamed_parts))
            error.provider = self.provider
            error.args = (f"{self.provider}（推理供应方）：{error}",)
            raise error from exc

    async def check(self) -> None:
        if not self.api_key:
            raise DeepSeekError(f"未配置 {self.api_key_env}")
        try:
            import httpx  # type: ignore
            response = await (await self._http_client()).get(
                f"{self.base_url}/models", headers=self._request_headers())
            if response.status_code >= 400:
                raise DeepSeekError(f"DeepSeek 鉴权检查失败：HTTP {response.status_code}")
            logger.info("deepseek.check_ok status=%d", response.status_code)
        except DeepSeekError:
            raise
        except Exception as exc:
            logger.exception("deepseek.check_failed")
            raise DeepSeekError(f"DeepSeek 鉴权检查失败：{exc}") from exc
