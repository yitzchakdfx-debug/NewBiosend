"""Configure the station — hardware backend, load address, report folders, load S/Ns.

Admin sees everything. Maintenance sees only the load module section and may
only choose each channel's S/N from the Admin's approved list
(`Capability.SELECT_LOAD_SERIALS`); adding or deleting list entries is
`Capability.MANAGE_LOAD_SERIALS`.

Customer GUI review (2026-11-30): "Check connection" (the load) and "Check
folder" (the MES folder) show a visible result, run once when the dialog opens
and on each click, and every result is written to the audit log as objective
evidence. The load check is never made during a test run.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from config import HARDWARE_BACKEND, PRODIGIT_VISA_RESOURCE, SIMULATED_BACKENDS, XML_EXPORT_DIR
from drivers.factory import (
    BACKEND_SETTING_KEY,
    LOAD_RESOURCE_KEY,
    LOAD_SERIAL_LIST_KEY,
    RESULTS_DIR_KEY,
    UUT_TYPES_KEY,
    XML_DIR_KEY,
    load_serial_key,
)
from logic import load_serials as load_serial_config
from logic import report_paths
from logic import uut_types as uut_type_config
from logic.database_manager import DatabaseManager
from logic.roles import Capability, can
from ui.views.mes_dialogs import MesAccessProbe
from ui.widgets.link_led import (
    PingProbe,
    find_usb_load_port,
    host_from_visa,
    port_from_visa,
    serial_load_state,
)

#: Colours of the check results (green / red / neutral grey).
_STATUS_STYLE = {
    "ok": "color: #16a34a; font-weight: bold;",
    "bad": "color: #dc2626; font-weight: bold;",
    "neutral": "color: gray;",
}

#: Label shown to the admin -> value stored. An empty stored value means "no
#: override, follow `.env`" -- both resolvers in `drivers.factory` fall through on
#: it -- which is what lets an admin undo a choice instead of shadowing the file
#: for good. The other accepted aliases ("simulator"/"demo", "visa"/"usb") are
#: not offered: they behave identically to the two below and would only confuse.
_USE_ENV = ""
_BACKEND_CHOICES: tuple[tuple[str, str], ...] = (
    ("Simulator (no hardware)", "mock"),
    ("Prodigit 3300G / 3316G (real hardware)", "prodigit"),
)


def _section(root: QVBoxLayout, title: str) -> QVBoxLayout:
    """A titled box for one part of the window; returns its layout.

    The window used bold labels and lines between the parts; a box per part is
    easier to scan (tidied 2026-12-01, the texts are unchanged).
    """
    box = QGroupBox(title)
    layout = QVBoxLayout(box)
    layout.setContentsMargins(10, 8, 10, 8)
    layout.setSpacing(6)
    root.addWidget(box)
    return layout


def _note(label: QLabel) -> QLabel:
    """A help text: wrapped, smaller and grey, so the controls stand out."""
    label.setWordWrap(True)
    label.setObjectName("conn_note")
    label.setStyleSheet("color: gray; font-size: 9pt;")
    return label


class ConnectionsDialog(QDialog):
    def __init__(
        self, username: str, employee_id: str, role: str, parent=None, *, run_active: bool = False
    ) -> None:
        super().__init__(parent)
        self._db = DatabaseManager()
        self._username = username
        self._employee_id = employee_id
        #: A test run is using the load: its one TCP connection must not be
        #: touched, so "Check connection" is disabled.
        self._run_active = run_active
        #: Backend, load address and report folders (Admin).
        self._can_station = can(role, Capability.EDIT_CONNECTIONS)
        #: Adding / deleting entries of the S/N list (Admin).
        self._can_manage_serials = can(role, Capability.MANAGE_LOAD_SERIALS)

        self.setWindowTitle("Connections" if self._can_station else "Connections - Load modules")
        self.resize(560, 420)

        outer = QVBoxLayout(self)
        # The sections scroll; Save / Cancel stay below them. On a small screen
        # the Admin's dialog is taller than the screen, and without the scroll
        # Qt squashed every row and cut the buttons in half.
        scroll = QScrollArea()
        scroll.setObjectName("conn_scroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content.setObjectName("conn_contents")
        scroll.setStyleSheet(
            "QScrollArea#conn_scroll, QWidget#conn_contents { background: transparent; border: none; }"
        )
        root = QVBoxLayout(content)
        root.setContentsMargins(0, 0, 4, 0)

        # Both controls are seeded from the STORED override, not from the
        # effective value. Seeding from the effective value looked friendlier but
        # meant merely opening this dialog and pressing Save copied the `.env`
        # settings into the database, shadowing the file permanently with no way
        # back. The `.env` value is shown as the placeholder / "keep" label
        # instead, so the admin can still see what is in force.
        stored_settings = self._db.list_instrument_connections()

        if self._can_station:
            self._build_station_sections(root, stored_settings)

        self._build_load_modules(root, stored_settings)
        if self._can_station:
            self._build_uut_types(root, stored_settings)
        root.addStretch(1)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)
        self._fit_to_screen(content, buttons)

        if self._can_station:
            # Once on opening, after the window is shown (both run off the GUI thread).
            QTimer.singleShot(0, self._check_load)
            QTimer.singleShot(0, self._check_xml)

    # --- Admin: hardware and report folders ------------------------------------

    def _build_station_sections(self, root: QVBoxLayout, stored_settings: dict[str, str]) -> None:
        # `drivers.factory` resolves the backend once per process and caches it,
        # so saving here genuinely takes effect only on the next launch -- which
        # is what the note below promises. That is not merely cosmetic: the 3300G
        # accepts one TCP connection, and the exit `loadoff` safety path builds a driver of its own. A mid-session
        # change would let that path command a simulator and report "load off"
        # while a real load stayed energized with a UUT attached.
        hw = _section(root, "Hardware")
        backend_form = QFormLayout()
        backend_form.setContentsMargins(0, 4, 0, 4)
        backend_form.setHorizontalSpacing(12)

        self._combo_backend = QComboBox()
        self._combo_backend.setObjectName("conn_backend")
        self._combo_backend.addItem(
            f"Use .env default  ({HARDWARE_BACKEND})", _USE_ENV
        )
        for label, value in _BACKEND_CHOICES:
            self._combo_backend.addItem(label, value)
        self._initial_backend = stored_settings.get(BACKEND_SETTING_KEY, "").strip().lower()
        idx = self._combo_backend.findData(self._initial_backend)
        # An unrecognised stored value (hand-edited row, older build) is not
        # silently normalised to a real choice -- it resolves to `.env` anyway,
        # so show that.
        self._combo_backend.setCurrentIndex(idx if idx >= 0 else 0)
        backend_form.addRow("Backend", self._combo_backend)

        self._edit_load = QLineEdit()
        self._edit_load.setObjectName("conn_load_resource")
        env_addr = PRODIGIT_VISA_RESOURCE.strip()
        self._edit_load.setPlaceholderText(
            f"e.g. 192.168.16.123   (blank = use .env: {env_addr or 'auto-discover USB'})"
        )
        self._edit_load.setToolTip(
            "LAN: the load's IP, e.g. 192.168.16.123 (port 4001 is added)\n"
            "USB as a COM port: COM3\n"
            "A full VISA string also works, e.g. TCPIP0::192.168.16.123::4001::SOCKET"
        )
        self._initial_load = stored_settings.get(LOAD_RESOURCE_KEY, "").strip()
        self._edit_load.setText(self._initial_load)
        # Shows what the program will actually use, so a plain IP is visibly
        # completed to the VISA form pyvisa needs.
        self._load_effective = QLabel()
        self._load_effective.setObjectName("conn_load_effective")
        self._edit_load.textChanged.connect(self._show_effective_load)
        self._show_effective_load(self._initial_load)
        load_box = QWidget()
        load_layout = QVBoxLayout(load_box)
        load_layout.setContentsMargins(0, 0, 0, 0)
        load_layout.setSpacing(2)
        load_layout.addWidget(self._edit_load)
        load_layout.addWidget(self._load_effective)
        # Customer GUI review: a visible, objective connection result.
        check_row = QHBoxLayout()
        self._btn_check_load = QPushButton("Check connection")
        self._btn_check_load.setObjectName("conn_load_check")
        self._btn_check_load.setAutoDefault(False)
        self._btn_check_load.clicked.connect(self._check_load)
        check_row.addWidget(self._btn_check_load)
        self._load_status = QLabel()
        self._load_status.setObjectName("conn_load_status")
        self._load_status.setWordWrap(True)
        check_row.addWidget(self._load_status, 1)
        load_layout.addLayout(check_row)
        backend_form.addRow("Electronic load address", load_box)
        hw.addLayout(backend_form)
        self._ping = PingProbe(self)
        self._ping.result.connect(self._on_load_checked)
        self._load_checking = False
        self._load_checked = ""
        if self._run_active:
            self._btn_check_load.setEnabled(False)
        # A result belongs to the address it was made for: an edit clears it.
        self._edit_load.textChanged.connect(lambda _t: self._load_changed())
        self._combo_backend.currentIndexChanged.connect(lambda _i: self._load_changed())

        note = QLabel(
            "Backend changes take effect after the application restarts. "
            "Leave a field empty to restore the default .env value shown in gray."
        )
        hw.addWidget(_note(note))

        # Applied to the next report (no restart). A network share works; a UNC
        # path is preferred, as a mapped drive letter may not exist for every
        # session. If the folder is unreachable when a report is written, the
        # report is saved locally and the operator is told (ReportGenerator).
        reports = _section(root, "Reports")
        reports_form = QFormLayout()
        reports_form.setContentsMargins(0, 4, 0, 4)
        reports_form.setHorizontalSpacing(12)
        self._initial_results = stored_settings.get(RESULTS_DIR_KEY, "").strip()
        self._initial_xml = stored_settings.get(XML_DIR_KEY, "").strip()
        self._edit_results = QLineEdit(self._initial_results)
        self._edit_results.setObjectName("conn_results_dir")
        self._edit_results.setPlaceholderText(f"blank = {report_paths.local_results_dir()}")
        self._edit_xml = QLineEdit(self._initial_xml)
        self._edit_xml.setObjectName("conn_xml_dir")
        self._edit_xml.setPlaceholderText(
            "the CAMSTAR folder, e.g. \\\\server\\camstar\\in  (blank = XML_EXPORT_DIR in .env)"
        )
        self._edit_xml.setToolTip(
            "The XML transfer service sends every XML report here, checks the copy,\n"
            "then moves the local file from Pending to Transferred. Retried every 60 s."
        )
        # What the old note said about this folder, kept where it belongs.
        self._edit_results.setToolTip(
            "Takes effect on the next report.\n"
            "For a shared network folder prefer a path like \\\\server\\share\\reports.\n"
            "If it is unreachable when a report is written, the report is saved\n"
            "locally and you are told."
        )
        self._btn_check_xml = QPushButton("Check folder")
        self._btn_check_xml.setObjectName("conn_xml_check")
        self._btn_check_xml.setAutoDefault(False)
        self._btn_check_xml.clicked.connect(self._check_xml)
        self._xml_status = QLabel()
        self._xml_status.setObjectName("conn_xml_status")
        self._xml_status.setWordWrap(True)
        reports_form.addRow("Reports folder", self._folder_row(self._edit_results))
        xml_box = QWidget()
        xml_layout = QVBoxLayout(xml_box)
        xml_layout.setContentsMargins(0, 0, 0, 0)
        xml_layout.setSpacing(2)
        xml_layout.addWidget(self._folder_row(self._edit_xml, self._btn_check_xml))
        xml_layout.addWidget(self._xml_status)
        reports_form.addRow("MES folder (XML transfer)", xml_box)
        reports.addLayout(reports_form)
        self._mes_probe = MesAccessProbe(self)
        self._mes_probe.result.connect(self._on_xml_checked)
        self._xml_checking = False
        self._xml_checked = ""
        self._edit_xml.textChanged.connect(lambda _t: self._xml_changed())
        reports_note = QLabel(
            "Reports are saved locally in the Reports folder. XML reports are then "
            "transferred to the MES folder. If the MES folder is unavailable, XML "
            "reports remain in the local Pending folder until transfer succeeds."
        )
        reports.addWidget(_note(reports_note))

    # --- Load module serial numbers -------------------------------------------

    def _build_load_modules(self, root: QVBoxLayout, stored_settings: dict[str, str]) -> None:
        # The 3316G cannot report its serial over the link, so each channel's
        # S/N is chosen here from a list the Admin keeps (typed once from the
        # module labels). Choosing only from the list keeps typos out of the
        # reports (PDF header and XML ChannelID); applies to the next run.
        modules = _section(root, "Load modules (3316G)")
        self._serial_list: list[str] = load_serial_config.serial_list(stored_settings)
        self._initial_list: list[str] = list(self._serial_list)
        #: The list row is written on the first save even if unchanged, so the
        #: values seeded from the channels are kept once a channel moves on.
        self._list_stored = bool(stored_settings.get(LOAD_SERIAL_LIST_KEY, "").strip())

        serials_form = QFormLayout()
        serials_form.setContentsMargins(0, 4, 0, 4)
        serials_form.setHorizontalSpacing(12)
        self._serial_combos: dict[int, QComboBox] = {}
        self._initial_serials: dict[int, str] = {}
        for slot in range(1, load_serial_config.channel_count() + 1):
            initial = stored_settings.get(load_serial_key(slot), "").strip()
            combo = QComboBox()
            combo.setObjectName(f"conn_load_serial_{slot}")
            self._serial_combos[slot] = combo
            self._initial_serials[slot] = initial
            serials_form.addRow(f"CH{slot} S/N", combo)
            self._fill_combo(slot, initial)
            combo.currentIndexChanged.connect(lambda _i: self._mark_taken_serials())
        self._mark_taken_serials()
        modules.addLayout(serials_form)

        if self._can_manage_serials:
            modules.addWidget(QLabel("Serial number list"))
            self._list_widget = QListWidget()
            self._list_widget.setObjectName("conn_serial_list")
            self._list_widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            self._list_widget.setMaximumHeight(80)
            self._list_widget.addItems(self._serial_list)
            modules.addWidget(self._list_widget)

            row = QHBoxLayout()
            self._edit_new_serial = QLineEdit()
            self._edit_new_serial.setObjectName("conn_serial_new")
            self._edit_new_serial.setPlaceholderText("New serial number, from the module label")
            self._edit_new_serial.setMaxLength(load_serial_config.MAX_SERIAL_LEN)
            # Enter adds the number instead of saving and closing the dialog.
            self._edit_new_serial.installEventFilter(self)
            row.addWidget(self._edit_new_serial, 1)
            btn_add = QPushButton("Add to list")
            btn_add.setObjectName("conn_serial_add")
            btn_add.setAutoDefault(False)
            btn_add.clicked.connect(self._add_serial)
            row.addWidget(btn_add)
            btn_delete = QPushButton("Delete from list")
            btn_delete.setObjectName("conn_serial_delete")
            btn_delete.setAutoDefault(False)
            btn_delete.clicked.connect(self._delete_serial)
            row.addWidget(btn_delete)
            modules.addLayout(row)
            note_text = (
                "Choose each 3316G module's serial number as shown on its label. It "
                "will appear in the report for the UUT tested on the corresponding "
                "channel. Add a new module to the list first. Changes take effect "
                "on the next test run."
            )
        else:
            note_text = (
                "Choose each 3316G module's serial number as shown on its label. It "
                "will appear in the report for the UUT tested on the corresponding "
                "channel. A module not in the list must be added by an Admin. "
                "Changes take effect on the next test run."
            )
        serials_note = QLabel(note_text)
        modules.addWidget(_note(serials_note))
        # The same S/N on two channels is refused on Save, but a similar one
        # (a typo, two digits swapped) is not - asked to be stated (2026-12-01).
        similar = QLabel(
            "Note: the same serial number cannot be chosen for two channels, but a "
            "similar one can (for example two digits swapped). Compare each S/N with "
            "the label on its module before saving."
        )
        similar.setObjectName("conn_serial_warning")
        similar.setWordWrap(True)
        similar.setStyleSheet("color: #b45309; font-size: 9pt;")
        modules.addWidget(similar)

    # --- Admin: UUT types (product models) --------------------------------------

    def _build_uut_types(self, root: QVBoxLayout, stored_settings: dict[str, str]) -> None:
        """The product models offered in Batch Setup and Import .tst (2026-12-01).

        The `.env` types stay fixed; an Admin adds more here. Stored on Save.
        """
        types = _section(root, "UUT types")
        self._uut_added: list[str] = uut_type_config.added_uut_types(stored_settings)
        self._initial_uut_added: list[str] = list(self._uut_added)
        self._uut_list = QListWidget()
        self._uut_list.setObjectName("conn_uut_list")
        self._uut_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._uut_list.setMaximumHeight(80)
        types.addWidget(self._uut_list)
        row = QHBoxLayout()
        self._edit_new_uut = QLineEdit()
        self._edit_new_uut.setObjectName("conn_uut_new")
        self._edit_new_uut.setPlaceholderText("New UUT type, e.g. EM-5406-01")
        self._edit_new_uut.setMaxLength(uut_type_config.MAX_UUT_TYPE_LEN)
        # Enter adds the type instead of saving and closing the dialog.
        self._edit_new_uut.installEventFilter(self)
        row.addWidget(self._edit_new_uut, 1)
        btn_add = QPushButton("Add type")
        btn_add.setObjectName("conn_uut_add")
        btn_add.setAutoDefault(False)
        btn_add.clicked.connect(self._add_uut_type)
        row.addWidget(btn_add)
        btn_delete = QPushButton("Delete type")
        btn_delete.setObjectName("conn_uut_delete")
        btn_delete.setAutoDefault(False)
        btn_delete.clicked.connect(self._delete_uut_type)
        row.addWidget(btn_delete)
        types.addLayout(row)
        types.addWidget(_note(QLabel(
            "Product models offered in Batch Setup and in Import .tst. Types marked "
            "(.env) come from the .env file and cannot be deleted here; a type used "
            "by a test version cannot be deleted. Changes take effect after Save."
        )))
        self._refresh_uut_list()

    def _refresh_uut_list(self) -> None:
        self._uut_list.clear()
        for name in uut_type_config.env_uut_types():
            item = QListWidgetItem(f"{name}   (.env)")
            item.setData(Qt.ItemDataRole.UserRole, "")  # not deletable here
            self._uut_list.addItem(item)
        for name in self._uut_added:
            item = QListWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, name)
            self._uut_list.addItem(item)

    def _add_uut_type(self) -> None:
        text = self._edit_new_uut.text().strip()
        existing = uut_type_config.env_uut_types() + self._uut_added
        problem = uut_type_config.uut_type_problem(text, existing)
        if problem:
            QMessageBox.information(self, "UUT types", problem)
            return
        self._uut_added.append(text)
        self._edit_new_uut.clear()
        self._refresh_uut_list()

    def _delete_uut_type(self) -> None:
        item = self._uut_list.currentItem()
        if item is None:
            QMessageBox.information(self, "UUT types", "Select a UUT type in the list first.")
            return
        name = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not name:
            QMessageBox.information(
                self, "UUT types",
                "This type comes from the .env file (UUT_TYPES) and cannot be deleted here.",
            )
            return
        used = [
            f"{r['test_name']} {r['version_name']}"
            for r in self._db.list_test_versions()
            if str(r.get("uut_type", "")).strip().casefold() == name.casefold()
        ]
        if used:
            QMessageBox.information(
                self, "UUT types",
                f"{name} is used by the test version(s): {', '.join(used)}.\n\n"
                "It is kept for traceability.",
            )
            return
        choice = QMessageBox.question(
            self, "UUT types", f"Delete {name} from the list?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return
        self._uut_added.remove(name)
        self._refresh_uut_list()

    def _fill_combo(self, slot: int, selected: str) -> None:
        """Refill channel `slot`'s choices from the list, keeping `selected`."""
        combo = self._serial_combos[slot]
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(f"(not set - {load_serial_config.env_serial(slot)} from .env)", "")
        for serial in self._serial_list:
            combo.addItem(serial, serial)
        idx = combo.findData(selected)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)

    def _mark_taken_serials(self) -> None:
        """Grey out, in each channel's list, the S/Ns chosen on the other channels.

        One module sits on one channel, so the same S/N cannot even be picked
        twice (2026-12-01; before, it was only refused on Save, which stays as
        a safety net). A value already stored twice stays shown until changed.
        """
        chosen = {slot: str(c.currentData() or "") for slot, c in self._serial_combos.items()}
        for slot, combo in self._serial_combos.items():
            model = combo.model()
            for i in range(combo.count()):
                serial = str(combo.itemData(i) or "")
                owners = [
                    s for s, value in chosen.items()
                    if s != slot and serial and value.casefold() == serial.casefold()
                ]
                item = model.item(i) if hasattr(model, "item") else None
                if item is None:
                    continue
                item.setEnabled(not owners)
                item.setToolTip(f"Chosen for CH{owners[0]}" if owners else "")

    def _refresh_serial_choices(self) -> None:
        for slot, combo in self._serial_combos.items():
            self._fill_combo(slot, str(combo.currentData() or ""))
        self._mark_taken_serials()
        self._list_widget.clear()
        self._list_widget.addItems(self._serial_list)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt API)
        if event.type() == QEvent.Type.KeyPress and event.key() in (
            Qt.Key.Key_Return, Qt.Key.Key_Enter
        ):
            if obj is getattr(self, "_edit_new_serial", None):
                self._add_serial()
                return True
            if obj is getattr(self, "_edit_new_uut", None):
                self._add_uut_type()
                return True
        return super().eventFilter(obj, event)

    def _add_serial(self) -> None:
        text = self._edit_new_serial.text().strip()
        problem = load_serial_config.serial_problem(text, self._serial_list)
        if problem:
            QMessageBox.information(self, "Serial number list", problem)
            return
        self._serial_list.append(text)
        self._edit_new_serial.clear()
        self._refresh_serial_choices()

    def _delete_serial(self) -> None:
        item = self._list_widget.currentItem()
        if item is None:
            QMessageBox.information(self, "Serial number list", "Select a serial number in the list first.")
            return
        serial = item.text()
        in_use = [f"CH{s}" for s, c in self._serial_combos.items() if c.currentData() == serial]
        if in_use:
            QMessageBox.information(
                self,
                "Serial number list",
                f"{serial} is chosen for {', '.join(in_use)}. "
                "Choose another serial number there first.",
            )
            return
        choice = QMessageBox.question(
            self,
            "Serial number list",
            f"Delete {serial} from the list?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return
        self._serial_list.remove(serial)
        self._refresh_serial_choices()

    # --- helpers ----------------------------------------------------------------

    def _fit_to_screen(self, content: QWidget, buttons: QWidget) -> None:
        """Size to the content, but never larger than the screen (it scrolls then).

        Wider for the Admin, whose MES row also has a "Check folder" button.
        """
        margins = self.layout().contentsMargins()
        scrollbar = self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
        width = max(
            640 if self._can_station else 560,
            content.sizeHint().width() + scrollbar + margins.left() + margins.right(),
        )
        height = (
            content.sizeHint().height()
            + buttons.sizeHint().height()
            + self.layout().spacing()
            + margins.top()
            + margins.bottom()
        )
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            width = min(width, int(avail.width() * 0.95))
            # Leaves room for the title bar.
            height = min(height, int(avail.height() * 0.90))
        self.resize(width, height)

    def _show_effective_load(self, text: str) -> None:
        from drivers.visa_address import normalize_resource

        value = normalize_resource(text.strip() or PRODIGIT_VISA_RESOURCE.strip())
        self._load_effective.setText(f"→ {value}" if value else "→ auto-discover (USB)")

    def _folder_row(self, edit: QLineEdit, extra: QPushButton | None = None) -> QWidget:
        """A path field with a Browse... button (and `extra`, e.g. Check folder)."""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(edit, 1)
        browse = QPushButton("Browse...")
        browse.setAutoDefault(False)
        browse.clicked.connect(lambda: self._browse(edit))
        layout.addWidget(browse)
        if extra is not None:
            layout.addWidget(extra)
        return row

    # --- Check connection / Check folder (customer GUI review) ----------------

    @staticmethod
    def _set_status(label: QLabel, kind: str, text: str) -> None:
        label.setText(text)
        label.setStyleSheet(_STATUS_STYLE[kind])

    def _audit_check(self, action: str, details: str) -> None:
        """Every check result is evidence: who, when, which address, what result."""
        try:
            self._db.log_audit_action(
                action, username=self._username, employee_id=self._employee_id, details=details
            )
        except Exception:
            pass

    def _load_resource(self) -> str:
        """The address being configured: the field, else `.env` (full VISA form)."""
        from drivers.visa_address import normalize_resource

        return normalize_resource(self._edit_load.text().strip() or PRODIGIT_VISA_RESOURCE.strip())

    def _load_changed(self) -> None:
        if self._run_active:
            return
        if not self._load_checking and self._load_status.text():
            self._set_status(self._load_status, "neutral", "Connection status: not checked - press Check connection.")

    def _check_load(self) -> None:
        if self._load_checking:
            return
        if self._run_active:
            self._set_status(
                self._load_status, "neutral",
                "Connection status: not available during a test run.",
            )
            return
        backend = (str(self._combo_backend.currentData() or "") or HARDWARE_BACKEND).strip().lower()
        if backend in SIMULATED_BACKENDS:
            self._set_status(self._load_status, "neutral", "Simulator - no hardware to check.")
            return
        resource = self._load_resource()
        if not resource:
            # The run auto-discovers the load on USB; show whether it is there.
            port = find_usb_load_port()
            now = f"{datetime.now():%H:%M:%S}"
            state, why = serial_load_state(port) if port else ("down", "")
            if state == "ok":
                self._set_status(
                    self._load_status, "ok",
                    f"Connection status: Connected - USB load on {port}, found automatically ({now})",
                )
            elif port:
                self._set_status(
                    self._load_status, "bad",
                    f"Connection status: Not answering - {why} ({now})",
                )
            else:
                self._set_status(
                    self._load_status, "bad",
                    "Connection status: Not detected - no USB load found; check the USB "
                    f"cable and the load's power, or enter the load's address ({now})",
                )
            self._audit_check(
                "Connections check - electronic load",
                f"USB auto-discovery: {port or 'not found'}" + (f"; {why}" if why else ""),
            )
            return
        self._load_checking = True
        self._load_checked = resource
        self._btn_check_load.setEnabled(False)
        self._set_status(self._load_status, "neutral", "Checking...")
        host = host_from_visa(resource)
        if host:
            self._ping.probe(host, port_from_visa(resource))
        else:
            self._ping.probe_resource(resource)  # USB / COM: present? (never opened)

    def _on_load_checked(self, state: str) -> None:
        self._load_checking = False
        self._btn_check_load.setEnabled(not self._run_active)
        resource = self._load_checked
        host, port = host_from_visa(resource), port_from_visa(resource)
        where = f"{host}:{port}" if host and port else (host or resource)
        now = f"{datetime.now():%H:%M:%S}"
        if state == "ok":
            kind = "ok"
            result = "Connected" if host else "Detected"
            text = f"Connection status: {result} ({where}, {now})"
        elif state == "port":
            kind = "bad"
            result = f"Not answering on port {port}"
            text = (
                f"Connection status: {result} - switch the 3300G off and on "
                f"({host}, {now})"
            )
        else:
            kind = "bad"
            result = "Not detected"
            # A COM port can be listed with the load switched off: say why.
            why = f"no reply from {host}" if host else (self._ping.detail or f"{resource} is not connected")
            text = f"Connection status: {result} - {why} ({now})"
        self._set_status(self._load_status, kind, text)
        self._audit_check("Connections check - electronic load", f"{result}; {resource}")

    def _xml_changed(self) -> None:
        if not self._xml_checking and self._xml_status.text():
            self._set_status(self._xml_status, "neutral", "Not checked - press Check folder.")

    def _xml_folder(self) -> Path | None:
        """The MES folder being configured: the field, else `XML_EXPORT_DIR`, else None."""
        text = self._edit_xml.text().strip() or XML_EXPORT_DIR.strip()
        return Path(text) if text else None

    def _check_xml(self) -> None:
        if self._xml_checking:
            return
        folder = self._xml_folder()
        if folder is None:
            self._set_status(
                self._xml_status, "bad",
                "Not set - XML reports will remain in the local Pending folder.",
            )
            self._audit_check("Connections check - MES folder", "Not set")
            return
        self._xml_checking = True
        self._xml_checked = str(folder)
        self._btn_check_xml.setEnabled(False)
        self._set_status(self._xml_status, "neutral", f"Checking {folder} ...")
        self._mes_probe.start(folder)  # write, read back, delete a test file

    def _on_xml_checked(self, ok: bool, reason: str) -> None:
        self._xml_checking = False
        self._btn_check_xml.setEnabled(True)
        now = f"{datetime.now():%H:%M:%S}"
        if ok:
            self._set_status(
                self._xml_status, "ok",
                f"Available - folder exists and is writable (checked {now}).",
            )
            self._audit_check("Connections check - MES folder", f"Available; {self._xml_checked}")
            return
        self._set_status(
            self._xml_status, "bad",
            f"Not available: {reason.rstrip('.')}. XML reports will remain in the local "
            f"Pending folder until the MES folder is reachable. (checked {now})",
        )
        self._audit_check("Connections check - MES folder", f"Not available; {reason}")

    def _browse(self, edit: QLineEdit) -> None:
        start = edit.text().strip() or str(report_paths.local_results_dir())
        chosen = QFileDialog.getExistingDirectory(self, "Choose folder", start)
        if chosen:
            edit.setText(str(Path(chosen)))

    @staticmethod
    def _folder_problem(text: str) -> str:
        """"" if `text` is empty or a folder this station can create and write to."""
        if not text:
            return ""
        folder = Path(text)
        probe = folder / f".mes_write_test_{uuid.uuid4().hex}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return ""
        except OSError as exc:
            return f"{folder}: {exc}"

    def _save(self) -> None:
        """Persist only the rows the user actually changed.

        Every write used to be unconditional, with the `if` deciding only what
        went in the audit log. Combined with fields seeded from the effective
        value, that meant opening this dialog and pressing Save -- to edit some
        unrelated COM port, say -- silently copied the `.env` backend and load
        address into the database, where they then shadowed the file forever with
        no way back, and reported a restart-required for a change nobody made.
        """
        if self._can_manage_serials and self._edit_new_serial.text().strip():
            QMessageBox.information(
                self,
                "Serial number list",
                "A new serial number is typed but not added. "
                "Click \"Add to list\", or clear the field.",
            )
            return  # keep the dialog open

        if self._can_station and self._edit_new_uut.text().strip():
            QMessageBox.information(
                self,
                "UUT types",
                "A new UUT type is typed but not added. "
                'Click "Add type", or clear the field.',
            )
            return  # keep the dialog open

        chosen = {slot: str(c.currentData() or "") for slot, c in self._serial_combos.items()}
        used: dict[str, int] = {}
        for slot, serial in chosen.items():
            if serial and serial.casefold() in used:
                QMessageBox.warning(
                    self,
                    "Load modules",
                    f"{serial} is chosen for both CH{used[serial.casefold()]} and CH{slot}.\n\n"
                    "Each module is fitted on one channel only.",
                )
                return
            used[serial.casefold()] = slot

        if self._can_station:
            results_value = self._edit_results.text().strip()
            xml_value = self._edit_xml.text().strip()
            xml_problem = self._folder_problem(xml_value)
            problems = [p for p in (self._folder_problem(results_value), xml_problem) if p]
            if problems:
                pending = (
                    "\n\nUntil a usable MES folder is set, XML reports remain in the "
                    "local Pending folder." if xml_problem else ""
                )
                QMessageBox.warning(
                    self,
                    "Folder not usable",
                    "This station cannot write to:\n\n" + "\n".join(problems)
                    + "\n\nCheck the path and the access rights, or leave it blank."
                    + pending,
                )
                return  # keep the dialog open

        changed: list[str] = []

        def _write(key: str, value: str, label: str, previous: str) -> None:
            """Upsert `key` only if `value` differs from what was loaded."""
            if value == previous:
                return
            changed.append(label)
            # Empty is stored, not deleted: both resolvers in `drivers.factory`
            # treat an empty override as absent, so this is how "go back to the
            # .env default" is expressed without a delete API.
            self._db.upsert_instrument_connection(key, value, self._username)

        if self._can_station:
            backend_value = str(self._combo_backend.currentData() or "")
            _write(
                BACKEND_SETTING_KEY,
                backend_value,
                f"backend={backend_value or 'use .env'}",
                self._initial_backend,
            )
            load_value = self._edit_load.text().strip()
            _write(LOAD_RESOURCE_KEY, load_value, "load address", self._initial_load)
            _write(RESULTS_DIR_KEY, results_value, f"reports folder={results_value or 'default'}", self._initial_results)
            _write(XML_DIR_KEY, xml_value, f"MES folder={xml_value or 'not set'}", self._initial_xml)

        serials_changed = any(chosen[s] != self._initial_serials[s] for s in chosen)
        if self._serial_list != self._initial_list or (serials_changed and not self._list_stored):
            added = [s for s in self._serial_list if s not in self._initial_list]
            removed = [s for s in self._initial_list if s not in self._serial_list]
            parts = [f"+{s}" for s in added] + [f"-{s}" for s in removed]
            self._db.upsert_instrument_connection(
                LOAD_SERIAL_LIST_KEY,
                load_serial_config.encode_serial_list(self._serial_list),
                self._username,
            )
            if parts:
                changed.append(f"S/N list {' '.join(parts)}")

        if self._can_station and self._uut_added != self._initial_uut_added:
            added = [t for t in self._uut_added if t not in self._initial_uut_added]
            removed = [t for t in self._initial_uut_added if t not in self._uut_added]
            self._db.upsert_instrument_connection(
                UUT_TYPES_KEY, uut_type_config.encode_uut_types(self._uut_added), self._username
            )
            changed.append(
                "UUT types " + " ".join([f"+{t}" for t in added] + [f"-{t}" for t in removed])
            )

        for slot, serial in chosen.items():
            _write(
                load_serial_key(slot),
                serial,
                f"CH{slot} S/N={serial or load_serial_config.env_serial(slot) + ' (.env)'}",
                self._initial_serials[slot],
            )

        if changed:
            try:
                self._db.log_audit_action(
                    "Updated instrument connections",
                    username=self._username,
                    employee_id=self._employee_id,
                    details=f"changed={changed!r}",
                )
            except Exception:
                pass

        backend_switched = any(c.startswith("backend=") for c in changed)
        if not changed:
            message = "No changes to save."
        else:
            message = "Instrument connections saved." if self._can_station else "Load modules saved."
            if backend_switched:
                message += (
                    "\n\nRestart the application for the backend change to apply."
                )
        QMessageBox.information(self, "Connections", message)
        self.accept()
