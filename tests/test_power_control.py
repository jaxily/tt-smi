# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""Hardware-free tests for opt-in power controls (fake device, nothing is sent)."""

import importlib.util
import sys
from pathlib import Path

import pytest

_PKG = Path(__file__).resolve().parents[1] / "tt_smi"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _PKG / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sysfs_telemetry = _load("sysfs_telemetry")
pc = _load("power_control")


class FakeReader:
    def __init__(self, tags):
        self.tags = tags

    def is_entry_available(self, t):
        return t in self.tags

    def read_entry(self, t):
        return self.tags[t]


class FakeDevice:
    """Mimics the firmware: applies host fmax / TDP to telemetry when asked."""

    def __init__(self, tags, accept=True):
        self.reader = FakeReader(dict(tags))
        self.sent = []
        self.accept = accept

    def get_arc_telemetry_reader(self):
        return self.reader

    def arc_msg(self, code, wait, args, timeout):
        self.sent.append((code, list(args)))
        if self.accept:
            if (
                code == pc.MSG_SET_ASIC_HOST_FMAX
                and pc.TAG_HOST_AICLK_LIMIT in self.reader.tags
            ):
                self.reader.tags[pc.TAG_HOST_AICLK_LIMIT] = 0 if args[1] else args[0]
            if code == pc.MSG_SET_TDP_LIMIT and not args[1]:
                self.reader.tags[pc.TAG_TDP_LIMIT_MAX] = args[0]
        return (0, 0, 0)


NEW_FW = {
    pc.TAG_AICLK: 1350,
    pc.TAG_AICLK_LIMIT_MAX: 1350,
    pc.TAG_HOST_AICLK_LIMIT: 0,
    pc.TAG_TDP_LIMIT_MAX: 150,
}
OLD_FW = {
    pc.TAG_AICLK: 0x546,
    pc.TAG_AICLK_LIMIT_MAX: 1350,
}  # bundle 18.10: no tags 64-70


def _snap(fw="19.11.0.0", board="p150a", procs=None):
    return {
        "device_info": [
            {
                "board_info": {
                    "dev_id": 0,
                    "bus_id": "0000:01:00.0",
                    "board_type": board,
                    "fw_bundle_version": fw,
                },
                "telemetry": {"aiclk": 1350, "power": 83.0},
                "processes": procs if procs is not None else [],
            }
        ]
    }


def test_build_request_layout_matches_firmware_struct():
    assert pc.build_request("aiclk_max", 1000) == (0x23, [1000, 0])
    assert pc.build_request("aiclk_max", None) == (0x23, [0, 1])
    assert pc.build_request("tdp_limit", 120) == (0x22, [120, 0])
    assert pc.build_request("tdp_limit", None) == (0x22, [0, 1])


def test_parse_value():
    assert pc.parse_value("default") is None
    assert pc.parse_value("1000") == 1000
    for bad in ("-5", "0", "fast"):
        with pytest.raises(pc.PowerControlError):
            pc.parse_value(bad)


def test_plan_blocks_tdp_on_old_firmware_and_never_needs_device():
    p = pc.plan("tdp_limit", 120, 0, _snap(fw="18.10.0.0", procs=[2657475]))
    assert any("19.11.0" in b for b in p["blockers"])
    assert p["processes_holding_device"] == [2657475]
    assert "force-while-in-use" in p["warnings"][0]
    assert p["message"] == {"code": "0x22", "args": [120, 0]}


def test_plan_range_and_board_checks():
    assert pc.plan("aiclk_max", 500, 0, _snap())["blockers"]
    assert pc.plan("tdp_limit", 900, 0, _snap())["blockers"]
    assert pc.plan("aiclk_max", 1000, 0, _snap(board="n300"))["blockers"]
    assert pc.plan("aiclk_max", 1000, 0, _snap())["blockers"] == []
    with pytest.raises(pc.PowerControlError):
        pc.plan("aiclk_max", 1000, 3, _snap())


def test_execute_refuses_when_device_in_use_without_force():
    opened = []
    with pytest.raises(pc.PowerControlError, match="refusing"):
        pc.execute("aiclk_max", 1000, 0, lambda d: opened.append(d), holders=[123])
    assert opened == []  # never even opened


def test_execute_aiclk_cap_and_restore():
    dev = FakeDevice(NEW_FW)
    r = pc.execute("aiclk_max", 1000, 0, lambda d: dev, holders=[])
    assert r["applied"] is True and r["after"]["host_aiclk_limit"] == 1000
    r = pc.execute("aiclk_max", None, 0, lambda d: dev, holders=[])
    assert r["applied"] is True and r["after"]["host_aiclk_limit"] == 0
    assert dev.sent == [(0x23, [1000, 0]), (0x23, [0, 1])]


def test_execute_aiclk_unsupported_firmware_sends_nothing():
    dev = FakeDevice(OLD_FW)
    with pytest.raises(pc.PowerControlError, match="TAG_HOST_AICLK_LIMIT"):
        pc.execute("aiclk_max", 1000, 0, lambda d: dev, holders=[])
    assert dev.sent == []


def test_execute_aiclk_above_fmax_sends_nothing():
    dev = FakeDevice(NEW_FW)
    with pytest.raises(pc.PowerControlError, match="above AICLK_LIMIT_MAX"):
        pc.execute("aiclk_max", 1400, 0, lambda d: dev, holders=[])
    assert dev.sent == []


def test_execute_detects_firmware_refusal():
    dev = FakeDevice(NEW_FW, accept=False)
    with pytest.raises(pc.PowerControlError, match="did not apply"):
        pc.execute("tdp_limit", 120, 0, lambda d: dev, holders=[])


def test_decode_old_firmware_explains_busy_clock():
    d = pc.decode_aiclk_limits(OLD_FW)
    assert d["aiclk_mhz"] == 1350 and d["arbiter_telemetry_available"] is False
    assert any("busy power state" in r for r in d["reasons"])


def test_decode_new_firmware_arbiters():
    tags = {
        pc.TAG_AICLK: 1100,
        pc.TAG_AICLK_LIMIT_MAX: 1350,
        pc.TAG_AICLK_ARB_MIN: (1 << 16) | 1350,  # busy floor
        pc.TAG_AICLK_ARB_MAX: (1 << 16) | 1100,  # TDP cap
        pc.TAG_ENABLED_MIN_ARB: 0b11,
        pc.TAG_ENABLED_MAX_ARB: (1 << 0) | (1 << 1) | (1 << 4) | (1 << 12),
        pc.TAG_HOST_AICLK_LIMIT: 0,
    }
    d = pc.decode_aiclk_limits(tags)
    assert d["effective_max"] == {"mhz": 1100, "arbiter": "tdp"}
    assert d["effective_min"] == {"mhz": 1350, "arbiter": "busy"}
    assert d["enabled_max_arbiters"] == ["fmax", "tdp", "thermal", "unknown_12"]
    assert d["host_aiclk_limit_mhz"] is None
    assert any("capped by tdp" in r for r in d["reasons"])
