"""Combined review service and report artifacts."""

from __future__ import annotations

import json
import time
from pathlib import Path

from .. import paths
from ..adapters import metrics
from . import audit as audit_service
from . import manufacturing as manufacturing_service
from . import validation


def markdown(result: dict, stem: str) -> str:
    lines = [
        f"# Board Review — {stem}",
        "",
        f"Status: **{result.get('status')}**",
        "",
    ]
    conditions = result.get("conditions") or []
    if conditions:
        lines.append("## Conditions")
        for condition in conditions:
            detail = ", ".join(
                f"{key}={value}"
                for key, value in condition.items()
                if key not in ("kind", "note") and value not in (None, [], {})
            )
            note = condition.get("note")
            lines.append(
                f"- **{condition.get('kind')}**"
                + (f" ({detail})" if detail else "")
                + (f" — {note}" if note else "")
            )
        lines.append("")
    lines.append("## Board")
    board_summary = (result.get("board") or {}).get("summary") or {}
    lines.extend(
        [
            f"- DRC: {board_summary.get('drc')}",
            f"- DRC unconnected: {board_summary.get('drc_unconnected')}",
            f"- Mechanical: {board_summary.get('mechanical')}",
            f"- Silk: {board_summary.get('silk')}",
            f"- GND isolated groups: {board_summary.get('gnd_isolated_groups')}",
            f"- Copper slivers: {board_summary.get('copper_slivers')}",
            "",
            "## Schematic",
        ]
    )
    schematic_summary = (result.get("schematic") or {}).get("summary") or {}
    lines.extend(
        [
            f"- ERC: {schematic_summary.get('erc')}",
            f"- Unconnected: {schematic_summary.get('unconnected_count')}",
            "",
        ]
    )
    manufacturing = result.get("manufacturing")
    if manufacturing:
        lines.extend(
            [
                "## Manufacturing",
                f"- ok: {manufacturing.get('ok')}",
                "",
            ]
        )
    dfm = result.get("dfm")
    if dfm:
        lines.extend(
            [
                "## DFM",
                f"- fabricator: {dfm.get('fabricator')}",
                f"- ok: {dfm.get('ok')}",
            ]
        )
        for issue in dfm.get("issues") or []:
            lines.append(
                f"- {issue.get('rule')}: {issue.get('count')} x "
                f"{issue.get('drill_mm')}/{issue.get('diameter_mm')} mm - "
                f"{issue.get('recommendation')}"
            )
        lines.append("")
    return "\n".join(lines)


def _conditions(
    board: dict,
    schematic_result: dict | None,
    manufacturing_result: dict | None,
    dfm_result: dict | None = None,
) -> list[dict]:
    """Explain every reason the review is not a clean PASS."""
    conditions: list[dict] = []
    board_summary = board.get("summary") or {}
    drc_summary = board_summary.get("drc") or {}
    warnings = int(drc_summary.get("warning") or 0)
    if warnings:
        types: dict[str, int] = {}
        warning_ids: list[dict] = []
        for violation in (board.get("drc") or {}).get("violations") or []:
            if str(violation.get("severity")) == "warning":
                key = str(violation.get("type") or "unknown")
                types[key] = types.get(key, 0) + 1
                warning_ids.append(
                    {
                        "id": violation.get("id"),
                        "type": key,
                        "nets": violation.get("nets") or [],
                    }
                )
        condition = {
            "kind": "drc_warning",
            "count": warnings,
            "types": types,
        }
        if any(row.get("id") or row.get("nets") for row in warning_ids):
            condition["violations"] = warning_ids
        conditions.append(condition)
    erc = (schematic_result or {}).get("summary", {}).get("erc") or {}
    erc_warnings = int(erc.get("warning") or 0)
    if erc_warnings:
        conditions.append({"kind": "erc_warning", "count": erc_warnings})
    isolated = int(board_summary.get("gnd_isolated_groups") or 0)
    if isolated:
        conditions.append(
            {
                "kind": "gnd_isolated_groups",
                "count": isolated,
                "note": "approximate island grouping; confirm in the zone inspector",
            }
        )
    slivers = int(board_summary.get("copper_slivers") or 0)
    if slivers:
        conditions.append({"kind": "copper_slivers", "count": slivers})
    keepout = int(board_summary.get("keepout_violations") or 0)
    if keepout:
        conditions.append({"kind": "keepout_violations", "count": keepout})
    unconnected = board.get("unconnected") or {}
    counts = unconnected.get("counts") or {}
    pad_level = int(counts.get("pads") or 0) + int(counts.get("tracks") or 0) + int(
        counts.get("vias") or 0
    )
    if pad_level:
        conditions.append(
            {"kind": "unconnected_pad_level", "count": pad_level}
        )
    zone_pairs = int(board_summary.get("unconnected_zone_pairs") or 0)
    if zone_pairs:
        conditions.append(
            {
                "kind": "unconnected_zone_pairs",
                "count": zone_pairs,
                "note": "zone-to-zone artifacts, no floating pad or track",
            }
        )
    mechanical = board_summary.get("mechanical") or {}
    unintended = int(mechanical.get("edge_clearance_unintended_count") or 0)
    if unintended:
        edge_rows = (
            (board.get("mechanical") or {}).get("edge_clearance") or {}
        ).get("unintended") or []
        refs = sorted(
            {str(row.get("ref")) for row in edge_rows if row.get("ref")}
        )
        condition = {
            "kind": "edge_clearance",
            "count": unintended,
            "intended_overhangs": int(
                mechanical.get("edge_clearance_intended_count") or 0
            ),
        }
        if refs:
            condition["refs"] = refs
        conditions.append(condition)
    if manufacturing_result and not manufacturing_result.get("ok"):
        classification = manufacturing_result.get("classification") or {}
        conditions.append(
            {
                "kind": "manufacturing",
                "verdict": classification.get("verdict"),
                "data_errors": classification.get("data_errors") or [],
            }
        )
    if dfm_result and not dfm_result.get("ok"):
        conditions.append(
            {
                "kind": "dfm",
                "fabricator": dfm_result.get("fabricator"),
                "issues": [
                    {
                        "rule": issue.get("rule"),
                        "count": issue.get("count"),
                        "drill_mm": issue.get("drill_mm"),
                        "diameter_mm": issue.get("diameter_mm"),
                        "recommendation": issue.get("recommendation"),
                    }
                    for issue in (dfm_result.get("issues") or [])
                ],
            }
        )
    return conditions


def run(
    pcb: Path,
    schematic: Path,
    manufacturing_dir: str | Path | None = None,
    include_items: bool = False,
    report_dir: str | Path | None = None,
    fabricator: str = "jlcpcb",
) -> dict:
    started = time.perf_counter()
    board = validation.board_validate(
        pcb,
        schematic if schematic.is_file() else None,
        include_items=include_items,
    )
    schematic_result = (
        validation.sch_validate(schematic, include_items=include_items)
        if schematic.is_file()
        else None
    )
    manufacturing_result = None
    if manufacturing_dir:
        manufacturing_result = manufacturing_service.verify(
            pcb,
            manufacturing_dir,
            fabricator=fabricator,
        )
    dfm_result = (
        manufacturing_result.get("dfm")
        if manufacturing_result and manufacturing_result.get("dfm")
        else audit_service.via_dfm_check(pcb, fabricator=fabricator)
    )
    conditions = _conditions(board, schematic_result, manufacturing_result, dfm_result)
    status = "PASS"
    if (
        not board.get("ok")
        or (schematic_result and not schematic_result.get("ok"))
        or (manufacturing_result and not manufacturing_result.get("ok"))
    ):
        status = "FAIL"
    elif conditions:
        status = "CONDITIONAL"
    result = {
        "ok": True,
        "status": status,
        "conditions": conditions,
        "board": board,
        "schematic": schematic_result,
        "manufacturing": manufacturing_result,
        "dfm": dfm_result,
    }
    if report_dir:
        root = paths.normalize_path(report_dir)
        root.mkdir(parents=True, exist_ok=True)
        json_path = root / f"{pcb.stem}-review.json"
        md_path = root / f"{pcb.stem}-review.md"
        json_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        md_path.write_text(markdown(result, pcb.stem), encoding="utf-8")
        result["report"] = {"json": str(json_path), "markdown": str(md_path)}
    metrics.record(
        "service",
        service="review_run",
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
        status=status,
    )
    return result
