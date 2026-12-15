"""HDC driver for locally attached HarmonyOS NEXT devices.

HDC target names do not prove the underlying transport is USB. Network-shaped
targets are excluded, but callers must ensure the remaining target is USB.
Commands are based on the public HDC/uitest interfaces illustrated by
Open-AutoGLM and callstack/agent-device. Hardware compatibility is unverified.
"""

import asyncio
import base64
from io import BytesIO
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import uuid

from PIL import Image, UnidentifiedImageError

from artemis.drivers.base import BaseDeviceDriver, KeyCode, ScreenData, SwipeDirection
from artemis.drivers.harmonyos.hierarchy import parse_harmony_layout

HARMONY_SERIAL_PREFIX = "harmonyos:"
logger = logging.getLogger(__name__)
_NETWORK_TARGET = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?$|^\[.*\](?::\d+)?$|^.+:\d+$")
_TARGET = re.compile(r"^[A-Za-z0-9_.-]+$")
_COMMAND_ERROR = re.compile(
    r"(?:^|\n)\s*(?:\[(?:error|fail(?:ed|ure)?)\]|error\b|fail(?:ed|ure)?\b|/system/bin/sh:|sh:)",
    re.IGNORECASE,
)


class HarmonyOSDeviceDriver(BaseDeviceDriver):
    def __init__(self, device_id: str, width: int, height: int):
        self._device_id = device_id
        self._size = (width, height)

    @property
    def device_id(self) -> str:
        return self._device_id

    @property
    def screen_size(self) -> tuple[int, int]:
        return self._size

    @property
    def _serial(self) -> str:
        serial = self.device_id.removeprefix(HARMONY_SERIAL_PREFIX)
        if not serial or _NETWORK_TARGET.fullmatch(serial) or not _TARGET.fullmatch(serial):
            raise ValueError("A valid non-network HDC target is required")
        return serial

    @staticmethod
    async def _run(*args: str, timeout: float = 15.0) -> str:
        executable = os.environ.get("ARTEMIS_HDC") or "hdc"
        try:
            process = await asyncio.create_subprocess_exec(
                executable, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
        except OSError as exc:
            raise RuntimeError("Cannot start HDC; install it on PATH or set ARTEMIS_HDC") from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        output = stdout.decode("utf-8", errors="replace")
        error = stderr.decode("utf-8", errors="replace")
        if process.returncode or _COMMAND_ERROR.search(output) or _COMMAND_ERROR.search(error):
            detail = error if _COMMAND_ERROR.search(error) or process.returncode else output
            detail = detail or output or error
            raise RuntimeError(f"HDC command failed: {detail.strip()}")
        return output

    async def _target(self, *args: str, timeout: float = 15.0) -> str:
        return await self._run("-t", self._serial, *args, timeout=timeout)

    async def _shell(self, *words: str, timeout: float = 15.0) -> str:
        # HDC wraps each argument in double quotes before the device shell parses it.
        if any(not word or "\x00" in word for word in words):
            raise ValueError("HDC shell arguments must be nonempty and contain no NUL")
        escaped = [re.sub(r'([\\$"`])', r"\\\1", word) for word in words]
        return await self._target("shell", *escaped, timeout=timeout)

    @classmethod
    async def list_devices(cls) -> list[dict[str, str]]:
        output = await cls._run("list", "targets")
        devices = []
        for line in output.splitlines():
            serial = line.strip()
            if serial == "[Empty]" or _NETWORK_TARGET.fullmatch(serial):
                continue
            if not _TARGET.fullmatch(serial):
                continue
            driver = cls(serial, 0, 0)
            # Metadata is best effort; discovery still reports a target that cannot be probed.
            try:
                name = (await driver._shell("param", "get", "const.product.name")).strip()
                version = (
                    await driver._shell("param", "get", "const.product.software.version")
                ).strip()
                state = "device"
            except (RuntimeError, TimeoutError):
                name, version = "", ""
                state = "unknown"
            devices.append(
                {"id": serial, "state": state, "name": name or serial, "version": version}
            )
        return devices

    async def connect(self) -> None:
        serial = self._serial
        for device in await self.list_devices():
            if device["id"] == serial:
                if device["state"] != "device":
                    raise RuntimeError("Selected HDC target could not be probed")
                return
        raise RuntimeError("Selected non-network HDC target is not connected")

    async def disconnect(self) -> None:
        return None

    async def get_accessibility_elements(self, *, screenshot_size: tuple[int, int]) -> list[dict]:
        remote = f"/data/local/tmp/artemis-layout-{uuid.uuid4().hex}.json"
        directory = tempfile.TemporaryDirectory(prefix="artemis-hdc-layout-")
        try:
            local = Path(directory.name) / "layout.json"
            await self._shell("uitest", "dumpLayout", "-p", remote, timeout=30)
            await self._target("file", "recv", remote, str(local))
            layout = json.loads(local.read_text(encoding="utf-8"))
            return parse_harmony_layout(layout, *screenshot_size)
        finally:
            try:
                await self._shell("rm", "-f", remote, timeout=5)
            except (RuntimeError, TimeoutError, OSError):
                logger.warning("Failed to remove HarmonyOS layout %s", remote, exc_info=True)
            try:
                directory.cleanup()
            except OSError:
                logger.warning("Failed to remove local HarmonyOS layout directory", exc_info=True)

    async def get_screen_data(self, skip_settling: bool = False) -> ScreenData:
        remote = f"/data/local/tmp/artemis-screen-{uuid.uuid4().hex}.png"
        directory = tempfile.TemporaryDirectory(prefix="artemis-hdc-")
        try:
            local = Path(directory.name) / "screen.png"
            try:
                await self._shell("uitest", "screenCap", "-p", remote)
                await self._target("file", "recv", remote, str(local))
                raw = local.read_bytes()
                with Image.open(BytesIO(raw)) as image:
                    if image.format != "PNG":
                        raise ValueError("HDC screenshot is not PNG")
                    image.load()
                    width, height = image.size
                if width <= 0 or height <= 0:
                    raise ValueError("HDC screenshot has invalid dimensions")
                self._size = (width, height)
                hierarchy_ok = True
                try:
                    elements = await self.get_accessibility_elements(screenshot_size=self._size)
                except (RuntimeError, ValueError, OSError, TimeoutError, RecursionError) as exc:
                    logger.warning(
                        "HarmonyOS accessibility unavailable; continuing with screenshot: %s", exc
                    )
                    elements = []
                    hierarchy_ok = False
                return ScreenData(
                    screenshot_bytes=raw,
                    screenshot_base64=base64.b64encode(raw).decode("ascii"),
                    width=width,
                    height=height,
                    platform="harmonyos",
                    ui_elements=elements,
                    hierarchy_ok=hierarchy_ok,
                )
            except (OSError, UnidentifiedImageError) as exc:
                raise RuntimeError("HDC did not return a valid screenshot") from exc
            finally:
                try:
                    await self._shell("rm", "-f", remote, timeout=5)
                except (RuntimeError, TimeoutError, OSError):
                    logger.warning(
                        "Failed to remove HarmonyOS screenshot %s", remote, exc_info=True
                    )
        finally:
            try:
                directory.cleanup()
            except OSError:
                logger.warning(
                    "Failed to remove local HarmonyOS screenshot directory", exc_info=True
                )

    async def tap(
        self, x: int, y: int, duration_ms: int = 100, times: int = 1, delay_ms: int = 100
    ) -> bool:
        if duration_ms != 100 or times != 1:
            raise NotImplementedError("HDC tap supports only one standard-duration tap")
        await self._shell("uitest", "uiInput", "click", str(x), str(y))
        return True

    async def long_press(self, x: int, y: int, duration_ms: int = 1000) -> bool:
        raise NotImplementedError(
            "HDC longClick has a fixed duration; requested duration cannot be honored"
        )

    async def swipe(
        self, start_x: int, start_y: int, end_x: int, end_y: int, duration_ms: int = 800
    ) -> bool:
        if duration_ms <= 0:
            raise ValueError("Swipe duration must be positive")
        distance = math.hypot(end_x - start_x, end_y - start_y)
        velocity = round(distance * 1000 / duration_ms)
        if not distance or not 200 <= velocity <= 40000:
            raise ValueError("Swipe duration and distance exceed HDC's supported velocity range")
        await self._shell(
            "uitest",
            "uiInput",
            "swipe",
            str(start_x),
            str(start_y),
            str(end_x),
            str(end_y),
            str(velocity),
        )
        return True

    async def swipe_direction(
        self, direction: SwipeDirection | str, duration_ms: int = 800
    ) -> bool:
        width, height = self.screen_size
        if width <= 0 or height <= 0:
            raise RuntimeError("Capture a screenshot before using directional swipes")
        match SwipeDirection(direction):
            case SwipeDirection.UP:
                points = (width // 2, 3 * height // 4, width // 2, height // 4)
            case SwipeDirection.DOWN:
                points = (width // 2, height // 4, width // 2, 3 * height // 4)
            case SwipeDirection.LEFT:
                points = (3 * width // 4, height // 2, width // 4, height // 2)
            case SwipeDirection.RIGHT:
                points = (width // 4, height // 2, 3 * width // 4, height // 2)
        return await self.swipe(*points, duration_ms=duration_ms)

    async def input_text(self, text: str, clear_existing: bool = True) -> bool:
        if clear_existing:
            raise NotImplementedError(
                "Clearing existing HarmonyOS input is not supported; use clear_exist=false to append"
            )
        if not text:
            return True
        if "\n" in text or "\r" in text or "\x00" in text:
            raise NotImplementedError("Multiline or NUL-containing HarmonyOS text is not supported")
        await self._shell("uitest", "uiInput", "text", text)
        return True

    async def press_key(self, key: KeyCode | str | int) -> bool:
        keys = {
            KeyCode.HOME: "Home",
            KeyCode.BACK: "Back",
            KeyCode.ENTER: "Enter",
            KeyCode.APP_SWITCH: "Recent",
        }
        try:
            native_key = keys[KeyCode(key)]
        except (ValueError, KeyError):
            raise NotImplementedError(f"Unsupported HarmonyOS key: {key}") from None
        await self._shell("uitest", "uiInput", "keyEvent", native_key)
        return True

    async def launch_app(self, package_name: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package_name):
            raise ValueError("Invalid HarmonyOS bundle name")
        output = await self._shell("bm", "dump", "-n", package_name)
        try:
            metadata = json.loads(output[output.index("{") :])
            modules = metadata["hapModuleInfos"]
            module = next(item for item in modules if item.get("mainElementName"))
            ability = module["mainElementName"]
            module_name = module.get("moduleName")
            if not isinstance(ability, str) or not ability:
                raise ValueError("Invalid ability")
            args = ["aa", "start", "-b", package_name, "-a", ability]
            if module_name:
                if not isinstance(module_name, str):
                    raise ValueError("Invalid module")
                args.extend(["-m", module_name])
        except (ValueError, KeyError, TypeError, StopIteration) as exc:
            raise RuntimeError(f"Cannot determine launch ability for {package_name}") from exc
        result = await self._shell(*args)
        if "start ability successfully" not in result.lower():
            raise RuntimeError(f"HarmonyOS did not confirm app launch: {result.strip()}")
        return True

    async def stop_app(self, package_name: str) -> bool:
        raise NotImplementedError("Stopping HarmonyOS apps is not supported")

    async def get_current_package(self) -> str | None:
        raise NotImplementedError("HarmonyOS foreground app detection is not supported")

    async def execute_shell(self, command: str, timeout_seconds: float = 15.0) -> str:
        raise NotImplementedError("Arbitrary HarmonyOS shell commands are not supported")

    async def start_video_recording(self, output_dir: Path | None = None) -> None:
        raise NotImplementedError("HarmonyOS video recording is not supported")

    async def stop_video_recording(self) -> str | None:
        raise NotImplementedError("HarmonyOS video recording is not supported")
