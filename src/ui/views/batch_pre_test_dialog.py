"""Batch setup and LED check: scan the UUT serials, record each green LED.

Customer GUI review (2026-11-30): the window is "Batch Setup & LED Check", the
tick column is "UUT Present", the green LED is an explicit ON / OFF choice per
position (nothing pre-selected; OK needs one for every included position), and
a channel whose 3316G S/N was never chosen shows "Not set" in red.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QEvent, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QHBoxLayout,
    QProgressBar,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from logic.uut_types import uut_types
from logic.load_serials import is_default_serial, load_serials
from logic.models import BatchUnit

# Two slots reading within this many volts of each other during the scan are
# treated as the same physical UUT seen twice (a stale `CHAN` selection echo)
# rather than two independently-connected units. Real supplies differ by more
# than this; an echo is bit-identical.
_SLOT_ECHO_TOLERANCE_V = 0.02


class _ScanThread(QThread):
    """Reads input voltage on every load slot and emits the active slot list."""

    scan_done = Signal(list)  # list[int]

    def __init__(self, parent=None, *, target_v: float = 24.0, tol_pct: float = 5.0) -> None:
        super().__init__(parent)
        self._target_v = target_v
        self._tol_pct = tol_pct

    def run(self) -> None:
        from config import PRODIGIT_SCAN_TIMEOUT_MS
        from drivers.factory import create_driver

        target = self._target_v
        tol = self._tol_pct
        min_v = target * (1.0 - tol / 100.0)
        max_v = target * (1.0 + tol / 100.0)

        # The scan must be fast: use a short timeout and skip the *IDN? identity
        # probe so empty/silent channels cap at ~1.5 s instead of the 5 s used
        # during real test runs.
        try:
            scan_timeout = float(PRODIGIT_SCAN_TIMEOUT_MS)
        except (TypeError, ValueError):
            scan_timeout = 1500.0

        # `reconnect_on_error=False`: most slots are expected to be empty, so a
        # failed read is normal here, not a fault. With the retry budget on, each
        # empty slot cost its read timeout *plus* seconds of reconnect attempts,
        # and every reopen could disturb the channel that did have a UUT.
        driver = create_driver(
            timeout_ms=scan_timeout,
            probe_identity=False,
            reconnect_on_error=False,
        )
        try:
            driver.connect()
        except Exception:
            # Do not fall back to MockHardware: it answers 24 V for every slot,
            # so a scan with no instrument reported all channels populated —
            # exactly the false positive this scan exists to prevent. Report
            # "nothing detected" and let the operator tick channels knowingly.
            self.scan_done.emit([])
            return

        active: list[int] = []
        readings: list[tuple[int, float | None]] = []
        # Slots whose selection the mainframe confirmed with CHAN?. Their
        # reading is trusted even if it equals another slot's: one supply wired
        # to two loads reads the same voltage on both, and is two real channels.
        confirmed: set[int] = set()
        for idx, load_serial in enumerate(load_serials()):
            slot = idx + 1
            try:
                if hasattr(driver, "activate_slot"):
                    driver.activate_slot(slot, load_serial_number=load_serial)  # type: ignore[attr-defined]
                reply = driver.selected_slot() if hasattr(driver, "selected_slot") else None
                if reply is not None and reply != slot:
                    # The selection did not take: any reading now comes from
                    # another channel. Skip rather than mis-attribute it.
                    readings.append((slot, None))
                    continue
                v = driver.execute_command("readinput", [str(slot)])
            except Exception:
                readings.append((slot, None))
                continue
            if reply == slot:
                confirmed.add(slot)
            readings.append((slot, v))
            if min_v <= v <= max_v:
                active.append(slot)

        # Fallback guard against a stale slot echo, used only for slots whose
        # selection could not be confirmed (no CHAN? support). A mainframe that
        # ignores a selection keeps answering with the previous channel, so
        # identical readings were taken as an echo. With CHAN? (measured on the
        # station: it confirms every selection, immediately) a confirmed slot
        # is trusted — otherwise one supply on two loads showed as one channel.
        deduped: list[int] = []
        seen: list[float] = []
        for slot in active:
            v = next((val for s, val in readings if s == slot and val is not None), None)
            if v is None:
                continue
            if slot in confirmed:
                seen.append(v)
                deduped.append(slot)
                continue
            if any(abs(v - prev) < _SLOT_ECHO_TOLERANCE_V for prev in seen):
                continue  # same voltage as an earlier slot → almost certainly an echo
            seen.append(v)
            deduped.append(slot)

        try:
            driver.disconnect()
        except Exception:
            pass

        self.scan_done.emit(deduped)


class BatchPreTestDialog(QDialog):
    """Collect batch size and serial numbers while keeping a fixed slot mapping."""

    def __init__(
        self,
        tester_name_default: str,
        default_uut_type: str = "",
        scan_target_v: float = 24.0,
        scan_tol_pct: float = 5.0,
        require_led: bool = False,
        on_led_failed: Callable[[BatchUnit, str, str], None] | None = None,
        parent=None,
    ) -> None:
        """`require_led` adds the per-unit "Green LED" ON / OFF column (spec
        §1.1.4.2: the LED check is the first test). `on_led_failed(unit,
        uut_type, tester)` is called for each unit marked OFF, so the caller can
        record its FAIL report; that unit is then removed from the batch.
        """
        super().__init__(parent)
        self.setWindowTitle("Batch Setup & LED Check" if require_led else "Batch Setup")
        self.resize(760 if require_led else 660, 460)
        self._require_led = require_led
        self._on_led_failed = on_led_failed
        self._serial_edits: list[QLineEdit] = []
        self._slot_indices: list[int] = []
        self._row_checks: list[QCheckBox] = []
        #: Per row: the exclusive ON / OFF pair (None selected until chosen).
        self._led_groups: list[QButtonGroup] = []
        self._led_on: list[QRadioButton] = []
        self._led_off: list[QRadioButton] = []
        self._detected_slots: list[int] | None = None

        root = QVBoxLayout(self)
        form = QFormLayout()

        from PySide6.QtWidgets import QComboBox

        self._combo_uut = QComboBox()
        types = uut_types()
        # The active version's type is offered even if it was removed from the
        # list since, so the run keeps the type the version was made for.
        if default_uut_type.strip() and default_uut_type.strip() not in types:
            types.append(default_uut_type.strip())
        self._combo_uut.addItems(types)
        if default_uut_type:
            self._combo_uut.setCurrentText(default_uut_type.strip())
        form.addRow("UUT Type", self._combo_uut)

        self._edit_tester = QLineEdit()
        self._edit_tester.setText(tester_name_default.strip())
        form.addRow("Tester Name", self._edit_tester)
        root.addLayout(form)

        # Scanning status
        self._scan_label = QLabel("Scanning for connected UUTs…")
        self._scan_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self._scan_label)
        self._scan_bar = QProgressBar()
        self._scan_bar.setRange(0, 0)
        self._scan_bar.setTextVisible(False)
        self._scan_bar.setFixedHeight(6)
        root.addWidget(self._scan_bar)

        self._units_box = QGroupBox("Serial Scan")
        self._grid = QGridLayout(self._units_box)
        self._grid.setContentsMargins(10, 10, 10, 10)
        self._grid.setHorizontalSpacing(10)
        self._grid.setVerticalSpacing(6)
        root.addWidget(self._units_box)

        self._error = QLabel("")
        self._error.setObjectName("lbl_error")
        root.addWidget(self._error)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._ok_btn = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok_btn.setEnabled(False)
        self._buttons.accepted.connect(self._try_accept)
        self._buttons.rejected.connect(self.reject)
        root.addWidget(self._buttons)

        self._rebuild_rows()

        self._scanner = _ScanThread(self, target_v=scan_target_v, tol_pct=scan_tol_pct)
        self._scanner.scan_done.connect(self._on_scan_done)
        self._scanner.start()

    # ------------------------------------------------------------------
    # Scan result handler
    # ------------------------------------------------------------------

    def _on_scan_done(self, active_slots: list[int]) -> None:
        self._scan_bar.hide()
        self._detected_slots = active_slots or None

        if active_slots:
            channels = ", ".join(f"CH{s}" for s in active_slots)
            self._scan_label.setText(
                f"{len(active_slots)} UUT(s) detected on {channels} - "
                "check or uncheck any channel to add or remove a device."
            )
        else:
            self._scan_label.setText(
                "No UUTs detected - check the channels you want to test manually."
            )

        # Pre-select the detected channels; the operator can still toggle any
        # channel on or off afterwards to add or remove devices from the batch.
        self._apply_detection()
        self._ok_btn.setEnabled(True)
        for idx, chk in enumerate(self._row_checks):
            if chk.isChecked():
                self._serial_edits[idx].setFocus(
                    Qt.FocusReason.ActiveWindowFocusReason
                )
                break

    def _apply_detection(self) -> None:
        """Tick the detected channels and enable their serial fields."""
        detected = set(self._detected_slots or [])
        for idx, chk in enumerate(self._row_checks):
            on = self._slot_indices[idx] in detected
            chk.setChecked(on)
            self._serial_edits[idx].setEnabled(on)
            if self._led_groups:
                self._set_led_enabled(idx, on)

    # ------------------------------------------------------------------
    # Layout helpers
    # ------------------------------------------------------------------

    def _clear_layout(self) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _rebuild_rows(self) -> None:
        """Render one checkable row per physical load channel (CH1..CHn).

        Every channel is always shown so the operator can add a device (tick an
        un-detected channel) or remove one (untick a detected channel) after the
        scan. Detected channels are ticked by `_apply_detection()`.
        """
        self._clear_layout()
        self._serial_edits.clear()
        self._slot_indices.clear()
        self._row_checks.clear()
        self._led_groups.clear()
        self._led_on.clear()
        self._led_off.clear()

        headers = ["UUT Present", "Position", "Load channel", "Load serial", "UUT serial"]
        if self._require_led:
            headers.append("Green LED")
        for col, text in enumerate(headers):
            lbl = QLabel(text)
            lbl.setObjectName("lbl_batch_header")
            if col == 0:
                lbl.setToolTip(
                    "Ticked: a UUT was detected on this position (or added by hand).\n"
                    "Tick or untick to add or remove a position from the batch."
                )
            if col == 5:
                lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                lbl.setToolTip("Look at each unit: is its green LED ON and steady, or OFF?")
            self._grid.addWidget(lbl, 0, col)

        # Read once per dialog: the serials the Admin set in Connections.
        self._load_serials = load_serials()
        for idx in range(len(self._load_serials)):
            slot = idx + 1
            self._slot_indices.append(slot)
            load_serial_str = self._load_serials[slot - 1]
            row = idx + 1

            edit = QLineEdit()
            edit.setPlaceholderText("Scan or type serial number")
            edit.setEnabled(False)  # enabled only when its channel is ticked
            # Enter is handled in `eventFilter`, not via `returnPressed`: a
            # barcode scanner ends each serial with Enter, and the dialog also
            # sent that Enter to its default OK button - a red "missing serial"
            # after every scan, and the run starting by itself after the last.
            edit.installEventFilter(self)
            self._serial_edits.append(edit)

            chk = QCheckBox()
            chk.setObjectName("chk_uut_present")
            chk.setToolTip("UUT present on this position (ticked automatically when detected) - untick to leave it out")
            chk.toggled.connect(edit.setEnabled)
            chk.toggled.connect(self._on_check_toggled)
            self._row_checks.append(chk)

            if self._require_led:
                # Nothing pre-selected: the operator must look at the unit and
                # choose ON or OFF (customer GUI review: an unticked box could
                # mean "off" or "not checked").
                cell = QWidget()
                cell_layout = QHBoxLayout(cell)
                cell_layout.setContentsMargins(0, 0, 0, 0)
                on_btn = QRadioButton("ON")
                on_btn.setObjectName("led_on")
                off_btn = QRadioButton("OFF")
                off_btn.setObjectName("led_off")
                group = QButtonGroup(self)
                group.setExclusive(True)
                group.addButton(on_btn)
                group.addButton(off_btn)
                cell_layout.addWidget(on_btn)
                cell_layout.addWidget(off_btn)
                self._led_groups.append(group)
                self._led_on.append(on_btn)
                self._led_off.append(off_btn)
                led_idx = len(self._led_groups) - 1
                self._set_led_enabled(led_idx, False)  # only when the channel is ticked
                chk.toggled.connect(lambda on, i=led_idx: self._set_led_enabled(i, on))
                self._grid.addWidget(cell, row, 5, Qt.AlignmentFlag.AlignCenter)

            self._grid.addWidget(chk, row, 0, Qt.AlignmentFlag.AlignCenter)
            self._grid.addWidget(QLabel(f"Position {slot}"), row, 1)
            self._grid.addWidget(QLabel(f"CH{slot}"), row, 2)
            self._grid.addWidget(self._load_serial_label(load_serial_str), row, 3)
            self._grid.addWidget(edit, row, 4)

    @staticmethod
    def _load_serial_label(serial: str) -> QLabel:
        """The module S/N, or a red "Not set" while it is still a default."""
        if not is_default_serial(serial):
            return QLabel(serial)
        label = QLabel("Not set")
        label.setObjectName("lbl_load_serial_not_set")
        label.setStyleSheet("color: #dc2626; font-weight: bold;")
        label.setToolTip(
            f"No 3316G module S/N was chosen for this channel (default {serial}).\n"
            "An Admin or Maintenance user chooses it in Connections > Load modules."
        )
        return label

    def _set_led_enabled(self, idx: int, on: bool) -> None:
        """Enable the ON / OFF pair of a row; an untick clears the choice."""
        self._led_on[idx].setEnabled(on)
        self._led_off[idx].setEnabled(on)
        if not on:
            self._clear_led(idx)

    def _clear_led(self, idx: int) -> None:
        group = self._led_groups[idx]
        group.setExclusive(False)  # an exclusive group cannot uncheck its last button
        self._led_on[idx].setChecked(False)
        self._led_off[idx].setChecked(False)
        group.setExclusive(True)

    def _led_choice(self, idx: int) -> bool | None:
        """True = ON, False = OFF, None = not chosen yet."""
        if self._led_on[idx].isChecked():
            return True
        if self._led_off[idx].isChecked():
            return False
        return None

    def _on_check_toggled(self, checked: bool) -> None:
        """When a channel is ticked, focus its serial field for quick entry."""
        if not checked:
            return
        for idx, chk in enumerate(self._row_checks):
            if chk is self.sender():
                self._serial_edits[idx].setFocus(Qt.FocusReason.OtherFocusReason)
                break

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt name)
        """Enter in a serial field moves to the next field and stops there."""
        if (
            event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and obj in self._serial_edits
        ):
            self._focus_next_serial_field(self._serial_edits.index(obj))
            return True  # consumed: never reaches the OK button
        return super().eventFilter(obj, event)

    def _focus_next_serial_field(self, current_index: int) -> None:
        for i in range(current_index + 1, len(self._serial_edits)):
            nxt = self._serial_edits[i]
            if nxt.isEnabled():
                nxt.setFocus(Qt.FocusReason.TabFocusReason)
                nxt.selectAll()
                return
        # Last serial scanned: on to the first LED not chosen yet, else to OK -
        # the operator confirms the LEDs and starts the run, not the scanner.
        for idx, on_btn in enumerate(self._led_on):
            if on_btn.isEnabled() and self._led_choice(idx) is None:
                on_btn.setFocus(Qt.FocusReason.TabFocusReason)
                return
        self._ok_btn.setFocus(Qt.FocusReason.TabFocusReason)

    # ------------------------------------------------------------------
    # Validation & result
    # ------------------------------------------------------------------

    def _try_accept(self) -> None:
        tester = self._edit_tester.text().strip()
        uut = self._combo_uut.currentText().strip()
        if not tester or not uut:
            self._error.setText("Tester name and UUT type are required.")
            return

        active_indices = self._active_row_indices()
        if not active_indices:
            self._error.setText("Select at least one unit.")
            return

        serials = [self._serial_edits[i].text().strip() for i in active_indices]
        if any(not s for s in serials):
            self._error.setText("Every selected position must have a serial number.")
            return
        if len({s.casefold() for s in serials}) != len(serials):
            self._error.setText("Duplicate serial numbers are not allowed.")
            return

        if self._require_led:
            missing = [i for i in active_indices if self._led_choice(i) is None]
            if missing:
                channels = ", ".join(f"CH{self._slot_indices[i]}" for i in missing)
                self._error.setText(
                    "Select ON or OFF for the green LED of every selected position "
                    f"(missing: {channels})."
                )
                self._led_on[missing[0]].setFocus(Qt.FocusReason.OtherFocusReason)
                return
            if not self._resolve_unlit_leds(active_indices, uut, tester):
                return

        self._error.clear()
        self.accept()

    def _resolve_unlit_leds(self, active_indices: list[int], uut: str, tester: str) -> bool:
        """Fail every active unit marked OFF (after a confirmation). True = all ON.

        Each OFF unit is recorded as a FAIL through `on_led_failed`; its serial
        and LED choice are cleared so a replacement can be scanned into the same
        channel. The run does not start until every unit in the batch is ON.
        """
        failed: list[str] = []
        for idx in active_indices:
            if self._led_choice(idx) is not False:
                continue
            slot = self._slot_indices[idx]
            serial = self._serial_edits[idx].text().strip()
            answer = QMessageBox.question(
                self,
                "Green LED OFF",
                f"CH{slot} - {serial}: the green LED is OFF.\n\n"
                "This unit fails the LED test (a FAIL report is written). Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._led_off[idx].setFocus(Qt.FocusReason.OtherFocusReason)
                return False
            if self._on_led_failed is not None:
                self._on_led_failed(self._unit_for_row(idx, led_verdict=False), uut, tester)
            failed.append(serial)
            self._serial_edits[idx].clear()
            self._clear_led(idx)
            self._serial_edits[idx].setFocus(Qt.FocusReason.OtherFocusReason)

        if not failed:
            return True
        self._error.setText(
            f"{', '.join(failed)} failed the LED check. Scan a replacement "
            "unit or uncheck the channel, then press OK."
        )
        return False

    def _active_row_indices(self) -> list[int]:
        if self._row_checks:
            return [i for i, chk in enumerate(self._row_checks) if chk.isChecked()]
        return list(range(len(self._serial_edits)))

    def _unit_for_row(self, idx: int, *, led_verdict: bool | None) -> BatchUnit:
        slot = self._slot_indices[idx] if idx < len(self._slot_indices) else idx + 1
        load_serial = (
            self._load_serials[slot - 1] if slot - 1 < len(self._load_serials) else f"LOAD-{slot}"
        )
        return BatchUnit(
            serial_number=self._serial_edits[idx].text().strip(),
            slot_index=slot,
            position_label=f"Position {slot}",
            load_channel=f"CH{slot}",
            load_serial_number=load_serial,
            led_verdict=led_verdict,
        )

    def result_dict(self) -> dict[str, object]:
        # Accept is only reached once every active unit's LED is ON.
        verdict = True if self._require_led else None
        units = [
            self._unit_for_row(idx, led_verdict=verdict)
            for idx in self._active_row_indices()
        ]
        return {
            "uut_type": self._combo_uut.currentText().strip(),
            "tester_name": self._edit_tester.text().strip(),
            "batch_units": units,
        }

    # ------------------------------------------------------------------
    # Qt overrides
    # ------------------------------------------------------------------

    def showEvent(self, event) -> None:
        super().showEvent(event)

    def closeEvent(self, event) -> None:
        if self._scanner.isRunning():
            self._scanner.quit()
            self._scanner.wait(2000)
        super().closeEvent(event)
