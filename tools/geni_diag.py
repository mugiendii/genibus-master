#!/usr/bin/env python3
"""GENIbus Diagnostics: plug in, and it finds the pumps and drives.

    python3 tools/geni_diag.py                  find the adapter and units by itself
    python3 tools/geni_diag.py --port /dev/ttyUSB0
    python3 tools/geni_diag.py --demo           simulated MP 204 + CUE (Linux/macOS)

Works with a plain USB-RS485 cable (this program is the GENIbus master) or the
FlowHub board (its firmware is the master). Read-only: it sends GET and INFO
requests only, never commands or settings. For MP 204 trip/stop/reset use
tools/geni_master.py with the FlowHub board.

Needs Python 3.8+, pyserial and tkinter.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", help="serial port (default: find it)")
    ap.add_argument("--demo", action="store_true", help="simulated units, no hardware")
    a = ap.parse_args()
    try:
        import serial  # noqa: F401
    except ImportError:
        sys.exit("pyserial is missing:  pip install pyserial")
    from genidiag.ui import App
    App(port=a.port, demo=a.demo).mainloop()


if __name__ == "__main__":
    main()
