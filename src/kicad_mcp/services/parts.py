"""Parts search and BOM services."""

from __future__ import annotations

import time

from .. import bom as bom_lib, paths, sourcing
from ..parts import parametric
from ..parts.http import RateLimitedSession
from ..parts.sites import digikey, icmart, lcsc

_DK_SESSION = digikey.make_session()
_IC_SESSION: RateLimitedSession = icmart.make_session()
_LC_SESSION: RateLimitedSession = lcsc.make_session()

_SITES = ("digikey", "icmart", "lcsc", "all")
_RETRY_DELAY = 0.6
_CATEGORY_CATALOG_IDS = {
    "resistor": [1199],
    "capacitor": [1142],
    "inductor": [1181],
}


def _filter_requirements(
    *,
    package: str | None = None,
    category: str | None = None,
    resistance: float | str | None = None,
    capacitance: float | str | None = None,
    inductance: float | str | None = None,
    tolerance_pct: float | str | None = None,
    power_w: float | str | None = None,
    voltage_v: float | str | None = None,
    current_a: float | str | None = None,
    mpn: str | None = None,
) -> dict:
    category_value = str(category or "").strip().lower() or None
    if category_value in ("resistors",):
        category_value = "resistor"
    if category_value in ("capacitors",):
        category_value = "capacitor"
    if category_value in ("inductors",):
        category_value = "inductor"
    tol = (
        float(parametric.parse_filter_quantity(tolerance_pct, "percent"))
        if tolerance_pct not in (None, "")
        else None
    )
    return {
        "package": str(package).strip() if package not in (None, "") else None,
        "category": category_value,
        "resistance": (
            parametric.parse_filter_quantity(resistance, "resistance")
            if resistance not in (None, "")
            else None
        ),
        "capacitance": (
            parametric.parse_filter_quantity(capacitance, "capacitance")
            if capacitance not in (None, "")
            else None
        ),
        "inductance": (
            parametric.parse_filter_quantity(inductance, "inductance")
            if inductance not in (None, "")
            else None
        ),
        "tolerance_pct": tol,
        "power_w": (
            parametric.parse_filter_quantity(power_w, "power")
            if power_w not in (None, "")
            else None
        ),
        "voltage_v": (
            parametric.parse_filter_quantity(voltage_v, "voltage")
            if voltage_v not in (None, "")
            else None
        ),
        "current_a": (
            parametric.parse_filter_quantity(current_a, "current")
            if current_a not in (None, "")
            else None
        ),
        "mpn": str(mpn).strip() if mpn not in (None, "") else None,
    }


def _item_matches_requirements(item: dict, req: dict) -> bool:
    category = req.get("category")
    text = parametric.candidate_text(item).lower()
    kind = category if category in ("resistor", "capacitor", "inductor") else None
    if category and not kind:
        if category not in text:
            return False
    ok, _, _ = parametric.evaluate_candidate(
        item,
        kind=kind,
        package=req.get("package"),
        resistance=req.get("resistance"),
        capacitance=req.get("capacitance"),
        inductance=req.get("inductance"),
        tolerance_pct=req.get("tolerance_pct"),
        power_w=req.get("power_w"),
        voltage_v=req.get("voltage_v"),
        current_a=req.get("current_a"),
        mpn=req.get("mpn"),
    )
    return ok


def _filter_result(result: dict, req: dict, limit: int) -> dict:
    if result.get("status") == "error" or "items" not in result:
        return result
    original = list(result.get("items") or [])
    kept = [item for item in original if _item_matches_requirements(item, req)]
    out = dict(result)
    out["items"] = kept[:limit]
    out["filtered_out"] = max(0, len(original) - len(kept))
    out["total_matched_before_filter"] = len(original)
    if out.get("status") == "ok" and not out["items"]:
        out["status"] = "no_results"
    return out


def _query_from_filters(query: str, raw: dict) -> str:
    """Build a keyword hint when only parametric filters were provided."""
    if query:
        return query
    terms = []
    for key in (
        "resistance",
        "capacitance",
        "inductance",
        "tolerance_pct",
        "power_w",
        "voltage_v",
        "current_a",
    ):
        value = raw.get(key)
        if value not in (None, ""):
            terms.append(str(value))
    for key in ("package", "category", "mpn"):
        value = raw.get(key)
        if value not in (None, ""):
            terms.append(str(value))
    return " ".join(terms)


def _with_retry(call, retries: int, site: str) -> dict:
    """Run a site search, retrying an empty result once before calling it empty.

    The LCSC endpoint intermittently answers 200 with an empty dataList for a
    query that returns hits seconds later, so one empty page is not proof that
    the part does not exist.
    """
    last: dict = {}
    for attempt in range(max(0, int(retries)) + 1):
        try:
            result = call()
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            if attempt < retries:
                time.sleep(_RETRY_DELAY)
                continue
            return {
                "site": site,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "items": [],
            }
        last = dict(result)
        if result.get("items"):
            last["status"] = "ok"
            return last
        if attempt < retries:
            time.sleep(_RETRY_DELAY)
    last.setdefault("items", [])
    last["status"] = "no_results"
    last["retries"] = int(retries)
    return last


def search(
    query: str = "",
    site: str = "digikey",
    limit: int = 10,
    code: str | None = None,
    retries: int = 1,
    package: str | None = None,
    category: str | None = None,
    resistance: float | str | None = None,
    capacitance: float | str | None = None,
    inductance: float | str | None = None,
    tolerance_pct: float | str | None = None,
    power_w: float | str | None = None,
    voltage_v: float | str | None = None,
    current_a: float | str | None = None,
    mpn: str | None = None,
) -> dict:
    """Search a vendor, or look up one LCSC code exactly with ``code``.

    ``status`` is ``ok``, ``no_results`` or ``error``; an unavailable backend is
    never reported as an empty search. Optional parametric filters are applied
    to the returned candidates before the result is reported.
    """
    site = site.lower().strip()
    if site not in _SITES:
        raise ValueError("site must be 'digikey', 'icmart', 'lcsc', or 'all'")

    if code:
        try:
            detail = lcsc.product(_LC_SESSION, code)
        except Exception as exc:  # noqa: BLE001
            return {
                "site": "lcsc",
                "query": code,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "items": [],
            }
        return {
            "site": "lcsc",
            "query": code,
            "status": "ok",
            "source": "product",
            "items": [detail],
        }

    raw_filters = {
        "package": package,
        "category": category,
        "resistance": resistance,
        "capacitance": capacitance,
        "inductance": inductance,
        "tolerance_pct": tolerance_pct,
        "power_w": power_w,
        "voltage_v": voltage_v,
        "current_a": current_a,
        "mpn": mpn,
    }
    filtered = any(value not in (None, "") for value in raw_filters.values())
    req = _filter_requirements(**raw_filters) if filtered else None
    effective_query = _query_from_filters(query, raw_filters) if filtered else query
    fetch_limit = min(100, max(int(limit) * 4, 20)) if filtered else int(limit)
    catalog_ids = None
    if req and req.get("category") in _CATEGORY_CATALOG_IDS:
        catalog_ids = _CATEGORY_CATALOG_IDS[req["category"]]

    def lcsc_call():
        if catalog_ids:
            return lcsc.search(
                _LC_SESSION,
                effective_query,
                fetch_limit,
                catalog_ids=catalog_ids,
            )
        return lcsc.search(_LC_SESSION, effective_query, fetch_limit)

    def finalize(result: dict, filter_limit: int = limit) -> dict:
        if not filtered or req is None:
            return result
        out = _filter_result(result, req, filter_limit)
        out["filters"] = {key: value for key, value in req.items() if value is not None}
        return out

    if site == "digikey":
        return finalize(
            _with_retry(
                lambda: digikey.search(_DK_SESSION, effective_query, fetch_limit),
                retries,
                "digikey",
            )
        )
    if site == "icmart":
        return finalize(
            _with_retry(
                lambda: icmart.search(_IC_SESSION, effective_query, fetch_limit),
                retries,
                "icmart",
            )
        )
    if site == "lcsc":
        return finalize(_with_retry(lcsc_call, retries, "lcsc"))

    results = {
        "digikey": finalize(
            _with_retry(
                lambda: digikey.search(_DK_SESSION, effective_query, fetch_limit),
                retries,
                "digikey",
            )
        ),
        "icmart": finalize(
            _with_retry(
                lambda: icmart.search(_IC_SESSION, effective_query, fetch_limit),
                retries,
                "icmart",
            )
        ),
        "lcsc": finalize(_with_retry(lcsc_call, retries, "lcsc")),
    }
    statuses = {entry.get("status") for entry in results.values()}
    overall = "ok" if "ok" in statuses else (
        "no_results" if statuses == {"no_results"} else "error"
    )
    return {"query": effective_query, "status": overall, **results}


def bom(
    action: str = "validate",
    path: str = "",
    output_path: str | None = None,
    limit: int = 100,
    verify_details: bool = False,
) -> dict:
    action = action.lower().strip()
    target = paths.normalize_path(path)
    if action == "validate":
        return bom_lib.bom_validate_mpn(target)
    if action == "enrich":
        return bom_lib.bom_enrich(
            target,
            paths.normalize_path(output_path) if output_path else None,
        )
    if action == "jlc":
        return bom_lib.bom_jlc(
            target,
            paths.normalize_path(output_path) if output_path else None,
        )
    if action == "orderability":
        return sourcing.prepare_orderable_bom(
            target,
            limit=limit,
            apply=False,
            verify_details=bool(verify_details),
        )
    raise ValueError("action must be validate, enrich, jlc or orderability")
