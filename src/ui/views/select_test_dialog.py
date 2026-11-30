"""Pick a test version from the database catalog; it becomes the active test.

Customer GUI review (2026-11-30): the window is "Test Version Selection", the
table shows which version is Active, the full creation time ("Created On") and
who created it, and loading asks for confirmation ("Load Selected Version").
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from logic.database_manager import DatabaseManager
from paths import user_tmp_path

TITLE = "Test Version Selection"
#: Shared with the Version Manager so both tables read the same.
VERSION_COLUMNS = ["Test Name", "UUT Type", "Version", "Status", "Created On", "Created By"]
STATUS_COL = 3
ACTIVE_COLOUR = "#16a34a"


def created_on_text(value) -> str:
    """`2026-11-02T14:03:21.123456` -> `2026-11-02 14:03:21` (versions are never
    edited in place, so the creation time is also the release time)."""
    try:
        return f"{datetime.fromisoformat(str(value).strip()):%Y-%m-%d %H:%M:%S}"
    except (TypeError, ValueError):
        return str(value or "")


def status_item(active: bool) -> QTableWidgetItem:
    """"Active" (bold green) for the version loaded now, else "Inactive"."""
    item = QTableWidgetItem("Active" if active else "Inactive")
    if active:
        font = QFont()
        font.setBold(True)
        item.setFont(font)
        item.setForeground(Qt.GlobalColor.darkGreen)
        item.setToolTip("The test loaded now on the main screen.")
    return item


def version_row_values(r: dict) -> list[str]:
    return [
        str(r["test_name"]),
        str(r["uut_type"]),
        str(r["version_name"]),
        "",  # status, set by the caller
        created_on_text(r.get("created_at")),
        str(r.get("created_by") or ""),
    ]


def size_version_columns(table: QTableWidget) -> None:
    header = table.horizontalHeader()
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    for col in range(1, len(VERSION_COLUMNS)):
        header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)


class SelectTestDialog(QDialog):
    def __init__(self, parent=None, *, active_version_id: int | None = None) -> None:
        super().__init__(parent)
        self._db = DatabaseManager()
        self._temp_path: Path | None = None
        self._selected_row: dict | None = None
        self._active_id = active_version_id

        self.setWindowTitle(TITLE)
        self.resize(900, 420)

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Choose a test version from the library:"))

        self._table = QTableWidget(0, len(VERSION_COLUMNS))
        self._table.setObjectName("select_test_table")
        self._table.setHorizontalHeaderLabels(VERSION_COLUMNS)
        size_version_columns(self._table)
        self._table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.doubleClicked.connect(lambda _i: self._accept_row())
        root.addWidget(self._table)

        row = QHBoxLayout()
        self._btn_refresh = QPushButton("Refresh")
        self._btn_refresh.clicked.connect(self._populate)
        row.addWidget(self._btn_refresh)
        row.addStretch()
        root.addLayout(row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._btn_load = buttons.addButton("Load Selected Version", QDialogButtonBox.ButtonRole.AcceptRole)
        self._btn_load.setObjectName("select_test_load")
        buttons.accepted.connect(self._accept_row)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._populate()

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
            if active:
                self._table.selectRow(i)

    def _accept_row(self) -> None:
        cr = self._table.currentRow()
        if cr < 0:
            QMessageBox.information(self, TITLE, "Select a row first.")
            return
        item0 = self._table.item(cr, 0)
        if item0 is None:
            return
        vid = item0.data(Qt.ItemDataRole.UserRole)
        if vid is None:
            return
        rec = self._db.get_test_version(int(vid))
        if rec is None:
            QMessageBox.warning(self, TITLE, "Version was removed.")
            self._populate()
            return
        answer = QMessageBox.question(
            self,
            TITLE,
            f"Load {rec['test_name']} {rec['version_name']} for {rec['uut_type']}?\n\n"
            "It becomes the active test.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            tmp_dir = user_tmp_path()
            tmp_dir.mkdir(parents=True, exist_ok=True)
            self._temp_path = tmp_dir / f"test_op_{uuid.uuid4().hex}.tst"
            self._temp_path.write_text(rec["test_content"], encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, TITLE, f"Could not create temp file:\n{exc}")
            return
        self._selected_row = {
            "id": rec["id"],
            "test_name": rec["test_name"],
            "uut_type": rec["uut_type"],
            "version_name": rec["version_name"],
        }
        self.accept()

    def selected_path(self) -> Path | None:
        return self._temp_path

    def selected_catalog(self) -> dict | None:
        return self._selected_row
