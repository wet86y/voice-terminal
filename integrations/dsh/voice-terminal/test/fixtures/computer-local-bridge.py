"""Local bridge（本机测试桥接）：从插件回调进入产品接口、设备任务台账和真实本机执行器。"""
import asyncio
import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[5]
sys.path[:0] = [str(ROOT), str(ROOT / ".local/tools/testing")]
from PIL import Image
from tests.test_product_api import ProductApiTests
from voice_terminal.devices.desktop_transport import LocalDesktopHelperTransport


def reply(value):
    print(json.dumps(value, ensure_ascii=True, separators=(",", ":")), flush=True)


async def finish(child):
    try:
        await asyncio.wait_for(child.wait(), 6)
    except asyncio.TimeoutError:
        child.kill()
        await child.wait()
        raise TimeoutError("测试子进程未在收尾期限内退出")
    if child.returncode:
        raise RuntimeError(f"测试子进程退出码 {child.returncode:#x}")


async def serve(directory, binary, bundle):
    if directory.parent != (ROOT / ".local/tmp").resolve() or not directory.name.startswith("computer-local-"):
        raise ValueError("需要本仓库的独立测试目录")
    tempfile.tempdir = str(directory)
    with (directory / "window.log").open("wb") as ui_log:
        ui = await asyncio.create_subprocess_exec("powershell.exe", "-NoProfile", "-NonInteractive", "-STA",
            "-File", str(Path(__file__).with_name("computer-local-window.ps1")), "-Directory", str(directory),
            stdout=ui_log, stderr=ui_log, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            for _ in range(250):
                if (directory / "ready").is_file(): break
                if ui.returncode is not None: raise RuntimeError("测试窗口启动失败：" + (directory/"window.log").read_text(errors="replace")[-1200:])
                await asyncio.sleep(.08)
            else: raise TimeoutError("测试窗口未就绪")
            if int((directory / "ready").read_text()) != ui.pid: raise ValueError("测试窗口身份不一致")
            await run_bridge(directory, binary, bundle, ui.pid)
        finally:
            (directory / "stop").touch()
            await finish(ui)


async def run_bridge(directory, binary, bundle, owner):
    files = (directory / "files").resolve()
    killable = await asyncio.create_subprocess_exec("powershell.exe", "-NoProfile", "-NonInteractive",
        "-Command", "[Threading.Thread]::Sleep(120000)", creationflags=subprocess.CREATE_NO_WINDOW)
    native = await asyncio.create_subprocess_exec(str(binary), str(bundle / "native/win32/device-helper.ps1"), str(directory), str(owner),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, limit=12*1024*1024, creationflags=subprocess.CREATE_NO_WINDOW,
        env={**os.environ, "VOICE_FIXTURE_KILL_PID": str(killable.pid)})
    case = ProductApiTests()
    initialized = False
    forced_empty = False
    calls = []
    clipboard = None
    try:
        # 使用本轮原生夹具的正式采集分派；临时原图与周期库都在本轮目录。
        os.environ["VOICE_PROCESS_HOST"] = str(binary)
        case.setUp()
        initialized = True
        runtime = case.runtime
        async def send(identifier, op, args, timeout, connection, executor):
            nonlocal clipboard
            calls.append(op)
            if op == "clipboard" or op == "material.metadata" and args.get("section") == "clipboard":
                if args.get("action") == "set" and args.get("text") != os.environ["VOXLOCK_FIXTURE_CLIPBOARD"]:
                    raise ValueError("测试剪贴板仅接收本轮标记")
                if clipboard is None:
                    clipboard = await asyncio.create_subprocess_exec("powershell.exe", "-NoProfile", "-NonInteractive",
                        "-STA", "-ExecutionPolicy", "Bypass", "-File", str(Path(__file__).with_name("computer-local-clipboard.ps1")),
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
                body = json.dumps({"protocol_version": 1, "request_id": identifier, "op": op, "args": args}).encode()
                clipboard.stdin.write(len(body).to_bytes(4, "big") + body)
                await clipboard.stdin.drain()
                size = int.from_bytes(await asyncio.wait_for(clipboard.stdout.readexactly(4), 12), "big")
                if not 0 < size < 65536:
                    raise ValueError("剪贴板测试回执长度无效")
                return json.loads(await asyncio.wait_for(clipboard.stdout.readexactly(size), 12))
            if forced_empty and op == "tree":
                return dict(protocol_version=1, request_id=identifier, ok=False, error={"message":"夹具注入控件树读取失败"})
            request = dict(id=identifier, op=op, args=args, connection=connection, executor=executor)
            native.stdin.write(json.dumps(request, ensure_ascii=True).encode() + b"\n")
            await native.stdin.drain()
            data = await asyncio.wait_for(native.stdout.readline(), timeout / 1000 + 3)
            if not data:
                code = await native.wait()
                print(f"{op} 本机原生执行器退出码 {code:#x}", file=sys.stderr, flush=True)
                raise RuntimeError(f"本机执行器已退出 {code:#x}")
            result = json.loads(data)
            if not result.get("ok"):
                print(op, result.get("error"), file=sys.stderr, flush=True)
            return result
        runtime._local_desktop_transport = LocalDesktopHelperTransport(send, file_store=runtime.device_file_transfer_store)
        from voice_terminal.devices.materials import DeviceMaterials
        from voice_terminal.session.reference_materials import ReferenceMaterials
        runtime.request_local_desktop_operation = send
        runtime.device_materials = DeviceMaterials(runtime, ReferenceMaterials())
        runtime.device_materials.start("fixture-voice")
        from tests.test_observation_service import owner as observation_owner
        from voice_terminal.screen_observation.service import ScreenObservationService
        model_runtime, episode = observation_owner()
        model_runtime.device_registry = runtime.device_registry
        episode.episode_id = "fixture-voice"
        runtime.controller = SimpleNamespace(episode=episode)
        observation = ScreenObservationService(model_runtime, directory / "observations")
        runtime.history.screen_observation = observation
        hub = runtime.dsh.bridge_hub
        hub.register(SimpleNamespace(voice_session_id="fixture-voice", dsh_session_id="fixture-dsh", epoch=1,
                                     activation_id="fixture-active", prepare_callback_binding=AsyncMock()))
        reply({"ready": True, "pid": owner, "kill_pid": killable.pid})
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            request = json.loads(line)
            try:
                if request.get("fixture") == "structure":
                    forced_empty = request["empty"]
                    result = {"empty": forced_empty}
                elif request.get("fixture") == "point":
                    # 从模型收到的真实图片定位绿色测试标记，参考宽高与图片外侧留白决定内容坐标。
                    with Image.open(directory / "marked.png") as image:
                        red, green, blue = image.convert("RGB").split()
                        from PIL import ImageChops
                        mask = ImageChops.multiply(green.point(lambda v: 255 if v > 165 else 0),
                            ImageChops.multiply(red.point(lambda v: 255 if v < 80 else 0), blue.point(lambda v: 255 if v < 80 else 0)))
                        box = mask.getbbox()
                        if not box: raise AssertionError("窗口截图中未找到绿色测试标记")
                        result = {"x": (box[0]+box[2])//2 - (image.width-request["width"]),
                                  "y": (box[1]+box[3])//2 - (image.height-request["height"])}
                else:
                    path = request["path"]
                    payload = {"protocol_version":"2.0", **request["body"]}
                    if (not path.startswith("/api/internal/dsh-bridge/device.") and path not in ("/api/internal/dsh-bridge/screen.capture", "/api/internal/dsh-bridge/observation.control")) or payload.get("device_id", "local") != "local":
                        raise ValueError("仅接收本机设备插件回调")
                    if "path" in payload and not Path(payload["path"]).resolve().is_relative_to(files):
                        raise ValueError("文件目标不属于测试目录")
                    before = len(calls)
                    response = await case._request("POST", path, json=payload, headers={"authorization":"Bearer "+hub._token})
                    if not response.is_success:
                        raise RuntimeError(f"callback rejected ({response.status_code}): {response.json().get('detail')}")
                    if response.headers.get("content-type") == "application/octet-stream":
                        import base64
                        result = {"stream":base64.b64encode(response.content).decode("ascii")}
                    else:
                        result = response.json()
                    reply({"ok":True, "result":result, "native":calls[before:]})
                    continue
                reply({"ok": True, "result":result})
            except Exception as exc:
                reply({"ok": False, "error":str(exc)})
    finally:
        try:
            if clipboard is not None:
                clipboard.stdin.close()
                await finish(clipboard)
        finally:
            native.stdin.close()
            try:
                await finish(native)
            finally:
                if killable.returncode is None:
                    killable.terminate()
                await killable.wait()
                if initialized:
                    try:
                        await case.runtime.history.screen_observation.close()
                    finally:
                        case.tearDown()


if __name__ == "__main__":
    asyncio.run(serve(*(Path(value).resolve() for value in sys.argv[1:])))
