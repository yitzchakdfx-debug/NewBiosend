"""Admin: view and edit step parameters (value, limits, time points, critical flag).

Reworked after the customer's GUI review of this screen (LIM-001..011,
2026-11-22): Min/Max wording as on every other screen, test times in minutes
from the start of the test, adding / removing time points, a fixed Polarity
row, "-" in every cell that does not apply, a confirmation with the list of
changes before a version is stored, and the choice of activating it.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from logic.database_manager import DatabaseManager
from logic.models import ScriptDocument, TestStep
from logic.script_manager import ScriptManager
from logic.test_engine import TestRunnerThread
from logic.test_groups import POLARITY_TEST_NAME


# Commands that never carry a numeric setpoint as their first arg. Used only by
# the numeric-Value detection pass; on/off (relay/setlogic) values are detected
# separately as a fallback when a step has no numeric setpoint.
_NON_NUMERIC_CMDS: frozenset[str] = frozenset({
    "relay", "setlogic", "readchannel", "getid",
    "delay", "log", "prompt", "promptyesno",
})

_ONOFF_CMDS: frozenset[str] = frozenset({"relay", "setlogic"})
_ONOFF_VALUES: frozenset[str] = frozenset({"on", "off"})

#: Unit of a setpoint, shown next to the Value (LIM-003). Display only.
_SETPOINT_UNITS: dict[str, str] = {
    "setresistance": "Ω",
    "setcurrent": "A",
    "setvoltage": "V",
    "setpower": "W",
}

#: Most measurement points one test may have: the MES XML schema delivered
#: with the program (PowerSupply_ATE_Report.xsd) allows Measurement1..20.
MAX_TIME_POINTS = 20

_MS_PER_MIN = 60000.0
_MS_PER: dict[str, float] = {"ms": 1.0, "s": 1000.0, "sec": 1000.0, "min": 60000.0, "hr": 3600000.0}

#: Shown in every cell that does not apply to a step (LIM-004).
NA = "-"

# Column layout. Named so a column can be inserted without renumbering every
# literal index in the populate/validate passes.
COL_STEP = 0
COL_TEST = 1
COL_VALUE = 2
COL_MIN = 3
COL_MAX = 4
COL_TIME = 5
COL_UNIT = 6
COL_CHANNEL = 7
COL_CRIT = 8

_HEADERS = ["Step", "Test", "Value", "Min", "Max", "Time (min)", "Unit", "Channel", "Crit"]
_COL_WIDTHS = {
    COL_STEP: 50,
    COL_VALUE: 80,
    COL_MIN: 80,
    COL_MAX: 80,
    COL_TIME: 95,
    COL_UNIT: 60,
    COL_CHANNEL: 75,
    COL_CRIT: 50,
}
_HEADER_TIPS = {
    COL_STEP: "Step number in the test script. Steps with nothing to edit are hidden.",
    COL_VALUE: "Load setpoint (for the load tests: the CR resistance).",
    COL_MIN: "Lowest passing value.",
    COL_MAX: "Highest passing value.",
    COL_TIME: "When the measurement is taken, in minutes from the start of its test.",
    COL_UNIT: "Unit of the value or of the limits (fixed by the measurement).",
    COL_CRIT: "Critical: a failure stops the test for that unit.",
}


def _is_float(s: str) -> bool:
    try:
        float(s)
        return True
    except (ValueError, TypeError):
        return False


def _fmt_num(value: float) -> str:
    return f"{value:g}"


@dataclass
class _RowDesc:
    step_idx: int
    value_cmd_idx: int | None    # command index providing the editable Value
    value_kind: str              # "numeric" | "onoff" | "none"
    value_arg_idx: int           # which arg within that command holds the value
    channel_cmd_idx: int | None  # command index for readchannel (channel)
    delay_cmd_idx: int | None    # command index for Delay (test duration, ms)


def _find_onoff_arg(args: list[str]) -> int | None:
    for ai, a in enumerate(args):
        if str(a).lower() in _ONOFF_VALUES:
            return ai
    return None


def build_rows(steps: list[TestStep]) -> list[_RowDesc]:
    """One descriptor per step: which command holds each editable field."""
    rows: list[_RowDesc] = []
    for idx, step in enumerate(steps):
        value_cmd_idx: int | None = None
        value_kind = "none"
        value_arg_idx = 0
        channel_cmd_idx: int | None = None
        delay_cmd_idx: int | None = None

        # Pass 1: numeric setpoint (highest priority) + channel + delay.
        for ci, c in enumerate(step.commands):
            cmd_lower = c["cmd"].lower()
            if channel_cmd_idx is None and cmd_lower == "readchannel" and c["args"]:
                channel_cmd_idx = ci
            if delay_cmd_idx is None and cmd_lower == "delay" and c["args"]:
                delay_cmd_idx = ci
            if (
                value_cmd_idx is None
                and cmd_lower not in _NON_NUMERIC_CMDS
                and c["args"]
                and _is_float(c["args"][0])
            ):
                value_cmd_idx = ci
                value_kind = "numeric"
                value_arg_idx = 0

        # Pass 2: no numeric value — fall back to an on/off state.
        if value_cmd_idx is None:
            for ci, c in enumerate(step.commands):
                if c["cmd"].lower() in _ONOFF_CMDS:
                    onoff_idx = _find_onoff_arg(c["args"])
                    if onoff_idx is not None:
                        value_cmd_idx = ci
                        value_kind = "onoff"
                        value_arg_idx = onoff_idx
                        break

        rows.append(
            _RowDesc(idx, value_cmd_idx, value_kind, value_arg_idx, channel_cmd_idx, delay_cmd_idx)
        )
    return rows


def _first_delay_ms(step: TestStep) -> float | None:
    for cmd in step.commands:
        if str(cmd.get("cmd", "")).strip().lower() == "delay":
            args = cmd.get("args") or []
            try:
                return float(args[0]) if args else None
            except (TypeError, ValueError):
                return None
    return None


def elapsed_ms(steps: list[TestStep]) -> dict[int, float]:
    """Time from the start of its test at which each delayed step ends, in ms.

    Same rule as the report's time points (`_resync_time_points`): delays are
    cumulative within one `Report` test and restart at the next one; only the
    first `Delay` of a reported step counts. A delay on a step outside any
    reported test is its own wait.
    """
    out: dict[int, float] = {}
    total = 0.0
    current: str | None = None
    for idx, step in enumerate(steps):
        test = (step.report_test or "").strip()
        delay = _first_delay_ms(step)
        if test:
            if test != current:
                current, total = test, 0.0
            if delay is not None:
                total += delay
                out[idx] = total
        elif delay is not None:
            out[idx] = delay
    return out


def _takes_reading(step: TestStep) -> bool:
    """Whether the step measures something, so Min/Max apply to it."""
    for cmd in step.commands:
        name = str(cmd.get("cmd", "")).strip().lower()
        if name.startswith(("meas", "read")) or (name.startswith("get") and name != "getid"):
            return True
        if name == "checkpolarity":
            return True
    return False


def timed_tests(steps: list[TestStep]) -> list[str]:
    """Reported tests whose measurements carry a TimePoint, in script order."""
    names: list[str] = []
    for step in steps:
        test = (step.report_test or "").strip()
        if test and step.report_time and test not in names:
            names.append(test)
    return names


def time_points(steps: list[TestStep], test: str) -> list[list[int]]:
    """Step indices of each measurement point of `test`, in script order.

    A point is the V/I/P/R steps sharing one `Measurement` index; a test
    without indices (index 0, the singular XML form) is one point.
    """
    order: list[int] = []
    points: dict[int, list[int]] = {}
    for idx, step in enumerate(steps):
        if (step.report_test or "").strip() != test:
            continue
        key = int(step.report_index or 0)
        if key not in points:
            points[key] = []
            order.append(key)
        points[key].append(idx)
    return [points[k] for k in order]


def _ms_to_uom(ms: float, uom: str) -> str:
    per = _MS_PER.get(uom.strip().lower(), _MS_PER_MIN)
    value = ms / per
    return f"{value:g}" if value % 1 else str(int(value))


_NAME_TIME = re.compile(r"(\d+(?:\.\d+)?)\s*min\b", re.IGNORECASE)
_GROUP_TIME = re.compile(r"(\d+(?:\.\d+)?)\s*Minutes?\b", re.IGNORECASE)


def retitle(step: TestStep, minutes: float) -> None:
    """Make the time written in a step's name and group match its time point.

    Script names carry the time ("Voltage Measurement [V] - 300W - 30min",
    group "High Load 300W - 30 Minutes"); left alone they would contradict the
    edited time on the screen and in the report.
    """
    step.name = _NAME_TIME.sub(f"{minutes:g}min", step.name)
    if step.group:
        plural = "" if minutes == 1 else "s"
        step.group = _GROUP_TIME.sub(f"{minutes:g} Minute{plural}", step.group)


def unique_names(steps: list[TestStep]) -> None:
    """Steps are addressed by name, so no two may share one."""
    seen: set[str] = set()
    for step in steps:
        base, n = step.name, 2
        while step.name.lower() in seen:
            step.name = f"{base} ({n})"
            n += 1
        seen.add(step.name.lower())


def next_version_name(existing: list[str]) -> str:
    """The next free "V<major>.<minor>" after the highest one in use."""
    best: tuple[int, int] | None = None
    for name in existing:
        m = re.fullmatch(r"[Vv](\d+)\.(\d+)", name.strip())
        if m:
            key = (int(m.group(1)), int(m.group(2)))
            best = key if best is None or key > best else best
    major, minor = best if best is not None else (1, 0)
    taken = {n.strip().lower() for n in existing}
    while True:
        minor += 1
        candidate = f"V{major}.{minor}"
        if candidate.lower() not in taken:
            return candidate


def _locked(text: str) -> QTableWidgetItem:
    it = QTableWidgetItem(text)
    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return it


class _ConfirmSaveDialog(QDialog):
    """List the changes, ask for the version name, and whether to activate it."""

    def __init__(
        self,
        test_name: str,
        current_version: str,
        changes: list[str],
        existing: list[str],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Save as new version")
        self.setObjectName("limits_confirm_dialog")
        self._existing = existing
        self.version_name = ""
        self.activate = False

        root = QVBoxLayout(self)
        root.addWidget(QLabel(f"Changes compared with {test_name} {current_version}:"))
        box = QPlainTextEdit("\n".join(f"• {line}" for line in changes))
        box.setObjectName("limits_changes")
        box.setReadOnly(True)
        box.setMinimumSize(560, 160)
        root.addWidget(box, stretch=1)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("New version name:"))
        self._name = QLineEdit(next_version_name(existing))
        self._name.setObjectName("limits_new_version")
        name_row.addWidget(self._name, stretch=1)
        root.addLayout(name_row)

        note = QLabel(
            f"{current_version} is kept unchanged and stays available in Versions.\n"
            "Save and activate: the new version is used from the next run.\n"
            f"Save only: {current_version} stays active; choose the new version "
            "later in Select Test."
        )
        note.setWordWrap(True)
        root.addWidget(note)
        self._error = QLabel("")
        self._error.setObjectName("limits_confirm_error")
        self._error.setStyleSheet("color: #b00020;")
        self._error.setWordWrap(True)
        root.addWidget(self._error)

        buttons = QHBoxLayout()
        back = QPushButton("Back to editing")
        back.setObjectName("btn_confirm_back")
        back.setAutoDefault(False)
        back.clicked.connect(self.reject)
        save_only = QPushButton("Save only")
        save_only.setObjectName("btn_confirm_save_only")
        save_only.setAutoDefault(False)
        save_only.clicked.connect(lambda: self._finish(False))
        activate = QPushButton("Save and activate")
        activate.setObjectName("btn_confirm_activate")
        # No default button: Enter in the name field must not store and
        # activate a version by accident (LIM-002).
        activate.setAutoDefault(False)
        activate.clicked.connect(lambda: self._finish(True))
        buttons.addWidget(back)
        buttons.addStretch()
        buttons.addWidget(save_only)
        buttons.addWidget(activate)
        root.addLayout(buttons)

    def _finish(self, activate: bool) -> None:
        try:
            self.version_name = ScriptManager.validate_version_name(
                self._name.text(), self._existing
            )
        except ValueError as exc:
            self._error.setText(str(exc))
            return
        self.activate = activate
        self.accept()


class LimitsEditorDialog(QDialog):
    """Table editor for step parameters in the loaded test.

    One row per step, grouped under the report test it belongs to (the four
    spec tests for biosense_test), with the engine-run Polarity Test shown as
    a fixed row after the LED test. Steps with nothing to edit -- the Current /
    Power / Resistance reads, which only document a value, and the cleanup --
    are hidden until "Show all steps" is ticked; they are still written back
    unchanged. Editable columns: Value (setpoint), Min, Max, Time (min),
    Channel (readchannel arg) and Critical flag. Together these cover the three
    parameters spec Rev.1.1 requires an Admin to be able to adjust — test
    duration (Time), voltage limits (Min/Max), and load resistance (Value, i.e.
    the `setresistance` setpoint). Time points of a load test can be added or
    removed.

    Unit is display only: it is fixed by the measurement (V, A, W, Ω) and an
    edited unit would only mislabel the report. The LED check is answered
    Yes/No at runtime, so its stored 1/1 "pass" limits are shown as "-".

    Retry and Prompt text remain out of scope (edit via the raw .tst editor).
    Multi-command steps are fine; only the identified Value/Delay/Channel args
    plus step-level fields are written back, leaving other lines intact.
    """

    def __init__(
        self,
        document: ScriptDocument,
        script_manager: ScriptManager,
        catalog_test_name: str,
        catalog_uut_type: str,
        catalog_version: str,
        username: str,
        employee_id: str,
        db: DatabaseManager,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._script_manager = script_manager
        self._catalog_test_name = catalog_test_name.strip()
        self._catalog_uut_type = catalog_uut_type.strip()
        self._catalog_version = catalog_version.strip()
        self._username = username.strip()
        self._employee_id = employee_id.strip()
        self._db = db
        self._metadata = document.metadata

        # Work on deep copies so edits never touch the live document.
        self._orig_steps: list[TestStep] = copy.deepcopy(document.steps)
        self._all_steps: list[TestStep] = copy.deepcopy(document.steps)
        #: Index in `_orig_steps` of each step in `_all_steps` (None = added).
        self._origin: list[int | None] = list(range(len(self._all_steps)))
        self._orig_content = self._serialize_steps(self._orig_steps)
        #: Tests written in the singular XML form (no Measurement index), now
        #: or before time points were added to them (`SingleForm` in the .tst,
        #: which outlives this session: the form is restored even when the
        #: points are removed after the version was saved and reopened).
        self._single_form = {
            test for test in timed_tests(self._orig_steps)
            if all(not s.report_index for s in self._orig_steps if s.report_test == test)
            or any(s.report_single_form for s in self._orig_steps if s.report_test == test)
        }
        self._rows: list[_RowDesc] = build_rows(self._all_steps)
        # Table row of each `_rows` entry; group heading rows sit in between.
        self._row_of: list[int] = []
        self._heading_rows: list[tuple[int, list[int]]] = []  # (table row, member indices)
        self._fixed_rows: list[int] = []  # Polarity heading + row: always shown
        self._populating = False
        self._dirty = False

        #: (version name, script text) once Save stored a new catalog version.
        self._saved: tuple[str, str] | None = None
        self._activate = False

        # Allow the user to maximize/restore the dialog from the title bar.
        self.setWindowFlags(self.windowFlags() | Qt.WindowMaximizeButtonHint)

        self.setWindowTitle(
            f"Limits - {self._catalog_test_name} {self._catalog_version}".strip()
        )
        self._apply_initial_size()

        root = QVBoxLayout(self)

        if not self._all_steps:
            root.addWidget(QLabel("No steps found in this test."))
        else:
            name = f"{self._catalog_test_name} {self._catalog_version}".strip()
            intro = QLabel(
                f"<b>Edit parameters for '{name}'.</b> Saving creates a new version; "
                "you choose whether it becomes active. "
                "Cancel discards any unsaved changes.<br>"
                f"Active version: {name}. Earlier versions are kept unchanged "
                "(Versions menu)."
            )
            intro.setObjectName("limits_intro")
            intro.setWordWrap(True)
            root.addWidget(intro)
            self._table = QTableWidget(0, len(_HEADERS))
            self._table.setObjectName("limits_table")
            self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            self._table.setEditTriggers(QTableWidget.EditTrigger.DoubleClicked)
            self._table.verticalHeader().setVisible(False)
            self._table.itemChanged.connect(self._mark_dirty)
            self._table.itemSelectionChanged.connect(self._update_point_buttons)
            self._populate_table()
            root.addWidget(self._table, stretch=1)

            view_row = QHBoxLayout()
            self._chk_show_all = QCheckBox(
                "Show all steps (including readings with no limits to edit)"
            )
            self._chk_show_all.toggled.connect(self._apply_row_visibility)
            self._lbl_count = QLabel("")
            self._lbl_count.setObjectName("limits_step_count")
            self._btn_add_point = QPushButton("Add time point")
            self._btn_add_point.setObjectName("btn_limits_add_point")
            self._btn_add_point.setAutoDefault(False)
            self._btn_add_point.clicked.connect(self._add_time_point)
            self._btn_remove_point = QPushButton("Remove last time point")
            self._btn_remove_point.setObjectName("btn_limits_remove_point")
            self._btn_remove_point.setAutoDefault(False)
            self._btn_remove_point.clicked.connect(self._remove_time_point)
            view_row.addWidget(self._chk_show_all)
            view_row.addSpacing(12)
            view_row.addWidget(self._lbl_count)
            view_row.addStretch()
            view_row.addWidget(self._btn_add_point)
            view_row.addWidget(self._btn_remove_point)
            root.addLayout(view_row)
            self._apply_row_visibility(False)
            self._update_point_buttons()

        btn_row = QHBoxLayout()
        self._btn_zoom = QPushButton("⛶ Maximize")
        self._btn_zoom.setObjectName("btn_limits_zoom")
        self._btn_zoom.setAutoDefault(False)
        self._btn_zoom.clicked.connect(self._toggle_maximize)
        # Save only. A run with changed limits must always belong to a stored,
        # audit-logged catalog version: the old "Apply / run" ran a temp copy
        # whose report still named the unchanged version.
        self._btn_save = QPushButton("Save as new version")
        self._btn_save.setObjectName("btn_limits_save")
        self._btn_save.setAutoDefault(False)
        btn_cancel = QPushButton("Cancel")
        btn_cancel.setObjectName("btn_limits_cancel")
        btn_cancel.setAutoDefault(False)

        self._btn_save.setEnabled(bool(self._all_steps))
        self._btn_save.clicked.connect(self._on_save)
        btn_cancel.clicked.connect(self.reject)

        btn_row.addWidget(self._btn_zoom)
        btn_row.addStretch()
        btn_row.addWidget(self._btn_save)
        btn_row.addWidget(btn_cancel)
        root.addLayout(btn_row)

    # ------------------------------------------------------------------
    # Window sizing / zoom
    # ------------------------------------------------------------------

    def _apply_initial_size(self) -> None:
        """Open at a size that always fits on screen so the buttons are visible.

        The table scrolls internally when there are more rows than fit; the
        user can still maximize via the title bar or the Maximize button.
        """
        desired_w = 1000
        shown = sum(1 for i in range(len(self._rows)) if self._is_relevant(i))
        groups = len({self._group_of(i) for i in range(len(self._rows))})
        desired_h = 260 + (shown + groups + 2) * 34

        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            max_w = int(avail.width() * 0.95)
            max_h = int(avail.height() * 0.90)
            self.resize(min(desired_w, max_w), min(desired_h, max_h))
        else:
            self.resize(desired_w, min(desired_h, 800))

    def _toggle_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
            self._btn_zoom.setText("⛶ Maximize")
        else:
            self.showMaximized()
            self._btn_zoom.setText("❐ Restore")

    # ------------------------------------------------------------------
    # Public accessors
    # ------------------------------------------------------------------

    def saved_version(self) -> tuple[str, str] | None:
        """(version name, script text) of the version Save created, else None."""
        return self._saved

    def activate_requested(self) -> bool:
        """True if the user chose "Save and activate" for the saved version."""
        return self._saved is not None and self._activate

    # ------------------------------------------------------------------
    # Close / cancel
    # ------------------------------------------------------------------

    def _mark_dirty(self, *_args) -> None:
        if not self._populating:
            self._dirty = True

    def reject(self) -> None:  # Cancel, Esc and the window's X all land here
        if self._dirty and self._saved is None:
            answer = QMessageBox.question(
                self,
                "Limits",
                "Discard the unsaved changes?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        super().reject()

    # ------------------------------------------------------------------
    # Grouping / visibility
    # ------------------------------------------------------------------

    def _is_led(self, i: int) -> bool:
        return TestRunnerThread.is_led_step(self._all_steps[self._rows[i].step_idx])

    def _limits_apply(self, i: int) -> bool:
        """Whether Min/Max mean anything for row `i` (else they show "-")."""
        step = self._all_steps[self._rows[i].step_idx]
        if self._is_led(i):
            return False  # answered Yes/No; the stored 1/1 is internal
        return step.min_val is not None or step.max_val is not None or _takes_reading(step)

    def _is_relevant(self, i: int) -> bool:
        """Whether row `i` has anything an admin would edit (shown by default)."""
        rd = self._rows[i]
        step = self._all_steps[rd.step_idx]
        return (
            rd.value_cmd_idx is not None
            or rd.delay_cmd_idx is not None
            or rd.channel_cmd_idx is not None
            or step.min_val is not None
            or step.max_val is not None
        )

    def _group_of(self, i: int) -> str:
        """The report test a step belongs to.

        A step without `Report` (the load setup before a test) belongs to the
        next reported test, so "Low Load 100W Setup" sits under Low Load.
        """
        for step in self._all_steps[self._rows[i].step_idx:]:
            if (step.report_test or "").strip():
                return step.report_test.strip()
        return "Other steps"

    def _display_name(self, step: TestStep) -> str:
        """Short name for a measurement step: "t2 (15 min) - Voltage"."""
        if TestRunnerThread.is_led_step(step):
            # The LED's answer is its state, ON / OFF, as on the screen and in
            # the reports (2026-12-01; it read "Yes").
            return f"{step.name} - expected result: ON"
        quantity = (step.report_quantity or "").strip()
        if not quantity or not (step.report_test or "").strip():
            return step.name
        idx = step.report_index or 1
        time_text = ""
        for other in self._all_steps:
            if (
                other.report_test == step.report_test
                and (other.report_index or 1) == idx
                and (other.report_time or "").strip()
            ):
                time_text = f" ({other.report_time} {other.report_time_uom or 'min'})"
                break
        return f"t{idx}{time_text} - {quantity}"

    def _apply_row_visibility(self, show_all: bool) -> None:
        for i, row in enumerate(self._row_of):
            self._table.setRowHidden(row, not (show_all or self._is_relevant(i)))
        for row, members in self._heading_rows:
            self._table.setRowHidden(
                row, not any(show_all or self._is_relevant(i) for i in members)
            )
        for row in self._fixed_rows:
            self._table.setRowHidden(row, False)
        shown = sum(1 for i in range(len(self._rows)) if show_all or self._is_relevant(i))
        self._lbl_count.setText(f"Showing {shown} of {len(self._rows)} steps")

    # ------------------------------------------------------------------
    # Table population
    # ------------------------------------------------------------------

    def _populate_table(self) -> None:
        self._populating = True
        try:
            self._fill_table()
        finally:
            self._populating = False

    def _fill_table(self) -> None:
        self._table.clearContents()
        self._table.clearSpans()
        groups: list[tuple[str, list[int]]] = []
        for i in range(len(self._rows)):
            title = self._group_of(i)
            if not groups or groups[-1][0] != title:
                groups.append((title, []))
            groups[-1][1].append(i)

        # The Polarity Check is run by the engine right after the LED test, so
        # it is not a script step; it is shown there as a fixed row (LIM-011).
        led_group = next(
            (gi for gi, (_t, members) in enumerate(groups) if any(self._is_led(i) for i in members)),
            None,
        )
        polarity_after = -1 if led_group is None else led_group

        self._row_of = [0] * len(self._rows)
        self._heading_rows = []
        self._fixed_rows = []
        polarity_row = -1
        table_row = 0
        if polarity_after == -1:
            self._fixed_rows = [0, 1]
            polarity_row = 1
            table_row = 2
        for gi, (_title, members) in enumerate(groups):
            self._heading_rows.append((table_row, members))
            table_row += 1
            for i in members:
                self._row_of[i] = table_row
                table_row += 1
            if gi == polarity_after:
                self._fixed_rows = [table_row, table_row + 1]
                polarity_row = table_row + 1
                table_row += 2
        self._table.setRowCount(table_row)

        bold = QFont()
        bold.setBold(True)
        headings = [(row, self._group_of(members[0])) for row, members in self._heading_rows]
        headings.append((self._fixed_rows[0], POLARITY_TEST_NAME))
        for row, title in headings:
            heading = QTableWidgetItem(title)
            heading.setFlags(Qt.ItemFlag.ItemIsEnabled)
            heading.setFont(bold)
            self._table.setItem(row, 0, heading)
            self._table.setSpan(row, 0, 1, len(_HEADERS))

        self._table.setHorizontalHeaderLabels(_HEADERS)
        for column, tip in _HEADER_TIPS.items():
            self._table.horizontalHeaderItem(column).setToolTip(tip)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(COL_TEST, QHeaderView.ResizeMode.Stretch)
        for column, width in _COL_WIDTHS.items():
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            self._table.setColumnWidth(column, width)

        elapsed = elapsed_ms(self._all_steps)
        for i, rd in enumerate(self._rows):
            self._fill_step_row(self._row_of[i], i, rd, elapsed)
        self._fill_polarity_row(polarity_row)

        # Channel is for multi-channel readers; hide it when nothing uses it.
        self._table.setColumnHidden(
            COL_CHANNEL, all(rd.channel_cmd_idx is None for rd in self._rows)
        )

    def _fill_step_row(self, row: int, i: int, rd: _RowDesc, elapsed: dict[int, float]) -> None:
        step = self._all_steps[rd.step_idx]
        step_item = _locked(str(rd.step_idx + 1))
        step_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._table.setItem(row, COL_STEP, step_item)

        # Test — always read-only; the full script name is in the tooltip
        name_item = _locked(self._display_name(step))
        name_item.setToolTip(step.name)
        self._table.setItem(row, COL_TEST, name_item)

        # Value — numeric setpoint or on/off; "-" if neither.
        # For the load tests this is the CR resistance (`setresistance`).
        setpoint_unit = ""
        if rd.value_cmd_idx is not None:
            cmd = step.commands[rd.value_cmd_idx]
            args = cmd["args"]
            val = args[rd.value_arg_idx] if rd.value_arg_idx < len(args) else ""
            self._table.setItem(row, COL_VALUE, QTableWidgetItem(str(val)))
            setpoint_unit = _SETPOINT_UNITS.get(str(cmd["cmd"]).lower(), "")
        else:
            self._table.setItem(row, COL_VALUE, _locked(NA))

        # Min / Max — editable where the step takes a reading; empty shows "-"
        if self._limits_apply(i):
            min_text = _fmt_num(step.min_val) if step.min_val is not None else NA
            max_text = _fmt_num(step.max_val) if step.max_val is not None else NA
            self._table.setItem(row, COL_MIN, QTableWidgetItem(min_text))
            self._table.setItem(row, COL_MAX, QTableWidgetItem(max_text))
        else:
            self._table.setItem(row, COL_MIN, _locked(NA))
            self._table.setItem(row, COL_MAX, _locked(NA))

        # Unit — display only: the measurement's unit, else the setpoint's
        if self._limits_apply(i) and step.unit:
            unit = "Ω" if step.unit.strip().lower() == "ohm" else step.unit
        else:
            unit = setpoint_unit or NA
        self._table.setItem(row, COL_UNIT, _locked(unit))

        # Time — minutes from the start of the test; "-" if no wait
        if rd.delay_cmd_idx is not None and rd.step_idx in elapsed:
            time_item = QTableWidgetItem(_fmt_num(elapsed[rd.step_idx] / _MS_PER_MIN))
            if not (step.report_test or "").strip():
                time_item.setToolTip("Wait (min) - not a reported time point")
            self._table.setItem(row, COL_TIME, time_item)
        else:
            self._table.setItem(row, COL_TIME, _locked(NA))

        # Channel — readchannel arg; "-" if no readchannel
        if rd.channel_cmd_idx is not None:
            args = step.commands[rd.channel_cmd_idx]["args"]
            self._table.setItem(row, COL_CHANNEL, QTableWidgetItem(args[0] if args else ""))
        else:
            self._table.setItem(row, COL_CHANNEL, _locked(NA))

        # Crit — checkbox; always shown and editable
        crit_item = QTableWidgetItem()
        crit_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
        crit_item.setCheckState(
            Qt.CheckState.Checked if step.is_critical else Qt.CheckState.Unchecked
        )
        self._table.setItem(row, COL_CRIT, crit_item)

    def _fill_polarity_row(self, row: int) -> None:
        cells = {
            COL_STEP: NA,
            # "(load OFF, 3 s)" was removed at the user's request (2026-12-01);
            # the engine still switches the load off and waits before reading.
            COL_TEST: f"{POLARITY_TEST_NAME} - mandatory, expected result: Positive",
        }
        for column in range(len(_HEADERS)):
            item = _locked(cells.get(column, NA if column != COL_CRIT else ""))
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            if column == COL_STEP:
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self._table.setItem(row, column, item)
        tip = (
            "Run by the test program on every unit, right after the LED test. "
            "It cannot be changed or switched off."
        )
        self._table.item(row, COL_TEST).setToolTip(tip)
        crit = self._table.item(row, COL_CRIT)
        crit.setCheckState(Qt.CheckState.Checked)  # shown checked, not checkable
        crit.setToolTip(tip)

    # ------------------------------------------------------------------
    # Time points (LIM-009)
    # ------------------------------------------------------------------

    def _selected_test(self) -> str:
        rows = {ix.row() for ix in self._table.selectedIndexes()}
        if not rows:
            return ""
        row = min(rows)
        for i, r in enumerate(self._row_of):
            if r == row:
                return self._group_of(i)
        for heading_row, members in self._heading_rows:
            if heading_row == row:
                return self._group_of(members[0])
        return ""

    def _update_point_buttons(self) -> None:
        if not hasattr(self, "_btn_add_point"):
            return
        test = self._selected_test()
        timed = test in timed_tests(self._all_steps)
        count = len(time_points(self._all_steps, test)) if timed else 0
        self._btn_add_point.setEnabled(timed and count < MAX_TIME_POINTS)
        self._btn_remove_point.setEnabled(timed and count > 1)
        hint = (
            f"For: {test}" if timed
            else "Select a row of a load test (Low Load or High Load) first."
        )
        self._btn_remove_point.setToolTip(hint)
        if timed and count >= MAX_TIME_POINTS:
            hint = f"A test can have at most {MAX_TIME_POINTS} time points (MES XML format)."
        self._btn_add_point.setToolTip(hint)

    def _rebuild(self, select_step: TestStep | None = None) -> None:
        self._rows = build_rows(self._all_steps)
        self._populate_table()
        self._apply_row_visibility(self._chk_show_all.isChecked())
        self._dirty = True
        if select_step is not None:
            for i, rd in enumerate(self._rows):
                if self._all_steps[rd.step_idx] is select_step:
                    self._table.selectRow(self._row_of[i])
                    self._table.scrollToItem(self._table.item(self._row_of[i], COL_TEST))
                    break
        self._update_point_buttons()

    def _add_time_point(self) -> None:
        test = self._selected_test()
        if test not in timed_tests(self._all_steps):
            return
        if not self._validate_and_apply_table():
            return
        points = time_points(self._all_steps, test)
        if len(points) >= MAX_TIME_POINTS:
            return
        elapsed = elapsed_ms(self._all_steps)
        ends = [max((elapsed[k] for k in p if k in elapsed), default=0.0) for p in points]
        last_t = ends[-1]
        step_ms = last_t - ends[-2] if len(ends) > 1 else last_t
        if step_ms <= 0:
            step_ms = _MS_PER_MIN
        new_t = last_t + step_ms
        number = len(points) + 1

        if len(points) == 1:
            # The singular XML form has no index; numbered from now on. A step
            # that was singular remembers it (SingleForm, written to the .tst),
            # and the copies below inherit it, so _remove_time_point restores
            # the form even after this version is saved and reopened.
            for k in points[0]:
                step = self._all_steps[k]
                if not step.report_index:
                    step.report_single_form = True
                step.report_index = 1

        copies = [copy.deepcopy(self._all_steps[k]) for k in points[-1]]
        timed_copy: TestStep | None = None
        for step in copies:
            step.report_index = number
            if step.report_time:
                step.report_time = _ms_to_uom(new_t, step.report_time_uom or "min")
                timed_copy = timed_copy or step
            for cmd in step.commands:
                if str(cmd.get("cmd", "")).strip().lower() == "delay" and cmd.get("args"):
                    cmd["args"][0] = str(int(round(step_ms)))
                    break
            retitle(step, new_t / _MS_PER_MIN)
        at = points[-1][-1] + 1
        self._all_steps[at:at] = copies
        self._origin[at:at] = [None] * len(copies)
        unique_names(self._all_steps)
        self._rebuild(select_step=timed_copy or copies[0])

    def _remove_time_point(self) -> None:
        test = self._selected_test()
        points = time_points(self._all_steps, test)
        if test not in timed_tests(self._all_steps) or len(points) <= 1:
            return
        if not self._validate_and_apply_table():
            return
        for k in sorted(points[-1], reverse=True):
            del self._all_steps[k]
            del self._origin[k]
        remaining = time_points(self._all_steps, test)
        if len(remaining) == 1 and test in self._single_form:
            for k in remaining[0]:
                self._all_steps[k].report_index = 0  # back to the original XML form
                self._all_steps[k].report_single_form = False
        last = remaining[-1]
        self._rebuild(select_step=self._all_steps[last[0]])

    # ------------------------------------------------------------------
    # Cell read helper
    # ------------------------------------------------------------------

    def _emit_monitor_dropped(self, step_name: str) -> None:
        """Warn that clearing limits also removed a step's continuous monitoring."""
        self._monitor_dropped.append(step_name)

    def _resync_time_points(self) -> None:
        """Recompute every `TimePoint` caption from the delays that precede it.

        `TimePoint 5 min` is only the label printed in the PDF/XML; `Delay` is
        what actually elapses. Nothing tied them together, so editing a duration
        here used to leave the old caption in place and ship a report claiming a
        measurement was taken at a time it was not.

        Delays are cumulative *within a test* -- High Load waits 5 min, then 10
        more, then 15 more, to land on t=5/15/30 -- so a step's time point is the
        running total of the delays since its own test began. The accumulator
        therefore resets on each new `Report` test: the spec's time points are
        measured from the start of that test, so the Low Load test's 1 minute
        must not push High Load's first point to t=6.

        Only steps that already declare a `TimePoint` are touched: the directive
        is what marks a step as a reported measurement point, and inventing one
        would add rows to the CAMSTAR XML. The existing unit is preserved, and a
        unit this method cannot convert is left alone rather than guessed at.

        Only delays on steps that belong to the reported test are counted (see
        `elapsed_ms`). The time written in the step names and groups of each
        point is updated to match (`retitle`).
        """
        elapsed = elapsed_ms(self._all_steps)
        for test in timed_tests(self._all_steps):
            for point in time_points(self._all_steps, test):
                end = max((elapsed[k] for k in point if k in elapsed), default=None)
                if end is None:
                    continue
                for k in point:
                    step = self._all_steps[k]
                    if step.report_time:
                        per = _MS_PER.get(step.report_time_uom.strip().lower())
                        if per is None or per <= 0:
                            continue
                        step.report_time = _ms_to_uom(end, step.report_time_uom)
                for k in point:
                    retitle(self._all_steps[k], end / _MS_PER_MIN)
        unique_names(self._all_steps)

    def _get_text(self, row: int, col: int) -> str:
        it = self._table.item(row, col)
        if it is None:
            return ""
        text = it.text().strip()
        return "" if text == NA else text

    # ------------------------------------------------------------------
    # Validation + write-back
    # ------------------------------------------------------------------

    def _validate_and_apply_table(self) -> bool:
        """Read table cells back into self._all_steps. Returns False on error."""
        self._monitor_dropped: list[str] = []
        delays_changed = False
        prev_end_min = 0.0
        current_test: str | None = None
        for i, rd in enumerate(self._rows):
            row = self._row_of[i]
            step = self._all_steps[rd.step_idx]
            label = f"Step {rd.step_idx + 1} ({self._display_name(step)})"

            # --- Value ---
            if rd.value_cmd_idx is not None:
                val_text = self._get_text(row, COL_VALUE)
                cmd_name = str(step.commands[rd.value_cmd_idx]["cmd"]).lower()
                if rd.value_kind == "numeric":
                    if not _is_float(val_text):
                        self._error(f"{label}: Value must be a number.")
                        return False
                    if cmd_name == "setresistance" and float(val_text) <= 0:
                        self._error(f"{label}: the resistance must be greater than 0 Ω.")
                        return False
                elif rd.value_kind == "onoff":
                    if val_text.lower() not in _ONOFF_VALUES:
                        self._error(f"{label}: Value must be 'on' or 'off'.")
                        return False
                    val_text = val_text.lower()
                args = step.commands[rd.value_cmd_idx]["args"]
                if rd.value_arg_idx < len(args):
                    args[rd.value_arg_idx] = val_text
                else:
                    args.append(val_text)

            # --- Min / Max ---
            if self._limits_apply(i):
                min_text = self._get_text(row, COL_MIN)
                max_text = self._get_text(row, COL_MAX)
                if step.has_limits and not (min_text and max_text):
                    # A limited measurement (the voltage) left with one side or
                    # none would pass anything -- not a valid test.
                    self._error(f"{label}: both Min and Max are required.")
                    return False
                try:
                    min_val = float(min_text) if min_text else None
                except ValueError:
                    self._error(f"{label}: Min must be a number.")
                    return False
                try:
                    max_val = float(max_text) if max_text else None
                except ValueError:
                    self._error(f"{label}: Max must be a number.")
                    return False
                if min_val is not None and max_val is not None and min_val > max_val:
                    self._error(
                        f"{label}: Min ({min_val:g}) must not be greater than Max ({max_val:g})."
                    )
                    return False
                step.min_val = min_val
                step.max_val = max_val

            # --- Time ---
            # Entered as minutes from the start of the step's test; stored as
            # the step's own Delay (the difference from the previous point).
            # Trailing monitoring bounds are re-derived from Min/Max: they
            # police the same window during the wait, and letting them drift
            # would mean continuous monitoring enforced a different range than
            # the step's own pass/fail.
            test = (step.report_test or "").strip()
            if test and test != current_test:
                current_test, prev_end_min = test, 0.0
            if rd.delay_cmd_idx is not None:
                time_text = self._get_text(row, COL_TIME)
                try:
                    minutes = float(time_text)
                except ValueError:
                    self._error(f"{label}: Time must be a number of minutes.")
                    return False
                if test:
                    if minutes <= prev_end_min:
                        self._error(
                            f"{label}: Time must be later than the previous time point "
                            f"({prev_end_min:g} min)."
                        )
                        return False
                    delay_ms = int(round((minutes - prev_end_min) * _MS_PER_MIN))
                    prev_end_min = minutes
                else:
                    if minutes <= 0:
                        self._error(f"{label}: Time must be greater than 0.")
                        return False
                    delay_ms = int(round(minutes * _MS_PER_MIN))
                args = step.commands[rd.delay_cmd_idx]["args"]
                monitored = len(args) >= 3
                if args and _is_float(args[0]) and int(round(float(args[0]))) != delay_ms:
                    delays_changed = True
                new_args = [str(delay_ms)]
                if monitored and step.min_val is not None and step.max_val is not None:
                    new_args += [_fmt_num(step.min_val), _fmt_num(step.max_val)]
                elif monitored:
                    # Limits were cleared, so there is nothing to monitor against.
                    self._emit_monitor_dropped(step.name)
                step.commands[rd.delay_cmd_idx]["args"] = new_args

            # --- Channel ---
            if rd.channel_cmd_idx is not None:
                ch_text = self._get_text(row, COL_CHANNEL)
                try:
                    channel = int(ch_text)
                except ValueError:
                    channel = 0
                if channel < 1:
                    self._error(f"{label}: Channel must be a whole number from 1.")
                    return False
                args = step.commands[rd.channel_cmd_idx]["args"]
                if args:
                    args[0] = str(channel)
                else:
                    args.append(str(channel))

            # --- Crit ---
            crit_item = self._table.item(row, COL_CRIT)
            if crit_item is not None:
                step.is_critical = crit_item.checkState() == Qt.CheckState.Checked

        # Only when a duration actually moved. Running unconditionally meant
        # merely opening the editor and pressing Save rewrote `report_time` on
        # untouched steps -- committed as a new script version and audit-logged
        # as a deliberate edit. Delays are final by this point, so one pass here
        # is enough.
        if delays_changed:
            self._resync_time_points()

        if self._monitor_dropped:
            QMessageBox.warning(
                self,
                "Continuous monitoring removed",
                "These steps had continuous voltage monitoring during their wait, "
                "but their limits were cleared, so monitoring has been removed:\n\n"
                + "\n".join(f"  • {name}" for name in self._monitor_dropped)
                + "\n\nRe-enter Min and Max to restore it.",
            )
        return True

    # ------------------------------------------------------------------
    # Change summary (LIM-001 / LIM-002)
    # ------------------------------------------------------------------

    @staticmethod
    def _step_fields(steps: list[TestStep]) -> list[dict[str, str]]:
        rows = build_rows(steps)
        elapsed = elapsed_ms(steps)
        out: list[dict[str, str]] = []
        for rd in rows:
            step = steps[rd.step_idx]
            value = ""
            if rd.value_cmd_idx is not None:
                args = step.commands[rd.value_cmd_idx]["args"]
                value = str(args[rd.value_arg_idx]) if rd.value_arg_idx < len(args) else ""
            channel = ""
            if rd.channel_cmd_idx is not None:
                args = step.commands[rd.channel_cmd_idx]["args"]
                channel = str(args[0]) if args else ""
            out.append({
                "Value": value,
                "Min": _fmt_num(step.min_val) if step.min_val is not None else NA,
                "Max": _fmt_num(step.max_val) if step.max_val is not None else NA,
                "Time (min)": (
                    _fmt_num(elapsed[rd.step_idx] / _MS_PER_MIN) if rd.step_idx in elapsed else NA
                ),
                "Channel": channel,
                "Crit": "Yes" if step.is_critical else "No",
            })
        return out

    def _point_label(self, step: TestStep, steps: list[TestStep]) -> str:
        idx = step.report_index or 1
        when = ""
        for other in steps:
            if (
                other.report_test == step.report_test
                and (other.report_index or 1) == idx
                and other.report_time
            ):
                when = f" ({other.report_time} {other.report_time_uom or 'min'})"
                break
        return f"{step.report_test}: t{idx}{when}"

    def describe_changes(self) -> list[str]:
        """One line per changed field, added or removed time point."""
        lines: list[str] = []
        before = self._step_fields(self._orig_steps)
        after = self._step_fields(self._all_steps)
        for new_idx, orig_idx in enumerate(self._origin):
            if orig_idx is None:
                continue
            step = self._all_steps[new_idx]
            name = self._display_name(step)
            test = (step.report_test or "").strip()
            label = f"{test} - {name}" if test and not name.startswith(test) else name
            for key, old in before[orig_idx].items():
                new = after[new_idx][key]
                if old != new:
                    lines.append(f"{label}: {key} {old} → {new}")
        kept = {o for o in self._origin if o is not None}
        for k, step in enumerate(self._orig_steps):
            if k not in kept and step.report_time:
                lines.append(f"Removed time point {self._point_label(step, self._orig_steps)}")
        for k, step in enumerate(self._all_steps):
            if self._origin[k] is None and step.report_time:
                lines.append(f"Added time point {self._point_label(step, self._all_steps)}")
        return lines

    # ------------------------------------------------------------------
    # Serialization helpers
    # ------------------------------------------------------------------

    def _serialize_steps(self, steps: list[TestStep]) -> str:
        return self._script_manager.serialize_ordered_steps(steps, metadata=self._metadata)

    def _serialize(self) -> str:
        return self._serialize_steps(self._all_steps)

    def _error(self, msg: str) -> None:
        QMessageBox.warning(self, "Limits", msg)

    # ------------------------------------------------------------------
    # Button handlers
    # ------------------------------------------------------------------

    def _on_save(self) -> None:
        if not self._validate_and_apply_table():
            return
        content = self._serialize()
        if content == self._orig_content:
            QMessageBox.information(self, "Limits", "Nothing was changed - no new version is needed.")
            return
        changes = self.describe_changes() or ["Other changes to the test script."]

        existing = [
            str(v["version_name"])
            for v in self._db.list_test_versions()
            if str(v["test_name"]) == self._catalog_test_name
        ]
        confirm = _ConfirmSaveDialog(
            self._catalog_test_name, self._catalog_version, changes, existing, parent=self
        )
        if confirm.exec() != QDialog.DialogCode.Accepted:
            return
        new_ver = confirm.version_name

        try:
            self._db.add_test_version(
                self._catalog_test_name,
                self._catalog_uut_type,
                new_ver,
                content,
                self._username,
            )
        except Exception as exc:
            self._error(f"Save failed:\n{exc}")
            return

        try:
            summary = "; ".join(changes)
            self._db.log_audit_action(
                "Saved limits as new version",
                username=self._username,
                employee_id=self._employee_id,
                details=(
                    f"test={self._catalog_test_name!r} "
                    f"new_version={new_ver!r} "
                    f"from={self._catalog_version!r} "
                    f"activated={'yes' if confirm.activate else 'no'} "
                    f"changes: {summary[:1500]}"
                ),
            )
        except Exception:
            pass

        self._saved = (new_ver, content)
        self._activate = confirm.activate
        if confirm.activate:
            text = (
                f"Saved as version {new_ver!r} for {self._catalog_test_name!r}.\n"
                "It is now the active test."
            )
        else:
            text = (
                f"Saved as version {new_ver!r} for {self._catalog_test_name!r}.\n"
                f"The active test is still {self._catalog_version!r}. "
                f"To use {new_ver!r}, choose it in Select Test."
            )
        QMessageBox.information(self, "Limits", text)
        self.accept()
