"""Admin: the database audit entries (who did what, and when).

Customer GUI review (2026-11-30): full timestamps with seconds (the UTC
offset was dropped on 1-Dec-2026), "Record ID", a search hint naming the columns, "View Selected Details"
in its own window.

1-Dec-2026 (decided with the user): the "Daily Hardware Trace" part (decrypt
and view the encrypted daily `sys_YYYYMMDD.dat` log, with a password) was
removed from this window. "Export Selected to TXT" asks for no password and
writes the selected rows followed by the daily log of each day they cover,
decrypted with the station's key and checked line by line (the same checks
the removed viewer made). Every export is written to the audit log.
"""

from __future__ import annotations

import json
from datetime import date, datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
)

from config import LOG_ENCRYPTION_PASSWORD
from logic.database_manager import DatabaseManager
from logic.secure_logger import LogFileCheck, get_secure_logger


def display_timestamp(text: str) -> str:
    """`2026-11-04T13:07:04.123456` -> `2026-11-04 13:07:04` (station local time).

    Full date and time with seconds (LOGS-001). The time-zone offset that
    followed ("+02:00") was removed on 1-Dec-2026 at the user's request: every
    time in the program is the station's local time. A time stored with a zone
    is shown in local time. Text that is not a timestamp is returned unchanged.
    """
    try:
        moment = datetime.fromisoformat(str(text).strip())
    except (TypeError, ValueError):
        return str(text)
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return f"{moment:%Y-%m-%d %H:%M:%S}"


def _file_header(check: LogFileCheck) -> list[str]:
    """Which file the records come from, and what the checks found."""
    return [
        f"File: {check.path}",
        f"Size: {check.size:,} bytes    SHA-256: {check.sha256}",
        f"Records: {len(check.records)} of {check.lines} verified"
        + ("" if not check.problems else "  -  " + "; ".join(check.problems)),
        "-" * 80,
    ]


def _format_records(records: list[dict]) -> list[str]:
    """One readable line per decrypted log record."""
    lines: list[str] = []
    for rec in records:
        payload = rec.get("payload")
        if isinstance(payload, str):
            payload_s = payload
        elif payload is not None:
            try:
                payload_s = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            except (TypeError, ValueError):
                payload_s = repr(payload)
        else:
            payload_s = ""
        lines.append(
            f"[{display_timestamp(str(rec.get('ts', '')))}] {rec.get('category', '')} {payload_s}"
        )
    return lines


class _DetailsDialog(QDialog):
    """Read-only window with the selected audit rows (does not touch the trace)."""

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Selected Details")
        self.resize(720, 480)
        layout = QVBoxLayout(self)
        view = QTextEdit()
        view.setObjectName("audit_details_text")
        view.setReadOnly(True)
        view.setPlainText(text)
        layout.addWidget(view)
        row = QHBoxLayout()
        row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        row.addWidget(close_btn)
        layout.addLayout(row)


class _NumericTableItem(QTableWidgetItem):
    """QTableWidgetItem that sorts numerically instead of lexicographically."""

    def __lt__(self, other: QTableWidgetItem) -> bool:
        try:
            return int(self.text()) < int(other.text())
        except (ValueError, TypeError):
            return super().__lt__(other)


class AuditViewerDialog(QDialog):
    def __init__(self, parent=None, *, username: str = "", employee_id: str = "") -> None:
        super().__init__(parent)
        self._db = DatabaseManager()
        #: Who opened the window - written with every "Audit log exported" row.
        self._username = username
        self._employee_id = employee_id
        self.setWindowTitle("Logs")
        self.resize(980, 600)

        root = QVBoxLayout(self)

        intro = QLabel("Recorded application and security actions (newest first).")
        root.addWidget(intro)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Search / Filter:"))
        self._edit_filter = QLineEdit()
        self._edit_filter.setPlaceholderText(
            "Search in all columns: record ID, time, user, employee ID, action, details"
        )
        self._edit_filter.textChanged.connect(self._apply_filter)
        filter_row.addWidget(self._edit_filter, stretch=1)
        self._btn_export_txt = QPushButton("Export Selected to TXT")
        self._btn_export_txt.clicked.connect(self._export_selected_to_txt)
        filter_row.addWidget(self._btn_export_txt)
        self._btn_view_details = QPushButton("View Selected Details")
        self._btn_view_details.clicked.connect(self._view_selected_db_rows)
        filter_row.addWidget(self._btn_view_details)
        root.addLayout(filter_row)

        self._audit_table = QTableWidget(0, 6)
        self._audit_table.setHorizontalHeaderLabels(
            ["Record ID", "Timestamp", "Username", "Employee ID", "Action", "Details"]
        )
        self._audit_table.horizontalHeader().setStretchLastSection(True)
        # The full "2026-11-04 13:07:04" must be readable in the table.
        metrics = self._audit_table.fontMetrics()
        self._audit_table.setColumnWidth(
            1, metrics.horizontalAdvance("2026-11-04 13:07:04") + 24
        )
        self._audit_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._audit_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._audit_table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self._audit_table.setSortingEnabled(True)
        root.addWidget(self._audit_table, stretch=1)

        row = QHBoxLayout()
        row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        row.addWidget(close_btn)
        root.addLayout(row)

        self._refresh_audit_table()

    def _refresh_audit_table(self) -> None:
        self._audit_table.setSortingEnabled(False)
        rows = self._db.get_audit_logs()
        self._audit_table.setRowCount(len(rows))
        numeric_columns = {0, 3}  # Record ID, Employee ID
        for r, row in enumerate(rows):
            values = (
                row["id"],
                display_timestamp(row["timestamp"]),
                row["username"],
                row["employee_id"],
                row["action"],
                row["details"],
            )
            for c, cell in enumerate(values):
                if c in numeric_columns:
                    item = _NumericTableItem(cell)
                else:
                    item = QTableWidgetItem(cell)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self._audit_table.setItem(r, c, item)
        self._audit_table.setSortingEnabled(True)

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().lower()
        for r in range(self._audit_table.rowCount()):
            if not needle:
                self._audit_table.setRowHidden(r, False)
                continue
            visible = False
            for c in range(self._audit_table.columnCount()):
                item = self._audit_table.item(r, c)
                if item and needle in item.text().lower():
                    visible = True
                    break
            self._audit_table.setRowHidden(r, not visible)

    def _export_selected_to_txt(self) -> None:
        """Write the selected rows, then the daily log of each of their days.

        No password (1-Dec-2026): opening this window already needs an Admin
        login, and the daily log is decrypted with the station's own key. The
        export itself is recorded in the audit log.
        """
        selected_rows = sorted(set(item.row() for item in self._audit_table.selectedItems()))
        if not selected_rows:
            QMessageBox.warning(self, "Export", "No rows selected. Select one or more rows first.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Audit Logs", "audit_export.txt", "Text Files (*.txt)"
        )
        if not path:
            return
        rows: list[str] = []
        days: set[date] = set()
        for r in selected_rows:
            ts = self._audit_table.item(r, 1)
            user = self._audit_table.item(r, 2)
            action = self._audit_table.item(r, 4)
            details = self._audit_table.item(r, 5)
            rows.append(
                f"[{ts.text() if ts else ''}] "
                f"| User: {user.text() if user else ''} "
                f"| Action: {action.text() if action else ''} "
                f"| Details: {details.text() if details else ''}"
            )
            try:
                days.add(date.fromisoformat((ts.text() if ts else "")[:10]))
            except ValueError:
                pass
        text = [f"AUDIT LOG - {len(rows)} selected row(s)", "=" * 80, *rows, ""]
        for day in sorted(days):
            text += self._daily_log_section(day)
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(text))
        except OSError as exc:
            QMessageBox.critical(self, "Export Failed", str(exc))
            return
        self._audit_export(len(rows), sorted(days), path)
        QMessageBox.information(
            self,
            "Export",
            f"Exported {len(rows)} row(s) and the daily log of "
            f"{len(days)} day(s) to:\n{path}",
        )

    @staticmethod
    def _daily_log_section(day: date) -> list[str]:
        """The decrypted daily log of `day`, with what its checks found."""
        title = f"DAILY LOG - {day:%Y-%m-%d}"
        path = get_secure_logger().day_file_path(day)
        if not path.is_file():
            return [title, "=" * 80, "No daily log file for this day.", ""]
        try:
            check = get_secure_logger().verify_file(path, LOG_ENCRYPTION_PASSWORD)
        except (ValueError, OSError) as exc:
            return [title, "=" * 80, f"{path.name} could not be read: {exc}", ""]
        return [title, "=" * 80, *_file_header(check), *_format_records(check.records), ""]

    def _audit_export(self, count: int, days: list[date], path: str) -> None:
        """Who exported what, and to which file."""
        try:
            self._db.log_audit_action(
                "Audit log exported",
                username=self._username,
                employee_id=self._employee_id,
                details=(
                    f"{count} row(s) and the daily log of "
                    f"{', '.join(f'{d:%Y-%m-%d}' for d in days) or 'no day'} to {path}"
                ),
            )
        except Exception:
            pass

    def _view_selected_db_rows(self) -> None:
        """Show the selected audit rows in a separate read-only window."""
        selected_rows = sorted(
            set(item.row() for item in self._audit_table.selectedItems())
        )
        if not selected_rows:
            QMessageBox.warning(
                self, "View Details", "No rows selected. Select one or more rows first."
            )
            return
        headers = [
            self._audit_table.horizontalHeaderItem(c).text()
            for c in range(self._audit_table.columnCount())
        ]
        blocks: list[str] = []
        for r in selected_rows:
            parts: list[str] = []
            for c, label in enumerate(headers):
                item = self._audit_table.item(r, c)
                parts.append(f"{label}: {item.text() if item else ''}")
            blocks.append("\n".join(parts))
            blocks.append("")
        _DetailsDialog("\n".join(blocks), self).exec()
