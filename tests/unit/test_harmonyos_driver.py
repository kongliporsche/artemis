import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace

from PIL import Image
import pytest

from artemis.drivers.base import ElementQuery, KeyCode
from artemis.drivers.harmonyos import HARMONY_SERIAL_PREFIX, HarmonyOSDeviceDriver
from artemis.drivers.harmonyos.hierarchy import parse_harmony_layout
from artemis.mcp.observation import observe
from artemis.utils.visualization import format_minimal_list_with_elements
from third_party.mobile_use.controllers.unified_controller import UnifiedMobileControllerBase


def _layout():
    return {
        "attributes": {"bounds": "[0,0][37,91]", "type": "root"},
        "children": [
            {
                "attributes": {
                    "bounds": "[2,4][22,24]",
                    "type": "Button",
                    "text": "设置",
                    "id": "settings",
                    "clickable": "true",
                }
            },
            {
                "attributes": {
                    "bounds": "[-2,25][30,50]",
                    "description": "More options",
                    "type": "Button",
                }
            },
            {
                "attributes": {
                    "bounds": "[0,50][30,60]",
                    "text": "Hidden",
                    "visible": "false",
                }
            },
        ],
    }


def test_layout_elements_are_compatible_with_screen_consumers():
    elements = parse_harmony_layout(_layout(), 37, 91)
    assert len(elements) == 2
    assert elements[0]["text"] == "设置"
    assert elements[0]["resource-id"] == "settings"
    assert elements[0]["clickable"] is True
    assert elements[0]["center"] == [12, 14]
    assert elements[1]["bounds"] == "[0,25][30,50]"
    _, formatted, _ = format_minimal_list_with_elements(elements, 37, 91)
    assert [(item["text"], item["resource_id"]) for item in formatted] == [
        ("设置", "settings"),
        ("More options", ""),
    ]


def test_layout_rejects_mismatched_and_malformed_roots_and_masks_password():
    with pytest.raises(ValueError, match="dimensions"):
        parse_harmony_layout(_layout(), 91, 37)
    with pytest.raises(ValueError, match="root"):
        parse_harmony_layout([], 37, 91)
    layout = _layout()
    layout["children"].append(
        {
            "attributes": {
                "bounds": "[1,61][30,70]",
                "text": "secret",
                "description": "secret",
                "password": "true",
                "id": "password",
            }
        }
    )
    password = parse_harmony_layout(layout, 37, 91)[-1]
    assert password["text"] == password["content-desc"] == ""
    layout["children"].append({"attributes": {}, "children": "invalid"})
    with pytest.raises(ValueError, match="node"):
        parse_harmony_layout(layout, 37, 91)


@pytest.mark.asyncio
async def test_screen_data_fetches_hierarchy_and_finds_elements(monkeypatch):
    png = BytesIO()
    Image.new("RGB", (37, 91)).save(png, "PNG")
    calls = []

    async def run(*args, timeout=15):
        calls.append(args)
        if "recv" in args:
            path = Path(args[-1])
            if args[-2].endswith(".json"):
                path.write_text(json.dumps(_layout(), ensure_ascii=False))
            else:
                path.write_bytes(png.getvalue())
        return ""

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    driver = HarmonyOSDeviceDriver("harmonyos:abc", 0, 0)
    data = await driver.get_screen_data()
    assert data.hierarchy_ok
    _, center, error = await driver.find_element(ElementQuery(resource_id="settings"), data)
    assert error is None and center == [12, 14]
    assert all(call[:2] == ("-t", "abc") for call in calls)
    layout_path = next(call[-1] for call in calls if "dumpLayout" in call)
    assert layout_path in [call[-1] for call in calls if "rm" in call]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["dump", "invalid", "mismatch"])
async def test_layout_failure_keeps_screenshot_and_cleans_up(monkeypatch, caplog, failure):
    png = BytesIO()
    Image.new("RGB", (37, 91)).save(png, "PNG")
    calls = []

    async def run(*args, timeout=15):
        calls.append(args)
        if "dumpLayout" in args and failure == "dump":
            raise RuntimeError("layout unavailable")
        if "recv" in args:
            if args[-2].endswith(".json"):
                layout = _layout()
                if failure == "mismatch":
                    layout["attributes"]["bounds"] = "[0,0][91,37]"
                Path(args[-1]).write_text("bad" if failure == "invalid" else json.dumps(layout))
            else:
                Path(args[-1]).write_bytes(png.getvalue())
        return ""

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    with tempfile.TemporaryDirectory(prefix=".test-hdc-", dir=Path.cwd()) as root:
        monkeypatch.setattr(tempfile, "tempdir", root)
        data = await HarmonyOSDeviceDriver("abc", 0, 0).get_screen_data()
        assert data.screenshot_bytes == png.getvalue()
        assert data.ui_elements == []
        assert not data.hierarchy_ok
        assert list(Path(root).iterdir()) == []
    assert "HarmonyOS accessibility unavailable" in caplog.text
    layout_path = next(call[-1] for call in calls if "dumpLayout" in call)
    assert layout_path in [call[-1] for call in calls if "rm" in call]


@pytest.mark.asyncio
async def test_failed_layout_status_reaches_observation(monkeypatch, tmp_path):
    class Driver:
        async def get_screen_data(self):
            from artemis.drivers.base import ScreenData

            return ScreenData(
                screenshot_bytes=b"image",
                screenshot_base64=base64.b64encode(b"image").decode(),
                hierarchy_ok=False,
                width=37,
                height=91,
                platform="harmonyos",
            )

    controller = UnifiedMobileControllerBase.__new__(UnifiedMobileControllerBase)
    controller._driver = Driver()
    monkeypatch.setattr("artemis.mcp.observation.get_temp_dir", lambda _: tmp_path)
    ctx = SimpleNamespace(device=SimpleNamespace(), data_engine=None)
    result, screenshot = await observe(ctx, controller, settle_ms=0)
    assert result.ok and not result.hierarchy_ok
    assert screenshot == b"image"


@pytest.mark.asyncio
async def test_layout_cancellation_cleans_both_remote_files_and_local_directories(monkeypatch):
    png = BytesIO()
    Image.new("RGB", (37, 91)).save(png, "PNG")
    received = asyncio.Event()
    calls = []

    async def run(*args, timeout=15):
        calls.append(args)
        if "recv" in args:
            if args[-2].endswith(".json"):
                Path(args[-1]).write_text("partial")
                received.set()
                await asyncio.Event().wait()
            else:
                Path(args[-1]).write_bytes(png.getvalue())
        return ""

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    with tempfile.TemporaryDirectory(prefix=".test-hdc-", dir=Path.cwd()) as root:
        monkeypatch.setattr(tempfile, "tempdir", root)
        task = asyncio.create_task(HarmonyOSDeviceDriver("abc", 0, 0).get_screen_data())
        await received.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not list(Path(root).iterdir())
    generated = [call[-1] for call in calls if "screenCap" in call or "dumpLayout" in call]
    removed = [call[-1] for call in calls if "rm" in call]
    assert sorted(generated) == sorted(removed)


@pytest.mark.asyncio
async def test_discovery_excludes_network_and_connects_only_requested_device(monkeypatch):
    async def run(*args, timeout=15):
        if args == ("list", "targets"):
            return "ABC123\n192.168.1.2:5555\n[::1]:5555\nDEF456\n[Empty]\n"
        if args[1] == "DEF456":
            raise RuntimeError("offline")
        return "phone" if args[-1] == "const.product.name" else "5.0"

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    devices = await HarmonyOSDeviceDriver.list_devices()
    assert devices == [
        {"id": "ABC123", "state": "device", "name": "phone", "version": "5.0"},
        {"id": "DEF456", "state": "unknown", "name": "DEF456", "version": ""},
    ]
    await HarmonyOSDeviceDriver(HARMONY_SERIAL_PREFIX + "ABC123", 0, 0).connect()
    with pytest.raises(RuntimeError, match="could not be probed"):
        await HarmonyOSDeviceDriver("DEF456", 0, 0).connect()
    with pytest.raises(RuntimeError, match="not connected"):
        await HarmonyOSDeviceDriver("MISSING", 0, 0).connect()
    with pytest.raises(ValueError, match="non-network"):
        await HarmonyOSDeviceDriver("192.168.1.2:5555", 0, 0).connect()


@pytest.mark.asyncio
async def test_shell_escapes_hdc_transport_and_text_refuses_unsafe_semantics(monkeypatch):
    calls = []

    async def run(*args, timeout=15):
        calls.append(args)
        return ""

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    driver = HarmonyOSDeviceDriver("harmonyos:serial", 100, 200)
    text = "中文 ' space;$(touch nope)`foo`\"\\"
    await driver.input_text(text, clear_existing=False)
    assert calls == [
        ("-t", "serial", "shell", "uitest", "uiInput", "text", re.sub(r'([\\$"`])', r"\\\1", text))
    ]
    with pytest.raises(NotImplementedError, match="Clearing"):
        await driver.input_text("test")
    with pytest.raises(NotImplementedError, match="Multiline"):
        await driver.input_text("a\nb", clear_existing=False)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_actions_and_launch_use_target_and_confirm_native_response(monkeypatch):
    calls = []

    async def run(*args, timeout=15):
        calls.append(args)
        if "dump" in args:
            return json.dumps(
                {"hapModuleInfos": [{"mainElementName": "Main", "moduleName": "entry"}]}
            )
        if "start" in args:
            return "start ability successfully."
        return ""

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    driver = HarmonyOSDeviceDriver("harmonyos:abc", 1000, 2000)
    assert await driver.tap(1, 2)
    assert await driver.swipe(100, 100, 500, 100, 800)
    assert await driver.press_key(KeyCode.HOME)
    assert await driver.launch_app("com.example.app")
    assert all(call[:2] == ("-t", "abc") for call in calls)
    assert calls[1][-1] == "500"
    assert calls[2][-1] == "Home"
    assert calls[-1][-7:] == ("start", "-b", "com.example.app", "-a", "Main", "-m", "entry")
    with pytest.raises(NotImplementedError):
        await driver.long_press(1, 2)
    with pytest.raises(NotImplementedError):
        await driver.press_key(KeyCode.POWER)
    with pytest.raises(ValueError):
        await driver.swipe(1, 1, 1, 1)

    async def failed_start(*args, timeout=15):
        if "dump" in args:
            return json.dumps({"hapModuleInfos": [{"mainElementName": "Main"}]})
        return "something unexpected"

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(failed_start))
    with pytest.raises(RuntimeError, match="did not confirm"):
        await driver.launch_app("com.example.app")


@pytest.mark.asyncio
async def test_screenshot_transfers_real_image_and_cleans_on_success_and_failure(monkeypatch):
    png = BytesIO()
    Image.new("RGB", (37, 91)).save(png, "PNG")
    calls = []
    receive_bad_data = False

    async def run(*args, timeout=15):
        calls.append(args)
        if "recv" in args:
            Path(args[-1]).write_bytes(b"bad" if receive_bad_data else png.getvalue())
        return ""

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    with tempfile.TemporaryDirectory(prefix=".test-hdc-", dir=Path.cwd()) as root:
        monkeypatch.setattr(tempfile, "tempdir", root)
        driver = HarmonyOSDeviceDriver("abc", 1, 1)
        screen = await driver.get_screen_data()
        assert (screen.width, screen.height) == driver.screen_size == (37, 91)
        assert (
            base64.b64decode(screen.screenshot_base64) == screen.screenshot_bytes == png.getvalue()
        )
        assert screen.platform == "harmonyos"
        receive_bad_data = True
        with pytest.raises(RuntimeError, match="valid screenshot"):
            await driver.get_screen_data()
        assert list(Path(root).iterdir()) == []
    captures = [call[-1] for call in calls if "screenCap" in call]
    cleanups = [call[-1] for call in calls if "rm" in call and call[-1].endswith(".png")]
    assert len(set(captures)) == 2
    assert captures == cleanups


@pytest.mark.asyncio
async def test_screenshot_cancellation_removes_remote_and_local_files(monkeypatch):
    received = asyncio.Event()
    calls = []

    async def run(*args, timeout=15):
        calls.append(args)
        if "recv" in args:
            Path(args[-1]).write_bytes(b"partial")
            received.set()
            await asyncio.Event().wait()
        return ""

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    with tempfile.TemporaryDirectory(prefix=".test-hdc-", dir=Path.cwd()) as root:
        monkeypatch.setattr(tempfile, "tempdir", root)
        task = asyncio.create_task(HarmonyOSDeviceDriver("abc", 1, 1).get_screen_data())
        await received.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not list(Path(root).iterdir())
    assert [call[-1] for call in calls if "screenCap" in call] == [
        call[-1] for call in calls if "rm" in call
    ]


@pytest.mark.asyncio
async def test_screenshot_cleanup_failure_is_logged_without_masking_original(monkeypatch, caplog):
    async def run(*args, timeout=15):
        if "recv" in args:
            raise RuntimeError("transfer failed")
        if "rm" in args:
            raise RuntimeError("cleanup failed")
        return ""

    monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
    with tempfile.TemporaryDirectory(prefix=".test-hdc-", dir=Path.cwd()) as root:
        monkeypatch.setattr(tempfile, "tempdir", root)
        with pytest.raises(RuntimeError, match="transfer failed"):
            await HarmonyOSDeviceDriver("abc", 1, 1).get_screen_data()
        assert not list(Path(root).iterdir())
    assert "Failed to remove HarmonyOS screenshot" in caplog.text
    assert "cleanup failed" in caplog.text


@pytest.mark.asyncio
async def test_local_cleanup_failure_preserves_capture_error(monkeypatch, caplog):
    real_tempdir = tempfile.TemporaryDirectory

    class FailingCleanup:
        def __init__(self, **kwargs):
            self.directory = real_tempdir(**kwargs)
            self.name = self.directory.name

        def cleanup(self):
            self.directory.cleanup()
            raise OSError("local cleanup failed")

    async def run(*args, timeout=15):
        if "screenCap" in args:
            raise RuntimeError("capture failed")
        return ""

    with real_tempdir(prefix=".test-hdc-", dir=Path.cwd()) as root:
        monkeypatch.setattr(tempfile, "tempdir", root)
        monkeypatch.setattr(tempfile, "TemporaryDirectory", FailingCleanup)
        monkeypatch.setattr(HarmonyOSDeviceDriver, "_run", staticmethod(run))
        with pytest.raises(RuntimeError, match="capture failed"):
            await HarmonyOSDeviceDriver("abc", 1, 1).get_screen_data()
        assert not list(Path(root).iterdir())
    assert "local cleanup failed" in caplog.text


@pytest.mark.asyncio
async def test_timeout_and_cancellation_kill_and_reap_process(monkeypatch):
    class Process:
        returncode = None
        killed = False
        waited = False

        async def communicate(self):
            await asyncio.Event().wait()

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            self.waited = True

    processes = []

    async def spawn(*args, **kwargs):
        process = Process()
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(TimeoutError):
        await HarmonyOSDeviceDriver._run("list", "targets", timeout=0.01)
    task = asyncio.create_task(HarmonyOSDeviceDriver._run("list", "targets"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(process.killed and process.waited for process in processes)


@pytest.mark.parametrize(
    "stdout,stderr",
    [
        (b"[Error] operation failed", b""),
        (b"[Fail] operation failed", b"warning"),
        (b"", b"[Fail] operation failed"),
    ],
)
@pytest.mark.asyncio
async def test_hdc_error_output_and_missing_executable(monkeypatch, stdout, stderr):
    class Process:
        returncode = 0

        async def communicate(self):
            return stdout, stderr

    async def spawn(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(RuntimeError, match="operation failed"):
        await HarmonyOSDeviceDriver._run("list", "targets")

    async def missing(*args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing)
    with pytest.raises(RuntimeError, match="ARTEMIS_HDC"):
        await HarmonyOSDeviceDriver._run("list", "targets")
