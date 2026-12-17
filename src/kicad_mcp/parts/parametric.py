"""Parametric parsing and matching helpers for passive parts and filters.

LCSC search results carry a short description (and, on detail lookup, a list of
parameter name/value pairs).  Value-only substring matching is not sufficient
for parts such as ``0.01`` 1206 shunts or ``27`` 0402 resistors because short
numbers also occur in unrelated descriptions.  This module converts schematic
values and catalog text into SI quantities so callers can verify component
kind, value, package and ratings before accepting a candidate.
"""

from __future__ import annotations

import re
from typing import Any

_MULTIPLIERS = {
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}

_KIND_UNITS = {
    "resistance": ("Ω", "ohm", "ohms", "R"),
    "capacitance": ("F", "farad", "farads"),
    "inductance": ("H", "henry", "henries"),
}

_KIND_ALIASES = {
    "resistance": "resistance",
    "resistor": "resistance",
    "capacitance": "capacitance",
    "capacitor": "capacitance",
    "inductance": "inductance",
    "inductor": "inductance",
}


def _clean(text: Any) -> str:
    value = str(text or "")
    return (
        value.replace("μ", "u")
        .replace("µ", "u")
        .replace("Ω", "ohm")
        .replace("Ω", "ohm")
        .replace("\u00a0", " ")
    )


def component_kind(footprint: str | None, lib_id: str | None = None) -> str | None:
    """Classify a footprint/lib_id as resistor, capacitor or inductor."""
    text = f"{footprint or ''} {lib_id or ''}".lower()
    if any(token in text for token in ("resistor", "r_0201", "r_0402", "r_0603", "r_0805", "r_1206", "r_1210")):
        return "resistor"
    if any(token in text for token in ("capacitor", "c_0201", "c_0402", "c_0603", "c_0805", "c_1206", "c_1210")):
        return "capacitor"
    if any(token in text for token in ("inductor", "l_0201", "l_0402", "l_0603", "l_0805", "l_1206", "l_1210")):
        return "inductor"
    if "ferrite" in text or "fb_" in text:
        return "ferrite"
    if "fuse" in text:
        return "fuse"
    return None


def parse_value(value: Any, kind: str | None) -> float | None:
    """Parse a schematic value such as ``5.1k``, ``100n``, ``0.01``.

    For resistance a suffix is optional (``27`` = 27 ohm).  Capacitance and
    inductance require an explicit unit suffix in the schematic value; bare
    numbers are ambiguous and return ``None``.
    """
    kind = _KIND_ALIASES.get(str(kind or "").lower(), (kind or "").lower() or None)
    if not kind:
        return None
    text = _clean(value).strip().replace(" ", "")
    if not text:
        return None
    # Strip trailing unit spelling, e.g. 10mohm / 100nF / 4.7uH.
    text = re.sub(r"(?i)(ohms?|farads?|henries?|henry)$", "", text)
    for unit in ("ohm", "f", "h", "r"):
        if text.lower().endswith(unit) and len(text) > len(unit):
            candidate = text[: -len(unit)]
            if candidate and candidate[-1] in "pnuµmkKMG":
                text = candidate
            elif unit == "r" and kind == "resistance":
                text = candidate
            break
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([pnuµmkKMG]?)", text)
    if not match:
        return None
    number = float(match.group(1))
    suffix = match.group(2).replace("µ", "u").replace("μ", "u")
    if kind in ("capacitance", "inductance") and not suffix:
        return None
    multiplier = _MULTIPLIERS.get(suffix)
    if multiplier is None:
        return None
    return number * multiplier


def parse_quantities(text: Any, kind: str) -> list[float]:
    """Extract all quantities of ``kind`` from a catalog text."""
    kind = _KIND_ALIASES.get(kind, kind)
    units = _KIND_UNITS.get(kind)
    if not units:
        return []
    cleaned = _clean(text)
    unit_pattern = "|".join(re.escape(unit) for unit in units)
    # Case-sensitive prefix (m vs M); unit matching is case-insensitive.
    pattern = re.compile(
        rf"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([pnuµmkKMG]?)\s*(?i:{unit_pattern})(?![A-Za-z])"
    )
    values = []
    for match in pattern.finditer(cleaned):
        suffix = match.group(2).replace("µ", "u").replace("μ", "u")
        multiplier = _MULTIPLIERS.get(suffix)
        if multiplier is None:
            continue
        values.append(float(match.group(1)) * multiplier)
    return values


def parse_tolerance(text: Any) -> float | None:
    cleaned = _clean(text)
    match = re.search(r"(?:±|\+/-|\+-)\s*(\d+(?:\.\d+)?)\s*%", cleaned)
    if not match:
        match = re.search(r"(\d+(?:\.\d+)?)\s*%", cleaned)
    return float(match.group(1)) if match else None


def parse_power(text: Any) -> list[float]:
    values = []
    for match in re.finditer(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mW|W|kW)(?![A-Za-z0-9])", _clean(text)):
        number = float(match.group(1))
        unit = match.group(2)
        values.append(number * (1e-3 if unit == "mW" else 1e3 if unit == "kW" else 1.0))
    return values


def parse_voltage(text: Any) -> list[float]:
    values = []
    for match in re.finditer(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(kV|V)(?![A-Za-z0-9])", _clean(text)):
        number = float(match.group(1))
        values.append(number * (1e3 if match.group(2) == "kV" else 1.0))
    return values


def parse_current(text: Any) -> list[float]:
    values = []
    for match in re.finditer(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mA|uA|A)(?![A-Za-z0-9])", _clean(text)):
        number = float(match.group(1))
        unit = match.group(2)
        values.append(number * (1e-3 if unit == "mA" else 1e-6 if unit == "uA" else 1.0))
    return values


def candidate_text(candidate: dict[str, Any]) -> str:
    parts = []
    for key in ("catalog", "description", "model", "name", "package", "key_attributes", "category"):
        value = candidate.get(key)
        if value:
            parts.append(str(value))
    catalog_path = candidate.get("catalog_path")
    if isinstance(catalog_path, (list, tuple)):
        parts.extend(str(item) for item in catalog_path if item)
    elif catalog_path:
        parts.append(str(catalog_path))
    params = candidate.get("parameters")
    if isinstance(params, list):
        for param in params:
            if isinstance(param, dict):
                parts.extend(str(param.get(k) or "") for k in ("name", "value"))
            else:
                parts.append(str(param))
    elif isinstance(params, dict):
        parts.extend(f"{k} {v}" for k, v in params.items())
    return " ".join(part for part in parts if part)


def candidate_kind(candidate: dict[str, Any]) -> str | None:
    catalog_text = " ".join(
        [
            str(candidate.get("catalog") or ""),
            " ".join(str(x) for x in (candidate.get("catalog_path") or []))
            if isinstance(candidate.get("catalog_path"), (list, tuple))
            else str(candidate.get("catalog_path") or ""),
            str(candidate.get("description") or ""),
            str(candidate.get("package") or ""),
        ]
    ).lower()
    # Prefer an explicit catalog/description category.
    if any(token in catalog_text for token in ("resistor", "resistors")):
        return "resistor"
    if any(token in catalog_text for token in ("capacitor", "capacitors")):
        return "capacitor"
    if any(token in catalog_text for token in ("inductor", "inductors", "ferrite bead")):
        return "inductor"
    if any(token in catalog_text for token in ("fuse", "fuses")):
        return "fuse"
    # Detail parameters can still identify the family when descriptions are sparse.
    text = candidate_text(candidate).lower()
    if "resistance" in text and not any(token in text for token in ("capacitor", "inductor")):
        return "resistor"
    if "capacitance" in text and not any(token in text for token in ("resistor", "inductor")):
        return "capacitor"
    if "inductance" in text and not any(token in text for token in ("resistor", "capacitor")):
        return "inductor"
    return None


def candidate_package(candidate: dict[str, Any]) -> str | None:
    package_field = str(candidate.get("package") or "").strip()
    for size in ("0201", "0402", "0603", "0805", "1206", "1210", "1812", "2010", "2512"):
        if re.search(rf"(?<!\d){size}(?!\d)", package_field):
            return size
    text = candidate_text(candidate)
    for size in ("0201", "0402", "0603", "0805", "1206", "1210", "1812", "2010", "2512"):
        if re.search(rf"(?<!\d){size}(?!\d)", text):
            return size
    return package_field or None


def _parameter_values(candidate: dict[str, Any], kind: str) -> list[float]:
    """Extract values from explicit detail parameters (if present)."""
    params = candidate.get("parameters")
    values: list[float] = []
    names = {
        "resistance": ("resistance", "ohm", "ohms"),
        "capacitance": ("capacitance", "farad"),
        "inductance": ("inductance", "henry"),
    }.get(kind, ())
    if isinstance(params, list):
        for param in params:
            if not isinstance(param, dict):
                continue
            name = str(param.get("name") or "").lower()
            value = param.get("value")
            if any(token in name for token in names):
                parsed = parse_value(value, kind)
                if parsed is not None:
                    values.append(parsed)
                values.extend(parse_quantities(value, kind))
    elif isinstance(params, dict):
        for name, value in params.items():
            if any(token in str(name).lower() for token in names):
                parsed = parse_value(value, kind)
                if parsed is not None:
                    values.append(parsed)
                values.extend(parse_quantities(value, kind))
    return values


def _same_value(left: float, right: float, rel_tol: float = 0.02) -> bool:
    return abs(left - right) <= max(abs(right) * rel_tol, 1e-15)


def evaluate_candidate(
    candidate: dict[str, Any],
    *,
    kind: str | None = None,
    value: float | None = None,
    package: str | None = None,
    resistance: float | None = None,
    capacitance: float | None = None,
    inductance: float | None = None,
    tolerance_pct: float | None = None,
    power_w: float | None = None,
    voltage_v: float | None = None,
    current_a: float | None = None,
    mpn: str | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Return (ok, reason, details) for one candidate against requirements."""
    details: dict[str, Any] = {}
    text = candidate_text(candidate)
    inferred_kind = candidate_kind(candidate)

    expected_kind = str(kind or "").lower() or None
    expected_kind = {
        "resistance": "resistor",
        "resistor": "resistor",
        "capacitance": "capacitor",
        "capacitor": "capacitor",
        "inductance": "inductor",
        "inductor": "inductor",
    }.get(expected_kind, expected_kind)
    if expected_kind == "ferrite":
        if "ferrite" not in text.lower() and inferred_kind != "inductor":
            return False, "category_mismatch", {"expected": "ferrite", "found": inferred_kind}
        if value is not None:
            actual = parse_quantities(text, "resistance") + _parameter_values(candidate, "resistance")
            details["resistance"] = actual[:5]
            if not actual:
                return False, "resistance_unknown", {"expected": value}
            if not any(_same_value(item, value) for item in actual):
                return False, "resistance_mismatch", {"expected": value, "found": actual[:5]}
    elif expected_kind:
        if expected_kind in ("resistor", "capacitor", "inductor"):
            if inferred_kind and inferred_kind != expected_kind:
                return False, "category_mismatch", {"expected": expected_kind, "found": inferred_kind}
            if inferred_kind is None:
                # Fall back to explicit tokens in the description/catalog.
                token = {"resistor": "resistor", "capacitor": "capacitor", "inductor": "inductor"}[expected_kind]
                if token not in text.lower():
                    return False, "category_mismatch", {"expected": expected_kind, "found": None}
        elif inferred_kind and inferred_kind != expected_kind:
            return False, "category_mismatch", {"expected": expected_kind, "found": inferred_kind}

    value_kind = expected_kind if expected_kind in ("resistor", "capacitor", "inductor") else None
    expected_values = {
        "resistance": resistance,
        "capacitance": capacitance,
        "inductance": inductance,
    }
    for quantity_kind, wanted in expected_values.items():
        if wanted is None:
            # For a schematic value group, use value only for matching family.
            continue
        actual = parse_quantities(text, quantity_kind) + _parameter_values(candidate, quantity_kind)
        details[quantity_kind] = actual[:5]
        if not actual:
            return False, f"{quantity_kind}_unknown", {"expected": wanted}
        if not any(_same_value(actual_value, wanted) for actual_value in actual):
            return False, f"{quantity_kind}_mismatch", {"expected": wanted, "found": actual[:5]}

    if value is not None and value_kind and expected_kind != "ferrite":
        quantity_kind = {"resistor": "resistance", "capacitor": "capacitance", "inductor": "inductance"}[value_kind]
        actual = parse_quantities(text, quantity_kind) + _parameter_values(candidate, quantity_kind)
        details[quantity_kind] = actual[:5]
        if not actual:
            return False, f"{quantity_kind}_unknown", {"expected": value}
        if not any(_same_value(actual_value, value) for actual_value in actual):
            return False, f"{quantity_kind}_mismatch", {"expected": value, "found": actual[:5]}

    if package:
        actual_package = candidate_package(candidate)
        details["package"] = actual_package
        expected_package = re.search(rf"(?<!\d){re.escape(str(package))}(?!\d)", str(actual_package or ""))
        if actual_package:
            if not expected_package:
                # Allow a descriptive package label when it clearly carries the
                # expected size token elsewhere (e.g. "1206 (3216 Metric)").
                if not re.search(rf"(?<!\d){re.escape(str(package))}(?!\d)", str(actual_package)):
                    return False, "package_mismatch", {"expected": package, "found": actual_package}
        elif not re.search(rf"(?<!\d){re.escape(str(package))}(?!\d)", text):
            return False, "package_mismatch", {"expected": package, "found": None}

    if tolerance_pct is not None:
        actual_tol = parse_tolerance(text)
        details["tolerance_pct"] = actual_tol
        if actual_tol is None:
            # Parameter names such as "Tolerance" are covered by text parsing;
            # reject when the tolerance cannot be verified.
            return False, "tolerance_unknown", {"expected_max": tolerance_pct}
        if actual_tol > tolerance_pct + 1e-9:
            return False, "tolerance_mismatch", {"expected_max": tolerance_pct, "found": actual_tol}

    if power_w is not None:
        actual_power = parse_power(text)
        details["power_w"] = actual_power[:5]
        if not actual_power:
            return False, "power_unknown", {"expected_min": power_w}
        if max(actual_power) + 1e-12 < power_w:
            return False, "power_mismatch", {"expected_min": power_w, "found": max(actual_power)}

    if voltage_v is not None:
        actual_voltage = parse_voltage(text)
        details["voltage_v"] = actual_voltage[:5]
        if not actual_voltage:
            return False, "voltage_unknown", {"expected_min": voltage_v}
        if max(actual_voltage) + 1e-12 < voltage_v:
            return False, "voltage_mismatch", {"expected_min": voltage_v, "found": max(actual_voltage)}

    if current_a is not None:
        actual_current = parse_current(text)
        details["current_a"] = actual_current[:5]
        if not actual_current:
            return False, "current_unknown", {"expected_min": current_a}
        if max(actual_current) + 1e-12 < current_a:
            return False, "current_mismatch", {"expected_min": current_a, "found": max(actual_current)}

    if mpn:
        if mpn.lower() not in text.lower():
            return False, "mpn_mismatch", {"expected": mpn}
    return True, "ok", details


def parse_filter_quantity(value: Any, kind: str | None = None) -> float | None:
    """Parse a numeric/parametric filter input (e.g. ``10m`` or ``10mOhm``)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = _clean(value).strip().replace(" ", "")
    text = text.replace("ohm", "").replace("Ω", "").replace("ohms", "")
    if not text:
        return None
    if kind:
        parsed = parse_value(text, kind)
        if parsed is not None:
            return parsed
    # Unit-suffixed strings such as 100nF / 4.7uH / 50V / 5A / 250mW.
    if kind in (None, "capacitance"):
        values = parse_quantities(text, "capacitance")
        if values:
            return values[0]
    if kind in (None, "inductance"):
        values = parse_quantities(text, "inductance")
        if values:
            return values[0]
    if kind in (None, "resistance"):
        values = parse_quantities(text, "resistance")
        if values:
            return values[0]
    if kind in (None, "power"):
        values = parse_power(text)
        if values:
            return values[0]
    if kind in (None, "voltage"):
        values = parse_voltage(text)
        if values:
            return values[0]
    if kind in (None, "current"):
        values = parse_current(text)
        if values:
            return values[0]
    try:
        return float(text)
    except ValueError:
        return None
