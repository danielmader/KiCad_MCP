"""Stackup-aware single-ended/differential impedance estimates.

Impedance is computed from the board stackup with the IPC-2141 microstrip and
stripline formulas.  These are closed-form estimates, not field-solver
results: solder mask, trapezoidal trace cross-sections, copper roughness and
frequency-dependent dielectric losses are ignored.
"""

from __future__ import annotations

import math
from pathlib import Path

from .. import board_parser, paths, pcb_edit

DEFAULT_ER = 4.5
DEFAULT_COPPER_THICKNESS_MM = 0.035
DEFAULT_WIDTH_TABLE_MM = [0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5]


def _copper_indices(rows: list[dict]) -> list[int]:
    return [
        index
        for index, row in enumerate(rows)
        if str(row.get("type") or "").lower() == "copper"
    ]


def _layer_name(rows: list[dict], index: int) -> str:
    return str(rows[index].get("name") or f"layer_{index}")


def _dielectric_between(
    rows: list[dict],
    start: int,
    end: int,
    default_er: float,
) -> tuple[float, float, bool]:
    """Return (thickness_mm, epsilon_r, er_was_defaulted) for rows[start:end]."""
    thickness = 0.0
    weighted_er = 0.0
    er_missing = False
    for row in rows[start + 1 : end]:
        if str(row.get("type") or "").lower() == "copper":
            continue
        layer_thickness = float(row.get("thickness_mm") or 0.0)
        if layer_thickness <= 0:
            continue
        thickness += layer_thickness
        er = row.get("epsilon_r")
        if er:
            try:
                weighted_er += float(er) * layer_thickness
            except (TypeError, ValueError):
                er_missing = True
        else:
            er_missing = True
    if thickness <= 0:
        return 0.0, default_er, True
    if weighted_er > 0 and not er_missing:
        return thickness, weighted_er / thickness, False
    if weighted_er > 0:
        # Mixed stackup: keep the known dielectric values and report that some
        # rows had no epsilon_r.
        known_thickness = 0.0
        known_er = 0.0
        for row in rows[start + 1 : end]:
            if str(row.get("type") or "").lower() == "copper":
                continue
            layer_thickness = float(row.get("thickness_mm") or 0.0)
            er = row.get("epsilon_r")
            if layer_thickness > 0 and er:
                try:
                    known_thickness += layer_thickness
                    known_er += float(er) * layer_thickness
                except (TypeError, ValueError):
                    continue
        if known_thickness > 0:
            return thickness, known_er / known_thickness, True
    return thickness, default_er, True


def _synthesized_stackup(board: dict, default_er: float) -> list[dict]:
    copper_count = int(board.get("copper_layers") or 2)
    copper_count = max(1, copper_count)
    if copper_count == 1:
        names = ["F.Cu"]
    elif copper_count == 2:
        names = ["F.Cu", "B.Cu"]
    else:
        names = ["F.Cu"] + [f"In{i}.Cu" for i in range(1, copper_count - 1)] + ["B.Cu"]
    board_thickness = float(board.get("board_thickness_mm") or 1.6)
    copper_thickness = DEFAULT_COPPER_THICKNESS_MM
    dielectric_total = max(0.0, board_thickness - copper_count * copper_thickness)
    gap_count = max(1, copper_count - 1)
    gap_thickness = dielectric_total / gap_count if dielectric_total > 0 else 0.0
    rows: list[dict] = []
    for index, name in enumerate(names):
        rows.append(
            {
                "name": name,
                "type": "copper",
                "thickness_mm": copper_thickness,
                "material": None,
                "epsilon_r": None,
                "loss_tangent": None,
                "color": None,
            }
        )
        if index < len(names) - 1:
            rows.append(
                {
                    "name": f"dielectric {index + 1}",
                    "type": "core",
                    "thickness_mm": round(gap_thickness, 4),
                    "material": "synthesized",
                    "epsilon_r": str(default_er),
                    "loss_tangent": None,
                    "color": None,
                }
            )
    return rows


def _microstrip_z0(width_mm: float, height_mm: float, copper_mm: float, er: float) -> float | None:
    if width_mm <= 0 or height_mm <= 0:
        return None
    denominator = 0.8 * width_mm + copper_mm
    if denominator <= 0:
        return None
    return (87.0 / math.sqrt(er + 1.41)) * math.log(5.98 * height_mm / denominator)


def _stripline_z0(width_mm: float, gap_mm: float, copper_mm: float, er: float) -> float | None:
    if width_mm <= 0 or gap_mm <= 0:
        return None
    denominator = 0.67 * math.pi * width_mm * (0.8 + copper_mm / width_mm)
    if denominator <= 0:
        return None
    return (60.0 / math.sqrt(er)) * math.log(4.0 * gap_mm / denominator)


def _diff_microstrip_z0(z0: float, gap_mm: float, height_mm: float) -> float | None:
    if height_mm <= 0:
        return None
    return 2.0 * z0 * (1.0 - 0.48 * math.exp(-0.96 * gap_mm / height_mm))


def _diff_stripline_z0(z0: float, gap_mm: float, gap_total_mm: float) -> float | None:
    if gap_total_mm <= 0:
        return None
    return 2.0 * z0 * (1.0 - 0.37 * math.exp(-2.9 * gap_mm / gap_total_mm))


def _layer_models(rows: list[dict], default_er: float) -> list[dict]:
    indices = _copper_indices(rows)
    models = []
    for position, index in enumerate(indices):
        layer = _layer_name(rows, index)
        copper_mm = float(rows[index].get("thickness_mm") or DEFAULT_COPPER_THICKNESS_MM)
        if len(indices) == 1:
            models.append(
                {
                    "layer": layer,
                    "kind": "unknown",
                    "reference_layers": [],
                    "dielectric_thickness_mm": None,
                    "epsilon_r": None,
                    "copper_thickness_mm": round(copper_mm, 4),
                    "er_defaulted": False,
                }
            )
            continue
        if position == 0:
            reference_index = indices[position + 1]
            thickness, er, defaulted = _dielectric_between(
                rows, index, reference_index, default_er
            )
            models.append(
                {
                    "layer": layer,
                    "kind": "microstrip",
                    "reference_layers": [_layer_name(rows, reference_index)],
                    "dielectric_thickness_mm": round(thickness, 4),
                    "epsilon_r": round(er, 3),
                    "copper_thickness_mm": round(copper_mm, 4),
                    "er_defaulted": defaulted,
                }
            )
        elif position == len(indices) - 1:
            reference_index = indices[position - 1]
            thickness, er, defaulted = _dielectric_between(
                rows, reference_index, index, default_er
            )
            models.append(
                {
                    "layer": layer,
                    "kind": "microstrip",
                    "reference_layers": [_layer_name(rows, reference_index)],
                    "dielectric_thickness_mm": round(thickness, 4),
                    "epsilon_r": round(er, 3),
                    "copper_thickness_mm": round(copper_mm, 4),
                    "er_defaulted": defaulted,
                }
            )
        else:
            upper_index = indices[position - 1]
            lower_index = indices[position + 1]
            upper_thickness, upper_er, upper_defaulted = _dielectric_between(
                rows, upper_index, index, default_er
            )
            lower_thickness, lower_er, lower_defaulted = _dielectric_between(
                rows, index, lower_index, default_er
            )
            total_thickness = upper_thickness + lower_thickness
            if total_thickness > 0:
                er = (
                    upper_er * upper_thickness + lower_er * lower_thickness
                ) / total_thickness
            else:
                er = default_er
            models.append(
                {
                    "layer": layer,
                    "kind": "stripline",
                    "reference_layers": [
                        _layer_name(rows, upper_index),
                        _layer_name(rows, lower_index),
                    ],
                    "dielectric_thickness_mm": round(total_thickness, 4),
                    "epsilon_r": round(er, 3),
                    "copper_thickness_mm": round(copper_mm, 4),
                    "er_defaulted": upper_defaulted or lower_defaulted,
                }
            )
    return models


def _z0_for_model(model: dict, width_mm: float) -> float | None:
    if model["kind"] == "microstrip":
        return _microstrip_z0(
            width_mm,
            model["dielectric_thickness_mm"],
            model["copper_thickness_mm"],
            model["epsilon_r"],
        )
    if model["kind"] == "stripline":
        return _stripline_z0(
            width_mm,
            model["dielectric_thickness_mm"],
            model["copper_thickness_mm"],
            model["epsilon_r"],
        )
    return None


def _suggest_width(model: dict, target_ohm: float) -> float | None:
    low, high = 0.05, 3.0
    low_z = _z0_for_model(model, low)
    high_z = _z0_for_model(model, high)
    if low_z is None or high_z is None:
        return None
    if target_ohm >= low_z:
        return round(low, 4)
    if target_ohm <= high_z:
        return round(high, 4)
    for _ in range(60):
        mid = (low + high) / 2.0
        value = _z0_for_model(model, mid)
        if value is None:
            return None
        if value > target_ohm:
            low = mid
        else:
            high = mid
    return round((low + high) / 2.0, 4)


def _suggest_diff_width(
    model: dict,
    target_ohm: float,
    gap_mm: float,
) -> float | None:
    def value(width_mm: float) -> float | None:
        z0 = _z0_for_model(model, width_mm)
        if z0 is None:
            return None
        if model["kind"] == "microstrip":
            return _diff_microstrip_z0(
                z0, gap_mm, model["dielectric_thickness_mm"]
            )
        return _diff_stripline_z0(
            z0, gap_mm, model["dielectric_thickness_mm"]
        )

    low, high = 0.05, 3.0
    low_z = value(low)
    high_z = value(high)
    if low_z is None or high_z is None:
        return None
    if target_ohm >= low_z:
        return round(low, 4)
    if target_ohm <= high_z:
        return round(high, 4)
    for _ in range(60):
        mid = (low + high) / 2.0
        current = value(mid)
        if current is None:
            return None
        if current > target_ohm:
            low = mid
        else:
            high = mid
    return round((low + high) / 2.0, 4)


def _impedance_table(model: dict, widths: list[float]) -> list[dict]:
    table = []
    for width in widths:
        z0 = _z0_for_model(model, float(width))
        table.append(
            {
                "width_mm": float(width),
                "z0_ohm": round(z0, 2) if z0 is not None else None,
            }
        )
    return table


def _target_result(
    pcb: Path,
    target: dict,
    models: list[dict],
    default_tolerance_pct: float,
) -> dict:
    net = str(target.get("net") or "")
    layer = str(target.get("layer") or "")
    target_ohm = float(target.get("target_ohm") or 0)
    tolerance_pct = float(target.get("tolerance_pct") or default_tolerance_pct)
    differential = bool(target.get("differential", False))
    gap_mm = target.get("gap_mm")
    model = next((row for row in models if row["layer"] == layer), None)
    result = {
        "net": net,
        "layer": layer,
        "target_ohm": target_ohm,
        "tolerance_pct": tolerance_pct,
        "differential": differential,
        "gap_mm": float(gap_mm) if gap_mm is not None else None,
        "model": model,
        "actual_widths_mm": [],
        "measurements": [],
        "nearest": None,
        "suggested_width_mm": None,
        "status": "UNKNOWN",
        "reason": "",
    }
    if target_ohm <= 0:
        result["reason"] = "target_ohm must be > 0"
        return result
    if model is None:
        result["reason"] = f"layer not found in stackup: {layer}"
        return result
    if model["kind"] == "unknown":
        result["reason"] = "no reference plane for this layer"
        return result
    width_override = target.get("width_mm")
    if width_override is not None:
        widths = [float(width_override)]
    else:
        tracks = pcb_edit.list_tracks(pcb, net=net)
        rows = [
            row
            for row in tracks.get("tracks") or []
            if row.get("layer") == layer
        ]
        widths = sorted({round(float(row.get("width_mm") or 0), 4) for row in rows})
        widths = [width for width in widths if width > 0]
    result["actual_widths_mm"] = widths
    if not widths:
        result["reason"] = "no track widths on this net/layer"
        return result
    if differential and gap_mm is None:
        result["reason"] = "differential target needs gap_mm"
        return result
    for width in widths:
        z0 = _z0_for_model(model, width)
        value = z0
        if differential and z0 is not None:
            if model["kind"] == "microstrip":
                value = _diff_microstrip_z0(z0, float(gap_mm), model["dielectric_thickness_mm"])
            else:
                value = _diff_stripline_z0(z0, float(gap_mm), model["dielectric_thickness_mm"])
        result["measurements"].append(
            {
                "width_mm": width,
                "z0_ohm": round(z0, 2) if z0 is not None else None,
                "value_ohm": round(value, 2) if value is not None else None,
            }
        )
    valid = [row for row in result["measurements"] if row["value_ohm"] is not None]
    if not valid:
        result["reason"] = "impedance formula returned no value"
        return result
    nearest = min(valid, key=lambda row: abs(row["value_ohm"] - target_ohm))
    result["nearest"] = nearest
    tolerance = target_ohm * tolerance_pct / 100.0
    if abs(nearest["value_ohm"] - target_ohm) <= tolerance:
        result["status"] = "PASS"
        result["reason"] = (
            f"{nearest['width_mm']:.3f} mm gives {nearest['value_ohm']:.1f} ohm "
            f"within +/-{tolerance_pct:.0f}%"
        )
    else:
        result["status"] = "FAIL"
        result["reason"] = (
            f"nearest {nearest['width_mm']:.3f} mm gives "
            f"{nearest['value_ohm']:.1f} ohm; target {target_ohm:.1f} ohm "
            f"+/-{tolerance_pct:.0f}%"
        )
    result["suggested_width_mm"] = (
        _suggest_diff_width(model, target_ohm, float(gap_mm))
        if differential
        else _suggest_width(model, target_ohm)
    )
    return result


def analyze_stackup(
    pcb_path: str | Path,
    targets: list[dict] | None = None,
    default_er: float = DEFAULT_ER,
    tolerance_pct: float = 10.0,
    width_table: list[float] | None = None,
) -> dict:
    """Report layer impedance models and check optional net/layer targets.

    Targets: ``{net, layer, target_ohm, width_mm?, gap_mm?, differential?,
    tolerance_pct?}``.  Without ``width_mm`` the actual track widths on the
    net/layer are measured from the board.
    """
    pcb = paths.normalize_path(pcb_path)
    if isinstance(targets, dict):
        targets = [targets]
    board = board_parser.read_board(pcb)
    explicit_stackup = board.get("stackup")
    stackup_present = bool(explicit_stackup)
    rows = explicit_stackup or _synthesized_stackup(board, default_er)
    models = _layer_models(rows, default_er)
    widths = [float(value) for value in (width_table or DEFAULT_WIDTH_TABLE_MM)]
    for model in models:
        model["impedance_table"] = _impedance_table(model, widths)

    target_results = []
    for target in targets or []:
        target_results.append(
            _target_result(pcb, target, models, tolerance_pct)
        )
    failed = [row for row in target_results if row["status"] == "FAIL"]
    return {
        "ok": not failed,
        "stackup_present": stackup_present,
        "stackup_source": "board" if stackup_present else "synthesized",
        "board_thickness_mm": board.get("board_thickness_mm"),
        "copper_layers": board.get("copper_layers"),
        "default_er": default_er,
        "width_table_mm": widths,
        "stackup": rows,
        "layers": models,
        "targets": target_results,
        "failed_targets": [row["net"] for row in failed],
        "assumptions": {
            "formula": (
                "IPC-2141 microstrip/stripline; differential values use "
                "edge-coupled closed-form approximations"
            ),
            "reference_plane": (
                "Every signal layer is modelled with a continuous reference "
                "plane on the adjacent copper layer named in "
                "layers[].reference_layers. The stackup alone cannot prove "
                "that; check the board (board_stats / In1/In4 routing) before "
                "trusting the impedance for an inner layer."
            ),
            "reference_plane_unverified_layers": [
                model["layer"] for model in models if model.get("reference_layers")
            ],
            "er_source": (
                "stackup epsilon_r when present, otherwise default_er"
            ),
            "copper_thickness": "stackup copper row, otherwise 0.035 mm",
            "solder_mask": "ignored",
            "trace_shape": "rectangular; trapezoidal etch and copper roughness ignored",
            "field_solver": False,
        },
    }
