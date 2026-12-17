"""Exercise the operating-mode select without a running Home Assistant."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

SELECT = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "samson_trovis_557x"
    / "select.py"
)


@pytest.fixture
def current_option():
    """Compile the real getter with lightweight Library/HA entity doubles."""
    tree = ast.parse(SELECT.read_text(encoding="utf-8"))
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TrovisSelect"
    )
    getter = next(
        node
        for node in cls.body
        if isinstance(node, ast.FunctionDef) and node.name == "current_option"
    )
    getter.decorator_list = []
    namespace = {}
    code = ast.Module(body=[getter], type_ignores=[])
    exec(compile(code, str(SELECT), "exec"), namespace)
    return namespace["current_option"]


@pytest.mark.parametrize(
    ("ownership", "effective", "expected"),
    [
        (True, None, "automatic"),
        (True, 4, "automatic"),
        (False, 2, "standby"),
        (False, 4, "day"),
        (False, 5, "night"),
        (False, 1, None),  # technical GLT AUTOMATIC is not AUTARK
        (False, None, None),
        (None, 4, None),
    ],
)
def test_operating_mode_select_uses_library_effective_state(
    current_option, ownership, effective, expected
):
    """The UI uses the Library result, even if the raw active_mode HR is absent."""
    entity = SimpleNamespace(
        entity_description=SimpleNamespace(field="mode"),
        _subsystem=SimpleNamespace(
            mode_control_autonomous=ownership, effective_operating_mode=effective
        ),
        _option_by_key={"automatic": SimpleNamespace(value=1)},
        _key_by_value={1: "automatic", 2: "standby", 4: "day", 5: "night"},
    )
    assert current_option(entity) == expected
