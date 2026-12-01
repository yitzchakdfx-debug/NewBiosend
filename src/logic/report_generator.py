"""PDF and CSV test reports with role-based detail and archiving."""

from __future__ import annotations

import csv
import io
import math
import re
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Callable

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from reportlab.platypus.tables import LongTable

from logic.report_templates import (
    COLUMN_FIELDS,
    DEFAULT_PDF_TEMPLATE,
    EXPECTED_FROM_LIMITS,
    read_pdf_template,
    template_dir,
)
from logic.report_xml import (
    build_camstar_tree,
    group_by_report_test,
    has_report_mapping,
    template_values,
    tree_to_text,
)
from logic import report_paths
from logic.roles import Capability, can, role_label
from logic.test_names import POLARITY_TEST

class ReportsForbiddenError(PermissionError):
    """Raised when a role that may not produce reports asks for one."""


def _reject_if_reports_forbidden(role: str) -> None:
    """Enforce the report ban in the logic layer, not only in the UI.

    Spec Rev.1.1 §1.1.4.3 forbids reports in Maintenance mode. Hiding the menu
    action is not enough — a stray call from a background worker would still
    write a production-looking artifact to the archive.
    """
    if not can(role, Capability.GENERATE_REPORTS):
        raise ReportsForbiddenError(
            f"role {role!r} may not generate test reports"
        )


def sanitize_path_segment(value: str) -> str:
    """Flatten whitespace and strip characters that break filesystem paths."""
    cleaned = re.sub(r"\s+", "_", value.strip())
    return re.sub(r'[\\/:*?"<>|]+', "", cleaned) or "unknown"


class ReportGenerator:
    """Writes PDF/XML archives under data/results/<UUT>/YYYYMMDD_HHMM_<SN>/ as YYYYMMDD_HHMM_<SN>.pdf/.xml, and optional manual exports."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._base = base_dir if base_dir is not None else report_paths.results_dir()
        #: Set when a report could not be written to the chosen folder (e.g. a
        #: network share that is down) and was saved locally instead.
        self.fallback_notes: list[str] = []
        #: The XML's copy in the transfer service's Pending folder, once queued.
        self.pending_xml: Path | None = None
        #: Folder and file stem reserved for each run (see `_resolved_archive_paths`).
        self._archive_paths: dict[tuple[str, str, str], tuple[Path, str]] = {}

    def _write_archived(self, run_meta: dict[str, Any], name: Callable[[str], str],
                        write: Callable[[Path], None]) -> Path:
        """Write one archive file; fall back to the local folder if the chosen one fails.

        A report must never be lost because the reports folder — typically a
        network share — is unreachable at that moment. The fallback keeps the
        same `<UUT>/<YYYYMMDD_HHMM_SN>/` layout under the station's own folder and
        records a note the caller shows the operator.
        """
        archive_dir, stem = self._resolved_archive_paths(run_meta)
        path = archive_dir / name(stem)
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
            write(path)
            return path
        except OSError as exc:
            local = report_paths.local_results_dir()
            if str(self._base) == str(local):
                raise
            local_dir = local / archive_dir.relative_to(self._base)
            local_dir.mkdir(parents=True, exist_ok=True)
            fallback = local_dir / name(stem)
            write(fallback)
            note = (
                f"The reports folder {self._base} is not reachable ({exc}) - the "
                f"report was saved locally in {local_dir}. Copy it to the shared "
                "folder when it is reachable again."
            )
            if note not in self.fallback_notes:
                self.fallback_notes.append(note)
            return fallback

    def suggested_export_path(self, run_meta: dict[str, Any], suffix: str = ".pdf") -> Path:
        """Return the path that ``generate_pdf_auto_archive`` would write to.

        Useful for showing the operator a preview destination before the run
        completes.  The timestamp component will differ from the actual write
        time; callers should treat this as an *approximate* path.
        """
        archive_dir, stem = self._resolved_archive_paths(run_meta, reserve=False)
        return archive_dir / (stem + suffix)

    def _resolved_archive_paths(
        self, run_meta: dict[str, Any], *, reserve: bool = True
    ) -> tuple[Path, str]:
        """The test's folder `<UUT>/<stem>/` and the stem of its file names.

        Customer POD: every PDF and XML is named YYYYMMDD_HHMM_SN, from the
        unit's test start (not the write time), so the two files of one test
        share one identifier. The test's folder has the same name as its
        reports (1-Dec-2026; it was `<SN>_<dd-mm-yyyy>_<HHhMMmSSs>`).

        The name has no seconds, so the same unit tested again within the same
        minute would land in the folder of the earlier test and overwrite its
        reports. The first call of a run therefore reserves a folder that does
        not exist yet (creating it is atomic, so it is never shared), adding
        `_2`, `_3`... to the folder and the file names, as the MES Pending
        queue does. The answer is kept per run, so the PDF and the XML of one
        test always land together. `reserve=False` (a preview) creates nothing.
        """
        uut_seg = sanitize_path_segment(str(run_meta.get("uut_type", "")).strip())
        sn_seg = sanitize_path_segment(str(run_meta.get("serial_number", "")).strip())
        key = (uut_seg, sn_seg, str(run_meta.get("start_time", "")))
        cached = self._archive_paths.get(key)
        if cached is not None:
            return cached

        try:
            started = datetime.fromisoformat(str(run_meta.get("start_time", "")))
        except ValueError:
            started = datetime.now()
        base_stem = f"{started.strftime('%Y%m%d_%H%M')}_{sn_seg}"
        parent = self._base / uut_seg
        if not reserve:
            return parent / base_stem, base_stem
        # The station's own folder is checked too: an earlier report of the
        # same minute may have been saved there while the share was down.
        local_parent = report_paths.local_results_dir() / uut_seg
        stem = base_stem
        for n in range(2, 1000):
            if local_parent != parent and (local_parent / stem).exists():
                stem = f"{base_stem}_{n}"
                continue
            try:
                (parent / stem).mkdir(parents=True, exist_ok=False)
                break
            except OSError:
                # Only this test's folder already existing means "taken". An
                # error anywhere else (the share is down, a file where a folder
                # should be - Windows reports some of these as FileExistsError
                # too) means it cannot be reached: `_write_archived` then saves
                # the report locally and tells the operator.
                if not (parent / stem).is_dir():
                    break
                stem = f"{base_stem}_{n}"
        self._archive_paths[key] = (parent / stem, stem)
        return parent / stem, stem

    def generate_pdf_auto_archive(
        self,
        run_meta: dict[str, Any],
        results: list[dict[str, Any]],
        role: str,
    ) -> Path:
        """Persist only PDF under the structured archive folder (CSV is manual-export only)."""
        role_key = role.strip().title()
        _reject_if_reports_forbidden(role_key)
        return self._write_archived(
            run_meta,
            lambda stem: f"{stem}.pdf",
            lambda path: write_pdf_report(path, run_meta, results, role_key),
        )

    def generate_xml_auto_archive(
        self,
        run_meta: dict[str, Any],
        results: list[dict[str, Any]],
        role: str,
    ) -> Path:
        """Write the XML next to the PDF, then queue a copy for the MES transfer.

        The copy goes to the local Pending folder; the XML transfer service
        (`xml_service.py`) sends it to the MES folder and verifies it. Pending
        is on this PC, so a network outage cannot lose the report. The queued
        path is kept in `self.pending_xml` for the end-of-run check.
        """
        _reject_if_reports_forbidden(role.strip().title())
        xml_path = self._write_archived(
            run_meta,
            lambda stem: f"{stem}.xml",
            lambda path: write_xml_report(path, run_meta, results),
        )
        from logic import xml_transfer

        try:
            self.pending_xml = xml_transfer.enqueue(xml_path)
        except OSError as exc:
            raise XmlQueueError(xml_path, xml_transfer.pending_dir(), exc) from exc
        return xml_path

    def generate_csv_file(
        self,
        dest: Path | str,
        run_meta: dict[str, Any],
        results: list[dict[str, Any]],
        role: str,
    ) -> Path:
        path = Path(dest)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_csv(path, run_meta, results, role.strip().title())
        return path

    def generate_pdf_file(
        self,
        dest: Path | str,
        run_meta: dict[str, Any],
        results: list[dict[str, Any]],
        role: str,
    ) -> Path:
        path = Path(dest)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_pdf_report(path, run_meta, results, role.strip().title())
        return path

    # Backward-compat name used elsewhere
    def generate(
        self,
        run_meta: dict[str, Any],
        results: list[dict[str, Any]],
        role: str,
    ) -> Path:
        """Auto-archive PDF only."""
        return self.generate_pdf_auto_archive(run_meta, results, role)


def _fmt_num(v: Any) -> str:
    if v is None:
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    # A step with no `Limits` carries NaN bounds (see `test_engine`), which is
    # correct for steps the spec records but does not bound — Current, Power and
    # Resistance. Render those as blank: printing the literal "nan" in a
    # customer-facing Min/Max column reads as a software defect.
    if not math.isfinite(f):
        return ""
    return f"{f:g}"


def _tests_passed(run_meta: dict[str, Any], results: list[dict[str, Any]]) -> str:
    """`"2 / 4"`: report tests whose every row passed, out of the unit's tests.

    The denominator is the tests the unit's rows cover — the script's tests,
    since a test not reached after a failure still leaves N/A rows, and
    Polarity after an LED fail is backfilled as N/A. It used to be the PDF
    template's section list (always the spec's four), so a script with a test
    removed reported a fully passing unit as "3 / 4". A deselected-steps run
    says so.
    """
    groups = group_by_report_test(results)
    passed = sum(
        1 for _, rows in groups
        if rows and all(r.get("passed") and not r.get("skipped") for r in rows)
    )
    total = len(groups)
    if not total:
        return ""
    text = f"{passed} / {total}"
    if "partial" in str(run_meta.get("steps_executed", "")):
        text += " (partial run)"
    return text


def _header_rows(
    run_meta: dict[str, Any], role: str, results: list[dict[str, Any]] | None = None
) -> list[tuple[str, str]]:
    """Header label/value pairs, ordered and selected by the PDF template."""
    values = template_values(run_meta)
    values["tests_passed"] = _tests_passed(run_meta, results or [])
    values["role"] = role_label(role)  # the spec's name, e.g. "Technician (Operator)"
    # The PDF has always shown channel as "CH1 / SN"; the XML uses the bare SN.
    load_ch = str(run_meta.get("load_serial_number", "")).strip()
    if run_meta.get("load_channel"):
        load_ch = (
            f"{run_meta['load_channel']} / {load_ch}"
            if load_ch
            else str(run_meta["load_channel"])
        )
    values["load_channel_id"] = load_ch
    if not values.get("overall_result"):
        values["overall_result"] = "-"

    rows: list[tuple[str, str]] = []
    for entry in read_pdf_template().get("header_fields", []):
        try:
            label, field = entry
        except (TypeError, ValueError):
            continue  # malformed row in an edited template — skip, don't crash
        value = values.get(str(field), "")
        # Step coverage is only meaningful when it was recorded, and only worth
        # a line when it says something. Printing an empty "Tests Executed:"
        # row on every full run would add noise and invite the reader to wonder
        # what is missing.
        if str(field) == "steps_executed" and not str(value).strip():
            continue
        rows.append((str(label), value))
    return rows


def _column_pairs(template: dict[str, Any], key: str) -> list[tuple[str, str]]:
    """`[label, field]` pairs for a results table, falling back to the default."""
    raw = template.get(key) or DEFAULT_PDF_TEMPLATE[key]
    pairs: list[tuple[str, str]] = []
    for entry in raw:
        try:
            label, field = entry
        except (TypeError, ValueError):
            continue  # malformed row in an edited template — skip it
        if field in COLUMN_FIELDS:
            pairs.append((str(label), str(field)))
    return pairs or [(str(a), str(b)) for a, b in DEFAULT_PDF_TEMPLATE[key]]


#: Tests whose Min/Max are shown as "-" (screen, PDF, CSV). The Polarity Test
#: limits are internal (a no-output floor and a sanity ceiling), not a spec
#: range, and printing them confused readers (2026-11-01). The old name is kept
#: so results stored before the rename (1-Dec-2026) still show "-".
HIDDEN_LIMIT_TESTS = frozenset({POLARITY_TEST, "Polarity Check"})
HIDDEN_LIMIT_TEXT = "-"


#: The `Unit` of a Yes/No step (the LED check): its 1/1 limits only encode
#: "answered Yes". "pass" is the outcome, not a unit, so such a row shows its
#: answer and "-" for Min, Max and Unit (customer GUI review LIM-005).
YES_NO_UNIT = "pass"


def is_yes_no(row: dict[str, Any]) -> bool:
    """True for an operator-answered Yes/No result such as the LED check."""
    return str(row.get("unit", "") or "").strip().lower() == YES_NO_UNIT


def _row_names(row: dict[str, Any], test_name: str = "") -> list[str]:
    return [str(row.get("report_test", "")), str(row.get("test_name", "")), str(test_name)]


def is_led_row(row: dict[str, Any], test_name: str = "") -> bool:
    """The green-LED check (its answer is shown as ON / OFF)."""
    return any(re.search(r"\bLED\b", n, re.IGNORECASE) for n in _row_names(row, test_name))


def yes_no_text(value: Any, row: dict[str, Any] | None = None) -> str:
    """The answer of a Yes/No result: "Yes" (1) or "No".

    For the LED check it is the observed state, "ON" or "OFF" (customer GUI
    review 2026-11-30: PASS when the LED is ON, FAIL when it is OFF).
    """
    try:
        yes = float(value) >= 1
    except (TypeError, ValueError):
        yes = False
    if row is not None and is_led_row(row):
        return "ON" if yes else "OFF"
    return "Yes" if yes else "No"


def is_polarity_row(row: dict[str, Any], test_name: str = "") -> bool:
    return bool(set(_row_names(row, test_name)) & HIDDEN_LIMIT_TESTS)


def polarity_text(row: dict[str, Any]) -> str:
    """The detected polarity: "Positive" or "Negative / no voltage".

    The Polarity Test passes only on a positive output voltage above its
    floor (customer GUI review 2026-11-30). A reversed UUT reads about 0 V on
    the 3316G, not a negative voltage, so it cannot be told from a dead one.
    The voltage itself stays in the XML report (Appendix B).
    """
    value, floor = row.get("value"), row.get("min")
    if _is_finite_number(value) and _is_finite_number(floor):
        positive = value >= floor
    else:
        positive = bool(row.get("passed"))
    return "Positive" if positive else "Negative / no voltage"


def limits_hidden(row: dict[str, Any], test_name: str = "") -> bool:
    """True if this result's Min/Max are not shown."""
    names = {str(row.get("report_test", "")), str(row.get("test_name", "")), str(test_name)}
    return bool(names & HIDDEN_LIMIT_TESTS) or is_yes_no(row)


def _row_cells(
    row: dict[str, Any],
    columns: list[tuple[str, str]],
    styles: Any,
    *,
    skipped: bool,
    ok: bool,
) -> list[Any]:
    """Render one results row in the column order the template specifies."""
    status = "N/A" if skipped else ("PASS" if ok else "FAIL")
    # Without a Unit column the unit rides with the value: "24 V".
    unit_in_value = all(field != "unit" for _, field in columns)
    yes_no = is_yes_no(row)
    polarity = is_polarity_row(row)
    cells: list[Any] = []
    for _, field in columns:
        if field == "test_name":
            cells.append(Paragraph(escape(str(row.get("test_name", ""))), styles["Normal"]))
        elif field == "value" and yes_no:
            cells.append("" if skipped else yes_no_text(row.get("value"), row))
        elif field == "value" and polarity:
            cells.append("" if skipped else polarity_text(row))
        elif field == "unit" and (yes_no or polarity):
            cells.append("" if skipped else HIDDEN_LIMIT_TEXT)
        elif field == "value" and unit_in_value and "value_text" not in row:
            unit = str(row.get("unit", "")).strip()
            unit = "Ω" if unit.lower() == "ohm" else unit
            text = "" if skipped else _fmt_num(row.get("value"))
            cells.append(f"{text} {unit}".strip() if text else "")
        elif field == "result":
            cells.append(status)
        elif field == "unit":
            cells.append("" if skipped else str(row.get("unit", "")))
        elif field == "value" and "value_text" in row:
            # A merged measurement point: "23.6 V · 0.436 A · 11.2 W · 57.6 Ω".
            text = "" if skipped else str(row["value_text"])
            cells.append(Paragraph(escape(text), styles["Normal"]))
        elif field in ("min", "max") and limits_hidden(row):
            cells.append(HIDDEN_LIMIT_TEXT)
        else:  # min / max / value — blank rather than 0 for a step never run
            cells.append("" if skipped else _fmt_num(row.get(field)))
    return cells


_QUANTITY_ORDER = {"voltage": 0, "current": 1, "power": 2, "resistance": 3}


def _is_finite_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and math.isfinite(v)


def _merge_point_rows(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows for "All Recorded Steps": one per measurement point, as on screen.

    The V/I/P/R steps of one point (same loop, `report_test` and `Measurement`
    index) become one row named like the results table ("High Load Burn-In
    Test  t2 (15 min)"), with the values joined in the Value column. Min,
    Max and the verdict come from the limited quantity (voltage); any failing
    member fails the row; a point whose steps were all skipped is N/A. Steps
    without a `Quantity` (input check, LED, older scripts) and single-reading
    points (polarity) pass through unchanged. PDF only — the CSV keeps one row per step.
    """
    ordered: list[dict[str, Any]] = []
    points: dict[tuple[int, str, int], list[dict[str, Any]]] = {}
    for row in results:
        test = str(row.get("report_test") or "").strip()
        if not test or not str(row.get("report_quantity") or "").strip():
            ordered.append(row)
            continue
        try:
            idx = int(row.get("report_index") or 0)
        except (TypeError, ValueError):
            idx = 0
        key = (int(row.get("loop", 1) or 1), test, idx)
        if key not in points:
            points[key] = []
            ordered.append({"_point": key})
        points[key].append(row)

    rows: list[dict[str, Any]] = []
    for item in ordered:
        key = item.get("_point")
        if key is None:
            rows.append(item)
            continue
        loop, test, idx = key
        if len(points[key]) == 1:
            rows.append(points[key][0])  # a lone reading (polarity) keeps its row
            continue
        members = sorted(
            points[key],
            key=lambda r: _QUANTITY_ORDER.get(str(r.get("report_quantity", "")).strip().lower(), 9),
        )
        name = f"{test}  t{idx or 1}"
        timed = next((r for r in members if str(r.get("report_time", "")).strip()), None)
        if timed is not None:
            uom = str(timed.get("report_time_uom", "")).strip() or "min"
            name += f" ({str(timed['report_time']).strip()} {uom})"
        ran = [r for r in members if not r.get("skipped")]
        values = []
        for r in ran:
            text = _fmt_num(r.get("value")) if r.get("is_measurement", True) else ""
            if text:
                unit = str(r.get("unit", "")).strip()
                values.append(f"{text} {'Ω' if unit.lower() == 'ohm' else unit}".rstrip())
        limited = next(
            (r for r in ran if _is_finite_number(r.get("min")) and _is_finite_number(r.get("max"))),
            None,
        )
        rows.append({
            "test_name": name,
            "loop": loop,
            "value_text": " · ".join(values) or "N/A",
            "min": limited.get("min") if limited else None,
            "max": limited.get("max") if limited else None,
            "unit": "",
            "passed": all(bool(r.get("passed")) for r in ran),
            "skipped": not ran,
        })
    return rows


#: Quantities printed on an Appendix A measurement line, in spec order.
_APPENDIX_A_QUANTITIES = (
    ("Voltage", "V"),
    ("Current", "A"),
    ("Power", "W"),
    ("Resistance", "Ω"),
)


def _measurement_lines(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """`(label, text)` measurement lines for one Appendix A test section.

    Multi-point tests (High Load) are keyed by `report_index` and labelled
    t1/t2/t3; single-point tests get one unlabelled line. Quantities come from
    `report_quantity`, so the order follows the spec rather than script order.
    """
    by_index: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        try:
            idx = int(row.get("report_index") or 0)
        except (TypeError, ValueError):
            idx = 0
        by_index.setdefault(idx, []).append(row)

    multi = sorted(i for i in by_index if i > 0)
    ordered = [(i, by_index[i]) for i in multi] or [(0, by_index.get(0, []))]

    lines: list[tuple[str, str]] = []
    for position, (idx, group) in enumerate(ordered, start=1):
        by_quantity = {
            str(r.get("report_quantity", "")).strip(): r
            for r in group
            if str(r.get("report_quantity", "")).strip()
        }
        parts: list[str] = []
        for quantity, uom in _APPENDIX_A_QUANTITIES:
            row = by_quantity.get(quantity)
            if row is None:
                continue
            shown = "N/A" if row.get("skipped") else _fmt_num(row.get("value"))
            parts.append(f"{quantity} {shown or '-'} [{uom}]")
        if not parts:
            continue
        # "t1 (1 min)" for every timed point, a single one included: Appendix A
        # prints "t1:" for Low Load too, which used to get no label at all.
        timed = next((r for r in group if str(r.get("report_time", "")).strip()), None)
        label = f"t{position}" if (multi or timed is not None) else ""
        if timed is not None:
            uom = str(timed.get("report_time_uom", "")).strip() or "min"
            label = f"{label} ({str(timed.get('report_time')).strip()} {uom})"
        lines.append((label, "   ".join(parts)))
    return lines


def _expected_text(text: str, rows: list[dict[str, Any]]) -> str:
    """Fill {nominal} {tol} {min} {max} from the test's voltage limits.

    Taken from the first voltage row with real limits (N/A rows carry their
    step's limits too), so a limits change in the editor reaches the report.
    Text without placeholders is returned as is; with placeholders but no
    limits to fill them, the line is left out rather than printed half-empty.
    """
    if "{" not in text:
        return text
    for row in rows:
        if str(row.get("report_quantity", "")).strip().lower() != "voltage":
            continue
        lo, hi = row.get("min"), row.get("max")
        if _is_finite_number(lo) and _is_finite_number(hi) and hi > lo:
            nominal = (lo + hi) / 2
            tol = (hi - lo) / 2 / nominal * 100 if nominal else 0.0
            return (
                text.replace("{nominal}", f"{nominal:g}")
                .replace("{tol}", f"{round(tol, 2):g}")
                .replace("{min}", f"{lo:g}")
                .replace("{max}", f"{hi:g}")
            )
    return ""


def _appendix_a_sections(
    results: list[dict[str, Any]],
    template: dict[str, Any],
    styles: Any,
) -> list[Any]:
    """Per-test Appendix A §2.1.3 sections, or [] if the script has no mapping.

    Returning [] lets the caller fall back to the flat results table, so
    non-spec products (SPREOS, 12VDC RF, …) still get a report.
    """
    grouped = group_by_report_test(results)
    if not grouped:
        return []

    sections_cfg = template.get("test_sections") or {}
    flow: list[Any] = []
    for number, (test_name, rows) in enumerate(grouped, start=1):
        cfg = sections_cfg.get(test_name)
        if cfg is None:
            # A test the Admin added to the script but not to the template:
            # state its limits like the spec's load tests do (all tests run in
            # CR, spec §1.1.3.4). Without voltage limits `_expected_text`
            # returns "" and the line is left out.
            cfg = (
                {"expected": EXPECTED_FROM_LIMITS, "load_mode": "Constant Resistance (CR)"}
                if _expected_text(EXPECTED_FROM_LIMITS, rows)
                else {}
            )
        # A test counts as skipped only when nothing in it ran; a partially-run
        # test that failed must read FAIL, not N/A (spec §1.1.4.5).
        if all(r.get("skipped") for r in rows):
            verdict = "N/A"
        elif all(r.get("passed") for r in rows if not r.get("skipped")):
            verdict = "Pass"
        else:
            verdict = "Fail"

        flow.append(Spacer(1, 0.16 * inch))
        flow.append(
            Paragraph(
                f"<b>Test {number}: {escape(test_name)}</b>", styles["Heading3"]
            )
        )
        colour = "#b91c1c" if verdict == "Fail" else "#000000"
        flow.append(
            Paragraph(
                f'Result [Pass / Fail]: <font color="{colour}"><b>{verdict}</b></font>',
                styles["Normal"],
            )
        )
        expected = _expected_text(str(cfg.get("expected", "")).strip(), rows)
        if expected:
            flow.append(
                Paragraph(f"Expected Value: {escape(expected)}", styles["Normal"])
            )
        load_mode = str(cfg.get("load_mode", "")).strip()
        if load_mode:
            flow.append(Paragraph(f"Load Mode: {escape(load_mode)}", styles["Normal"]))

        lines = _measurement_lines(rows)
        if lines:
            flow.append(
                Paragraph(
                    "Measured Output Value"
                    + ("s" if len(lines) > 1 else "")
                    + ":",
                    styles["Normal"],
                )
            )
            for label, text in lines:
                prefix = f"<b>{escape(label)}:</b> " if label else ""
                flow.append(
                    Paragraph(f"&nbsp;&nbsp;&nbsp;{prefix}{escape(text)}", styles["Normal"])
                )
    return flow


def _write_csv(
    path: Path,
    run_meta: dict[str, Any],
    results: list[dict[str, Any]],
    role: str,
) -> None:
    template = read_pdf_template()
    key = "detail_columns" if can(role, Capability.VIEW_MEASURED_DETAIL) else "summary_columns"
    columns = _column_pairs(template, key)
    # The PDF prints the unit inside Value; the CSV keeps it in its own column
    # so the values stay plain numbers.
    if any(f == "value" for _, f in columns) and not any(f == "unit" for _, f in columns):
        at = next(i for i, (_, f) in enumerate(columns) if f == "value") + 1
        columns = columns[:at] + [("Unit", "unit")] + columns[at:]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Field", "Value"])
        for k, v in _header_rows(run_meta, role, results):
            writer.writerow([k, v])
        writer.writerow([])
        writer.writerow([label for label, _ in columns])
        for row in results:
            skipped = bool(row.get("skipped"))
            status = "N/A" if skipped else ("PASS" if row.get("passed") else "FAIL")
            cells: list[str] = []
            for _, field in columns:
                if field == "test_name":
                    cells.append(str(row.get("test_name", "")))
                elif field == "result":
                    cells.append(status)
                elif field == "value" and is_yes_no(row):
                    cells.append("" if skipped else yes_no_text(row.get("value"), row))
                elif field == "value" and is_polarity_row(row):
                    cells.append("" if skipped else polarity_text(row))
                elif field == "unit":
                    no_unit = is_yes_no(row) or is_polarity_row(row)
                    unit = HIDDEN_LIMIT_TEXT if no_unit else str(row.get("unit", ""))
                    cells.append("" if skipped else unit)
                elif field in ("min", "max") and limits_hidden(row):
                    cells.append(HIDDEN_LIMIT_TEXT)
                else:
                    cells.append("" if skipped else _fmt_num(row.get(field)))
            writer.writerow(cells)




#: The customer's logo (J&J MedTech), bundled with the program.
CUSTOMER_LOGO = ("ui", "assets", "icons", "JJMedTechLogo.png")


def _report_logo(logo_path: str) -> Path | None:
    """The image for the top of the PDF.

    Empty (the default) = the customer's logo; "none" = no logo; anything else
    is a file, relative to the templates folder unless absolute.
    """
    if logo_path.lower() == "none":
        return None
    if not logo_path:
        from paths import resource_path

        candidate = resource_path(*CUSTOMER_LOGO)
    else:
        candidate = Path(logo_path)
        if not candidate.is_absolute():
            candidate = template_dir() / candidate
    return candidate if candidate.is_file() else None


def write_pdf_report(
    path: Path,
    run_meta: dict[str, Any],
    results: list[dict[str, Any]],
    role: str,
) -> None:
    """Build paginated PDF (SimpleDocTemplate + LongTable for results splits across pages)."""
    template = read_pdf_template()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=0.75 * inch,
        leftMargin=0.75 * inch,
        topMargin=0.75 * inch,
        bottomMargin=0.75 * inch,
    )
    styles = getSampleStyleSheet()
    flow: list[Any] = []

    candidate = _report_logo(str(template.get("logo_path", "")).strip())
    if candidate is not None:
        try:
            # lazy=0: decode the image now, so an unreadable logo is caught
            # here. reportlab otherwise defers it to doc.build(), where it
            # failed every report built from the template.
            logo = Image(str(candidate), lazy=0)
            # Keep the logo's own proportions within a 2.2 x 0.55 inch box.
            scale = min(2.2 * inch / logo.imageWidth, 0.55 * inch / logo.imageHeight)
            logo.drawWidth, logo.drawHeight = logo.imageWidth * scale, logo.imageHeight * scale
            logo.hAlign = "LEFT"
            flow.append(logo)
            flow.append(Spacer(1, 0.1 * inch))
        except Exception:
            pass  # an unreadable logo must not cost the run its report

    flow.append(
        Paragraph(f"<b>{escape(str(template.get('title', '')))}</b>", styles["Heading1"])
    )
    subtitle = str(template.get("subtitle", "")).strip()
    if subtitle:
        flow.append(Paragraph(escape(subtitle), styles["Normal"]))
    flow.append(Spacer(1, 0.15 * inch))

    header_data = [["Field", "Value"]]
    for h, v in _header_rows(run_meta, role, results):
        header_data.append([h, v])
    ht = Table(header_data, colWidths=[2.4 * inch, 4 * inch])
    ht.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2f65ca")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    flow.append(ht)
    flow.append(Spacer(1, 0.25 * inch))

    # Appendix A §2.1.3: per-test sections with Result / Expected Value / Load
    # Mode / measured values. Present only for scripts that declare `Report`
    # directives; other products fall through to the flat table alone.
    sections = _appendix_a_sections(results, template, styles)
    if sections:
        flow.append(Paragraph("<b>Tests</b>", styles["Heading2"]))
        flow.extend(sections)
        flow.append(Spacer(1, 0.28 * inch))
        flow.append(Paragraph("<b>All Recorded Steps</b>", styles["Heading2"]))
        flow.append(Spacer(1, 0.1 * inch))

    # Always `detail_columns`, never `summary_columns`. Appendix A §2.1.3.2-
    # 2.1.3.4 require the Measured Output Value on Tests 2/3/4 with no role
    # qualifier, so the archived PDF always carries the numbers. This used to
    # select the column list from `Capability.VIEW_MEASURED_DETAIL`, which
    # Operator lacks — meaning a normal production run archived a
    # PDF of test names and PASS/FAIL with no measurements at all. The
    # capability still gates the live results table and trace log in the UI;
    # what the permanent record must contain is a separate question.
    #
    # `summary_columns` therefore has no effect here and is CSV-only — see
    # `_write_csv`. Selecting it via a dead `if` was worse than not offering it:
    # an admin could edit it, be told the template was valid, save, and see no
    # change in the PDF, which is exactly what spec §1.1.4.4 Note 2 forbids.
    columns = _column_pairs(template, "detail_columns")
    headers = [label for label, _ in columns]
    # The first column absorbs the slack, so renaming or reordering columns in
    # the template cannot push the table off the page.
    table_rows = _merge_point_rows(results)
    rest = 0.75 * inch
    col_w = [rest] * len(headers)
    if any("value_text" in r for r in table_rows):
        # Merged points carry four values; widen Value so they wrap to two lines.
        for i, (_, field) in enumerate(columns):
            if i > 0 and field == "value":
                col_w[i] = 1.45 * inch
    col_w[0] = max(1.2 * inch, 6.35 * inch - sum(col_w[1:]))

    n_cols = len(headers)
    # The rows themselves say how many loops ran; run_meta carries no
    # loop_count, so reading it from there never printed the loop headers.
    loop_total = max(
        [int(run_meta.get("loop_count", 1) or 1)]
        + [int(r.get("loop", 1) or 1) for r in table_rows]
    )
    has_loops = loop_total > 1

    data: list[list[Any]] = [headers]
    loop_header_rows: list[int] = []
    fail_rows: list[int] = []
    current_loop: int | None = None

    for row in table_rows:
        loop_num = int(row.get("loop", 1))
        if has_loops and loop_num != current_loop:
            loop_header_rows.append(len(data))
            data.append(
                [f"Loop {loop_num} of {loop_total}"] + [""] * (n_cols - 1)
            )
            current_loop = loop_num

        skipped = bool(row.get("skipped"))
        ok = bool(row.get("passed"))
        # Spec Rev.1.1 §1.1.4.5: steps after a failure are not performed and are
        # reported N/A — not as a failed measurement of 0.
        if not ok and not skipped:
            fail_rows.append(len(data))

        cells = _row_cells(row, columns, styles, skipped=skipped, ok=ok)
        data.append(cells)

    rt = LongTable(data, colWidths=col_w, repeatRows=1)

    fail_bg = colors.HexColor("#fee2e2")   # light pink — highlights the row
    fail_fg = colors.HexColor("#b91c1c")   # strong red — bold FAIL text

    style_cmds: list[Any] = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#444444")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]
    for ridx in loop_header_rows:
        style_cmds.extend(
            [
                ("SPAN", (0, ridx), (-1, ridx)),
                ("BACKGROUND", (0, ridx), (-1, ridx), colors.HexColor("#2f65ca")),
                ("TEXTCOLOR", (0, ridx), (-1, ridx), colors.whitesmoke),
                ("FONTNAME", (0, ridx), (-1, ridx), "Helvetica-Bold"),
                ("ALIGN", (0, ridx), (-1, ridx), "CENTER"),
                ("TOPPADDING", (0, ridx), (-1, ridx), 6),
                ("BOTTOMPADDING", (0, ridx), (-1, ridx), 6),
            ]
        )
    for ridx in fail_rows:
        style_cmds.extend(
            [
                ("BACKGROUND", (0, ridx), (-1, ridx), fail_bg),
                ("TEXTCOLOR", (-1, ridx), (-1, ridx), fail_fg),
                ("FONTNAME", (-1, ridx), (-1, ridx), "Helvetica-Bold"),
            ]
        )
    rt.setStyle(TableStyle(style_cmds))
    flow.append(rt)

    doc.build(flow)
    path.write_bytes(buffer.getvalue())
    buffer.close()


class XmlQueueError(OSError):
    """The XML report was written to the unit folder but not queued in Pending."""

    def __init__(self, xml_path: Path, folder: Path, cause: Exception) -> None:
        super().__init__(f"{xml_path} could not be queued in {folder}: {cause}")
        self.xml_path, self.folder, self.cause = xml_path, folder, cause


class XmlMappingMissingError(RuntimeError):
    """Raised when a script cannot produce the Appendix B XML structure.

    The nested CAMSTAR document is built from the `Report` / `Quantity`
    directives on a script's steps. Without them there is nothing to map rows
    onto `<Test>` / `<MeasuredOutput>` nodes.

    This used to fall back to a flat one-node-per-row document. That document
    is not what CAMSTAR ingests — `<Name>` instead of `<TestName>`, no
    `<TestLoad>`, no `<Measurement1..3>` — so the fallback produced a file that
    looked like a successful export and was rejected downstream. Failing loudly
    is the point: a missing mapping is a script defect, not a format choice.
    """


def write_xml_report(path: Path, run_meta: dict[str, Any], results: list[dict[str, Any]]) -> None:
    """Write the CAMSTAR XML test report (spec Rev.1.1 Appendix B).

    Raises `XmlMappingMissingError` if the script carries no `Report`
    directives, rather than emitting a non-conformant document.
    """
    if not has_report_mapping(results):
        script = str(run_meta.get("test_program_name") or "this script").strip()
        # Distinguish "the script cannot be mapped" from "the run never reached a
        # mappable step". Both leave `results` without a `report_test`, but the
        # causes are unrelated and only the first is the script author's problem.
        # Blaming the script for the second sent an operator to fix a correct
        # `.tst` after what was really a comms failure.
        if not any(str(r.get("test_name", "")).strip() for r in results):
            raise XmlMappingMissingError(
                "Cannot write the CAMSTAR XML report: the run stopped before any "
                "test was performed, so there are no results to report. This is "
                "usually a station fault rather than a script problem - check "
                "that the electronic load is powered and reachable at the "
                "configured address (Admin > Connections > Check connection). "
                "The script itself was not the cause. The PDF report is unaffected."
            )
        raise XmlMappingMissingError(
            f"Cannot write the CAMSTAR XML report: {script} declares no "
            "'Report' directives, so its results cannot be mapped onto the "
            "Appendix B structure. Add 'Report <TestName>' (and 'Quantity "
            "Voltage|Current|Power|Resistance' on measurement steps, plus "
            "'Measurement <n>' / 'TimePoint <n> min' for multi-point tests) to "
            "the script's steps. The PDF report is unaffected."
        )
    path.write_text(tree_to_text(build_camstar_tree(run_meta, results)), encoding="utf-8")

