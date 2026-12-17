"""IPC-2221 trace capacity and voltage-drop analysis.

Zone-aware checks use the zone outline/filled polygons and the zone's
``min_thickness`` as the copper bottleneck.  Via ampacity is estimated from
the plated barrel cross-section with the IPC-2221 curve.  Both are
approximations: zone fill geometry is simplified to polygon area and via
current sharing is assumed to be equal.
"""

from __future__ import annotations

import math
from pathlib import Path

from .. import board_parser, paths, pcb_edit, sexpr

COPPER_THICKNESS_MIL_PER_OZ = 1.378
MIL_TO_MM = 0.0254
COPPER_THICKNESS_M_PER_OZ = 35e-6
COPPER_RESISTIVITY_OHM_M = 1.72e-8
IPC_K_EXTERNAL = 0.048
IPC_K_INTERNAL = 0.024
VIA_PLATING_UM_DEFAULT = 25.0


def required_width_mm(
    current_a: float,
    copper_oz: float = 1.0,
    temp_rise_c: float = 10.0,
    external: bool = True,
) -> float:
    """Return the IPC-2221 minimum width for a current and copper weight."""
    if current_a <= 0:
        return 0.0
    if copper_oz <= 0:
        raise ValueError("copper_oz must be > 0")
    if temp_rise_c <= 0:
        raise ValueError("temp_rise_c must be > 0")
    k = IPC_K_EXTERNAL if external else IPC_K_INTERNAL
    area_mil2 = (current_a / (k * (temp_rise_c ** 0.44))) ** (1.0 / 0.725)
    thickness_mil = copper_oz * COPPER_THICKNESS_MIL_PER_OZ
    width_mil = area_mil2 / thickness_mil
    return width_mil * MIL_TO_MM


def _copper_oz_from_stackup(stackup: list[dict] | None) -> float | None:
    for row in stackup or []:
        layer_type = str(row.get("type") or "").lower()
        thickness = row.get("thickness_mm")
        if layer_type == "copper" and thickness:
            return round(float(thickness) / COPPER_THICKNESS_M_PER_OZ, 3)
    return None


def _narrowest_segments(rows: list[dict], limit: int = 10) -> list[dict]:
    """Return the thinnest segments with coordinates.

    ``min_width_mm`` alone hides where the bottleneck is; a power net can carry
    1.0 mm for most of its length and still have 0.1 mm where the router had no
    room.
    """
    ordered = sorted(rows, key=lambda row: float(row.get("width_mm") or 0.0))
    out = []
    for row in ordered[:limit]:
        out.append(
            {
                "layer": row.get("layer") or row.get("layer_name"),
                "width_mm": float(row.get("width_mm") or 0.0),
                "start_mm": row.get("start_mm") or row.get("start"),
                "end_mm": row.get("end_mm") or row.get("end"),
            }
        )
    return out


def _track_length_mm(track: dict) -> float:
    start = track.get("start_mm") or [0, 0]
    end = track.get("end_mm") or [0, 0]
    return math.hypot(float(end[0]) - float(start[0]), float(end[1]) - float(start[1]))


def _polygon_area_mm2(pts_node: list | None) -> float | None:
    if not pts_node:
        return None
    points: list[tuple[float, float]] = []
    for xy in sexpr.get_all(pts_node, "xy"):
        if len(xy) >= 3:
            try:
                points.append((float(xy[1]), float(xy[2])))
            except (TypeError, ValueError):
                continue
    if len(points) < 3:
        return None
    area = 0.0
    for index, (x1, y1) in enumerate(points):
        x2, y2 = points[(index + 1) % len(points)]
        area += x1 * y2 - x2 * y1
    return abs(area) / 2.0


def _polygon_bbox(pts_node: list | None) -> list[float] | None:
    if not pts_node:
        return None
    xs: list[float] = []
    ys: list[float] = []
    for xy in sexpr.get_all(pts_node, "xy"):
        if len(xy) >= 3:
            try:
                xs.append(float(xy[1]))
                ys.append(float(xy[2]))
            except (TypeError, ValueError):
                continue
    if not xs or not ys:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


def _zone_layers(zone: list) -> list[str]:
    layers_node = sexpr.get_first(zone, "layers")
    if layers_node:
        return [str(value) for value in layers_node[1:] if not isinstance(value, list)]
    layer = sexpr.get_value(zone, "layer")
    return [str(layer)] if layer else []


def _zone_net(zone: list) -> str | None:
    net_node = sexpr.get_first(zone, "net")
    name = board_parser._net_name(net_node) if net_node else None
    if name and not name.lstrip("-").isdigit():
        return name
    # Older KiCad files store a numeric net id plus a separate net_name.
    return sexpr.get_value(zone, "net_name") or name


def _zone_rows(pcb: Path) -> dict[str, list[dict]]:
    """Return zone metrics grouped by net name (rule areas are skipped)."""
    try:
        root = sexpr.load_file_checked(pcb)
    except Exception:
        return {}
    grouped: dict[str, list[dict]] = {}
    for zone in sexpr.get_all(root, "zone"):
        if sexpr.get_first(zone, "keepout") is not None:
            continue
        net = _zone_net(zone)
        if not net:
            continue
        min_thickness = sexpr.get_value(zone, "min_thickness")
        fill = sexpr.get_first(zone, "fill")
        bridge = sexpr.get_value(fill, "thermal_bridge_width") if fill else None
        polygon = sexpr.get_first(zone, "polygon")
        outline_pts = sexpr.get_first(polygon, "pts") if polygon else None
        outline_area = _polygon_area_mm2(outline_pts)
        bbox = _polygon_bbox(outline_pts)
        bbox_min = (
            min(bbox[2] - bbox[0], bbox[3] - bbox[1]) if bbox else None
        )
        filled: dict[str, float] = {}
        for filled_polygon in sexpr.get_all(zone, "filled_polygon"):
            layer = sexpr.get_value(filled_polygon, "layer")
            area = _polygon_area_mm2(sexpr.get_first(filled_polygon, "pts"))
            if layer and area is not None:
                filled[str(layer)] = filled.get(str(layer), 0.0) + area
        equivalent_width = None
        width_layer = None
        if filled:
            layer_widths = []
            for layer, area in filled.items():
                width = math.sqrt(area)
                if bbox_min is not None:
                    width = min(width, bbox_min)
                layer_widths.append((width, layer))
            if layer_widths:
                equivalent_width, width_layer = max(layer_widths)
        elif outline_area:
            equivalent_width = math.sqrt(outline_area)
            if bbox_min is not None:
                equivalent_width = min(equivalent_width, bbox_min)
        grouped.setdefault(net, []).append(
            {
                "layers": _zone_layers(zone),
                "min_thickness_mm": float(min_thickness) if min_thickness else None,
                "thermal_bridge_width_mm": float(bridge) if bridge else None,
                "outline_area_mm2": round(outline_area, 3) if outline_area else None,
                "filled_area_mm2": round(sum(filled.values()), 3) if filled else None,
                "filled_layers": sorted(filled),
                "bbox_mm": [round(value, 3) for value in bbox] if bbox else None,
                "bbox_min_mm": round(bbox_min, 4) if bbox_min else None,
                "equivalent_width_mm": (
                    round(equivalent_width, 4) if equivalent_width else None
                ),
                "equivalent_width_layer": width_layer,
            }
        )
    return grouped


def _zone_summary(rows: list[dict]) -> dict:
    layers = sorted({layer for row in rows for layer in row.get("layers") or []})
    thicknesses = [
        row["min_thickness_mm"]
        for row in rows
        if row.get("min_thickness_mm") is not None
    ]
    bridges = [
        row["thermal_bridge_width_mm"]
        for row in rows
        if row.get("thermal_bridge_width_mm") is not None
    ]
    filled_areas = [
        row["filled_area_mm2"] for row in rows if row.get("filled_area_mm2")
    ]
    outline_areas = [
        row["outline_area_mm2"] for row in rows if row.get("outline_area_mm2")
    ]
    equivalents = [
        row["equivalent_width_mm"]
        for row in rows
        if row.get("equivalent_width_mm") is not None
    ]
    bbox_mins = [
        row["bbox_min_mm"] for row in rows if row.get("bbox_min_mm") is not None
    ]
    return {
        "zone_count": len(rows),
        "zone_layers": layers,
        "zone_min_thickness_mm": round(min(thicknesses), 4) if thicknesses else None,
        "zone_thermal_bridge_width_mm": round(min(bridges), 4) if bridges else None,
        "zone_filled_area_mm2": round(sum(filled_areas), 3) if filled_areas else None,
        "zone_outline_area_mm2": round(sum(outline_areas), 3) if outline_areas else None,
        "zone_equivalent_width_mm": (
            round(max(equivalents), 4) if equivalents else None
        ),
        "zone_equivalent_width_layer": (
            max(rows, key=lambda row: row.get("equivalent_width_mm") or 0).get(
                "equivalent_width_layer"
            )
            if rows
            else None
        ),
        "zone_bbox_min_mm": round(min(bbox_mins), 4) if bbox_mins else None,
        "zone_filled": bool(filled_areas),
        "zones": rows,
    }


def via_ampacity_a(
    drill_mm: float,
    plating_um: float = VIA_PLATING_UM_DEFAULT,
    temp_rise_c: float = 10.0,
) -> float:
    """Estimate one via barrel's ampacity from its plated copper annulus.

    The barrel is treated as an internal conductor (IPC-2221 k=0.024).  This
    ignores pad spreading and parallel current-sharing imbalance.
    """
    if drill_mm <= 0:
        return 0.0
    if plating_um <= 0:
        raise ValueError("plating_um must be > 0")
    if temp_rise_c <= 0:
        raise ValueError("temp_rise_c must be > 0")
    drill_mil = drill_mm / MIL_TO_MM
    plating_mil = plating_um / 25.4
    inner_mil = max(0.0, drill_mil - 2.0 * plating_mil)
    area_mil2 = math.pi / 4.0 * (drill_mil ** 2 - inner_mil ** 2)
    if area_mil2 <= 0:
        return 0.0
    return IPC_K_INTERNAL * (area_mil2 ** 0.725) * (temp_rise_c ** 0.44)


def analyze_power(
    pcb_path: str | Path,
    requirements: list[dict],
    default_copper_oz: float = 1.0,
    default_temp_rise_c: float = 10.0,
    include_zones: bool = True,
    via_plating_um: float = VIA_PLATING_UM_DEFAULT,
) -> dict:
    """Check each net against a current requirement using IPC-2221.

    Requirements: ``{net, current_a, copper_oz?, temp_rise_c?, max_drop_mv?,
    external?}``.  Copper weight comes from the board stackup when present,
    otherwise ``default_copper_oz`` is used and reported as an assumption.

    When ``include_zones`` is true, zone pours on the net contribute their
    ``min_thickness`` as the width bottleneck and their filled area as a
    copper reservoir.  Via ampacity is estimated from the via barrel.
    """
    pcb = paths.normalize_path(pcb_path)
    if isinstance(requirements, dict):
        requirements = [requirements]
    board = board_parser.read_board(pcb)
    stackup = board.get("stackup")
    stackup_copper = _copper_oz_from_stackup(stackup)
    zones_by_net = _zone_rows(pcb) if include_zones else {}
    results = []
    for requirement in requirements:
        net = str(requirement.get("net") or "")
        current = float(requirement.get("current_a") or 0)
        copper_oz = float(
            requirement.get("copper_oz")
            or stackup_copper
            or default_copper_oz
        )
        temp_rise = float(
            requirement.get("temp_rise_c") or default_temp_rise_c
        )
        external = bool(requirement.get("external", True))
        max_drop_mv = requirement.get("max_drop_mv")
        tracks = pcb_edit.list_tracks(pcb, net=net)
        rows = tracks.get("tracks") or []
        vias = tracks.get("vias") or []
        widths = [float(row.get("width_mm") or 0) for row in rows]
        min_width = min(widths) if widths else None
        total_length = sum(_track_length_mm(row) for row in rows)
        required = required_width_mm(
            current, copper_oz=copper_oz, temp_rise_c=temp_rise,
            external=external,
        )
        drop_mv = None
        if min_width:
            resistance = (
                COPPER_RESISTIVITY_OHM_M
                * (total_length / 1000.0)
                / ((min_width / 1000.0) * (copper_oz * COPPER_THICKNESS_M_PER_OZ))
            )
            drop_mv = current * resistance * 1000.0

        zone = _zone_summary(zones_by_net.get(net) or []) if include_zones else None
        effective_width = min_width
        width_source = "track" if min_width is not None else None
        if zone and zone.get("zone_equivalent_width_mm") is not None:
            if (
                effective_width is None
                or zone["zone_equivalent_width_mm"] > effective_width
            ):
                effective_width = zone["zone_equivalent_width_mm"]
                width_source = "zone_equivalent_width"

        via_capacity = None
        via_total_capacity = None
        via_drill_min = None
        if vias:
            drills = [float(row.get("drill_mm") or 0) for row in vias]
            drills = [drill for drill in drills if drill > 0]
            if drills:
                via_drill_min = min(drills)
                via_capacity = via_ampacity_a(
                    via_drill_min,
                    plating_um=via_plating_um,
                    temp_rise_c=temp_rise,
                )
                via_total_capacity = via_capacity * len(drills)

        status = "PASS"
        reasons: list[str] = []
        if effective_width is None:
            status = "UNKNOWN"
            reasons.append("no tracks or zones on this net")
        elif effective_width < required:
            status = "FAIL"
            reasons.append(
                f"{width_source} width {effective_width:.3f} mm < required "
                f"{required:.3f} mm"
            )
        drop_check_applied = bool(
            max_drop_mv is not None
            and drop_mv is not None
            and not (zone and zone.get("zone_count"))
        )
        if (
            status != "FAIL"
            and drop_check_applied
            and drop_mv > float(max_drop_mv)
        ):
            status = "FAIL"
            reasons.append(
                f"estimated drop {drop_mv:.1f} mV > limit {float(max_drop_mv):.1f} mV"
            )
        if (
            status != "FAIL"
            and via_total_capacity is not None
            and current > via_total_capacity
        ):
            status = "FAIL"
            reasons.append(
                f"via barrel capacity {via_total_capacity:.2f} A < current "
                f"{current:.2f} A"
            )
        if status == "PASS":
            reasons.append(
                "width and drop within limits"
                if via_total_capacity is None
                else "width, drop and via capacity within limits"
            )

        result = {
            "net": net,
            "current_a": current,
            "copper_oz": copper_oz,
            "temp_rise_c": temp_rise,
            "external": external,
            "track_count": len(rows),
            "via_count": tracks.get("via_count"),
            "min_width_mm": round(min_width, 4) if min_width else None,
            "max_width_mm": round(max(widths), 4) if widths else None,
            "narrowest_segments": _narrowest_segments(rows, limit=10),
            "total_length_mm": round(total_length, 3),
            "required_width_mm": round(required, 4),
            "width_margin_mm": (
                round(effective_width - required, 4)
                if effective_width is not None
                else None
            ),
            "effective_width_mm": (
                round(effective_width, 4) if effective_width is not None else None
            ),
            "width_source": width_source,
            "estimated_drop_mv": round(drop_mv, 2) if drop_mv is not None else None,
            "max_drop_mv": max_drop_mv,
            "drop_check_applied": drop_check_applied,
            "drop_note": (
                "track-only estimate; skipped because a zone covers the net"
                if zone and zone.get("zone_count")
                else "track-only estimate"
            ),
            "via_drill_mm": round(via_drill_min, 4) if via_drill_min else None,
            "via_capacity_a": round(via_capacity, 3) if via_capacity else None,
            "via_total_capacity_a": (
                round(via_total_capacity, 3) if via_total_capacity else None
            ),
            "status": status,
            "reason": "; ".join(reasons),
        }
        if zone is not None:
            result.update(
                {
                    "zone_count": zone["zone_count"],
                    "zone_layers": zone["zone_layers"],
                    "zone_min_thickness_mm": zone["zone_min_thickness_mm"],
                    "zone_equivalent_width_mm": zone["zone_equivalent_width_mm"],
                    "zone_equivalent_width_layer": zone[
                        "zone_equivalent_width_layer"
                    ],
                    "zone_bbox_min_mm": zone["zone_bbox_min_mm"],
                    "zone_thermal_bridge_width_mm": zone[
                        "zone_thermal_bridge_width_mm"
                    ],
                    "zone_filled_area_mm2": zone["zone_filled_area_mm2"],
                    "zone_outline_area_mm2": zone["zone_outline_area_mm2"],
                    "zone_filled": zone["zone_filled"],
                    "zone_details": zone["zones"],
                }
            )
        results.append(result)

    failed = [row for row in results if row["status"] == "FAIL"]
    unknown = [row for row in results if row["status"] == "UNKNOWN"]
    return {
        "ok": not failed,
        "stackup_present": bool(stackup),
        "stackup_copper_oz": stackup_copper,
        "zone_analysis_included": bool(include_zones),
        "assumptions": {
            "copper_oz_source": "stackup" if stackup_copper else "default",
            "default_copper_oz": default_copper_oz,
            "default_temp_rise_c": default_temp_rise_c,
            "ipc2221": "external k=0.048, internal k=0.024",
            "copper_resistivity_ohm_m": COPPER_RESISTIVITY_OHM_M,
            "via_ampacity": (
                "plated barrel annulus, IPC-2221 internal curve, equal "
                "current sharing assumed"
            ),
            "via_plating_um": via_plating_um,
            "zone_width": (
                "per-layer equivalent width = min(sqrt(filled layer area), "
                "outline bbox min dimension), best layer reported; zone "
                "min_thickness is a separate fill-quality metric, not a "
                "guaranteed neck width"
            ),
            "drop_estimate": "track-only; zone copper is not included",
        },
        "results": results,
        "failed_nets": [row["net"] for row in failed],
        "unknown_nets": [row["net"] for row in unknown],
    }
