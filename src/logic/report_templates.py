"""Admin-editable report templates for the XML and PDF outputs.

Spec Rev.1.1 §1.1.4.4 Notes 1 and 2 require that an authorized administrator be
able to update the XML report template and the final PDF report template, with
the changes reflected in generated reports. Both were previously hardcoded in
`report_generator.py`, so any change meant a new software build.

What is templated and what is not
---------------------------------
The *fixed* parts are templated: the report wrapper, which `<Information>`
fields appear and in what order, the PDF title, and the PDF header/column
layout. The *repeating* parts are not: the `<Tests>` subtree is generated from
the `Report`/`Quantity`/`Measurement` directives carried by the test steps (see
`logic.report_xml`), because its shape is dictated by what the run actually
measured and must stay valid for CAMSTAR. In the XML template the generated
subtree is spliced in wherever an empty `<Tests/>` element appears.

Templates live under `data/templates/` and are seeded from the built-in
defaults on first use. A missing, unreadable, or malformed template falls back
to the default rather than failing the run — losing a report would be worse
than ignoring a bad edit, and the fallback is logged by the caller.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from typing import Any

from paths import user_data_path
from logic.test_names import (
    HIGH_LOAD_TEST,
    LED_TEST,
    LOW_LOAD_TEST,
    POLARITY_TEST,
    current_test_name,
)

TEMPLATE_DIR_NAME = "templates"
XML_TEMPLATE_NAME = "report_template.xml"
PDF_TEMPLATE_NAME = "report_template.json"

#: Marker element in the XML template that the generated <Tests> subtree
#: replaces. Present as an empty element so the template stays valid XML.
TESTS_PLACEHOLDER = "Tests"

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

DEFAULT_XML_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<!--
  CAMSTAR test-report template.

  Placeholders written as {{ name }} (without the spaces) are replaced with run
  values. Available names:
    uut_type, tester_name, employee_id, serial_number, part_number,
    start_time, end_time, overall_result, test_program_name,
    load_channel_id, test_load_model, tester_serial, software_version

  The empty <Tests/> element is replaced by the generated test results. Keep it
  exactly once, and do not put anything inside it.

  Elements and attributes may be added, removed, renamed or reordered. Anything
  that is not a placeholder is copied through verbatim.

  type="PS_Test" identifies the report kind to the customer's MES (requested
  2026-11-02); PowerSupply_ATE_Report.xsd requires it.
-->
<TestReport type="PS_Test">
    <Information>
        <ProductName>{{uut_type}}</ProductName>
        <OperatorName>{{tester_name}}</OperatorName>
        <SerialNumber>{{serial_number}}</SerialNumber>
        <TestDateTime>{{start_time}}</TestDateTime>
        <TestLoad>
            <Model>{{test_load_model}}</Model>
            <ChannelID>{{load_channel_id}}</ChannelID>
        </TestLoad>
    </Information>
    <Tests/>
</TestReport>
"""

#: Expected-Value text computed from a test's voltage limits (see
#: `report_generator._expected_text`).
EXPECTED_FROM_LIMITS = "{nominal}VDC ±{tol}% ({min}-{max} V)"

DEFAULT_PDF_TEMPLATE: dict[str, Any] = {
    "title": "Power Supply EM-5406-00F / EM-5406-00 Load Test Report",
    "subtitle": "Complies with TI-5406-00, latest revision.",
    "logo_path": "",
    # Appendix A §2.1.2's five fields first, with its labels and order; then
    # the result and traceability rows (2026-10-28). Employee ID, End Time,
    # SW SN and Role remain available as fields for an admin to add back.
    "header_fields": [
        ["Product Name", "uut_type"],
        ["Operator Name", "tester_name"],
        ["Serial Number (UUT)", "serial_number"],
        ["Test Date & Time", "test_datetime"],
        ["Test Load 3316G Channel ID (SN)", "load_channel_id"],
        ["Result (Overall)", "overall_result"],
        ["Tests Passed", "tests_passed"],
        ["Part Number", "part_number"],
        ["Test Program", "test_program_name"],
        ["SW Version", "software_version"],
    ],
    "_previous_header_fields": [
        ["Result (Overall)", "overall_result"],
        ["User Name", "tester_name"],
        ["Employee ID", "employee_id"],
        # Spec Rev.1.1 §2.1.2 names one "Product Name" field, and the CAMSTAR
        # template maps `<ProductName>` to `uut_type` (report_template.xml). This
        # row used to carry `test_program_name` — the test script and version —
        # so the same run reported "Power main" in the XML and
        # "biosense_test V1.0" in the PDF for a field the customer cross-checks
        # between the two. The script/version is still useful traceability, so it
        # keeps its own row under a label that says what it is.
        ["Product Name", "uut_type"],
        ["Test Program", "test_program_name"],
        ["PartNumber", "part_number"],
        ["SN", "serial_number"],
        ["Test Load 3316G Channel ID (SN)", "load_channel_id"],
        ["Start Time", "start_time"],
        ["End Time", "end_time"],
        ["SW SN", "tester_serial"],
        ["SW Version", "software_version"],
        ["Role / Report Detail", "role"],
        # How many of the report tests (LED, Polarity, Low Load, High Load)
        # passed: "2 / 4". Adds "(partial run)" when steps were deselected
        # before the run, which leaves no N/A row — the disclosure the older
        # "Tests Executed 17 / 20 (partial)" line made. `steps_executed` is
        # still available as a field (and in the XML).
        ["Tests Passed", "tests_passed"],
    ],
    # [column label, value field]. Fields: test_name, min, max, value, unit,
    # result. Labels are free text; fields must come from that set.
    #
    # `detail_columns` drives the PDF's "All Recorded Steps" table, and the CSV
    # export for roles holding `Capability.VIEW_MEASURED_DETAIL`.
    #
    # No "Unit" column (2026-10-28): a merged measurement point carries four
    # units, so the unit is printed with the value ("24 V", "1 pass"). The CSV
    # adds its own Unit column back so the numbers stay machine-readable.
    "detail_columns": [
        ["Test Name", "test_name"],
        ["Min", "min"],
        ["Max", "max"],
        ["Value", "value"],
        ["Status", "result"],
    ],
    # CSV-ONLY, for roles without `Capability.VIEW_MEASURED_DETAIL`. The PDF
    # ignores this and always uses `detail_columns`: Appendix A requires the
    # measured values in the archived report regardless of who ran the test.
    # See the comment in `report_generator.write_pdf_report`.
    "summary_columns": [
        ["Test Name", "test_name"],
        ["Result", "result"],
    ],
    # Appendix A §2.1.3: per-test sections. Keyed by the `Report <name>` value a
    # step declares in the .tst, which is also the Appendix B <TestName>. Each
    # entry supplies the static text the spec prints above the measurements:
    #   expected   -> "Expected Value:" line
    #   load_mode  -> "Load Mode:" line (omitted when blank, e.g. Tests 1-2)
    # Admin-editable, per spec §1.1.4.4 Note 2. A test with no entry here still
    # renders its measurements, just without the two static lines.
    "test_sections": {
        LED_TEST: {
            "expected": "Green LED ON and Steady",
            "load_mode": "",
        },
        POLARITY_TEST: {
            "expected": "Positive (+24VDC)",
            "load_mode": "",
        },
        # {nominal} {tol} {min} {max} are filled from the test's actual voltage
        # limits, so a limits change in the editor shows in the report (Req
        # 22/25). With 22.8-25.2 V: "24VDC ±5% (22.8-25.2 V)".
        LOW_LOAD_TEST: {
            "expected": EXPECTED_FROM_LIMITS,
            "load_mode": "Constant Resistance (CR)",
        },
        HIGH_LOAD_TEST: {
            "expected": EXPECTED_FROM_LIMITS,
            "load_mode": "Constant Resistance (CR)",
        },
    },
}

#: Per-row value fields a PDF results column may reference.
COLUMN_FIELDS: frozenset[str] = frozenset(
    {"test_name", "min", "max", "value", "unit", "result"}
)


def template_dir():
    return user_data_path(TEMPLATE_DIR_NAME)


def _template_path(name: str):
    return template_dir() / name


#: Earlier shipped defaults, comments aside. A station whose XML template still
#: matches one of these was never edited, so it is moved to the new default.
_PREVIOUS_XML_DEFAULTS = (
    DEFAULT_XML_TEMPLATE.replace('<TestReport type="PS_Test">', "<TestReport>"),
)


def _xml_body(text: str) -> str:
    """Template text without comments and whitespace, to compare structure only."""
    return re.sub(r"\s+", "", re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL))


def ensure_templates_seeded() -> None:
    """Write the default templates to disk if they are not there yet.

    An XML template that is still an earlier default (never edited by an Admin)
    is replaced by the current default; an edited one is left alone. One whose
    structure is the current default but whose comments are not (the comment
    names the XSD file, renamed 2026-11-17) gets the current comments: the
    report XML is unchanged, since comments are not copied into it.
    """
    directory = template_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        xml_path = _template_path(XML_TEMPLATE_NAME)
        if not xml_path.exists():
            xml_path.write_text(DEFAULT_XML_TEMPLATE, encoding="utf-8")
        else:
            text = xml_path.read_text(encoding="utf-8")
            stored = _xml_body(text)
            outdated = stored in {_xml_body(t) for t in _PREVIOUS_XML_DEFAULTS}
            old_comments = stored == _xml_body(DEFAULT_XML_TEMPLATE) and text != DEFAULT_XML_TEMPLATE
            if outdated or old_comments:
                xml_path.write_text(DEFAULT_XML_TEMPLATE, encoding="utf-8")
        pdf_path = _template_path(PDF_TEMPLATE_NAME)
        if not pdf_path.exists():
            pdf_path.write_text(
                json.dumps(DEFAULT_PDF_TEMPLATE, indent=2), encoding="utf-8"
            )
    except OSError:
        pass  # read-only install: callers fall back to the built-in defaults


def read_xml_template() -> str:
    """Current XML template text, or the built-in default."""
    try:
        text = _template_path(XML_TEMPLATE_NAME).read_text(encoding="utf-8")
    except OSError:
        return DEFAULT_XML_TEMPLATE
    return text if text.strip() else DEFAULT_XML_TEMPLATE


def write_xml_template(text: str) -> None:
    validate_xml_template(text)  # refuse to persist something unusable
    template_dir().mkdir(parents=True, exist_ok=True)
    _template_path(XML_TEMPLATE_NAME).write_text(text, encoding="utf-8")


#: Previous default header rows (before Appendix A ordering, 2026-10-28), with
#: either Tests line. A saved template that still equals one is upgraded.
_OLD_HEADERS = [
    DEFAULT_PDF_TEMPLATE.pop("_previous_header_fields"),
]
_OLD_HEADERS.append(
    [["Tests Executed", "steps_executed"] if h == ["Tests Passed", "tests_passed"] else h
     for h in _OLD_HEADERS[0]]
)

#: The default results columns before the Unit column was folded into Value.
_OLD_DETAIL_COLUMNS = [
    ["Test Name", "test_name"], ["Min", "min"], ["Max", "max"],
    ["Value", "value"], ["Unit", "unit"], ["Status", "result"],
]


def read_pdf_template() -> dict[str, Any]:
    """Current PDF template config, with defaults filled in for missing keys."""
    merged = dict(DEFAULT_PDF_TEMPLATE)
    try:
        loaded = json.loads(_template_path(PDF_TEMPLATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return merged
    if isinstance(loaded, dict):
        merged.update(loaded)
    # A template saved before 2026-10-28 still has the Unit column; drop it
    # from the unedited default column set only.
    if [list(c) for c in merged.get("detail_columns") or []] == _OLD_DETAIL_COLUMNS:
        merged["detail_columns"] = [list(c) for c in DEFAULT_PDF_TEMPLATE["detail_columns"]]
    if [list(h) for h in merged.get("header_fields") or []] in _OLD_HEADERS:
        merged["header_fields"] = [list(h) for h in DEFAULT_PDF_TEMPLATE["header_fields"]]
    sections = merged.get("test_sections")
    if isinstance(sections, dict):
        upgraded = {}
        for name, cfg in sections.items():
            if isinstance(cfg, dict) and str(cfg.get("expected", "")).strip() == "24VDC ±5%":
                cfg = {**cfg, "expected": EXPECTED_FROM_LIMITS}
            # A template saved before the tests were renamed (1-Dec-2026) is
            # keyed by the old names; the scripts now report the new ones.
            name = current_test_name(name)
            if name not in upgraded:
                upgraded[name] = cfg
        merged["test_sections"] = upgraded
    # A template saved before 2026-10-28 still lists the step count. Swap that
    # exact default row for the tests-passed one; an admin's own rows are kept.
    headers = merged.get("header_fields")
    if isinstance(headers, list):
        merged["header_fields"] = [
            ["Tests Passed", "tests_passed"]
            if list(entry) == ["Tests Executed", "steps_executed"] else entry
            for entry in headers
            if isinstance(entry, (list, tuple))
        ]
    return merged


def write_pdf_template(text: str) -> None:
    validate_pdf_template(text)
    template_dir().mkdir(parents=True, exist_ok=True)
    _template_path(PDF_TEMPLATE_NAME).write_text(text, encoding="utf-8")


class TemplateError(ValueError):
    """A template edit that would break report generation."""


def validate_xml_template(text: str) -> None:
    """Reject an XML template that cannot produce a report."""
    if not text.strip():
        raise TemplateError("Template is empty.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise TemplateError(f"Not well-formed XML: {exc}") from exc

    markers = [root] if root.tag == TESTS_PLACEHOLDER else []
    markers += root.findall(f".//{TESTS_PLACEHOLDER}")
    if len(markers) != 1:
        raise TemplateError(
            f"Template must contain exactly one empty <{TESTS_PLACEHOLDER}/> element "
            f"marking where results are inserted (found {len(markers)})."
        )
    if len(markers[0]) or (markers[0].text or "").strip():
        raise TemplateError(
            f"<{TESTS_PLACEHOLDER}/> must be empty - its contents are generated."
        )

    # Comments are dropped when the template is parsed, so placeholders inside
    # them never render — don't hold the author to the known-name list there.
    without_comments = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    unknown = sorted(
        set(_PLACEHOLDER_RE.findall(without_comments)) - set(placeholder_names())
    )
    if unknown:
        raise TemplateError(
            "Unknown placeholder(s): "
            + ", ".join(f"{{{{{name}}}}}" for name in unknown)
            + ".\nAvailable: "
            + ", ".join(sorted(placeholder_names()))
        )


def validate_pdf_template(text: str) -> None:
    """Reject a PDF template config that cannot produce a report."""
    try:
        loaded = json.loads(text)
    except ValueError as exc:
        raise TemplateError(f"Not valid JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise TemplateError("Template must be a JSON object.")

    fields = loaded.get("header_fields", [])
    if not isinstance(fields, list):
        raise TemplateError("'header_fields' must be a list of [label, field] pairs.")
    known = set(placeholder_names()) | {"role"}
    for entry in fields:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise TemplateError(
                f"Each header field must be a [label, field] pair; got {entry!r}."
            )
        if entry[1] not in known:
            raise TemplateError(
                f"Unknown header field {entry[1]!r}.\nAvailable: "
                + ", ".join(sorted(known))
            )
    for key in ("detail_columns", "summary_columns"):
        if key not in loaded:
            continue
        columns = loaded[key]
        if not isinstance(columns, list) or not columns:
            raise TemplateError(
                f"'{key}' must be a non-empty list of [label, field] pairs."
            )
        for entry in columns:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise TemplateError(
                    f"Each {key} entry must be a [label, field] pair; got {entry!r}."
                )
            if entry[1] not in COLUMN_FIELDS:
                raise TemplateError(
                    f"Unknown column field {entry[1]!r}.\nAvailable: "
                    + ", ".join(sorted(COLUMN_FIELDS))
                )

    sections = loaded.get("test_sections")
    if sections is not None:
        # Free-form keys (they match whatever `Report <name>` a script declares,
        # so new products need no code change), but the shape must hold or the
        # Appendix A renderer would fail mid-report.
        if not isinstance(sections, dict):
            raise TemplateError(
                "'test_sections' must be an object keyed by test name."
            )
        for name, cfg in sections.items():
            if not isinstance(cfg, dict):
                raise TemplateError(
                    f"'test_sections[{name!r}]' must be an object with "
                    "'expected' and/or 'load_mode' text."
                )
            for field in ("expected", "load_mode"):
                if field in cfg and not isinstance(cfg[field], str):
                    raise TemplateError(
                        f"'test_sections[{name!r}].{field}' must be text."
                    )


def placeholder_names() -> set[str]:
    """Placeholder names the XML template may use."""
    return {
        "uut_type",
        "tester_name",
        "employee_id",
        "serial_number",
        "part_number",
        "start_time",
        "end_time",
        "overall_result",
        "test_program_name",
        "load_channel_id",
        # "17 / 20 (partial)" when steps were deselected before the run; blank
        # for a full run. Must stay in step with `report_xml.template_values` —
        # a name missing here is rejected by `validate_pdf_template` even though
        # the report layer would render it fine.
        "steps_executed",
        "tests_passed",
        "test_datetime",
        "test_load_model",
        "tester_serial",
        "software_version",
    }


# Characters XML 1.0 forbids even escaped (e.g. control codes a barcode
# scanner can send).
_XML_INVALID_RE = re.compile("[^\x09\x0A\x0D\x20-\uD7FF\uE000-\uFFFD]")


def _xml_value(value: str) -> str:
    """A run value made safe for XML text and attribute values."""
    text = _XML_INVALID_RE.sub("", str(value))
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;").replace("'", "&apos;")
    )


def substitute(text: str, values: dict[str, str]) -> str:
    """Replace `{{name}}` with `values[name]`, XML-escaped; unknown names become empty.

    Escaped because the result is parsed as XML: a serial like "AB&12" or an
    operator "Smith & Sons" used to make the parse fail, and the unit got no
    CAMSTAR XML at all.
    """
    return _PLACEHOLDER_RE.sub(lambda m: _xml_value(values.get(m.group(1), "")), text)
