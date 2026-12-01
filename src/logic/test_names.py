"""The names of the product's tests, in one place (customer GUI review, 1-Dec-2026).

The customer asked for the same wording everywhere -- screen, Limits screen,
test list, PDF, CSV and the MES XML `<TestName>`:

* "Input Connection Check"          -> "Voltage Presence Check"
* "Polarity Check"                  -> "Polarity Test"
* "Burn-In / Continuous Load Test"  -> "High Load Burn-In Test" (EXEC-011)

Test versions already stored in the catalog, and report templates saved on a
station, still carry the old names. A stored version is never rewritten (it
stays as it was run, for traceability); instead the old names are translated
when a script is read (`ScriptManager.parse_text`) and when the PDF template is
read, so an existing station shows and reports the new names without anyone
re-importing the test. Saving a version from the Limits screen then stores the
new names.
"""

from __future__ import annotations

LED_TEST = "LED Indication Test"
VOLTAGE_PRESENCE_CHECK = "Voltage Presence Check"
POLARITY_TEST = "Polarity Test"
LOW_LOAD_TEST = "Low Load Stability Test"
HIGH_LOAD_TEST = "High Load Burn-In Test"

#: Old test name -> current name (the `Report` test names and engine checks).
LEGACY_TEST_NAMES: dict[str, str] = {
    "Input Connection Check": VOLTAGE_PRESENCE_CHECK,
    "Polarity Check": POLARITY_TEST,
    "Burn-In / Continuous Load Test": HIGH_LOAD_TEST,
}

#: Old start of a step or group name -> current one ("Burn-In 300W Setup",
#: "Burn-In 300W - 5 Minutes" -> "High Load 300W ...").
_LEGACY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("Burn-In ", "High Load "),
    ("Polarity Check ", "Polarity Test "),
)


def current_test_name(name: str) -> str:
    """`name` with an old test name replaced by the current one."""
    return LEGACY_TEST_NAMES.get(name.strip(), name)


def current_step_name(name: str) -> str:
    """A step or group name with an old test name or prefix replaced."""
    renamed = LEGACY_TEST_NAMES.get(name.strip())
    if renamed is not None:
        return renamed
    for old, new in _LEGACY_PREFIXES:
        if name.startswith(old):
            return new + name[len(old):]
    return name
