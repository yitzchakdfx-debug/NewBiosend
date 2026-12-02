"""Toolbar indicator: is there communication with the electronic load?"""

from __future__ import annotations

import re
import socket
import struct
import subprocess
import sys
import threading
from datetime import datetime

from PySide6.QtCore import QObject, Signal

from drivers.link_recovery import kick_stale_session
from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

from ui.widgets.fit_labels import ElidedLabel

#: Text shown for each state. Colours live in the .qss (`[state="..."]`).
_TEXT = {
    "ok": "Load connected",
    "reconnecting": "Load reconnecting...",
    "down": "No connection to load",
    # Ping answers but the control port does not: seen after a LAN cable was
    # pulled mid-run (2026-10-29); only a power cycle of the 3300G cleared it.
    "port": "Load not answering - switch the 3300G off and on",
    "unknown": "Load: not checked",
    "sim": "Simulator",
}

#: The MES-folder indicator next to it reuses the same states and colours.
MES_TEXT = {
    "ok": "MES: Available",
    "down": "MES: Unavailable",
    "reconnecting": "MES: transfer service stopped",
    # PowerSupply_ATE_XmlTransfer.exe not in the installation folder: it cannot be
    # started, so nothing is sent until the software is reinstalled.
    "missing": "MES: transfer service missing - reinstall",
    "unknown": "MES: checking...",
}


#: USB vendor id of Prolific, the USB-to-serial chip of the 3300G's USB port
#: (PL2303TA / PL2303GC). Windows lists it with every COM port, so the load can
#: be found without opening any port.
PROLIFIC_VID = 0x067B


def find_usb_load_port() -> str:
    """The COM port of a Prolific USB-serial device (the 3300G's USB), or "".

    Lists the ports only - never opens one, so it cannot take the port from a
    run or from the channel scan. Used when no load address is set (the run
    then auto-discovers the load).
    """
    try:
        from serial.tools import list_ports

        for port in list_ports.comports():
            if port.vid == PROLIFIC_VID:
                return str(port.device)
    except Exception:
        pass
    return ""


def serial_load_state(port: str, timeout_s: float = 0.6) -> tuple[str, str]:
    """Does the load on COM `port` answer? ("ok" | "down", reason for the tooltip).

    The Prolific chip is powered by the USB cable, so the COM port stays in
    Windows' list when the 3300G is switched off (station, 1-Dec-2026): being
    listed is not enough. The port is opened for a moment, `*IDN?` is asked and
    the front panel handed back (`PRODIGIT_SERIAL_RELEASE_CMD`, as at the end
    of every run), then it is closed. A port that another program holds - our
    own run or the channel scan - is in use, so the load is there ("ok").
    """
    try:
        import serial

        from config import (
            PRODIGIT_QUERY_ID,
            PRODIGIT_SERIAL_BAUD,
            PRODIGIT_SERIAL_FLOW,
            PRODIGIT_SERIAL_RELEASE_CMD,
            PRODIGIT_VISA_WRITE_TERM,
        )
    except Exception as exc:  # pragma: no cover - packaging problem
        return "down", f"cannot check {port}: {exc}"
    flow = PRODIGIT_SERIAL_FLOW.strip().lower()
    try:
        baud = int(float(PRODIGIT_SERIAL_BAUD or 115200))
    except ValueError:
        baud = 115200
    try:
        link = serial.Serial(
            port, baudrate=baud, bytesize=8, parity="N", stopbits=1,
            rtscts=flow == "rtscts", xonxoff=flow == "xonxoff",
            timeout=timeout_s, write_timeout=timeout_s,
        )
    except Exception as exc:
        text = str(exc).lower()
        if "denied" in text or "permission" in text or "in use" in text:
            return "ok", f"{port} is in use (a run or the channel scan)"
        return "down", f"{port} cannot be opened: {exc}"
    term = PRODIGIT_VISA_WRITE_TERM or "\r\n"
    try:
        link.reset_input_buffer()
        link.write((PRODIGIT_QUERY_ID + term).encode("ascii", "replace"))
        answer = link.readline().decode("ascii", "replace").strip()
        release = PRODIGIT_SERIAL_RELEASE_CMD.strip()
        if release:
            try:
                link.write((release + term).encode("ascii", "replace"))
            except Exception:
                pass
    except Exception as exc:
        # A switched-off 3300G does not raise CTS, so with hardware flow
        # control the write itself times out (station, 1-Dec-2026).
        answer = ""
        why = f"no answer on {port} - is the load switched on? ({exc})"
    else:
        why = f"no answer on {port} - is the load switched on?"
    finally:
        try:
            link.close()
        except Exception:
            pass
    if answer:
        return "ok", f"USB load on {port} answers"
    return "down", why


def host_from_visa(resource: str) -> str:
    """IP/host of a `TCPIP0::192.168.16.123::4001::SOCKET` resource, else ""."""
    match = re.match(r"^\s*TCPIP\d*::([^:]+)::", resource or "", re.IGNORECASE)
    return match.group(1) if match else ""


def port_from_visa(resource: str) -> int | None:
    """Port of a `TCPIP0::host::4001::SOCKET` resource, else None."""
    match = re.match(r"^\s*TCPIP\d*::[^:]+::(\d+)::SOCKET", resource or "", re.IGNORECASE)
    return int(match.group(1)) if match else None


class LinkLed(QWidget):
    """A coloured dot and a short label: ok / reconnecting / down / unknown / sim."""

    def __init__(self, parent: QWidget | None = None, texts: dict[str, str] | None = None) -> None:
        super().__init__(parent)
        self._texts = texts or _TEXT
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self._dot = QLabel()
        self._dot.setObjectName("link_led_dot")
        # Shortened with "..." when the top bar is tight, so a long state text
        # never widens the window (2026-11-11). The full text is in the tooltip.
        self._text = ElidedLabel(tooltip=False, min_chars=6)
        self._text.setObjectName("link_led_text")
        layout.addWidget(self._dot)
        layout.addWidget(self._text)
        self._state = ""
        self.set_state("unknown")

    def state(self) -> str:
        return self._state

    def set_state(self, state: str, detail: str = "") -> None:
        state = state if state in self._texts else "unknown"
        self._state = state
        self._text.setText(self._texts[state])
        tip = f"{detail}\n" if detail else ""
        self.setToolTip(f"{self._texts[state]}\n{tip}Last update: {datetime.now():%H:%M:%S}")
        for widget in (self._dot, self._text):
            # A property change only restyles after a re-polish.
            widget.setProperty("state", state)
            widget.style().unpolish(widget)
            widget.style().polish(widget)


class PingProbe(QObject):
    """Checks the load on a background thread; `result(state)` arrives in the GUI thread.

    State is "ok", "port" (ping answers, control port does not) or "down".
    Ping alone said "connected" while the 3300G's control port was dead after a
    pulled cable, so with a port the probe also opens a TCP connection and
    closes it at once with RST (SO_LINGER 0), which frees the instrument's
    single connection slot in ~0.1 s. The caller only probes between runs and
    when no dialog (e.g. the channel scan) may be using the port.
    """

    result = Signal(str)

    #: Shared by every probe (the toolbar LED and Connections > Check
    #: connection): the 3300G accepts one TCP connection, so two checks must
    #: never open it at the same moment. A second check waits for the first.
    _wire_lock = threading.Lock()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._busy = False
        #: The COM port `probe_usb_auto` found ("" = none).
        self.usb_port = ""
        #: Why the last USB / COM check gave its result (for the tooltip).
        self.detail = ""

    def probe(self, host: str, port: int | None = None) -> None:
        if self._busy or not host:
            return
        self._busy = True
        threading.Thread(target=self._run, args=(host, port), daemon=True).start()

    @staticmethod
    def _port_open(host: str, port: int) -> bool:
        try:
            sock = socket.create_connection((host, port), timeout=2.0)
        except OSError:
            return False
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except OSError:
            pass
        sock.close()
        return True

    def probe_resource(self, resource: str) -> None:
        """USB / COM-port load: is the device present? ("ok" / "down").

        Presence only - opening it here could take the port from the scan or
        the next run. Listing does not open anything.
        """
        if self._busy or not resource:
            return
        self._busy = True
        threading.Thread(target=self._run_resource, args=(resource,), daemon=True).start()

    def probe_usb_auto(self) -> None:
        """No load address set: is a USB load (Prolific COM port) connected?

        "ok" / "down"; the port found is kept in `usb_port` for the tooltip.
        Added 2026-12-01: the indicator stayed grey "Load: not checked" between
        runs although the load was connected by USB.
        """
        if self._busy:
            return
        self._busy = True
        threading.Thread(target=self._run_usb_auto, daemon=True).start()

    def _run_usb_auto(self) -> None:
        port, state = "", "down"
        self.detail = "No USB load found (no Prolific USB-serial port) - check the USB cable"
        try:
            with PingProbe._wire_lock:
                port = find_usb_load_port()
                if port:
                    # Listed is not enough: the load may be switched off.
                    state, self.detail = serial_load_state(port)
        finally:
            self.usb_port = port
            self._busy = False
        self.result.emit(state)

    def _run_resource(self, resource: str) -> None:
        state = "down"
        self.detail = f"{resource} is not connected"
        try:
            with PingProbe._wire_lock:
                present = self._resource_present(resource)
                com = re.fullmatch(r"ASRL(\d+)::INSTR", resource.strip().upper())
                if present and com:
                    # A COM port: the load must also answer (it may be off).
                    state, self.detail = serial_load_state(f"COM{com.group(1)}")
                elif present:
                    state, self.detail = "ok", f"{resource} is connected"
        finally:
            self._busy = False
        self.result.emit(state)

    @staticmethod
    def _resource_present(resource: str) -> bool:
        """Is the USB/COM load connected? Lists only; never closes anything.

        pyvisa returns ONE shared ResourceManager per VISA library, and its
        `close()` closes every resource it opened - the driver's live session
        included. So the manager is never closed here, and a COM port is
        checked through pyserial without touching VISA at all.
        """
        name = resource.strip().upper()
        com = re.fullmatch(r"ASRL(\d+)::INSTR", name)
        try:
            if com:
                from serial.tools import list_ports

                return any(p.device.upper() == f"COM{com.group(1)}" for p in list_ports.comports())
            import warnings

            import pyvisa

            from config import PRODIGIT_VISA_BACKEND

            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # pyvisa-py's optional-package notes
                backend = PRODIGIT_VISA_BACKEND.strip()
                rm = pyvisa.ResourceManager(backend) if backend else pyvisa.ResourceManager()
                return name in {str(r).upper() for r in rm.list_resources("?*")}
        except Exception:
            return False

    def _run(self, host: str, port: int | None) -> None:
        state = "down"
        try:
            with PingProbe._wire_lock:
                if self._ping(host):
                    state = "ok" if port is None or self._port_open(host, port) else "port"
                    # Ping answers, the port does not: the 3300G is most likely
                    # holding the session a pulled cable left behind. Free it and
                    # look again (see drivers.link_recovery).
                    if state == "port" and kick_stale_session(host, port) and self._port_open(host, port):
                        state = "ok"
        finally:
            self._busy = False
        self.result.emit(state)

    @staticmethod
    def _ping(host: str) -> bool:
        ok = False
        try:
            windows = sys.platform.startswith("win")
            cmd = ["ping", "-n" if windows else "-c", "1", "-w" if windows else "-W", "1000" if windows else "1", host]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if windows else 0
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=5, creationflags=flags)
            # Windows can exit 0 for "Destination host unreachable"; a real reply has a TTL.
            ok = done.returncode == 0 and "ttl=" in done.stdout.lower()
        except Exception:
            ok = False
        return ok
