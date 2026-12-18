# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for Unified Base Device Driver and implementations."""

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from artemis.drivers.base import KeyCode, ScreenData, SwipeDirection
from artemis.drivers.mock.mock_driver import MockDeviceDriver
from artemis.drivers.android.adb_driver import AndroidAdbDriver
from artemis.drivers.ios.ios_driver import IOSDeviceDriver
from third_party.mobile_use.controllers.types import ElementQuery


_ONE_PIXEL_PNG = base64.b64encode(
    base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
).decode("ascii")


@pytest.mark.asyncio
async def test_ios_standalone_accessibility_does_not_depend_on_initial_dimensions(monkeypatch):
    driver = IOSDeviceDriver("ios:test", 1080, 2400)
    elements = [{"text": "Search", "bounds": "[15,30][315,120]", "focused": True}]
    helper = AsyncMock(return_value={"width": 1179, "height": 2556, "elements": elements})
    monkeypatch.setattr(driver, "_call", helper)

    assert await driver.get_accessibility_elements() == elements
    helper.assert_awaited_once_with("accessibility")


@pytest.mark.asyncio
async def test_ios_screenshot_keeps_image_when_accessibility_dimensions_differ(monkeypatch):
    monkeypatch.delenv("ARTEMIS_IOS_ACCESSIBILITY", raising=False)
    driver = IOSDeviceDriver("ios:test", 1080, 2400)
    helper = AsyncMock(
        side_effect=[
            {"width": 1179, "height": 2556, "png_base64": _ONE_PIXEL_PNG},
            {"width": 2556, "height": 1179, "elements": [{"text": "Search"}]},
        ]
    )
    monkeypatch.setattr(driver, "_call", helper)

    result = await driver.get_screen_data()

    assert result.screenshot_base64 == _ONE_PIXEL_PNG
    assert result.ui_elements == []
    assert not result.hierarchy_ok


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_ios_accessibility_defaults_to_enabled_and_can_be_disabled(monkeypatch, enabled):
    if enabled:
        monkeypatch.delenv("ARTEMIS_IOS_ACCESSIBILITY", raising=False)
    else:
        monkeypatch.setenv("ARTEMIS_IOS_ACCESSIBILITY", "0")
    driver = IOSDeviceDriver("ios:test", 0, 0)
    elements = [{"text": "Search", "bounds": "[15,30][315,120]"}]
    responses = [{"width": 1179, "height": 2556, "png_base64": _ONE_PIXEL_PNG}]
    if enabled:
        responses.append({"width": 1179, "height": 2556, "elements": elements})
    helper = AsyncMock(side_effect=responses)
    monkeypatch.setattr(driver, "_call", helper)

    result = await driver.get_screen_data()

    assert result.ui_elements == (elements if enabled else [])
    assert result.hierarchy_ok
    assert [call.args[0] for call in helper.await_args_list] == (
        ["screenshot", "accessibility"] if enabled else ["screenshot"]
    )


@pytest.mark.asyncio
async def test_ios_screenshot_and_accessibility_are_captured_concurrently(monkeypatch):
    monkeypatch.setenv("ARTEMIS_IOS_ACCESSIBILITY", "1")
    driver = IOSDeviceDriver("ios:test", 0, 0)
    ax_started = asyncio.Event()
    elements = [{"text": "Search"}]

    async def helper(method):
        if method == "screenshot":
            await asyncio.wait_for(ax_started.wait(), timeout=0.5)
            return {"width": 1179, "height": 2556, "png_base64": _ONE_PIXEL_PNG}
        ax_started.set()
        return {"width": 1179, "height": 2556, "elements": elements}

    monkeypatch.setattr(driver, "_call", helper)
    result = await driver.get_screen_data()

    assert result.screenshot_base64 == _ONE_PIXEL_PNG
    assert result.ui_elements == elements


@pytest.mark.asyncio
async def test_ios_concurrent_screen_reads_keep_their_own_dimensions(monkeypatch):
    monkeypatch.setenv("ARTEMIS_IOS_ACCESSIBILITY", "1")
    driver = IOSDeviceDriver("ios:test", 0, 0)
    first_ax_started = asyncio.Event()
    release_first_ax = asyncio.Event()
    calls = {"screenshot": 0, "accessibility": 0}

    async def helper(method):
        calls[method] += 1
        first = calls[method] == 1
        width, height = (1398, 2034) if first else (1878, 2670)
        if method == "screenshot":
            return {"width": width, "height": height, "png_base64": _ONE_PIXEL_PNG}
        if first:
            first_ax_started.set()
            await release_first_ax.wait()
        return {"width": width, "height": height, "elements": [{"text": str(width)}]}

    monkeypatch.setattr(driver, "_call", helper)
    first = asyncio.create_task(driver.get_screen_data())
    await first_ax_started.wait()
    second_result = await driver.get_screen_data()
    release_first_ax.set()
    first_result = await first

    assert first_result.ui_elements == [{"text": "1398"}]
    assert second_result.ui_elements == [{"text": "1878"}]
    assert driver.screen_size == (1398, 2034)


@pytest.mark.asyncio
async def test_ios_screenshot_failure_cancels_accessibility(monkeypatch):
    monkeypatch.setenv("ARTEMIS_IOS_ACCESSIBILITY", "1")
    driver = IOSDeviceDriver("ios:test", 0, 0)
    ax_started = asyncio.Event()
    ax_cancelled = asyncio.Event()

    async def helper(method):
        if method == "screenshot":
            await ax_started.wait()
            raise RuntimeError("screenshot failed")
        ax_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ax_cancelled.set()

    monkeypatch.setattr(driver, "_call", helper)
    with pytest.raises(RuntimeError, match="screenshot failed"):
        await driver.get_screen_data()
    assert ax_cancelled.is_set()


@pytest.mark.asyncio
async def test_ios_accessibility_error_falls_back_to_screenshot(monkeypatch):
    monkeypatch.setenv("ARTEMIS_IOS_ACCESSIBILITY", "1")
    driver = IOSDeviceDriver("ios:test", 0, 0)

    async def helper(method):
        if method == "accessibility":
            raise RuntimeError("accessibility unavailable")
        return {"width": 1179, "height": 2556, "png_base64": _ONE_PIXEL_PNG}

    monkeypatch.setattr(driver, "_call", helper)
    result = await driver.get_screen_data()

    assert result.screenshot_base64 == _ONE_PIXEL_PNG
    assert result.ui_elements == []
    assert not result.hierarchy_ok


@pytest.mark.asyncio
@pytest.mark.parametrize("gesture", ["tap", "swipe"])
async def test_ios_touch_uses_most_recent_screenshot_dimensions(monkeypatch, gesture):
    monkeypatch.setenv("ARTEMIS_IOS_ACCESSIBILITY", "0")
    driver = IOSDeviceDriver("ios:test", 0, 0)
    helper = AsyncMock(
        side_effect=[
            {"width": 1398, "height": 2034, "png_base64": _ONE_PIXEL_PNG},
            True,
        ]
    )
    monkeypatch.setattr(driver, "_call", helper)
    await driver.get_screen_data()

    if gesture == "tap":
        await driver.tap(100, 200)
        helper.assert_awaited_with(
            "tap",
            x=100,
            y=200,
            duration_ms=100,
            times=1,
            delay_ms=100,
            screenshot_width=1398,
            screenshot_height=2034,
        )
    else:
        await driver.swipe(100, 200, 300, 400)
        helper.assert_awaited_with(
            "swipe",
            x=100,
            y=200,
            end_x=300,
            end_y=400,
            duration_ms=800,
            screenshot_width=1398,
            screenshot_height=2034,
        )


@pytest.mark.asyncio
async def test_ios_screen_identity_is_checked_for_accessibility_and_touch(monkeypatch):
    monkeypatch.setenv("ARTEMIS_IOS_ACCESSIBILITY", "1")
    driver = IOSDeviceDriver("ios:test", 0, 0)

    async def helper(method, **params):
        if method == "screenshot":
            return {
                "width": 100,
                "height": 200,
                "display_key": "inner",
                "png_base64": _ONE_PIXEL_PNG,
            }
        if method == "accessibility":
            return {
                "width": 100,
                "height": 200,
                "display_key": "outer",
                "elements": [{"text": "wrong display"}],
            }
        assert params["display_key"] == "inner"
        return True

    monkeypatch.setattr(driver, "_call", helper)
    screen = await driver.get_screen_data()
    assert screen.ui_elements == []
    assert not screen.hierarchy_ok
    assert await driver.tap(1, 2)


@pytest.mark.asyncio
async def test_ios_long_press_and_double_tap_preserve_gesture_parameters(monkeypatch):
    driver = IOSDeviceDriver("ios:test", 0, 0)
    helper = AsyncMock(return_value=True)
    monkeypatch.setattr(driver, "_call", helper)
    assert await driver.long_press(20, 30, 800)
    helper.assert_awaited_with("tap", x=20, y=30, duration_ms=800, times=1, delay_ms=100)
    assert await driver.tap(20, 30, times=2, delay_ms=150)
    helper.assert_awaited_with("tap", x=20, y=30, duration_ms=100, times=2, delay_ms=150)


@pytest.mark.asyncio
async def test_ios_back_uses_edge_swipe(monkeypatch):
    driver = IOSDeviceDriver("ios:test", 2000, 2000)
    driver._last_screenshot_size = (2000, 2000)
    swipe = AsyncMock(return_value=True)
    monkeypatch.setattr(driver, "swipe", swipe)
    assert await driver.press_key("KEYCODE_BACK")
    swipe.assert_awaited_once_with(0, 1000, 1400, 1000, 250)


@pytest.mark.asyncio
async def test_ios_keyboard_keys_and_unsupported_android_key(monkeypatch):
    driver = IOSDeviceDriver("ios:test", 0, 0)
    helper = AsyncMock(return_value=True)
    monkeypatch.setattr(driver, "_call", helper)
    assert await driver.press_key("KEYCODE_ENTER")
    helper.assert_awaited_once_with("key", key="enter")
    assert await driver.press_key(KeyCode.HOME)
    helper.assert_awaited_with("key", key="home")
    with pytest.raises(NotImplementedError, match="app_switch"):
        await driver.press_key("KEYCODE_APP_SWITCH")


@pytest.mark.asyncio
async def test_mock_driver_actions():
    """Verify MockDeviceDriver records and performs all core actions."""
    driver = MockDeviceDriver(device_id="test-mock", width=1080, height=2400)
    assert driver.device_id == "test-mock"
    assert driver.screen_size == (1080, 2400)

    # 1. Screen data
    screen_data = await driver.get_screen_data()
    assert isinstance(screen_data, ScreenData)
    assert screen_data.width == 1080
    assert screen_data.height == 2400
    assert screen_data.screenshot_base64 is not None

    # 2. Tap
    assert await driver.tap(500, 1000) is True
    assert driver.action_history[-1]["action"] == "tap"
    assert driver.action_history[-1]["x"] == 500

    # 3. Swipe
    assert await driver.swipe(100, 200, 300, 400) is True
    assert driver.action_history[-1]["action"] == "swipe"

    # 4. Swipe direction
    assert await driver.swipe_direction(SwipeDirection.UP) is True
    assert driver.action_history[-1]["direction"] == "up"

    # 5. Input text
    assert await driver.input_text("Hello Artemis") is True
    assert driver.action_history[-1]["text"] == "Hello Artemis"

    # 6. Press key
    assert await driver.press_key(KeyCode.HOME) is True
    assert driver.action_history[-1]["key"] == "home"

    # 7. App lifecycle
    assert await driver.launch_app("com.android.settings") is True
    assert await driver.get_current_package() == "com.android.settings"
    assert await driver.stop_app("com.android.settings") is True


@pytest.mark.asyncio
async def test_android_driver_with_mock_adb():
    """Verify AndroidAdbDriver formats shell commands properly."""
    mock_adb_client = MagicMock()
    mock_adb_device = MagicMock()
    mock_adb_client.device.return_value = mock_adb_device

    driver = AndroidAdbDriver(
        device_id="emulator-5554",
        adb_client=mock_adb_client,
        width=1080,
        height=2400,
    )

    # Test tap
    await driver.tap(540, 1200)
    mock_adb_device.shell.assert_called_with("input tap 540 1200")

    # Test multi-tap
    await driver.tap(540, 1200, times=3, delay_ms=100)
    expected_multi = "input tap 540 1200 && sleep 0.100 && input tap 540 1200 && sleep 0.100 && input tap 540 1200"
    mock_adb_device.shell.assert_called_with(expected_multi)

    # Test press key
    await driver.press_key(KeyCode.BACK)
    mock_adb_device.shell.assert_called_with("input keyevent 4")


@pytest.mark.asyncio
async def test_android_driver_preserves_elements_from_combined_screen_data():
    """The combined uiautomator2 response is the authoritative live snapshot."""
    mock_adb_client = MagicMock()
    mock_ui_client = MagicMock()
    expected_elements = [
        {
            "text": "",
            "class": "android.widget.FrameLayout",
            "bounds": "[0,0][1080,2400]",
            "clickable": "false",
            "focusable": "false",
        },
        {
            "text": "Start",
            "class": "android.widget.Button",
            "bounds": "[10,20][100,80]",
        },
    ]
    mock_ui_client.get_screen_data.return_value = SimpleNamespace(
        base64=_ONE_PIXEL_PNG,
        hierarchy_xml="<hierarchy />",
        elements=expected_elements,
        width=1080,
        height=2400,
    )

    driver = AndroidAdbDriver(
        device_id="emulator-5554",
        adb_client=mock_adb_client,
        ui_adb_client=mock_ui_client,
    )

    screen_data = await driver.get_screen_data(skip_settling=True)

    assert screen_data.ui_elements == [expected_elements[1]]
    assert screen_data.ui_hierarchy_xml == "<hierarchy />"
    mock_ui_client.get_hierarchy.assert_not_called()


@pytest.mark.asyncio
async def test_android_driver_parses_xml_hierarchy_fallback():
    """XML-only clients remain supported without discarding their hierarchy."""
    mock_adb_client = MagicMock()
    mock_ui_client = MagicMock()
    mock_ui_client.get_screen_data.return_value = SimpleNamespace(
        base64=_ONE_PIXEL_PNG,
        width=1080,
        height=2400,
    )
    mock_ui_client.get_hierarchy.return_value = (
        '<hierarchy><node text="Settings" class="android.widget.TextView" '
        'bounds="[0,0][100,100]" /></hierarchy>'
    )

    driver = AndroidAdbDriver(
        device_id="emulator-5554",
        adb_client=mock_adb_client,
        ui_adb_client=mock_ui_client,
    )

    screen_data = await driver.get_screen_data(skip_settling=True)

    assert screen_data.ui_hierarchy_xml is not None
    assert any(element.get("text") == "Settings" for element in screen_data.ui_elements)


@pytest.mark.asyncio
async def test_find_element_prefers_fresh_bounds_over_stale_center():
    """Layout transitions must not leave dynamic element taps at old coordinates."""
    driver = MockDeviceDriver(device_id="test-mock", width=1080, height=2400)
    driver.get_screen_data = AsyncMock(
        return_value=ScreenData(
            screenshot_bytes=base64.b64decode(_ONE_PIXEL_PNG),
            screenshot_base64=_ONE_PIXEL_PNG,
            ui_elements=[
                {
                    "resource_id": "app:id/digit_4",
                    "bounds": "[10,1700][270,1940]",
                    "parsed_bounds": {
                        "left": 10,
                        "top": 1700,
                        "right": 270,
                        "bottom": 1940,
                    },
                    "center": [140, 1600],
                }
            ],
            width=1080,
            height=2400,
        )
    )

    _, center, error = await driver.find_element(ElementQuery(resource_id="app:id/digit_4"))

    assert error is None
    assert center == [140, 1820]
