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

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from apps.admin_console.routers import tasks
from apps.admin_console.schemas.task_schema import RunRequest
from artemis.core.diagnostics.schema import (
    ProbeCategory,
    ProbeResult,
    ProbeStatus,
)
from artemis.runtime.device_pool import DeviceStatus
from apps.admin_console.services.task_queue_service import TaskQueueService
from artemis.runtime.adb_endpoint import AdbEndpoint


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "cloud", "helper", "expected"),
    [
        ("linux", "0", True, "unsupported_host"),
        ("darwin", "1", True, "cloud_mode"),
        ("darwin", "0", False, "helper_missing"),
        ("darwin", "0", True, "available"),
    ],
)
async def test_device_list_explains_ios_setup_without_hiding_android(
    monkeypatch, host, cloud, helper, expected
):
    device_pool = import_module("artemis.runtime.device_pool")
    monkeypatch.setattr(device_pool, "sys", SimpleNamespace(platform=host))
    monkeypatch.setattr(
        device_pool, "shutil", SimpleNamespace(which=lambda binary: binary if helper else None)
    )
    monkeypatch.setenv("ARTEMIS_CLOUD_MODE", cloud)
    monkeypatch.setattr(
        tasks.device_pool,
        "list_devices_async",
        AsyncMock(return_value=[DeviceStatus("pixel", "device")]),
    )
    discover = AsyncMock(side_effect=RuntimeError("Xcode devicectl unavailable"))
    monkeypatch.setattr(device_pool.IOSDeviceDriver, "list_devices", discover)
    monkeypatch.setattr(
        tasks.device_pool, "list_harmonyos_devices_async", AsyncMock(return_value=[])
    )

    report = await tasks.list_devices()

    assert report["ios_usb_support"] == expected
    assert [device["serial"] for device in report["devices"]] == ["pixel"]
    if expected == "available":
        discover.assert_awaited_once()
        assert report["ios_error"] == "Xcode devicectl unavailable"
    else:
        discover.assert_not_awaited()
        assert "ios_error" not in report


@pytest.mark.asyncio
async def test_harmony_discovery_failure_does_not_hide_other_platforms(monkeypatch):
    monkeypatch.setattr(tasks.device_pool, "ios_usb_support", lambda: "available")
    monkeypatch.setattr(tasks.device_pool, "harmonyos_usb_support", lambda: "available")
    monkeypatch.setattr(
        tasks.device_pool,
        "list_devices_async",
        AsyncMock(return_value=[DeviceStatus("pixel", "device")]),
    )
    monkeypatch.setattr(
        tasks.device_pool,
        "list_ios_devices_async",
        AsyncMock(return_value=[DeviceStatus("ios:phone", "device", platform="ios")]),
    )
    monkeypatch.setattr(
        tasks.device_pool,
        "list_harmonyos_devices_async",
        AsyncMock(side_effect=RuntimeError("HDC failed")),
    )

    report = await tasks.list_devices()

    assert [device["serial"] for device in report["devices"]] == ["pixel", "ios:phone"]
    assert report["harmonyos_error"] == "HDC failed"


@pytest.mark.asyncio
async def test_harmony_discovery_preserves_status_and_lock_owner(monkeypatch):
    from artemis.runtime.device_pool import DeviceExecutionLock, DevicePool, HarmonyOSDeviceDriver

    pool = DevicePool()
    monkeypatch.setattr(pool, "harmonyos_usb_support", lambda: "available")
    monkeypatch.setattr(
        HarmonyOSDeviceDriver,
        "list_devices",
        AsyncMock(
            return_value=[{"id": "usb123", "state": "device", "name": "Phone", "version": "5"}]
        ),
    )
    owner = SimpleNamespace(pid=12, description="task", session_id="s", acquired_at="now")
    key = DeviceExecutionLock._normalize_lock_id("harmonyos:usb123", AdbEndpoint.local().identity)
    monkeypatch.setattr(DeviceExecutionLock, "get_active_owners", lambda: {key: owner})

    devices = await pool.list_harmonyos_devices_async()

    assert len(devices) == 1
    assert devices[0].serial == "harmonyos:usb123"
    assert devices[0].platform == "harmonyos"
    assert devices[0].state == "device"
    assert devices[0].is_busy


@pytest.mark.asyncio
async def test_harmony_task_skips_android_readiness(monkeypatch):
    probe = AsyncMock()
    enqueue = AsyncMock(return_value={"status": "queued", "tasks": []})
    monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", probe)
    monkeypatch.setattr(tasks.task_queue_service, "enqueue_tasks", enqueue)
    monkeypatch.setattr(tasks.state, "queue_items", [])
    monkeypatch.setattr(tasks.state, "active_connections", {})
    monkeypatch.setattr(tasks.session_repo, "get_session_by_id", lambda _: None)

    result = await tasks.run_task(
        RunRequest(goal="Open settings", device_serial="harmonyos:usb123")
    )

    assert result["status"] == "queued"
    probe.assert_not_awaited()
    assert enqueue.await_args.kwargs["device_serial"] == "harmonyos:usb123"


@pytest.mark.asyncio
async def test_harmony_task_rejects_android_apk(monkeypatch):
    monkeypatch.setattr(tasks.state, "queue_items", [])
    monkeypatch.setattr(tasks.session_repo, "get_session_by_id", lambda _: None)
    with pytest.raises(HTTPException, match="Android-only"):
        await tasks.run_task(
            RunRequest(goal="Open app", device_serial="harmonyos:usb123", app_path="app.apk")
        )


@pytest.mark.asyncio
async def test_harmony_queue_requires_the_selected_device(monkeypatch):
    discover = AsyncMock(
        return_value=[DeviceStatus("harmonyos:other", "device", platform="harmonyos")]
    )
    monkeypatch.setattr(tasks.device_pool, "list_harmonyos_devices_async", discover)
    monkeypatch.setattr(
        tasks.device_pool,
        "validate_explicit_serial_async",
        AsyncMock(side_effect=AssertionError("Must not use ADB")),
    )

    rejection = await TaskQueueService._reject_unavailable_device("harmonyos:missing")

    assert rejection is not None
    assert "not connected" in rejection["error"]


def test_harmony_queue_uses_local_lock_scope():
    target = TaskQueueService._task_target(
        {
            "device_serial": "harmonyos:usb123",
            "adb_endpoint": AdbEndpoint.create("remote.example", 5037).to_dict(),
        }
    )
    assert target.endpoint == AdbEndpoint.local()
    assert target.serial == "harmonyos:usb123"


@pytest.mark.asyncio
async def test_run_task_rejects_locked_device(monkeypatch):
    locked_probe = ProbeResult(
        id="android_adb",
        category=ProbeCategory.DEVICE,
        title="Device / Emulator Connected",
        status=ProbeStatus.WARN,
        is_blocker=True,
        summary="Device Locked",
        description="Unlock the device.",
    )
    run_probe = AsyncMock(return_value=locked_probe)
    enqueue_tasks = AsyncMock()
    monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", run_probe)
    monkeypatch.setattr(tasks.task_queue_service, "enqueue_tasks", enqueue_tasks)

    with pytest.raises(HTTPException) as exc_info:
        await tasks.run_task(RunRequest(goal="Open Settings"))

    assert exc_info.value.status_code == 409
    assert "locked" in exc_info.value.detail.lower()
    enqueue_tasks.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_task_enqueues_when_device_is_unlocked(monkeypatch):
    unlocked_probe = ProbeResult(
        id="android_adb",
        category=ProbeCategory.DEVICE,
        title="Device / Emulator Connected",
        status=ProbeStatus.PASS,
        is_blocker=True,
        summary="Connected",
        description="Ready.",
    )
    run_probe = AsyncMock(return_value=unlocked_probe)
    enqueue_tasks = AsyncMock(return_value={"status": "started", "tasks": []})
    monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", run_probe)
    monkeypatch.setattr(tasks.task_queue_service, "enqueue_tasks", enqueue_tasks)

    result = await tasks.run_task(RunRequest(goal="Open Settings"))

    assert result["status"] == "started"
    enqueue_tasks.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_task_binds_probe_verified_device_when_no_serial_requested(monkeypatch):
    """Without an explicit serial, run_task enqueues on the probe-verified live device."""
    unlocked_probe = ProbeResult(
        id="android_adb",
        category=ProbeCategory.DEVICE,
        title="Device / Emulator Connected",
        status=ProbeStatus.PASS,
        is_blocker=True,
        summary="Connected",
        description="Ready.",
        metadata={
            "installed": True,
            "submission_probe": True,
            "active_device": {"serial": "emulator-5556", "is_locked": False},
        },
    )
    run_probe = AsyncMock(return_value=unlocked_probe)
    enqueue_tasks = AsyncMock(return_value={"status": "started", "tasks": []})
    monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", run_probe)
    monkeypatch.setattr(tasks.task_queue_service, "enqueue_tasks", enqueue_tasks)

    result = await tasks.run_task(RunRequest(goal="Run on any ready device"))

    assert result["status"] == "started"
    enqueue_tasks.assert_awaited_once()
    # Check that device_serial passed to enqueue_tasks is the verified unlocked device
    _, kwargs = enqueue_tasks.call_args
    assert kwargs.get("device_serial") == "emulator-5556"


@pytest.mark.asyncio
async def test_idempotent_retry_skips_device_probe_for_active_session(monkeypatch):
    run_probe = AsyncMock()
    monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", run_probe)
    monkeypatch.setattr(tasks.state, "active_session_id", "sdk-task-1")
    monkeypatch.setattr(tasks.state, "active_connections", {})
    monkeypatch.setattr(
        tasks.session_repo,
        "get_session_by_id",
        lambda session_id: None,
    )

    result = await tasks.run_task(
        RunRequest(
            goal="Open Settings",
            session_id="sdk-task-1",
            device_serial="pixel-10",
            ingress="python_sdk",
        )
    )

    assert result["status"] == "running"
    assert result["enqueued_count"] == 0
    assert result["tasks"][0]["session_id"] == "sdk-task-1"
    run_probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_explicit_device_is_rejected_before_readiness_probe(monkeypatch):
    run_probe = AsyncMock()
    monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", run_probe)
    monkeypatch.setattr(tasks.state, "active_session_id", None)
    monkeypatch.setattr(tasks.state, "active_connections", {})
    monkeypatch.setattr(tasks.state, "queue_items", [])
    monkeypatch.setattr(tasks.session_repo, "get_session_by_id", lambda session_id: None)
    monkeypatch.setattr(
        tasks.device_pool,
        "try_list_devices_async",
        AsyncMock(
            return_value=[
                SimpleNamespace(serial="pixel-10", state="device"),
            ]
        ),
    )

    result = await tasks.run_task(
        RunRequest(
            goal="Must not run",
            device_serial="missing-device",
            session_id="00000000-0000-4000-8000-000000000099",
        )
    )

    assert result["status"] == "rejected"
    assert result["tasks"] == []
    assert "not connected" in result["error"]
    run_probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_device_is_rejected_when_attached_but_not_ready(monkeypatch):
    run_probe = AsyncMock()
    monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", run_probe)
    monkeypatch.setattr(tasks.state, "active_session_id", None)
    monkeypatch.setattr(tasks.state, "active_connections", {})
    monkeypatch.setattr(tasks.state, "queue_items", [])
    monkeypatch.setattr(tasks.session_repo, "get_session_by_id", lambda session_id: None)
    monkeypatch.setattr(
        tasks.device_pool,
        "try_list_devices_async",
        AsyncMock(
            return_value=[
                SimpleNamespace(serial="pixel-10", state="unauthorized"),
            ]
        ),
    )

    result = await tasks.run_task(
        RunRequest(
            goal="Must not run",
            device_serial="pixel-10",
            session_id="00000000-0000-4000-8000-000000000100",
        )
    )

    assert result["status"] == "rejected"
    assert "unauthorized" in result["error"]
    run_probe.assert_not_awaited()


@pytest.mark.parametrize("enumeration", [None, []])
@pytest.mark.asyncio
async def test_explicit_device_proceeds_when_enumeration_is_indeterminate(monkeypatch, enumeration):
    """A failed (None) or empty enumeration must never hard-reject an explicit
    serial: the submission queues and fails downstream if the device is truly
    absent. This is the startup-storm regression guard."""
    run_probe = AsyncMock(return_value=None)
    enqueue_tasks = AsyncMock(return_value={"status": "queued", "tasks": []})
    monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", run_probe)
    monkeypatch.setattr(tasks.task_queue_service, "enqueue_tasks", enqueue_tasks)
    monkeypatch.setattr(tasks.state, "active_session_id", None)
    monkeypatch.setattr(tasks.state, "active_connections", {})
    monkeypatch.setattr(tasks.state, "queue_items", [])
    monkeypatch.setattr(tasks.session_repo, "get_session_by_id", lambda session_id: None)
    monkeypatch.setattr(
        tasks.device_pool,
        "try_list_devices_async",
        AsyncMock(return_value=enumeration),
    )

    result = await tasks.run_task(
        RunRequest(
            goal="Queue through the startup storm",
            device_serial="pixel-10",
            session_id="00000000-0000-4000-8000-000000000101",
        )
    )

    assert result["status"] == "queued"
    enqueue_tasks.assert_awaited_once()
    _, kwargs = enqueue_tasks.call_args
    assert kwargs.get("device_serial") == "pixel-10"
