"""Admin: manage test versions in the database (import / view / delete / export)."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from config import UUT_TYPES
from logic.database_manager import DatabaseManager
from logic.script_manager import ScriptManager
from ui.views.script_editor import ScriptEditorDialog, confirm_script
from ui.views.select_test_dialog import (
    STATUS_COL,
    VERSION_COLUMNS,
    size_version_columns,
    status_item,
    version_row_values,
)


def _next_import_version_name(db: DatabaseManager, test_name: str) -> str:
    """First import uses V1.0; further imports bump V1.1, V1.2, ..."""
    if not db.version_exists(test_name.strip(), "V1.0"):
        return "V1.0"
    n = 1
    while db.version_exists(test_name.strip(), f"V1.{n}"):
        n += 1
    return f"V1.{n}"


class ImportTestMetaDialog(QDialog):
    """Collect logical test name and UUT type after picking a `.tst` file."""

    def __init__(self, suggested_test_name: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Import Test Metadata")
        root = QVBoxLayout(self)
        form = QFormLayout()
        self._edit_name = QLineEdit(suggested_test_name)
        form.addRow("Test Name", self._edit_name)
        self._combo_uut = QComboBox()
        self._combo_uut.addItems(UUT_TYPES)
        form.addRow("UUT Type", self._combo_uut)
        root.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def test_name(self) -> str:
        return self._edit_name.text().strip()

    def uut_type(self) -> str:
        return self._combo_uut.currentText().strip()


class VersionManagerDialog(QDialog):
    def __init__(
        self,
        current_username: str,
        script_manager: ScriptManager,
        *,
        employee_id: str = "",
        active_version_id: int | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._db = DatabaseManager()
        #: The version loaded on the main screen: shown as Active, never deleted.
        self._active_id = active_version_id
        self._script_manager = script_manager
        self._user = current_username.strip()
        self._employee_id = employee_id.strip()
        #: Id of the last version this dialog stored; the main window makes it
        #: the active test when the dialog closes.
        #: Ids created in this dialog, oldest first; `created_version_id` is the
        #: newest still present, so "create A, create B, delete B" leaves A.
        self._created_ids: list[int] = []
        #: Ids deleted in this dialog; the main window moves off its active
        #: version if it is among them.
        self.deleted_ids: set[int] = set()
        self.setWindowTitle("Test Version Manager")
        self.resize(920, 480)

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Imported Test Sequences (Admin only)."))

        self._table = QTableWidget(0, len(VERSION_COLUMNS))
        self._table.setObjectName("version_table")
        self._table.setHorizontalHeaderLabels(VERSION_COLUMNS)
        self._table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        size_version_columns(self._table)
        root.addWidget(self._table)

        row = QHBoxLayout()
        self._btn_import = QPushButton("Import .tst")
        self._btn_import.clicked.connect(self._import_tst)
        row.addWidget(self._btn_import)
        self.btn_update_from_tst = QPushButton("Update from .tst")
        self.btn_update_from_tst.clicked.connect(self._update_from_tst)
        row.addWidget(self.btn_update_from_tst)
        self._btn_view = QPushButton("View")
        self._btn_view.clicked.connect(self._view)
        row.addWidget(self._btn_view)
        # Editing never overwrites a version: it is saved as a new one.
        self._btn_edit = QPushButton("Edit && Save as New Version...")
        self._btn_edit.clicked.connect(self._edit)
        row.addWidget(self._btn_edit)
        self._btn_delete = QPushButton("Delete")
        self._btn_delete.clicked.connect(self._delete)
        row.addWidget(self._btn_delete)
        self._btn_export = QPushButton("Export .tst")
        self._btn_export.clicked.connect(self._export)
        row.addWidget(self._btn_export)
        self._btn_refresh = QPushButton("Refresh")
        self._btn_refresh.clicked.connect(self._populate)
        row.addWidget(self._btn_refresh)
        row.addStretch()
        root.addLayout(row)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        close_row.addWidget(close_btn)
        root.addLayout(close_row)

        self._populate()

    def _selected_id(self) -> int | None:
        cr = self._table.currentRow()
        if cr < 0:
            return None
        it = self._table.item(cr, 0)
        if it is None:
            return None
        data = it.data(Qt.ItemDataRole.UserRole)
        return int(data) if data is not None else None

    @property
    def created_version_id(self) -> int | None:
        """The newest version stored in this dialog and not deleted again, else None."""
        return self._created_ids[-1] if self._created_ids else None

    @created_version_id.setter
    def created_version_id(self, version_id: int | None) -> None:
        if version_id is not None:
            self._created_ids.append(int(version_id))

    def _ask_version_name(self, test_name: str, prompt: str) -> str | None:
        """Ask until the name is valid and free; None if the user cancels.

        A taken or invalid name asks again with the typed text kept, so a long
        edit is never lost to a name clash.
        """
        text = _next_import_version_name(self._db, test_name)
        while True:
            name, ok = QInputDialog.getText(self, "New Version Name", prompt, text=text)
            if not ok:
                return None
            text = name
            try:
                clean = ScriptManager.validate_version_name(name)
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid Name", str(exc))
                continue
            if self._db.version_exists(test_name, clean):
                QMessageBox.warning(
                    self,
                    "Name taken",
                    f"Version {clean!r} already exists for test {test_name!r}.\n"
                    "Enter another name.",
                )
                continue
            return clean

    def _populate(self) -> None:
        rows = self._db.list_test_versions()
        self._table.setRowCount(0)
        for r in rows:
            i = self._table.rowCount()
            self._table.insertRow(i)
            active = self._active_id is not None and int(r["id"]) == int(self._active_id)
            for c, text in enumerate(version_row_values(r)):
                item = status_item(active) if c == STATUS_COL else QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, int(r["id"]))
                self._table.setItem(i, c, item)

    def _import_tst(self) -> None:
        path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Import test script",
            str(self._script_manager.scripts_dir),
            "Test Scripts (*.tst);;All Files (*)",
        )
        if not path_str:
            return
        src = Path(path_str)
        try:
            raw = src.read_text(encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "Import", str(exc))
            return
        if not confirm_script(self, self._script_manager, raw):
            return
        meta = ImportTestMetaDialog(src.stem, parent=self)
        if meta.exec() != QDialog.DialogCode.Accepted:
            return
        tname = meta.test_name()
        uut = meta.uut_type()
        if not tname or not uut:
            QMessageBox.warning(self, "Import", "Test name and UUT type are required.")
            return
        ver = _next_import_version_name(self._db, tname)
        try:
            self.created_version_id = self._db.add_test_version(tname, uut, ver, raw, self._user)
        except Exception as exc:
            QMessageBox.warning(self, "Import Failed", str(exc))
            return
        try:
            self._db.log_audit_action(
                "Imported test version",
                username=self._user,
                employee_id=self._employee_id,
                details=f"test={tname!r} version={ver!r} uut_type={uut!r}",
            )
        except Exception:
            pass
        self._populate()
        QMessageBox.information(self, "Import", f"Saved as version {ver!r}.")

    def _update_from_tst(self) -> None:
        cr = self._table.currentRow()
        if cr < 0:
            QMessageBox.information(
                self, "Update from .tst", "Select a test first."
            )
            return
        item0 = self._table.item(cr, 0)
        item1 = self._table.item(cr, 1)
        if item0 is None or item1 is None:
            QMessageBox.information(
                self, "Update from .tst", "Select a test first."
            )
            return
        test_name = item0.text().strip()
        uut_type = item1.text().strip()
        path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Select test script",
            str(self._script_manager.scripts_dir),
            "Test Scripts (*.tst);;All Files (*)",
        )
        if not path_str:
            return
        src = Path(path_str)
        try:
            raw = src.read_text(encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "Update from .tst", str(exc))
            return
        if not confirm_script(self, self._script_manager, raw):
            return
        new_ver = self._ask_version_name(test_name, "Enter new version name:")
        if new_ver is None:
            return
        prior_conn = ""
        prior_id = self._selected_id()
        if prior_id is not None:
            prior = self._db.get_test_version(prior_id)
            if prior is not None:
                prior_conn = str(prior.get("connection_params", "") or "")
        try:
            self.created_version_id = self._db.add_test_version(
                test_name,
                uut_type,
                new_ver,
                raw,
                self._user,
                connection_params=prior_conn,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Update Failed", str(exc))
            return
        try:
            self._db.log_audit_action(
                "Created new test version",
                username=self._user,
                employee_id=self._employee_id,
                details=f"Updated from external file: {new_ver}",
            )
        except Exception:
            pass
        self._populate()
        QMessageBox.information(
            self,
            "Update from .tst",
            f"Stored new version {new_ver!r} for {test_name!r}.",
        )

    def _view(self) -> None:
        vid = self._selected_id()
        if vid is None:
            QMessageBox.information(self, "View", "Select a version first.")
            return

        rec = self._db.get_test_version(vid)
        if rec is None:
            self._populate()
            return

        dlg = QDialog(self)
        dlg.setWindowTitle(f"{rec['test_name']} - {rec['version_name']}")
        dlg.resize(720, 520)

        layout = QVBoxLayout(dlg)

        editor = QPlainTextEdit(str(rec["test_content"]))

        mono_font = QFont("Consolas")
        mono_font.setPointSize(10)
        mono_font.setStyleHint(QFont.StyleHint.Monospace)
        mono_font.setFixedPitch(True)

        editor.setFont(mono_font)
        editor.setReadOnly(True)

        layout.addWidget(editor)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn = QPushButton("Close")
        btn.clicked.connect(dlg.accept)
        btn_row.addWidget(btn)
        layout.addLayout(btn_row)

        dlg.exec()

    def _edit(self) -> None:
        vid = self._selected_id()
        if vid is None:
            QMessageBox.information(self, "Edit", "Select a version first.")
            return
        rec = self._db.get_test_version(vid)
        if rec is None:
            self._populate()
            return
        tname = str(rec["test_name"]).strip()
        uut = str(rec["uut_type"]).strip()
        body = str(rec["test_content"])
        edited = False
        while True:
            dlg = ScriptEditorDialog(self._script_manager, parent=self)
            dlg.load_catalog_version(tname, str(rec["version_name"]), body, modified=edited)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return  # the editor itself asked before discarding changes
            body, edited = dlg.result_text(), True
            new_ver = self._ask_version_name(
                tname,
                "Enter a new unique version name (the selected row will not be overwritten):",
            )
            if new_ver is not None:
                break
            # Name prompt cancelled: back to the editor, the text is kept.
        try:
            self.created_version_id = self._db.add_test_version(
                tname,
                uut,
                new_ver,
                body,
                self._user,
                connection_params=str(rec.get("connection_params", "") or ""),
            )
        except Exception as exc:
            QMessageBox.warning(self, "Save Failed", str(exc))
            return
        try:
            self._db.log_audit_action(
                "Created new test version",
                username=self._user,
                employee_id=self._employee_id,
                details=f"Edited to {new_ver}",
            )
        except Exception:
            pass
        self._populate()
        QMessageBox.information(
            self, "Saved", f"Stored new version {new_ver!r} for {tname!r}."
        )

    def _delete(self) -> None:
        vid = self._selected_id()
        if vid is None:
            QMessageBox.information(self, "Delete", "Select a version first.")
            return
        rec = self._db.get_test_version(vid)
        if rec is None:
            self._populate()
            return
        if self._active_id is not None and vid == int(self._active_id):
            QMessageBox.warning(
                self,
                "Delete",
                f"{rec['test_name']} {rec['version_name']} is the active test and cannot "
                "be deleted.\n\nLoad another version first (Select Test).",
            )
            return
        # Customer GUI review: a version that test runs used is kept, so every
        # report can be traced to the sequence it ran. Fails closed: if the
        # check cannot be made, nothing is deleted.
        try:
            used = self._db.version_has_runs(vid)
        except Exception as exc:
            QMessageBox.warning(
                self, "Delete", f"Could not check whether this version was used:\n{exc}"
            )
            return
        if used:
            QMessageBox.warning(
                self,
                "Delete",
                f"{rec['test_name']} {rec['version_name']} was used by test runs and "
                "cannot be deleted - it is kept for traceability.",
            )
            return
        if (
            QMessageBox.question(
                self,
                "Delete",
                f"Delete {rec['test_name']} {rec['version_name']} ({rec['uut_type']}) "
                "permanently?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._db.delete_test_version(vid)
        self.deleted_ids.add(vid)
        if vid in self._created_ids:
            self._created_ids.remove(vid)
        try:
            self._db.log_audit_action(
                "Deleted test version",
                username=self._user,
                employee_id=self._employee_id,
                details=(
                    f"test={rec['test_name']!r} version={rec['version_name']!r}"
                    if rec else f"id={vid}"
                ),
            )
        except Exception:
            pass
        self._populate()

    def _export(self) -> None:
        vid = self._selected_id()
        if vid is None:
            QMessageBox.information(self, "Export", "Select a version first.")
            return
        rec = self._db.get_test_version(vid)
        if rec is None:
            self._populate()
            return
        default = (
            f"{rec['test_name']}_{rec['version_name']}.tst"
            .replace(" ", "_")
        )
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Export test script",
            str(self._script_manager.scripts_dir / default),
            "Test Scripts (*.tst)",
        )
        if not path_str:
            return
        outp = Path(path_str)
        if outp.suffix.lower() != ".tst":
            outp = outp.with_suffix(".tst")
        try:
            outp.write_text(rec["test_content"], encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "Export", str(exc))
            return
