# PC tools

| App | Talks through | Use it for |
|---|---|---|
| `geni_diag.py` | **USB-RS485 cable** or the FlowHub board | **Plug in and see**: finds the port, the units and their addresses by itself, recognises the product, live values with trends. Read-only. |
| `geni_master.py` | FlowHub board | Any GENIbus product: profiles, commands (MP 204 trip/stop/reset), outage logging |
| `geni_console.py` | FlowHub board | MP 204 console: raw log, command box, MP 204 panel |
| `bench_log.py` | FlowHub board | MP 204 bench test to spreadsheets (needs `print on`) |

They need `pyserial` and `tkinter`; both are in `~/.platformio/penv/bin/python`,
and in the system Python on this laptop. **Only one program can hold a port**:
close the VS Code serial monitor and the other apps first.

## geni_diag.py: GENIbus Diagnostics

```bash
python3 tools/geni_diag.py                    # finds everything by itself
python3 tools/geni_diag.py --port /dev/ttyUSB0
python3 tools/geni_diag.py --demo             # simulated MP 204 + CUE, no hardware
```

Wire a USB-RS485 cable to the unit's **A, B and Y** (Y = GND reference) and
start the app. It then:

1. **Finds the adapter.** Every USB serial port is tried: first as a FlowHub
   board (its JSON console at 115200), then as an RS-485 cable (GENIbus
   Connection Requests at 9600 8N1; GENIbus has no other speed or parity).
   Ports that are busy, silent or answer with damaged data are listed with
   the likely cause.
2. **Finds the units.** Connection Requests discover every unit and its
   address. *Deep scan* also asks each address 32..231 directly, for units
   that do not answer Connection Requests.
3. **Recognises the product** from family/type (class 2, IDs 148/149) and
   loads its profile from `profiles/`. The banner says what it matched;
   *Device type* overrides it.
4. **Unknown product?** It reads the unit's own scaling (INFO) for every
   class 2 ID and shows each value that has a physical unit (V, A, Hz, bar,
   ...), with multi-byte values joined. Names are unknown until they come from
   the product's GENIbus functional profile. *Save as draft profile* writes a
   JSON to start from.

Tabs:

| Tab | Shows |
|---|---|
| Live | values grouped by kind, with trend lines; MP 204 status bits one per row; red banner when the unit trips (with the alarm) |
| Registers | every item: raw bytes, INFO scaling, value; read any class/ID by hand |
| Log | units found, status/alarm changes, unit stopped answering (power failure or cable) and back |
| Diagnostics | requests, good replies, no reply, CRC/truncated errors with wiring hints, poll cycle time, raw telegrams |

*Record CSV* writes `logs/diag_addr<N>_<date-time>.csv`.

**Read-only.** It sends GET and INFO requests only: no commands, no
settings. To trip, stop or reset an MP 204 use `geni_master.py` with the
FlowHub board.

With the FlowHub board, the app switches the board's own polling off while
connected (`poll off`), and back on with automatic targeting when it
disconnects (`poll on`, `target 0`).

Code: `genidiag/protocol.py` (port of `lib/genibus`), `links.py` (RS-485
cable and FlowHub), `detect.py`, `engine.py` (bus thread), `ui.py`,
`sim.py` (simulated units). Tests, against the spec vectors and the
simulator: `python3 -m unittest discover -s tools/tests -v`.

**One-file app** for a PC without Python (build on that OS):

```bash
pip install pyinstaller pyserial
pyinstaller --onefile --windowed --name GENIbusDiagnostics \
  --add-data "tools/profiles:profiles" tools/geni_diag.py
```

(On Windows use `tools\profiles;profiles`.) **The simulator needs Linux or
macOS.**

## geni_master.py: master console

```bash
python3 tools/geni_master.py [port]
```

1. **Connect** (automatic). The board's own polling is switched off so the app
   decides what goes on the bus; it is switched back on when the app
   disconnects (MP 204 profile only).
2. **Scan bus.** Each unit is listed with address, family and type, and a
   profile from `profiles/` is suggested.
3. **Device family / profile.** Confirm or override. A profile that does not
   match the unit's family/type asks first.
4. **Use this unit.** Scaling is read from the unit (INFO); the profile's items
   are polled every 2 s, status fields decoded, changes logged.
5. **Commands** come from the profile and ask before acting.

Read-only tools: Identify (family/type), Probe IDs (class 2 or 4), Bus counters.

Products: [`profiles/`](profiles/README.md). Today: `mp204.json` (complete),
`cue202_draft.json` (read-only, names unknown), `_generic.json` (anything else).

### Logging

Each "Use this unit" starts `logs/<date-time>_unit<addr>/` (not in git),
written row by row so nothing is lost if the app or PC stops. The app must be
running to log.

- `readings.csv`: every good poll, scaled values, second row = units.
- `events.csv`:

| Event | When |
|---|---|
| FIRST READING | first good poll, with a snapshot |
| CHANGE | a watched item changed (mode, relays, alarm, warnings) |
| ALERT / ALERT CLEARED | the profile's alert condition (MP 204: tripped) |
| PHASE VOLTAGE LOW / ALL PHASES LOW / PHASE VOLTAGES NORMAL | a phase below 85 % of the highest or below 50 V |
| LINK DOWN | 2 polls in a row unanswered; includes the last readings |
| LINK UP | answering again: outage length, and "WITHOUT POWER for about N min" or "STAYED POWERED" from the unit's power-on counter |
| STATUS AFTER RECOVERY | the profile's status command after LINK UP (MP 204: alarm log) |
| COMMAND | a command sent from the app |

Phase checks and the power verdict need `phases` and `power_on_counter` in the
profile (MP 204 has both; the CUE draft has neither). Pop-ups never block
polling, so an unattended outage is still logged.

## geni_console.py: MP 204 console

```bash
python3 tools/geni_console.py [port]
```

Colour-coded log, command box (Up/Down = history), buttons for the read-only
commands, TRIP / STOP / RESET with confirmation, and an MP 204 panel (mode,
alarm text, relays, readings) refreshed every 5 s without filling the log.
Shows the firmware's `event` lines and pops up when the MP 204 trips. Uses the
firmware's own polling, so it is MP 204 only.

## bench_log.py: bench test to spreadsheets

```bash
python3 tools/bench_log.py [port]
```

Send `print on` first (one line per poll). Takes the same commands as the
console. Writes `logs/<date-time>/readings.csv` (one row per poll),
`events.csv` (mode, relay, alarm and warning changes, lost bus, commands) and
`raw.txt`. A change that reverses between two polls is not seen; check the
alarm log with `mp204`.
