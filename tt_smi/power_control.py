# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""
Opt-in Blackhole power controls and AICLK limit decoding.

Commands (all refuse to run without ``--allow-power-changes``)::

    tt-smi --set-aiclk-max 1000 --dev 0 --allow-power-changes
    tt-smi --set-aiclk-max default --dev 0 --allow-power-changes
    tt-smi --set-tdp-limit 120 --dev 0 --allow-power-changes
    tt-smi --set-tdp-limit default --dev 0 --allow-power-changes

Without ``--allow-power-changes`` the command only prints a dry-run plan built
from sysfs (no device open). With it, tt-smi opens the one target device,
checks firmware capability from telemetry, sends a single firmware message
(TT_SMC_MSG_SET_ASIC_HOST_FMAX = 0x23 or TT_SMC_MSG_SET_TDP_LIMIT = 0x22) and
reads the result back from telemetry.

Safety rails:

* Blackhole only.
* Refuses while another process holds the device open, unless
  ``--force-while-in-use`` is also given (a cap slows a running workload).
* Range checks before anything is sent: AICLK cap within
  [800 MHz, AICLK_LIMIT_MAX]; TDP within [50 W, 500 W] (firmware may refuse
  values above the board's own maximum, which is detected on read-back).
* TDP limit needs firmware bundle >= 19.11.0 (same gate as tt-umd's
  ``set_tdp_limit``). Host AICLK cap needs firmware that publishes
  telemetry tag 70 (TAG_HOST_AICLK_LIMIT).
* ``default`` restores the firmware default (the restore bit in the message).
  Limits are not persistent: a board reset or reboot also restores defaults.

``decode_aiclk_limits`` turns the raw AICLK arbiter telemetry tags (65-70)
into the reason the clock sits where it does (busy floor, TDP, thermal ...).
Those tags are absent on older firmware (e.g. bundle 18.10), in which case it
reports only AICLK vs. AICLK_LIMIT_MAX.
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from tt_smi import sysfs_telemetry
except ImportError:  # loaded by path (tests)
    import sysfs_telemetry  # type: ignore

# Blackhole firmware message codes (tt-zephyr-platforms include/tenstorrent/smc_msg.h)
MSG_SET_TDP_LIMIT = 0x22
MSG_SET_ASIC_HOST_FMAX = 0x23

# Blackhole telemetry tags (tt-zephyr-platforms lib/tenstorrent/fw_common/telemetry.h)
TAG_AICLK = 14
TAG_AICLK_LIMIT_MAX = 63
TAG_TDP_LIMIT_MAX = 64
TAG_AICLK_ARB_MIN = 65
TAG_AICLK_ARB_MAX = 66
TAG_ENABLED_MIN_ARB = 67
TAG_ENABLED_MAX_ARB = 68
TAG_HOST_AICLK_LIMIT = 70

# Index order is fixed by firmware (aiclk_ppm.h); newer firmware may append.
MAX_ARBITERS = [
    "fmax",
    "tdp",
    "fast_tdc",
    "tdc",
    "thermal",
    "board_power",
    "voltage",
    "gddr_thermal",
    "doppler_slow",
    "doppler_critical",
    "host_fmax",
]
MIN_ARBITERS = ["fmin", "busy"]

BH_AICLK_IDLE_MHZ = 800  # tt-umd blackhole::AICLK_IDLE_VAL
BH_AICLK_BUSY_MHZ = 1350  # tt-umd blackhole::AICLK_BUSY_VAL
AICLK_CAP_MIN_MHZ = 800
TDP_MIN_W, TDP_MAX_W = 50, 500
TDP_MIN_FW = (19, 11, 0)


class PowerControlError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# decoding (pure)
# --------------------------------------------------------------------------


def _arb_name(table: List[str], idx: int) -> str:
    return table[idx] if 0 <= idx < len(table) else f"unknown_{idx}"


def _bits(mask: int, table: List[str]) -> List[str]:
    return [_arb_name(table, i) for i in range(32) if mask >> i & 1]


def decode_aiclk_limits(tags: Dict[int, Optional[int]]) -> Dict[str, Any]:
    """
    Explain the current AICLK from raw telemetry values keyed by tag number.

    Missing tags (None or absent) are reported as unavailable rather than guessed.
    """
    aiclk_raw = tags.get(TAG_AICLK)
    aiclk = aiclk_raw & 0xFFFF if aiclk_raw is not None else None
    fmax = tags.get(TAG_AICLK_LIMIT_MAX)
    out: Dict[str, Any] = {"aiclk_mhz": aiclk, "aiclk_limit_max_mhz": fmax}

    arb_min, arb_max = tags.get(TAG_AICLK_ARB_MIN), tags.get(TAG_AICLK_ARB_MAX)
    en_min, en_max = tags.get(TAG_ENABLED_MIN_ARB), tags.get(TAG_ENABLED_MAX_ARB)
    host = tags.get(TAG_HOST_AICLK_LIMIT)
    out["arbiter_telemetry_available"] = None not in (arb_min, arb_max)
    if arb_min is not None:
        out["effective_min"] = {
            "mhz": arb_min & 0xFFFF,
            "arbiter": _arb_name(MIN_ARBITERS, arb_min >> 16),
        }
    if arb_max is not None:
        out["effective_max"] = {
            "mhz": arb_max & 0xFFFF,
            "arbiter": _arb_name(MAX_ARBITERS, arb_max >> 16),
        }
    if en_min is not None:
        out["enabled_min_arbiters"] = _bits(en_min, MIN_ARBITERS)
    if en_max is not None:
        out["enabled_max_arbiters"] = _bits(en_max, MAX_ARBITERS)
    if host is not None:
        out["host_aiclk_limit_mhz"] = host or None

    reasons = []
    if out["arbiter_telemetry_available"]:
        emax = out["effective_max"]
        emin = out["effective_min"]
        if (
            emax["arbiter"] not in ("fmax",)
            and aiclk is not None
            and aiclk <= emax["mhz"]
        ):
            reasons.append(f"capped by {emax['arbiter']} at {emax['mhz']} MHz")
        if emin["arbiter"] == "busy" and aiclk is not None and aiclk >= emin["mhz"]:
            reasons.append(
                f"held at the busy floor ({emin['mhz']} MHz): a process has the device in the busy power state"
            )
    else:
        reasons.append(
            "firmware does not publish AICLK arbiter telemetry (tags 65-68); upgrade firmware for throttle reasons"
        )
        if aiclk is not None and fmax is not None and aiclk >= fmax:
            reasons.append(
                f"AICLK {aiclk} MHz equals AICLK_LIMIT_MAX: running at full clock, consistent with the busy power state "
                f"(Blackhole idle AICLK is {BH_AICLK_IDLE_MHZ} MHz)"
            )
    out["reasons"] = reasons
    return out


def parse_fw_version(text: Optional[str]) -> Optional[Tuple[int, int, int]]:
    if not text:
        return None
    try:
        parts = [int(p) for p in text.split(".")[:3]]
    except ValueError:
        return None
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)  # type: ignore[return-value]


def parse_value(value: str) -> Optional[int]:
    """'default' -> None (restore), otherwise a positive integer."""
    if value.strip().lower() in ("default", "restore", "reset"):
        return None
    try:
        v = int(value, 0)
    except ValueError:
        raise PowerControlError(f"expected an integer or 'default', got '{value}'")
    if v <= 0:
        raise PowerControlError("value must be positive")
    return v


def build_request(kind: str, value: Optional[int]) -> Tuple[int, List[int]]:
    """(message code, args) for tt_umd TTDevice.arc_msg; args are words 1..n."""
    restore = 1 if value is None else 0
    if kind == "aiclk_max":
        return MSG_SET_ASIC_HOST_FMAX, [value or 0, restore]
    if kind == "tdp_limit":
        return MSG_SET_TDP_LIMIT, [value or 0, restore]
    raise ValueError(kind)


# --------------------------------------------------------------------------
# planning (sysfs only) and execution (device)
# --------------------------------------------------------------------------


def plan(
    kind: str, value: Optional[int], dev_id: int, snap: Dict[str, Any]
) -> Dict[str, Any]:
    """Dry-run plan from a sysfs snapshot. Never opens the device."""
    devs = {d["board_info"].get("dev_id"): d for d in snap.get("device_info") or []}
    if dev_id not in devs:
        raise PowerControlError(f"device {dev_id} not found in sysfs")
    dev = devs[dev_id]
    info, tel = dev.get("board_info") or {}, dev.get("telemetry") or {}
    board = (info.get("board_type") or "").lower()
    fw = parse_fw_version(info.get("fw_bundle_version"))
    blockers: List[str] = []
    if not board.startswith("p"):  # p100/p150/p300 are Blackhole
        blockers.append(f"not a Blackhole board ({info.get('board_type')})")
    if kind == "aiclk_max" and value is not None:
        if value < AICLK_CAP_MIN_MHZ:
            blockers.append(f"AICLK cap below {AICLK_CAP_MIN_MHZ} MHz")
    if kind == "tdp_limit":
        if fw is not None and fw < TDP_MIN_FW:
            blockers.append(
                f"TDP limit needs firmware >= {'.'.join(map(str, TDP_MIN_FW))}, device has {info.get('fw_bundle_version')}"
            )
        if value is not None and not TDP_MIN_W <= value <= TDP_MAX_W:
            blockers.append(f"TDP limit outside [{TDP_MIN_W}, {TDP_MAX_W}] W")
    warnings: List[str] = []
    if dev.get("processes"):
        warnings.append(
            f"device is open by PIDs {dev['processes']}: execution will refuse unless "
            "--force-while-in-use is given"
        )
    code, args = build_request(kind, value)
    return {
        "device": dev_id,
        "bus_id": info.get("bus_id"),
        "board_type": info.get("board_type"),
        "fw_bundle_version": info.get("fw_bundle_version"),
        "current": {"aiclk_mhz": tel.get("aiclk"), "power_w": tel.get("power")},
        "action": kind,
        "value": "default" if value is None else value,
        "message": {"code": hex(code), "args": args},
        "processes_holding_device": dev.get("processes"),
        "blockers": blockers,
        "warnings": warnings,
    }


def execute(
    kind: str,
    value: Optional[int],
    dev_id: int,
    open_device: Callable[[int], Any],
    holders: Optional[List[int]],
    force_while_in_use: bool = False,
) -> Dict[str, Any]:
    """
    Apply one change. ``open_device(dev_id)`` must return an object with
    ``arc_msg(code, wait_for_done, args, timeout_ms)`` and
    ``get_arc_telemetry_reader()`` (tt_umd.TTDevice).
    """
    if holders and not force_while_in_use:
        raise PowerControlError(
            f"device {dev_id} is open by PIDs {holders}; refusing to change power limits under a "
            "running workload (add --force-while-in-use to override)"
        )
    dev = open_device(dev_id)
    reader = dev.get_arc_telemetry_reader()

    def tag(t: int) -> Optional[int]:
        return reader.read_entry(t) if reader.is_entry_available(t) else None

    if kind == "aiclk_max":
        if not reader.is_entry_available(TAG_HOST_AICLK_LIMIT):
            raise PowerControlError(
                "firmware does not publish TAG_HOST_AICLK_LIMIT (70); host AICLK cap unsupported, nothing sent"
            )
        fmax = tag(TAG_AICLK_LIMIT_MAX)
        if value is not None and fmax is not None and value > fmax:
            raise PowerControlError(
                f"AICLK cap {value} MHz above AICLK_LIMIT_MAX {fmax} MHz, nothing sent"
            )
    before = {
        "host_aiclk_limit": tag(TAG_HOST_AICLK_LIMIT),
        "tdp_limit_max": tag(TAG_TDP_LIMIT_MAX),
        "aiclk": tag(TAG_AICLK),
    }
    code, args = build_request(kind, value)
    exit_code, r0, r1 = dev.arc_msg(code, True, args, 1000)
    after = {
        "host_aiclk_limit": tag(TAG_HOST_AICLK_LIMIT),
        "tdp_limit_max": tag(TAG_TDP_LIMIT_MAX),
        "aiclk": tag(TAG_AICLK),
    }
    applied = None
    if kind == "aiclk_max":
        applied = after["host_aiclk_limit"] == (value or 0)
    elif (
        kind == "tdp_limit" and value is not None and after["tdp_limit_max"] is not None
    ):
        applied = after["tdp_limit_max"] == value
    result = {
        "device": dev_id,
        "message": {"code": hex(code), "args": args},
        "exit_code": exit_code,
        "before": before,
        "after": after,
        "applied": applied,
    }
    if exit_code != 0 or applied is False:
        raise PowerControlError(f"firmware did not apply the change: {result}")
    return result


def _umd_open(dev_id: int):  # pragma: no cover - needs hardware
    from tt_umd import TTDevice

    dev = TTDevice.create(dev_id)
    dev.init_tt_device()
    return dev


def main(args) -> int:  # pragma: no cover - thin CLI wrapper
    import json

    kind = "aiclk_max" if args.set_aiclk_max is not None else "tdp_limit"
    raw = args.set_aiclk_max if kind == "aiclk_max" else args.set_tdp_limit
    try:
        value = parse_value(raw)
        p = plan(kind, value, args.dev, sysfs_telemetry.snapshot())
        if not args.allow_power_changes:
            print(json.dumps({"dry_run": True, **p}, indent=4))
            print(
                "Dry run only: nothing was sent. Re-run with --allow-power-changes to apply.",
                file=sys.stderr,
            )
            return 0
        if p["blockers"]:
            raise PowerControlError("; ".join(p["blockers"]))
        result = execute(
            kind,
            value,
            args.dev,
            _umd_open,
            p["processes_holding_device"],
            args.force_while_in_use,
        )
        print(json.dumps(result, indent=4))
        return 0
    except PowerControlError as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 1
