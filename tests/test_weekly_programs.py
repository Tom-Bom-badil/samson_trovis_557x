"""Weekly schedules, without a running Home Assistant."""

import ast
import asyncio
import importlib.util
import json
import sys
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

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
        info=SimpleNamespace(model_code=5573, firmware_version="2.33", system_code=2.1),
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


@pytest.mark.parametrize("remaining", [(), ("rk1", "dhw")])
def test_topology_change_invalidates_and_rereads_before_hourly_poll(
    editor, device, remaining
):
    programs = editor.coordinator.weekly_programs
    read = device.async_read_weekly_program
    read.return_value = programs.values["zp"]
    asyncio.run(programs.async_refresh())
    assert editor.available and not programs.due

    device.weekly_program_keys = remaining
    assert not editor.available
    assert programs.due
    asyncio.run(programs.async_refresh())
    assert set(programs.values) == set(remaining)

    device.weekly_program_keys = ("rk1", "dhw", "zp")
    assert not editor.available and programs.due
    read.return_value = SimpleNamespace(hours=0, days={"monday": []})
    asyncio.run(programs.async_refresh())
    assert editor.available and editor.native_value == 0
    assert not programs.due


def test_cancelled_refresh_discards_old_and_partial_weeks(weekly, device, monkeypatch):
    programs = weekly.WeeklyPrograms(device, True)
    read = device.async_read_weekly_program
    read.return_value = "old"
    asyncio.run(programs.async_refresh())
    assert programs.values
    deadline = programs._next_read
    monkeypatch.setattr(weekly, "monotonic", lambda: deadline)
    read.side_effect = ["partial", asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(programs.async_refresh())
    assert not programs.values and programs.due
    read.side_effect = None
    read.return_value = "fresh"
    asyncio.run(programs.async_refresh())
    assert programs.values == dict.fromkeys(device.weekly_program_keys, "fresh")
    assert not programs.due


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


@pytest.fixture
def sensor_class():
    """Execute the production sensor properties with a minimal HA stand-in."""
    module = ast.parse((COMPONENT / "sensor.py").read_text())
    classes = [
        n
        for n in module.body
        if isinstance(n, ast.ClassDef) and n.name == "TrovisWeeklyProgramSensor"
    ]
    assert len(classes) == 1

    class Base:
        available = True
        enabled = True
        entity_id = "sensor.test_zp_weekly_program"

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
        ConfigEntryState=SimpleNamespace(LOADED="loaded"),
        CONF_READ_WEEKLY_PROGRAMS="read_weekly_programs",
        ServiceValidationError=ActionError,
        HomeAssistantError=ActionError,
        ModbusError=OSError,
        TrovisWriteAccessDisabledError=PermissionError,
        TrovisWriteAccessError=PermissionError,
        TrovisWriteVerificationError=RuntimeError,
        asyncio=asyncio,
        DOMAIN="samson_trovis_557x",
    )
    exec(compile(ast.Module(body=classes, type_ignores=[]), "<sensor>", "exec"), env)
    return env["TrovisWeeklyProgramSensor"]


class ActionError(Exception):
    def __init__(self, *, translation_domain, translation_key):
        super().__init__(translation_key)


def test_sensors_report_hours_and_day_windows(sensor_class):
    programs = SimpleNamespace(
        keys=("zp",),
        values={"zp": SimpleNamespace(hours=1.25, days={"monday": ["06:00-07:15"]})},
    )
    sensor = sensor_class(SimpleNamespace(weekly_programs=programs), "zp")
    assert sensor.key == "zp_weekly_program"
    assert sensor.available and sensor.native_value == 1.25
    assert sensor.extra_state_attributes == {"monday": ["06:00-07:15"]}
    programs.values.clear()
    assert not sensor.available and sensor.native_value is None
    assert sensor.extra_state_attributes == {}


@pytest.fixture
def editor(sensor_class, device, weekly):
    device.writing_enabled = True
    device.async_write_weekly_program_day = AsyncMock()
    programs = weekly.WeeklyPrograms(device, True)
    programs.writer = Mock(return_value=AsyncMock())
    programs.values["zp"] = SimpleNamespace(
        hours=1.25, days={"monday": ["06:00-07:15"]}
    )
    entry = SimpleNamespace(
        state="loaded", disabled_by=None, options={"read_weekly_programs": True}
    )
    coordinator = SimpleNamespace(
        device=device,
        weekly_programs=programs,
        access_code=123,
        _scan_unloading=False,
        config_entry=entry,
        async_modbus_write_guard=nullcontext,
        async_set_updated_data=Mock(),
        async_update_listeners=Mock(),
    )
    entry.runtime_data = coordinator
    return sensor_class(coordinator, "zp")


@pytest.mark.parametrize("unchanged", [False, True])
def test_edit_publishes_without_postponing_normal_polls(editor, device, unchanged):
    coordinator = editor.coordinator
    original = coordinator.weekly_programs.values["zp"]
    new = original if unchanged else SimpleNamespace(hours=0, days={"monday": []})
    write = device.async_write_weekly_program_day
    write.return_value = new
    windows = new.days["monday"]
    asyncio.run(editor.async_set_weekly_program_day("monday", windows, ["06:00-07:15"]))
    write.assert_awaited_once_with(
        "zp",
        "monday",
        windows,
        expected=original,
        access_code=123,
        check_ready=coordinator.weekly_programs.writer.call_args.args[0],
        write_once=coordinator.weekly_programs.writer.return_value,
    )
    assert editor.native_value == new.hours
    assert editor.extra_state_attributes == new.days
    coordinator.async_set_updated_data.assert_not_called()
    coordinator.async_update_listeners.assert_called_once_with()
    device.async_read_weekly_program.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        lambda e: setattr(e, "enabled", False),
        lambda e: setattr(e.coordinator.weekly_programs, "writer", None),
        lambda e: setattr(e.coordinator, "_scan_unloading", True),
        lambda e: setattr(e.coordinator.config_entry, "state", "unloading"),
        lambda e: setattr(e.coordinator.config_entry, "disabled_by", "user"),
        lambda e: e.coordinator.config_entry.options.clear(),
        lambda e: e.coordinator.weekly_programs.values.clear(),
        lambda e: setattr(e.coordinator.weekly_programs, "enabled", False),
        lambda e: setattr(e.coordinator.device, "writing_enabled", False),
        lambda e: setattr(e.coordinator.device, "weekly_program_keys", ()),
        lambda e: setattr(e.coordinator.device, "async_write_weekly_program_day", None),
        lambda e: e.coordinator.weekly_programs.values["zp"].days.update(monday=[]),
    ],
)
def test_recheck_while_waiting_for_write_lock(editor, device, change):
    write = device.async_write_weekly_program_day

    @asynccontextmanager
    async def guard():
        change(editor)
        yield

    editor.coordinator.async_modbus_write_guard = guard
    with pytest.raises(ActionError):
        asyncio.run(editor.async_set_weekly_program_day("monday", [], ["06:00-07:15"]))
    write.assert_not_awaited()
    device.async_read_weekly_program.assert_not_awaited()


@pytest.mark.parametrize("error", [TimeoutError, ValueError, PermissionError])
@pytest.mark.parametrize("read_fails", [False, True])
def test_failed_edit_reads_only_that_program_under_lock(
    editor, device, error, read_fails
):
    coordinator = editor.coordinator
    programs = coordinator.weekly_programs
    programs._next_read = float("inf")
    programs.values["dhw"] = other = object()
    device.async_write_weekly_program_day.side_effect = error()
    device.async_read_weekly_program.return_value = SimpleNamespace(
        hours=3, days={"monday": ["12:00-15:00"]}
    )
    if read_fails:
        device.async_read_weekly_program.side_effect = TimeoutError()

    @asynccontextmanager
    async def guard():
        try:
            yield
        finally:
            device.async_read_weekly_program.assert_awaited_once_with("zp")

    coordinator.async_modbus_write_guard = guard
    with pytest.raises(ActionError):
        asyncio.run(editor.async_set_weekly_program_day("monday", [], ["06:00-07:15"]))
    device.async_write_weekly_program_day.assert_awaited_once()
    assert programs.values["dhw"] is other
    if read_fails:
        assert not editor.available and programs.due
    else:
        assert editor.native_value == 3
        assert not programs.due
    coordinator.async_update_listeners.assert_called_once_with()


@pytest.mark.parametrize("during_reload", [False, True])
def test_cancelled_edit_invalidates_snapshot_and_never_replays(
    editor, device, during_reload
):
    programs = editor.coordinator.weekly_programs
    programs._next_read = float("inf")
    device.async_write_weekly_program_day.side_effect = (
        TimeoutError() if during_reload else asyncio.CancelledError()
    )
    device.async_read_weekly_program.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(editor.async_set_weekly_program_day("monday", [], ["06:00-07:15"]))
    device.async_write_weekly_program_day.assert_awaited_once()
    assert device.async_read_weekly_program.await_count == int(during_reload)
    assert not editor.available and programs.due
    editor.coordinator.async_update_listeners.assert_called_once_with()


@pytest.fixture
def action(monkeypatch, sensor_class):
    """Run the actual entity service handler as HA would after schema validation."""
    init = ast.parse((COMPONENT / "__init__.py").read_text())
    nodes = [
        node
        for node in init.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_async_set_weekly_program_day"
    ]
    assert len(nodes) == 1
    monkeypatch.setitem(
        sys.modules,
        "test_weekly.sensor",
        SimpleNamespace(TrovisWeeklyProgramSensor=sensor_class),
    )
    context = object()

    async def dispatch(hass, entities, method, call):
        # Like Core, skip unavailable targets silently unless a response is required.
        assert call.context is context
        (key,) = call.data["entity_id"]
        sensor = entities.get(key)
        if sensor is None or not sensor.available:
            if call.return_response:
                raise ActionError(
                    translation_domain=call.domain, translation_key="empty"
                )
            return
        kwargs = {k: v for k, v in call.data.items() if k != "entity_id"}
        await getattr(sensor, method)(**kwargs)

    env = dict(
        __package__="test_weekly",
        ServiceValidationError=ActionError,
        DOMAIN="samson_trovis_557x",
        ServiceCall=SimpleNamespace,
        service=SimpleNamespace(entity_service_call=dispatch),
        entity_platform=SimpleNamespace(
            async_get_platforms=lambda hass, _: hass.platforms
        ),
        ATTR_ENTITY_ID="entity_id",
    )
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<service>", "exec"), env)

    async def run(entity, call):
        entities = {entity.entity_id: entity} if entity is not None else {}
        call.hass = SimpleNamespace(platforms=[SimpleNamespace(entities=entities)])
        call.context = context
        call.domain = env["DOMAIN"]
        call.service = "set_weekly_program_day"
        await env[nodes[0].name](call)

    return run


@pytest.mark.parametrize("missing", [False, True])
def test_service_rejects_unavailable_or_missing_target(action, editor, device, missing):
    data = dict(
        entity_id=[editor.entity_id],
        day="monday",
        expected=["06:00-07:15"],
        windows=[],
        confirm=True,
    )
    editor.coordinator.weekly_programs.values.clear()
    with pytest.raises(ActionError, match="empty"):
        asyncio.run(action(None if missing else editor, SimpleNamespace(data=data)))
    device.async_write_weekly_program_day.assert_not_awaited()


def test_service_requires_one_explicit_target_and_confirmation(action, editor, device):
    data = dict(
        entity_id=[editor.entity_id],
        day="monday",
        expected=["06:00-07:15"],
        windows=[],
        confirm=True,
    )
    for bad in (
        dict(entity_id=[editor.entity_id, "sensor.other"]),
        dict(entity_id="all"),
        dict(entity_id=["sensor.other"]),
        dict(device_id=["test"]),
        dict(area_id=["test"]),
        dict(confirm=False),
        dict(confirm=1),
        dict(confirm="yes"),
    ):
        with pytest.raises(ActionError):
            asyncio.run(action(editor, SimpleNamespace(data=data | bad)))
    with pytest.raises(ActionError):
        asyncio.run(
            action(
                SimpleNamespace(entity_id=editor.entity_id), SimpleNamespace(data=data)
            )
        )
    device.async_write_weekly_program_day.assert_not_awaited()
    asyncio.run(action(editor, SimpleNamespace(data=data)))
    device.async_write_weekly_program_day.assert_awaited_once()


def test_weekly_service_contract():
    name = "set_weekly_program_day"
    init = (COMPONENT / "__init__.py").read_text()
    assert f'SERVICE_SET_WEEKLY_PROGRAM_DAY = "{name}"' in init
    assert (
        "hass.services.async_register(DOMAIN, SERVICE_SET_WEEKLY_PROGRAM_DAY, "
        "_async_set_weekly_program_day," in ast.unparse(ast.parse(init))
    )
    yaml = (COMPONENT / "services.yaml").read_text().split(f"{name}:")[1]
    fields = {"day", "windows", "expected", "confirm"}
    for field in fields:
        assert f"    {field}:\n      required: true" in yaml
        assert f'vol.Required("{field}")' in init
    for language in ("en", "de"):
        strings = json.loads((COMPONENT / f"translations/{language}.json").read_text())
        assert strings["services"][name]["fields"].keys() == fields


@pytest.mark.parametrize("unload", [False, True])
def test_revocation_during_weekly_edit_prevents_dispatch(editor, device, unload):
    async def preflight(*args, **kwargs):
        if unload:
            editor.coordinator._scan_unloading = True
        else:
            # HA can revoke access even when the previous library still says ON.
            editor.coordinator.writing_enabled = False
        kwargs["check_ready"]()
        await kwargs["write_once"](2999, [0] * 6)

    device.async_write_weekly_program_day.side_effect = preflight
    with pytest.raises(ActionError):
        asyncio.run(editor.async_set_weekly_program_day("monday", [], ["06:00-07:15"]))
    editor.coordinator.weekly_programs.writer.return_value.assert_not_awaited()


def test_legacy_weekly_api_remains_read_only(weekly, device):
    device.async_write_weekly_program_day = (
        lambda key, day, windows, expected, access_code: None
    )
    programs = weekly.WeeklyPrograms(device, True)
    assert programs.enabled and not programs.supports_write_once
    device.async_write_weekly_program_day = lambda *args, check_ready, write_once: None
    assert programs.supports_write_once


def test_unload_drains_the_weekly_write_lock_and_refuses_queued_writes():
    module = ast.parse((COMPONENT / "coordinator.py").read_text())
    methods = [
        method
        for method in ast.walk(module)
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
        and method.name
        in {
            "_revoke_device_writing",
            "async_stop_scan_for_unload",
            "async_modbus_write_guard",
            "_async_bus_guard",
            "writing_enabled",
        }
    ]
    env = dict(
        asyncio=asyncio,
        asynccontextmanager=asynccontextmanager,
        HomeAssistantError=RuntimeError,
    )
    source = "from __future__ import annotations\n" + ast.unparse(
        ast.Module(body=methods, type_ignores=[])
    )
    exec(source, env)
    coordinator = type("Coordinator", (), {m.name: env[m.name] for m in methods})()
    coordinator.device = SimpleNamespace(
        revoke_local_writing=Mock(), writing_enabled=True
    )
    coordinator.async_update_listeners = Mock()
    coordinator._scan_active = coordinator._scan_unloading = False
    coordinator._write_generation = coordinator._granted_generation = 1
    coordinator._scan_task = None
    coordinator._modbus_lock = asyncio.Lock()

    async def queued_write():
        async with coordinator.async_modbus_write_guard():
            pytest.fail("A queued write must never run during unload")

    async def run():
        async with coordinator._modbus_lock:
            pending = asyncio.create_task(queued_write())
            await asyncio.sleep(0)
            unload = asyncio.create_task(coordinator.async_stop_scan_for_unload())
            await asyncio.sleep(0)
            assert not unload.done()
            coordinator.device.revoke_local_writing.assert_called_once()
        with pytest.raises(RuntimeError):
            await pending
        assert await unload is True
        with pytest.raises(RuntimeError):
            await queued_write()

    asyncio.run(run())


def test_transient_timeout_recovers_without_waiting_an_hour(
    weekly, device, monkeypatch
):
    now = 100
    monkeypatch.setattr(weekly, "monotonic", lambda: now)
    programs = weekly.WeeklyPrograms(device, True)
    read = device.async_read_weekly_program
    read.side_effect = ["rk1", "dhw", "zp", TimeoutError(), "rk1", "dhw", "zp"]
    asyncio.run(programs.async_refresh())
    now += 3600
    asyncio.run(programs.async_refresh())
    assert not programs.values and not programs.due
    now += 60
    asyncio.run(programs.async_refresh())
    assert tuple(programs.values) == device.weekly_program_keys
    assert programs._next_read == now + 3600


@pytest.mark.parametrize("applied", [True, False])
def test_unverified_week_is_locked_until_read_on_next_poll(editor, device, applied):
    programs = editor.coordinator.weekly_programs
    programs._next_read = float("inf")
    old = programs.values["zp"]
    programs.values["dhw"] = old
    other = type(editor)(editor.coordinator, "dhw")
    changed = SimpleNamespace(hours=0, days={"monday": []})
    write = device.async_write_weekly_program_day
    write.side_effect = [RuntimeError("unverified"), changed]
    with pytest.raises(ActionError):
        asyncio.run(editor.async_set_weekly_program_day("monday", [], ["06:00-07:15"]))
    assert not editor.available and editor.extra_state_attributes == {}
    assert programs.due and other.available
    with pytest.raises(ActionError):
        asyncio.run(editor.async_set_weekly_program_day("monday", [], ["06:00-07:15"]))
    write.assert_awaited_once()
    device.async_read_weekly_program.assert_not_awaited()

    asyncio.run(other.async_set_weekly_program_day("monday", [], ["06:00-07:15"]))
    assert other.native_value == 0
    device.async_read_weekly_program.side_effect = [
        object(),
        changed,
        changed if applied else old,
    ]
    asyncio.run(programs.async_refresh())
    assert editor.available
    assert editor.native_value == (0 if applied else 1.25)
    assert write.await_count == 2


def test_identity_change_clears_rejections_and_rejects_queued_edit(editor, device):
    programs = editor.coordinator.weekly_programs
    old = programs.values["zp"]
    device.async_read_weekly_program.return_value = old
    asyncio.run(programs.async_refresh())
    programs._rejected.add("dhw")

    @asynccontextmanager
    async def guard():
        device.info.system_code = 2.2
        assert not editor.available
        assert programs.due
        await programs.async_refresh()
        assert "dhw" in programs.values
        assert editor.available
        yield

    editor.coordinator.async_modbus_write_guard = guard
    with pytest.raises(ActionError):
        asyncio.run(editor.async_set_weekly_program_day("monday", [], ["06:00-07:15"]))
    device.async_write_weekly_program_day.assert_not_awaited()


def test_add_new_programs_once_when_keys_change(editor, device, sensor_class):
    module = ast.parse((COMPONENT / "sensor.py").read_text())
    function = next(
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == "_setup_weekly_sensors"
    )
    env = dict(TrovisWeeklyProgramSensor=sensor_class, callback=lambda fn: fn)
    exec("from __future__ import annotations\n" + ast.unparse(function), env)
    coordinator = editor.coordinator
    entry = coordinator.config_entry
    coordinator.async_add_listener = Mock()
    entry.async_on_unload = Mock()
    device.weekly_program_keys = ("rk1",)
    entities = []
    env["_setup_weekly_sensors"](entry, entities.extend)
    refresh = coordinator.async_add_listener.call_args.args[0]
    for keys in [("rk1", "dhw", "zp"), (), ("rk1", "dhw", "zp")]:
        device.weekly_program_keys = keys
        refresh()
    assert [entity._key for entity in entities] == ["rk1", "dhw", "zp"]
    entry.async_on_unload.assert_called_once_with(
        coordinator.async_add_listener.return_value
    )
