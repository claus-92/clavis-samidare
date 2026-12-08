# Configuration and operation

Create a board with at least `board_id`, `name`, and `host`. The plugin also
accepts:

| Field | Default | Meaning |
|---|---:|---|
| `port_base` | `15` | Base fakernet UDP port |
| `reliable` | `false` | Enable fakernet reliable-channel setup |
| `reliable_channel` | `0` | Reliable channel offset |
| `timeout` | `0.1` | UDP timeout in seconds |
| `power_settle_time` | `2.2` | Delay after enabling power |
| `reset_settle_time` | `0.01` | Delay after SAMPA reset |

The current driver implements global start-source, event-source, threshold,
polarity, gain, sample-count, pretrigger, and clock-source controls.
`start_source` accepts `local`, `gpio0`, or `mikumari`; `event_source` accepts
`gpio1`, `mikumari`, `self`, or `1khz`. `mikumari` selects the LACCP pulse
distributed over the Mikumari link. `clock_source` accepts
`internal`, `gpio`, or `mikumari`. Groups `0`–`3` select SAMPA chips and expose
`self_trigger_mask` on supporting firmware. No channel parameters are exposed.

## Self-trigger channel mask

Each chip has a full 32-bit `self_trigger_mask`, defaulting in firmware to
`0xffffffff`. Bit `c` enables physical channel `c`; the rightmost bit is channel
0. A zero mask disables that chip as a self-trigger source without removing any
of its data from events. The common threshold still uses strict `sample > threshold`.

```bash
# Disable self-triggering from SAMPA 2.
clavis boards set-group sam-1 2 self_trigger_mask=0
# Enable only physical channels 0-3 on SAMPA 2 (equivalent forms).
clavis boards set-group sam-1 2 self_trigger_mask=0x0000000F
clavis boards set-group sam-1 2 self_trigger_mask=0b00001111
clavis boards set-group sam-1 2 self_trigger_mask=15
# Enable every channel on SAMPA 2.
clavis boards set-group sam-1 2 self_trigger_mask=0xFFFFFFFF
```

Hex/binary input requires the updated CLAVIS core and is also accepted by its
TUI integer editor. REST/JSON configuration uses integer numbers in decimal,
not strings like `"0xFFFFFFFF"`. For example, exported/imported parameters use
`"groups": {"2": {"self_trigger_mask": 4294967295}}`.

Each command replaces one complete chip mask; there is no per-channel setter
or read-modify-write operation. Writes are allowed during acquisition, with no
guarantee of simultaneous application across bits/chips. Transitional extra or
missed triggers during updates are acceptable; let settings settle before
measurement. External/periodic triggers and event payloads are unaffected.

Status reads all four masks into `group_options` from hardware when
`self_trigger_mask_available` is true. Unsupported firmware leaves groups empty
and rejects mask writes while retaining existing controls. The plugin does not
write masks on connect, power-on or arm; status/config export reflect readback
rather than implicit defaults. Configuration import explicitly writes saved
group masks.

The normal sequence is connect, select sources and clock while disarmed, power
on, arm acquisition, then start it if `start_source` is `local`. With `gpio0` or
`mikumari` selected, arming waits for the selected external pulse instead; a
Fakernet start request is rejected for those sources. Stop disarms acquisition.
Refresh status until receiver-ready after arming and confirm run-active after
starting, then power off and disconnect. Power-on performs the required power
settle and reset sequence, starts calibration, and returns without waiting for
calibration to finish. Changing the clock source while powered is rejected
because switching a live application clock can reset or stall calibration.
Power-on and acquisition operations write hardware registers; use only on a
trusted network with the intended board and firmware.

While connected, each status request reads the PON control, source selections,
run status, calibration status, and calibration diagnostic registers. Power, acquisition,
and control values therefore reflect the board rather than only the driver's
previous writes. Disconnect closes only the control channel: it does not stop
acquisition or power off the board. The last complete observation remains
available with `status_fresh=false` until a successful reconnect and refresh.
The CLI `boards status` command performs a manual refresh; the TUI refreshes
automatically every two seconds. The controller reports receiver readiness only
after arm, so CLAVIS must arm before checking that status.
