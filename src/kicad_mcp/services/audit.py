"""Board statistics, width audits and schematic/PCB netlist parity.

These fill gaps found while re-laying out a 6-layer board: there was no way to
see per-layer copper usage, to detect segments thinner than their net class, or
to compare a schematic netlist against the placed pads.
"""

from __future__ import annotations

import fnmatch
import json
import re
import tempfile
from pathlib import Path

from .. import kicad_cli, paths, pcb_edit, sch_parser

_DUMP_SCRIPT = r"""
import json, sys
from collections import Counter
import pcbnew

p = json.load(open(sys.argv[1], encoding="utf-8"))
board = pcbnew.LoadBoard(p["pcb"])
MM = pcbnew.ToMM

def mm(value):
    return round(MM(value), 4)

layers = []
for lid in range(pcbnew.PCB_LAYER_ID_COUNT):
    try:
        if not board.IsLayerEnabled(lid):
            continue
        name = board.GetLayerName(lid)
    except Exception:
        continue
    if name.endswith(".Cu"):
        layers.append(name)

tracks = []
vias = []
for tr in board.GetTracks():
    if isinstance(tr, pcbnew.PCB_VIA):
        try:
            pos = tr.GetPosition()
            vias.append({
                "x": mm(pos.x), "y": mm(pos.y),
                "dia": round(MM(tr.GetFrontWidth()), 4),
                "drill": round(MM(tr.GetDrillValue()), 4),
                "net": tr.GetNetname(),
                "uuid": tr.m_Uuid.AsString(),
            })
        except Exception:
            continue
        continue
    try:
        a, b = tr.GetStart(), tr.GetEnd()
        tracks.append({
            "net": tr.GetNetname(),
            "layer": board.GetLayerName(tr.GetLayer()),
            "w": round(MM(tr.GetWidth()), 4),
            "x1": mm(a.x), "y1": mm(a.y),
            "x2": mm(b.x), "y2": mm(b.y),
            "len": round(MM(tr.GetLength()), 4),
        })
    except Exception:
        continue

zones = []
for z in board.Zones():
    try:
        bb = z.GetBoundingBox()
        zones.append({
            "layer": board.GetLayerName(z.GetLayer()),
            "net": z.GetNetname(),
            "priority": z.GetAssignedPriority(),
            "rule_area": bool(z.GetIsRuleArea()),
            "bbox_mm": [mm(bb.GetLeft()), mm(bb.GetTop()), mm(bb.GetRight()), mm(bb.GetBottom())],
        })
    except Exception:
        continue

pads = 0
netnames = set()
for fp in board.GetFootprints():
    ref = fp.GetReference()
    for pad in fp.Pads():
        pads += 1
        try:
            net = pad.GetNetname()
        except Exception:
            net = ""
        if net:
            netnames.add(net)

print(json.dumps({
    "ok": True,
    "layers": layers,
    "tracks": tracks,
    "vias": vias,
    "zones": zones,
    "pad_count": pads,
    "footprint_count": len(list(board.GetFootprints())),
    "net_count": len(netnames),
    "track_count": len(tracks),
    "via_count": len(vias),
}))
"""


def _dump(pcb: Path) -> dict:
    result = pcb_edit._run_on_pcb(
        _DUMP_SCRIPT,
        pcb,
        {"pcb": str(pcb)},
        timeout=300.0,
        write_back=False,
    )
    if not result.get("ok"):
        raise RuntimeError(f"pcb dump failed: {result.get('result') or result}")
    return result.get("result") or {}


def _project_netclasses(pcb: Path) -> tuple[dict, list[tuple[str, str]]]:
    """Return {class: width_mm} and [(class, pattern)] from the project file."""
    project = pcb.with_suffix(".kicad_pro")
    widths: dict[str, float] = {"Default": 0.0}
    patterns: list[tuple[str, str]] = []
    if not project.is_file():
        return widths, patterns
    try:
        data = json.loads(project.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return widths, patterns
    settings = data.get("net_settings") or {}
    for entry in settings.get("classes") or []:
        name = str(entry.get("name") or "Default")
        try:
            widths[name] = float(entry.get("track_width") or 0.0)
        except (TypeError, ValueError):
            widths[name] = 0.0
    for entry in settings.get("netclass_patterns") or []:
        cls = str(entry.get("netclass") or "")
        pattern = str(entry.get("pattern") or "")
        if cls and pattern:
            patterns.append((cls, pattern))
    return widths, patterns


def _netclass_of(net: str, patterns: list[tuple[str, str]]) -> str:
    for cls, pattern in patterns:
        if fnmatch.fnmatchcase(net, pattern):
            return cls
    return "Default"


def board_stats(pcb_path: str | Path) -> dict:
    """Per-layer copper usage, via sizes, zones and net/pad counts."""
    pcb = paths.normalize_path(pcb_path)
    data = _dump(pcb)
    per_layer: dict[str, dict] = {
        name: {"segments": 0, "length_mm": 0.0, "nets": set()} for name in data["layers"]
    }
    width_hist: dict[str, int] = {}
    for track in data["tracks"]:
        layer = track["layer"]
        if layer not in per_layer:
            per_layer[layer] = {"segments": 0, "length_mm": 0.0, "nets": set()}
        per_layer[layer]["segments"] += 1
        per_layer[layer]["length_mm"] = round(per_layer[layer]["length_mm"] + track["len"], 2)
        per_layer[layer]["nets"].add(track["net"])
        key = f"{track['w']:.2f}"
        width_hist[key] = width_hist.get(key, 0) + 1
    via_sizes: dict[str, int] = {}
    for via in data["vias"]:
        key = f"{via['dia']:.2f}/{via['drill']:.2f}"
        via_sizes[key] = via_sizes.get(key, 0) + 1
    return {
        "ok": True,
        "layers": [
            {
                "layer": name,
                "segments": info["segments"],
                "length_mm": info["length_mm"],
                "net_count": len(info["nets"]),
            }
            for name, info in per_layer.items()
        ],
        "track_width_histogram_mm": dict(sorted(width_hist.items())),
        "via_sizes_dia_drill_mm": dict(sorted(via_sizes.items())),
        "zones": [
            {
                "layer": zone["layer"],
                "net": zone["net"],
                "priority": zone["priority"],
                "rule_area": zone["rule_area"],
                "bbox_mm": zone["bbox_mm"],
            }
            for zone in data["zones"]
        ],
        "counts": {
            "footprints": data["footprint_count"],
            "pads": data["pad_count"],
            "nets": data["net_count"],
            "segments": data["track_count"],
            "vias": data["via_count"],
            "zones": len(data["zones"]),
        },
    }


# Fabricator DFM rules checked against via (drill, pad diameter) pairs.
# Facts are limited to documented supplier rules; keep additions sourced.
DFM_RULES: dict[str, list[dict]] = {
    "jlcpcb": [
        {
            "rule": "jlcpcb_4wire_kelvin_test",
            "severity": "high",
            "drill_mm": 0.20,
            "diameter_mm": 0.40,
            "message": (
                "JLCPCB requires a mandatory paid 4-Wire Kelvin Test for "
                "holes with 0.20 mm drill / 0.40 mm diameter."
            ),
            "recommendation": (
                "Change the via pad diameter to 0.45 mm "
                "(0.20 mm drill / 0.45 mm pad) to avoid the mandatory test."
            ),
            "recommended_diameter_mm": 0.45,
        }
    ],
}
_FABRICATOR_ALIASES = {"jlc": "jlcpcb", "jlcpcb": "jlcpcb"}
_DFM_TOLERANCE_MM = 0.005


def via_dfm_check(pcb_path: str | Path, fabricator: str = "jlcpcb") -> dict:
    """Flag via drill/pad pairs that match supplier DFM rules.

    Returns matching via UUIDs and sample positions so the caller can apply
    ``board_edit`` ``set_via_size`` with the exact UUID list.
    """
    pcb = paths.normalize_path(pcb_path)
    requested = str(fabricator or "jlcpcb").strip().lower()
    fab = _FABRICATOR_ALIASES.get(requested)
    rules = DFM_RULES.get(fab, []) if fab else []
    data = _dump(pcb)
    vias = data.get("vias") or []
    via_sizes: dict[str, int] = {}
    for via in vias:
        key = f"{via['dia']:.2f}/{via['drill']:.2f}"
        via_sizes[key] = via_sizes.get(key, 0) + 1
    issues: list[dict] = []
    for rule in rules:
        matched = [
            via
            for via in vias
            if abs(float(via.get("dia", 0.0)) - rule["diameter_mm"]) <= _DFM_TOLERANCE_MM
            and abs(float(via.get("drill", 0.0)) - rule["drill_mm"]) <= _DFM_TOLERANCE_MM
        ]
        if not matched:
            continue
        issues.append(
            {
                "rule": rule["rule"],
                "severity": rule["severity"],
                "count": len(matched),
                "drill_mm": rule["drill_mm"],
                "diameter_mm": rule["diameter_mm"],
                "message": rule["message"],
                "recommendation": rule["recommendation"],
                "recommended_diameter_mm": rule["recommended_diameter_mm"],
                "via_uuids": [via.get("uuid") for via in matched if via.get("uuid")],
                "sample_positions_mm": [
                    [via.get("x"), via.get("y")] for via in matched[:5]
                ],
            }
        )
    result = {
        "ok": not issues,
        "fabricator": fab or requested,
        "supported": fab in DFM_RULES,
        "checked_rules": [rule["rule"] for rule in rules],
        "via_count": len(vias),
        "via_sizes_dia_drill_mm": dict(sorted(via_sizes.items())),
        "issues": issues,
    }
    if not result["supported"]:
        result["note"] = "no DFM rules configured for this fabricator"
    return result


def net_width_audit(pcb_path: str | Path, tolerance_mm: float = 0.01) -> dict:
    """List segments thinner than their net class requires.

    A router that necks down to the global minimum track width leaves power nets
    with segments far below the class width; this is a real electrical defect
    that clearance-only DRC does not report.
    """
    pcb = paths.normalize_path(pcb_path)
    data = _dump(pcb)
    widths, patterns = _project_netclasses(pcb)
    findings: list[dict] = []
    per_net: dict[str, dict] = {}
    for track in data["tracks"]:
        cls = _netclass_of(track["net"], patterns)
        target = float(widths.get(cls) or 0.0)
        if target <= 0:
            continue
        if track["w"] + tolerance_mm >= target:
            continue
        entry = per_net.setdefault(
            track["net"],
            {"net": track["net"], "netclass": cls, "target_mm": target,
             "segments": 0, "min_width_mm": track["w"]},
        )
        entry["segments"] += 1
        entry["min_width_mm"] = min(entry["min_width_mm"], track["w"])
        if len(findings) < 200:
            findings.append(
                {
                    "net": track["net"],
                    "netclass": cls,
                    "layer": track["layer"],
                    "width_mm": track["w"],
                    "target_mm": target,
                    "from_mm": [track["x1"], track["y1"]],
                    "to_mm": [track["x2"], track["y2"]],
                }
            )
    nets = sorted(per_net.values(), key=lambda item: (-item["segments"], item["net"]))
    return {
        "ok": True,
        "netclasses": {name: round(value, 3) for name, value in widths.items()},
        "under_width_net_count": len(nets),
        "under_width_segment_count": sum(item["segments"] for item in nets),
        "nets": nets,
        "segments": findings,
    }


def _normalise_net(name: str) -> str:
    return str(name or "").lstrip("/")


def netlist_compare(
    schematic_path: str | Path,
    pcb_path: str | Path,
) -> dict:
    """Compare schematic netlist nodes against the pads placed on the board."""
    sch = paths.normalize_path(schematic_path)
    pcb = paths.normalize_path(pcb_path)
    out = Path(tempfile.gettempdir()) / "kicad-mcp" / "netlist-compare" / f"{sch.stem}.net"
    out.parent.mkdir(parents=True, exist_ok=True)
    export = kicad_cli.export_netlist(sch, out, refresh=True)
    netlist = sch_parser.read_netlist(out)
    sch_map: dict[tuple[str, str], str] = {}
    for net in netlist.get("nets") or []:
        name = _normalise_net(net.get("name"))
        if name.startswith("unconnected-"):
            continue
        for node in net.get("nodes") or []:
            ref = str(node.get("ref") or "")
            pin = str(node.get("pin") or "")
            if ref and pin:
                sch_map[(ref, pin)] = name

    dump = _dump(pcb)
    # pads are not part of the track dump; read them with a tiny second script
    pad_script = r"""
import json, sys
import pcbnew
p = json.load(open(sys.argv[1], encoding="utf-8"))
board = pcbnew.LoadBoard(p["pcb"])
out = []
for fp in board.GetFootprints():
    ref = fp.GetReference()
    for pad in fp.Pads():
        num = pad.GetNumber()
        if not num:
            continue
        try:
            net = pad.GetNetname()
        except Exception:
            net = ""
        out.append([ref, num, net])
print(json.dumps({"ok": True, "pads": out}))
"""
    pad_result = pcb_edit._run_on_pcb(
        pad_script, pcb, {"pcb": str(pcb)}, timeout=300.0, write_back=False
    )
    pads = (pad_result.get("result") or {}).get("pads") or []
    pcb_map = {(ref, num): _normalise_net(net) for ref, num, net in pads}

    mismatches = []
    missing_on_pcb = []
    for key, name in sch_map.items():
        have = pcb_map.get(key)
        if have is None:
            missing_on_pcb.append({"ref": key[0], "pin": key[1], "schematic_net": name})
        elif have != name:
            mismatches.append(
                {
                    "ref": key[0],
                    "pin": key[1],
                    "schematic_net": name,
                    "pcb_net": have,
                }
            )
    extra = [
        {"ref": key[0], "pin": key[1], "pcb_net": name}
        for key, name in pcb_map.items()
        if key not in sch_map and name
    ]
    return {
        "ok": not mismatches and not missing_on_pcb,
        "summary": {
            "schematic_nodes": len(sch_map),
            "pcb_pads": len(pcb_map),
            "mismatch_count": len(mismatches),
            "missing_on_pcb_count": len(missing_on_pcb),
            "pcb_only_count": len(extra),
            "dumped_tracks": dump.get("track_count"),
        },
        "export": export,
        "mismatches": mismatches[:200],
        "missing_on_pcb": missing_on_pcb[:200],
        "pcb_only": extra[:200],
    }
