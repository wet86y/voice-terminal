"""正式设备网关上的观察长连接；授权复用现有设备签名与观察启动登记。"""
from fastapi import HTTPException, WebSocket


def register_observation_gateway(app, runtime, require_gateway, authorize):
    @app.websocket("/v1/observation")
    async def observation_stream(websocket: WebSocket):
        try:
            require_gateway(websocket)
            query = dict(websocket.query_params)
            if (len(query) != len(websocket.query_params.multi_items())
                    or set(query) != {"protocol_version", "cycle_id", "connection_generation", "executor_generation"}):
                raise HTTPException(422, "观察通道握手字段无效")
            try:
                payload = {**query, **{name: int(query[name]) for name in (
                    "protocol_version", "connection_generation", "executor_generation")}}
            except (ValueError, TypeError) as error:
                raise HTTPException(422, "观察通道握手代次无效") from error
            if (payload["protocol_version"] != 1 or not 0 < len(payload["cycle_id"]) <= 128
                    or any(not 0 < payload[k] <= 2 ** 53 - 1 for k in (
                        "connection_generation", "executor_generation"))):
                raise HTTPException(422, "观察通道版本或代次无效")
            authorize(runtime, websocket, payload, method="GET")
            if (websocket.headers.get("x-voice-terminal-core-session-id") != runtime.core_session_id
                    or getattr(runtime, "application_initializing", False)):
                raise HTTPException(409, "观察通道核心代次已变化")
            device = websocket.headers.get("x-voice-terminal-device-id", "")
            service = getattr(getattr(runtime, "history", None), "screen_observation", None)
            stream = service.streams.find(device, payload["cycle_id"]) if service is not None else None
            if stream is None:
                await websocket.accept()
                await websocket.send_json({"type": "observation.retired", "cycle_id": payload["cycle_id"]})
                await websocket.close(code=1000)
                return
            connection = stream.connection
            if (connection.connection_generation != payload["connection_generation"]
                    or connection.executor_generation != payload["executor_generation"]):
                raise HTTPException(409, "观察通道连接代次不匹配")
            stream.ensure_current()
        except (HTTPException, RuntimeError, ValueError):
            await websocket.close(code=1008)
            return
        try:
            await stream.attach(websocket)
        except Exception as error:
            if not stream._closed:
                stream.state["error"] = str(error)[:240]
            try:
                await websocket.close(code=1008)
            except RuntimeError:
                pass
