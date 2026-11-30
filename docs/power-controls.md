# Opt-in power controls (Blackhole)

`tt-smi` can ask Blackhole firmware for two power limits. Both are **off by default**: without `--allow-power-changes` the command prints a dry-run plan built from sysfs and never opens the device.

| Command | Firmware message | Requirement | Restore |
|---|---|---|---|
| `--set-aiclk-max MHZ` | `TT_SMC_MSG_SET_ASIC_HOST_FMAX` (0x23), host-fmax arbiter | firmware publishes telemetry tag 70 `TAG_HOST_AICLK_LIMIT`; 800 MHz ≤ MHZ ≤ `AICLK_LIMIT_MAX` | `--set-aiclk-max default` |
| `--set-tdp-limit WATTS` | `TT_SMC_MSG_SET_TDP_LIMIT` (0x22) | firmware bundle ≥ 19.11.0 (same gate as tt-umd `set_tdp_limit`); 50 W ≤ WATTS ≤ 500 W, and not above the board's SPI-table maximum (firmware refuses; detected on read-back) | `--set-tdp-limit default` |

Both need an explicit `--dev N`. Both refuse while any other process holds `/dev/tenstorrent/N` open, unless you add `--force-while-in-use`, because a cap slows a running workload. Neither limit persists: a board reset or a reboot restores the firmware defaults.

```
$ tt-smi --set-aiclk-max 1000 --dev 0                 # dry run, sysfs only
$ tt-smi --set-aiclk-max 1000 --dev 0 --allow-power-changes
$ tt-smi --set-aiclk-max default --dev 0 --allow-power-changes
```

## What this does not do

- **Idle clock-down while a workload holds the card.** tt-kmd ORs the power flags of every open file descriptor. A serving process that opened the device in the busy state keeps AICLK at the busy floor (1350 MHz on Blackhole; idle is 800 MHz), whatever another process asks for. `SET_POWER_STATE` from a short-lived CLI also ends when that CLI closes its fd. So `tt-smi` does not offer a one-shot "power state" command. The workload itself (UMD/tt-metal) has to request the idle state between jobs.
- **Throttle reasons on older firmware.** `decode_aiclk_limits()` explains the clock from the AICLK arbiter tags 65–68 (busy floor, TDP, TDC, thermal, board power, GDDR thermal, di/dt, host fmax). Firmware bundle 18.10 does not publish these tags, nor tags 64 and 70.

## Test plan (run on a dedicated, idle card only)

This needs separate approval before it touches real hardware. Never run it on a card that is serving.

1. Preconditions: no process in `tt-smi --processes` for the target card; FW bundle and tag support recorded with `tt-smi -s`; baseline `tt-smi --query temp,power,aiclk --watch 1 --count 30` saved.
2. Dry run: `tt-smi --set-aiclk-max 1000 --dev N`. Expect a plan with message `0x23 [1000, 0]` and no blockers, and confirm with strace that `/dev/tenstorrent` was not opened.
3. Unsupported-firmware path (FW 18.x): the same command with `--allow-power-changes` must refuse with "TAG_HOST_AICLK_LIMIT" and send nothing.
4. Supported firmware: apply 1000 MHz. Expect `applied: true` and `TAG_HOST_AICLK_LIMIT == 1000`. Run a short busy workload and confirm AICLK ≤ 1000 MHz in `--watch`.
5. Restore with `--set-aiclk-max default`. Expect `TAG_HOST_AICLK_LIMIT == 0` and AICLK returning to 1350 under load.
6. Range guards: 500 and 1400 MHz must be refused before anything is sent.
7. TDP (FW ≥ 19.11 only): set 120 W and confirm the read-back. Set above the board maximum and confirm it is reported as refused. Restore the default.
8. In-use guard: with a workload holding the card open, a command without `--force-while-in-use` must refuse before opening the device.
9. Stop at once on any thermal warning, AER error (`tt-smi --health`), or heartbeat stall.
