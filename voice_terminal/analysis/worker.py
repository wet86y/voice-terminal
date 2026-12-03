from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import time
from typing import Callable

from .protocol import decode_request, open_request_audio
from ..resources import process_resource_status, registry, process_resource_policy, model_load_footprint
from ..tensor_runtime import cuda_tensor_loaded


class AnalysisLane:
    """No backlog: keep the slot until a native call actually exits."""

    def __init__(
        self,
        model: Callable | None = None,
        error: str | None = None,
        *,
        model_name: str | None = None,
        device_preference: str | None = None,
    ) -> None:
        self.model, self.error, self.model_name = model, error, model_name
        self.device_preference = device_preference
        self.device_fallback = "cpu"  # device_fallback（该模型最近核验成功的实际设备）。
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speech-analysis")
        self.active: asyncio.Future | None = None
        self.active_request_id: str | None = None
        self.active_run_options = None
        self.resource_footprint = None  # resource_footprint（加载及预热的内存增量估算）。
        self.changing = False  # changing（模型正在装卸，暂停新任务准入）。
        self._closed = False
        self._managed_audio = process_resource_policy().shared_audio

    def prepare(self, factory: Callable) -> None:
        """prepare（准备）：在独立推理线程加载、预热，完成后才报告服务就绪。"""
        def load():
            with model_load_footprint() as footprint:
                model = factory()
                warmup = getattr(model, "warmup", None)
                if callable(warmup):
                    warmup()
            self.resource_footprint = getattr(model, "resource_footprint", None) or footprint
            return model
        self.model = self.executor.submit(load).result()
        self.model_name = getattr(self.model, "model_file", self.model_name)
        requested = getattr(self.model, "requested_device", None)
        if isinstance(requested, str):
            self.device_preference = requested
        actual = getattr(self.model, "device", None)
        if isinstance(actual, str):
            self.device_fallback = "cuda" if actual.startswith("cuda") else "cpu"

    def health_payload(self) -> dict:
        model = self.model
        alive = getattr(model, "alive", True)
        loaded = model is not None and alive
        resources = (getattr(model, "resource_status", None) or process_resource_status()) if alive else None
        return {
            "status": "DISABLED" if self.error == "disabled" else "READY" if loaded else "DEGRADED",
            "model": self.model_name,
            "identity": getattr(model, "identity", None),  # identity（固定模型身份与来源修订）。
            "model_loaded": loaded,
            "tensor_cuda_build": getattr(model, "tensor_cuda_build", cuda_tensor_loaded()),
            "model_warmed": getattr(model, "warmed", None),  # model_warmed（是否完成真实推理预热）。
            "model_file": getattr(model, "model_file", None),  # model_file（实际模型文件）。
            "providers": getattr(model, "providers", None),  # providers（实际推理后端）。
            "runtime": getattr(model, "runtime", None),  # runtime（实际加载引擎）。
            "requested_device": getattr(model, "requested_device", None),  # requested_device（请求设备）。
            "device": getattr(model, "device", None),  # device（实际设备）。
            "internal_vad_device": getattr(model, "internal_vad_device", None),  # internal_vad_device（内部语音检测设备）。
            "load_error": getattr(model, "load_error", None),  # load_error（加载或回退原因）。
            "process_memory_rss_bytes": resources["rss_bytes"] if resources else None,
            "resource_status": resources,  # resource_status（模型所在进程最近一次采样）。
            "resource_footprint": self.resource_footprint if loaded else None,  # resource_footprint（同进程内加载增量估算）。
            "error": self.error or getattr(model, "error", None),
        }

    async def run(self, pcm: bytes, request_id: str, audio_owner=None) -> dict:
        result, _ = await self.run_measured(pcm, request_id, audio_owner)
        return result

    async def run_measured(self, pcm: bytes, request_id: str, audio_owner=None) -> tuple[dict, dict]:
        """run_measured（带耗时执行）：计时绑定本次请求，避免下一次调用覆盖它。"""
        if self.changing:
            raise RuntimeError("analysis model switching")
        if self.model is None:
            raise RuntimeError(self.error or "model unavailable")
        if self.active is not None and not self.active.done():
            raise RuntimeError("analysis busy")
        factory = getattr(self.model, "new_run_options", None)
        run_options = factory() if callable(factory) else None
        self.active_request_id = request_id
        self.active_run_options = run_options
        lease = registry.lease(f"analysis:{request_id}", pcm, release_on="native_complete")
        if audio_owner:
            audio_owner.in_use = True
        submitted = time.perf_counter()
        try:
            def invoke():
                started = time.perf_counter()
                from ..audio.allocation import conversion_scope
                with conversion_scope(pcm, enabled=self._managed_audio):
                    result = self.model(pcm) if run_options is None else self.model(pcm, run_options)
                latency = dict(getattr(self.model, "last_latency", {}))
                latency.update({
                    "executor_wait_ms": (started - submitted) * 1000,  # executor_wait_ms（推理线程调度等待毫秒）。
                    "native_ms": (time.perf_counter() - started) * 1000,  # native_ms（原生调用总耗时毫秒）。
                })
                return result, latency
            self.active = asyncio.get_running_loop().run_in_executor(self.executor, invoke)
        except BaseException:
            lease.close()
            if audio_owner:
                audio_owner.in_use = False
            raise
        active = self.active
        # Retrieve errors even if the requesting connection has gone away.
        def finished(f):
            lease.close()  # 原生调用退出后释放，即使请求早已断开。
            if audio_owner:
                audio_owner.close()
            if not f.cancelled():
                f.exception()
            if self.active is f:
                self.active = None
                self.active_request_id = None
                self.active_run_options = None
        active.add_done_callback(finished)
        return await asyncio.shield(active)

    def cancel(self, request_id: str) -> bool:
        if request_id != self.active_request_id or self.active is None or self.active.done():
            return False
        if self.active_run_options is not None:
            self.active_run_options.terminate = True
        return True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.executor.submit(self.release).result()
        self.executor.shutdown(wait=True, cancel_futures=True)

    def release(self) -> None:
        """release（卸载）：在推理线程退出模型进程，等待原生内存真正释放。"""
        close = getattr(self.model, "close", None)
        if callable(close):
            close()
        self.model = None
        self.resource_footprint = None


def create_analysis_app(lanes: dict[str, AnalysisLane], factories: dict | None = None):
    from fastapi import FastAPI, WebSocket
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app):
        yield
        for lane in lanes.values():
            lane.close()

    app = FastAPI(lifespan=lifespan)
    configuration_lock = asyncio.Lock()  # configuration_lock（模型切换全局互斥）。

    @app.get("/health")
    async def health():
        from ..audio.shared import capabilities
        result = {name: lane.health_payload() for name, lane in lanes.items()}
        result["shared_audio"] = capabilities()  # shared_audio（共享音频能力）。
        return result

    # FastAPI must resolve this annotation in the module namespace.
    globals()["WebSocket"] = WebSocket

    @app.websocket("/analysis")
    async def analyze(socket: WebSocket):
        await socket.accept()
        request = {}
        run_task = receive_task = None
        lane = None
        audio_owner = None
        try:
            request = await asyncio.wait_for(socket.receive_json(), 5)
            if request.get("operation") == "health":
                await socket.send_json(await health())
                return
            if request.get("operation") == "configure":
                changes = request.get("enabled", {})
                devices = request.get("devices", {})
                allow_cuda_fallback = request.get("allow_cuda_fallback", {})  # allow_cuda_fallback（GPU 回滚标记）。
                if (not isinstance(changes, dict) or not isinstance(devices, dict)
                    or not isinstance(allow_cuda_fallback, dict) or not factories or any(
                    name not in factories or type(enabled) is not bool for name, enabled in changes.items()
                ) or any(name not in {"emotion"} or not isinstance(mode, str) or mode not in {"auto", "cpu", "cuda"}
                         for name, mode in devices.items())
                or any(name != "emotion" or type(enabled) is not bool
                       for name, enabled in allow_cuda_fallback.items()) or not (changes or devices)):
                    raise ValueError("背景感知模型设置无效")
                async with configuration_lock:
                    for name in dict.fromkeys((*changes.keys(), *devices.keys())):
                        selected = lanes[name]
                        enabled = changes.get(name, selected.error != "disabled")
                        selected.changing = True
                        try:
                            if selected.active is not None:
                                await asyncio.gather(asyncio.shield(selected.active), return_exceptions=True)
                            from ..asr.worker import AsrWorkerEngine
                            await AsrWorkerEngine._await_native(asyncio.get_running_loop().run_in_executor(
                                selected.executor, selected.release))
                            selected.error = "disabled" if not enabled else None
                            if enabled:
                                factory = factories[name]
                                device = devices.get(name, selected.device_preference)
                                allow_fallback = allow_cuda_fallback.get(name, False)
                                if name == "emotion" and device is not None:
                                    import inspect
                                    try:
                                        parameters = inspect.signature(factory).parameters
                                        accepts_kwargs = any(parameter.kind is inspect.Parameter.VAR_KEYWORD
                                                              for parameter in parameters.values())
                                    except (TypeError, ValueError):
                                        parameters, accepts_kwargs = {}, False
                                    factory_options = {}
                                    if accepts_kwargs or "fallback_device" in parameters:
                                        factory_options["fallback_device"] = selected.device_fallback
                                    if accepts_kwargs or "allow_cuda_fallback" in parameters:
                                        factory_options["allow_cuda_fallback"] = allow_fallback
                                    prepare = lambda: factory(device, **factory_options)
                                else:
                                    prepare = factory
                                await AsrWorkerEngine._await_native(asyncio.ensure_future(
                                    asyncio.to_thread(selected.prepare, prepare)))
                                if name in devices:
                                    selected.device_preference = devices[name]
                        except Exception as exc:
                            selected.error = str(exc)
                            raise
                        finally:
                            selected.changing = False
                await socket.send_json(await health())
                return
            try:
                pcm, audio_owner = open_request_audio(request)
            except Exception as exc:
                if isinstance(request, dict) and "audio_ref" in request:
                    await socket.send_json({"request_id": request.get("request_id"),
                        "error": str(exc), "code": "AUDIO_REF_REJECTED"})
                    return  # AUDIO_REF_REJECTED（引用被拒）：仅在未提交原生任务时允许回退。
                raise
            operation = request["operation"]
            lane = lanes[operation]
            started = time.perf_counter()
            run_task = asyncio.create_task(lane.run_measured(pcm, request["request_id"], audio_owner))
            receive_task = asyncio.create_task(socket.receive_json())
            done, _ = await asyncio.wait({run_task, receive_task}, return_when=asyncio.FIRST_COMPLETED)
            if run_task in done:
                receive_task.cancel()
                await asyncio.gather(receive_task, return_exceptions=True)
                result, latency = await run_task
                elapsed_ms = (time.perf_counter() - started) * 1000
                logging.info("analysis.result operation=%s request_id=%s device=%s elapsed_ms=%.2f latency=%s",
                             operation, request["request_id"], getattr(lane.model, "device", None), elapsed_ms, latency)
                await socket.send_json({"request_id": request["request_id"], "turn_id": request["turn_id"],
                                        "generation_id": request["generation_id"], "result": result,
                                        "elapsed_ms": elapsed_ms,
                                        "latency": latency})  # latency（本次请求的分阶段耗时）。
                return
            try:
                control = receive_task.result()
            except Exception:
                # A disconnected client must not hold native endpoint inference.
                lane.cancel(request["request_id"])
                return
            if control.get("operation") != "cancel" or control.get("request_id") != request["request_id"]:
                raise ValueError("invalid analysis cancellation")
            lane.cancel(request["request_id"])
            await asyncio.gather(run_task, return_exceptions=True)
            await socket.send_json({"request_id": request["request_id"], "cancelled": True})
        except Exception as exc:
            try:
                await socket.send_json({"request_id": request.get("request_id"), "error": str(exc)})
            except Exception:
                pass
        finally:
            if lane is not None and request.get("request_id"):
                lane.cancel(request["request_id"])
            if run_task is not None and not run_task.done():
                run_task.cancel()
            if receive_task is not None and not receive_task.done():
                receive_task.cancel()
            pending = [task for task in (run_task, receive_task) if task is not None]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if audio_owner is not None and not audio_owner.in_use:
                audio_owner.close()
            try:
                await socket.close()
            except Exception:
                pass

    return app
