"""Resolve per-controller timing options in seconds."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from math import isfinite
from typing import Any, Final

from trovis_modbus import (
    DEFAULT_MODBUS_CONNECT_DELAY,
    DEFAULT_MODBUS_MESSAGE_SPACING,
    DEFAULT_MODBUS_TIMEOUT,
)

from .const import (
    CONF_MODBUS_CONNECT_DELAY,
    CONF_MODBUS_MESSAGE_SPACING,
    CONF_MODBUS_TIMEOUT,
    CONF_SCAN_INTERVAL,
    SCAN_INTERVAL,
)

DEFAULT_TIMING_OPTIONS: Final = {
    CONF_SCAN_INTERVAL: SCAN_INTERVAL.total_seconds(),
    CONF_MODBUS_TIMEOUT: DEFAULT_MODBUS_TIMEOUT,
    CONF_MODBUS_CONNECT_DELAY: DEFAULT_MODBUS_CONNECT_DELAY,
    CONF_MODBUS_MESSAGE_SPACING: DEFAULT_MODBUS_MESSAGE_SPACING,
}


def _seconds(options: Mapping[str, Any], key: str, minimum: float) -> float:
    """Return a finite duration, preserving an explicit zero where allowed."""
    value = float(options.get(key, DEFAULT_TIMING_OPTIONS[key]))
    if not isfinite(value) or value < minimum:
        raise ValueError(f"{key} must be a finite number >= {minimum}")
    return value


def polling_interval(options: Mapping[str, Any]) -> timedelta:
    """Return the Home Assistant polling interval, independent of Modbus."""
    return timedelta(seconds=_seconds(options, CONF_SCAN_INTERVAL, 1))


def modbus_timing(options: Mapping[str, Any]) -> dict[str, float]:
    """Return the library timing keyword arguments, using its defaults."""
    return {
        "timeout": _seconds(options, CONF_MODBUS_TIMEOUT, 0.001),
        "connect_delay": _seconds(options, CONF_MODBUS_CONNECT_DELAY, 0),
        "message_spacing": _seconds(options, CONF_MODBUS_MESSAGE_SPACING, 0),
    }
