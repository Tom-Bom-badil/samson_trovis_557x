"""Read-only weekly schedules, without a running Home Assistant."""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

COMPONENT = Path(__file__).parents[1] / "custom_components" / "samson_trovis_557x"


@pytest.fixture
def weekly(monkeypatch):
    """Like the timing tests, keep CI independent of the Modbus stack."""
    spec = importlib.util.spec_from_file_location(
        "weekly_programs", COMPONENT / "weekly_programs.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(
        sys.modules, "modbus_connection", SimpleNamespace(ModbusError=OSError)
    )
    monkeypatch.setitem(
        sys.modules,
        "trovis_modbus",
        SimpleNamespace(supports_weekly_programs=lambda fw: fw == 233),
    )
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def device():
    return SimpleNamespace(
        firmware_reference=233,
        weekly_program_keys=("rk1", "dhw", "zp"),
        async_read_weekly_program=AsyncMock(),
    )


def test_opt_in_and_library_support(weekly, device, monkeypatch):
    for enabled, firmware in [(False, 233), (True, None), (True, 185)]:
        device.firmware_reference = firmware
        programs = weekly.WeeklyPrograms(device, enabled)
        asyncio.run(programs.async_refresh())
        assert not programs.keys
    # A downgrade with the saved option on must also remain safe.
    device.firmware_reference = 233
    monkeypatch.delattr(sys.modules["trovis_modbus"], "supports_weekly_programs")
    del device.weekly_program_keys
    programs = weekly.WeeklyPrograms(device, True)
    asyncio.run(programs.async_refresh())
    assert not programs.keys
    device.async_read_weekly_program.assert_not_awaited()


def test_read_after_detection_and_then_hourly(weekly, device, monkeypatch):
    monkeypatch.setattr(weekly, "monotonic", lambda: 10)
    device.weekly_program_keys = ()
    programs = weekly.WeeklyPrograms(device, True)
    asyncio.run(programs.async_refresh())
    device.async_read_weekly_program.assert_not_awaited()
    device.weekly_program_keys = ("rk1", "rk3")
    asyncio.run(programs.async_refresh())
    monkeypatch.setattr(weekly, "monotonic", lambda: 3609)
    asyncio.run(programs.async_refresh())
    assert set(programs.values) == {"rk1", "rk3"}
    assert device.async_read_weekly_program.await_args_list == [
        call("rk1"),
        call("rk3"),
    ]
    monkeypatch.setattr(weekly, "monotonic", lambda: 3610)
    device.async_read_weekly_program.side_effect = [ValueError(), OSError()]
    asyncio.run(programs.async_refresh())
    assert device.async_read_weekly_program.await_count == 4
    assert programs.values == {}


def test_missing_topology_clears_previous_snapshot(weekly, device, monkeypatch):
    programs = weekly.WeeklyPrograms(device, True)
    asyncio.run(programs.async_refresh())
    assert programs.values
    device.weekly_program_keys = ()
    monkeypatch.setattr(weekly, "monotonic", lambda: programs._next_read)
    asyncio.run(programs.async_refresh())
    assert not programs.values
    assert device.async_read_weekly_program.await_count == 3


def test_timeout_stops_optional_reads(weekly, device):
    read = device.async_read_weekly_program
    read.side_effect = ["ok", TimeoutError()]
    programs = weekly.WeeklyPrograms(device, True)
    asyncio.run(programs.async_refresh())
    assert read.await_args_list == [call("rk1"), call("dhw")]
    assert programs.values == {"rk1": "ok"}


def test_rejected_program_is_skipped_until_reload(weekly, device, monkeypatch):
    class IllegalAddress(OSError):
        exception_code = 2

    read = device.async_read_weekly_program
    read.side_effect = [IllegalAddress(), "dhw", "zp", "dhw", "zp"]
    programs = weekly.WeeklyPrograms(device, True)
    asyncio.run(programs.async_refresh())
    assert set(programs.values) == {"dhw", "zp"}
    read.reset_mock()
    monkeypatch.setattr(weekly, "monotonic", lambda: programs._next_read)
    asyncio.run(programs.async_refresh())
    assert read.await_args_list == [call("dhw"), call("zp")]
    assert weekly.WeeklyPrograms(device, True).keys == ("rk1", "dhw", "zp")


def test_sensors_report_hours_and_day_windows():
    """Execute the production sensor properties with a minimal HA stand-in."""
    import ast

    module = ast.parse((COMPONENT / "sensor.py").read_text())
    classes = [
        n
        for n in module.body
        if isinstance(n, ast.ClassDef) and n.name == "TrovisWeeklyProgramSensor"
    ]
    assert len(classes) == 1

    class Base:
        available = True

        def __init__(self, coordinator, key, component, platform):
            self.coordinator = coordinator
            self.key = key

    env = dict(
        TrovisEntity=Base,
        SensorEntity=object,
        TrovisCoordinator=object,
        EntityCategory=SimpleNamespace(DIAGNOSTIC="diagnostic"),
        SensorDeviceClass=SimpleNamespace(DURATION="duration"),
        UnitOfTime=SimpleNamespace(HOURS="h"),
        MATCH_ALL="*",
    )
    exec(compile(ast.Module(body=classes, type_ignores=[]), "<sensor>", "exec"), env)
    programs = SimpleNamespace(
        values={"zp": SimpleNamespace(hours=1.25, days={"monday": ["06:00-07:15"]})}
    )
    sensor = env["TrovisWeeklyProgramSensor"](
        SimpleNamespace(weekly_programs=programs), "zp"
    )
    assert sensor.key == "zp_weekly_program"
    assert sensor.available and sensor.native_value == 1.25
    assert sensor.extra_state_attributes == {"monday": ["06:00-07:15"]}
    programs.values.clear()
    assert not sensor.available and sensor.native_value is None
    assert sensor.extra_state_attributes == {}
