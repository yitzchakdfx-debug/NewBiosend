"""Configure the station — hardware backend, load address, report folders, load S/Ns.

Admin sees everything. Maintenance sees only the load module section and may
only choose each channel's S/N from the Admin's approved list
(`Capability.SELECT_LOAD_SERIALS`); adding or deleting list entries is
`Capability.MANAGE_LOAD_SERIALS`.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from config import HARDWARE_BACKEND, PRODIGIT_VISA_RESOURCE
from drivers.factory import (
    BACKEND_SETTING_KEY,
    LOAD_RESOURCE_KEY,
    LOAD_SERIAL_LIST_KEY,
    RESULTS_DIR_KEY,
    XML_DIR_KEY,
    load_serial_key,
)
from logic import load_serials as load_serial_config
from logic import report_paths
from logic.database_manager import DatabaseManager
from logic.roles import Capability, can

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


def _hline() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setFrameShadow(QFrame.Shadow.Sunken)
    return line


class ConnectionsDialog(QDialog):
    def __init__(self, username: str, employee_id: str, role: str, parent=None) -> None:
        super().__init__(parent)
        self._db = DatabaseManager()
        self._username = username
        self._employee_id = employee_id
        #: Backend, load address and report folders (Admin).
        self._can_station = can(role, Capability.EDIT_CONNECTIONS)
        #: Adding / deleting entries of the S/N list (Admin).
        self._can_manage_serials = can(role, Capability.MANAGE_LOAD_SERIALS)

        self.setWindowTitle("Connections" if self._can_station else "Connections - Load modules")
        self.resize(560, 420)

        root = QVBoxLayout(self)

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

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        # Sized to the content: a fixed height squashed the rows.
        self.resize(560, self.sizeHint().height())

    # --- Admin: hardware and report folders ------------------------------------

    def _build_station_sections(self, root: QVBoxLayout, stored_settings: dict[str, str]) -> None:
        # `drivers.factory` resolves the backend once per process and caches it,
        # so saving here genuinely takes effect only on the next launch -- which
        # is what the note below promises. That is not merely cosmetic: the 3300G
        # accepts one TCP connection, and the exit `loadoff` safety path builds a driver of its own. A mid-session
        # change would let that path command a simulator and report "load off"
        # while a real load stayed energized with a UUT attached.
        root.addWidget(QLabel("<b>Hardware</b>"))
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
        backend_form.addRow("Electronic load address", load_box)
        root.addLayout(backend_form)

        note = QLabel(
            "Changing the backend takes effect the next time the application "
            "starts. Leave a field empty to fall back to the .env default shown "
            "in grey - that is also how you undo a change made here."
        )
        note.setWordWrap(True)
        root.addWidget(note)
        root.addWidget(_hline())

        # Applied to the next report (no restart). A network share works; a UNC
        # path is preferred, as a mapped drive letter may not exist for every
        # session. If the folder is unreachable when a report is written, the
        # report is saved locally and the operator is told (ReportGenerator).
        root.addWidget(QLabel("<b>Reports</b>"))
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
        reports_form.addRow("Reports folder", self._folder_row(self._edit_results))
        reports_form.addRow("MES folder (XML transfer)", self._folder_row(self._edit_xml))
        root.addLayout(reports_form)
        reports_note = QLabel(
            "Takes effect on the next report. For a shared network folder prefer a "
            "path like \\\\server\\share\\reports. If it is unreachable when a "
            "report is written, the report is saved locally and you are told. "
            "XML reports wait in the local Pending folder until the MES folder "
            "accepts them."
        )
        reports_note.setWordWrap(True)
        root.addWidget(reports_note)
        root.addWidget(_hline())

    # --- Load module serial numbers -------------------------------------------

    def _build_load_modules(self, root: QVBoxLayout, stored_settings: dict[str, str]) -> None:
        # The 3316G cannot report its serial over the link, so each channel's
        # S/N is chosen here from a list the Admin keeps (typed once from the
        # module labels). Choosing only from the list keeps typos out of the
        # reports (PDF header and XML ChannelID); applies to the next run.
        root.addWidget(QLabel("<b>Load modules (3316G)</b>"))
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
        root.addLayout(serials_form)

        if self._can_manage_serials:
            root.addWidget(QLabel("Serial number list"))
            self._list_widget = QListWidget()
            self._list_widget.setObjectName("conn_serial_list")
            self._list_widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            self._list_widget.setMaximumHeight(110)
            self._list_widget.addItems(self._serial_list)
            root.addWidget(self._list_widget)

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
            root.addLayout(row)
            note_text = (
                "Choose the serial number from each module's label. Add new modules "
                "to the list first; Admin and Maintenance users choose from it. "
                "Takes effect on the next run."
            )
        else:
            note_text = (
                "Choose the serial number from each module's label. A module that "
                "is not in the list must be added by an Admin. Takes effect on the "
                "next run."
            )
        serials_note = QLabel(note_text)
        serials_note.setWordWrap(True)
        root.addWidget(serials_note)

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

    def _refresh_serial_choices(self) -> None:
        for slot, combo in self._serial_combos.items():
            self._fill_combo(slot, str(combo.currentData() or ""))
        self._list_widget.clear()
        self._list_widget.addItems(self._serial_list)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt API)
        if (
            obj is getattr(self, "_edit_new_serial", None)
            and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        ):
            self._add_serial()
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

    def _show_effective_load(self, text: str) -> None:
        from drivers.visa_address import normalize_resource

        value = normalize_resource(text.strip() or PRODIGIT_VISA_RESOURCE.strip())
        self._load_effective.setText(f"→ {value}" if value else "→ auto-discover (USB)")

    def _folder_row(self, edit: QLineEdit) -> QWidget:
        """A path field with a Browse... button."""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(edit, 1)
        browse = QPushButton("Browse...")
        browse.clicked.connect(lambda: self._browse(edit))
        layout.addWidget(browse)
        return row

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
            problems = [p for p in (self._folder_problem(results_value), self._folder_problem(xml_value)) if p]
            if problems:
                QMessageBox.warning(
                    self,
                    "Folder not usable",
                    "This station cannot write to:\n\n" + "\n".join(problems)
                    + "\n\nCheck the path and the access rights, or leave it blank.",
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
