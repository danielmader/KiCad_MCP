"""PCB editing and copper-connectivity analysis via KiCad's bundled pcbnew python.

Edit helpers (add_tracks / add_via / refill_zones) save the board in place and,
by default, write a timestamped .bak next to the file first. Analysis helpers
(find_isolated_islands) are read-only. All pcbnew scripts print exactly one
JSON line on stdout; SWIG chatter goes to stderr and is returned for diagnostics.

Note: pcbnew scripts must never call PCB_TRACK.GetWidth() without a layer
argument on vias - that raises a wx assert dialog and hangs the process.
Always pass an explicit layer for vias (t.GetWidth(pcbnew.F_Cu)).
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import kicad_cli, paths

_DEFAULT_TIMEOUT = 300.0
# KiCad 10 raises a modal wxWidgets assert dialog for deprecated pcbnew calls
# (for example PCB_VIA.GetWidth without a layer). A dialog blocks the headless
# runner, so every generated script starts by disabling wx asserts.
_SCRIPT_PREAMBLE = (
    "import wx\n"
    "try:\n"
    "    wx.DisableAsserts()\n"
    "except Exception:\n"
    "    pass\n"
)
_CONNECTION_MODES = {"full", "thermal", "none", "tht_thermal", "inherited"}

_ADD_TRACKS_SCRIPT = r"""
import json, math, sys
import pcbnew

MM = 1e6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}

_LAYERS = {
    "F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu,
    "F.SilkS": pcbnew.F_SilkS, "B.SilkS": pcbnew.B_SilkS,
    "F.Mask": pcbnew.F_Mask, "B.Mask": pcbnew.B_Mask,
    "F.Paste": pcbnew.F_Paste, "B.Paste": pcbnew.B_Paste,
    "F.Adhes": pcbnew.F_Adhes, "B.Adhes": pcbnew.B_Adhes,
    "Edge.Cuts": pcbnew.Edge_Cuts, "F.CrtYd": pcbnew.F_CrtYd,
    "B.CrtYd": pcbnew.B_CrtYd, "F.Fab": pcbnew.F_Fab, "B.Fab": pcbnew.B_Fab,
}

# Inner copper layers (In1.Cu .. In30.Cu) exist only in multi-layer boards.
for _i in range(1, 31):
    _key = "In%d.Cu" % _i
    _attr = "In%d_Cu" % _i
    if hasattr(pcbnew, _attr):
        _LAYERS[_key] = getattr(pcbnew, _attr)


def _layer(name):
    if name in _LAYERS:
        return _LAYERS[name]
    try:
        return pcbnew.GetLayer(name)
    except Exception:
        return None


try:
    board = pcbnew.LoadBoard(p["pcb"])
    net = None
    _raw = p["net"]
    for _candidate in (_raw, _raw.lstrip("/"), "/" + _raw.lstrip("/")):
        net = board.FindNet(_candidate)
        if net is not None and net.GetNetname().lstrip("/") == _candidate.lstrip("/"):
            break
        net = None
    if net is None:
        names = set()
        for t in board.GetTracks():
            if t.GetNetname():
                names.add(t.GetNetname())
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                if pad.GetNetname():
                    names.add(pad.GetNetname())
        out = {"error": "net_not_found", "net": p["net"], "available_nets": sorted(names)}
    else:
        layer_id = _layer(p["layer"])
        if layer_id is None:
            out = {"error": "bad_layer", "layer": p["layer"]}
        else:
            pts = p["points"]
            width = int(round(p["width"] * MM))
            added = 0
            uuids = []
            for i in range(len(pts) - 1):
                t = pcbnew.PCB_TRACK(board)
                t.SetStart(pcbnew.VECTOR2I(int(round(pts[i][0] * MM)), int(round(pts[i][1] * MM))))
                t.SetEnd(pcbnew.VECTOR2I(int(round(pts[i + 1][0] * MM)), int(round(pts[i + 1][1] * MM))))
                t.SetWidth(width)
                t.SetLayer(layer_id)
                t.SetNetCode(net.GetNetCode())
                board.Add(t)
                added += 1
                uuids.append(t.m_Uuid.AsString())
            pcbnew.SaveBoard(p["pcb"], board)
            out = {
                "added_segments": added,
                "uuids": uuids,
                "net": net.GetNetname(),
                "layer": p["layer"],
                "width_mm": p["width"],
            }
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""

_ADD_VIA_SCRIPT = r"""
import json, sys
import pcbnew

MM = 1e6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}

try:
    board = pcbnew.LoadBoard(p["pcb"])
    net = None
    _raw = p["net"]
    for _candidate in (_raw, _raw.lstrip("/"), "/" + _raw.lstrip("/")):
        net = board.FindNet(_candidate)
        if net is not None and net.GetNetname().lstrip("/") == _candidate.lstrip("/"):
            break
        net = None
    if net is None:
        names = set()
        for t in board.GetTracks():
            if t.GetNetname():
                names.add(t.GetNetname())
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                if pad.GetNetname():
                    names.add(pad.GetNetname())
        out = {"error": "net_not_found", "net": p["net"], "available_nets": sorted(names)}
    else:
        v = pcbnew.PCB_VIA(board)
        v.SetPosition(pcbnew.VECTOR2I(int(round(p["x"] * MM)), int(round(p["y"] * MM))))
        v.SetWidth(int(round(p["diameter"] * MM)))
        v.SetDrill(int(round(p["drill"] * MM)))
        v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        v.SetNetCode(net.GetNetCode())
        board.Add(v)
        pcbnew.SaveBoard(p["pcb"], board)
        out = {"via_added": True, "uuid": v.m_Uuid.AsString(), "at_mm": [p["x"], p["y"]],
               "diameter_mm": p["diameter"], "drill_mm": p["drill"], "net": net.GetNetname()}
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""

_BOARD_QUERY_SCRIPT = r"""
import json, sys
import pcbnew

MM = 1e6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}
try:
    board = pcbnew.LoadBoard(p["pcb"])
    kind = p.get("kind")

    def layer_name(layer):
        try:
            return pcbnew.LayerName(layer)
        except Exception:
            return str(layer)

    def layer_id(name):
        # LSET.Contains expects a PCB_LAYER_ID enum, not a plain integer.
        mapping = {
            "F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu,
            "In1.Cu": pcbnew.In1_Cu, "In2.Cu": pcbnew.In2_Cu,
            "In3.Cu": getattr(pcbnew, "In3_Cu", None),
            "In4.Cu": getattr(pcbnew, "In4_Cu", None),
            "F.SilkS": pcbnew.F_SilkS, "B.SilkS": pcbnew.B_SilkS,
            "F.Mask": pcbnew.F_Mask, "B.Mask": pcbnew.B_Mask,
            "F.Paste": pcbnew.F_Paste, "B.Paste": pcbnew.B_Paste,
            "Edge.Cuts": pcbnew.Edge_Cuts,
            "F.CrtYd": pcbnew.F_CrtYd, "B.CrtYd": pcbnew.B_CrtYd,
            "F.Fab": pcbnew.F_Fab, "B.Fab": pcbnew.B_Fab,
        }
        if name in mapping and mapping[name] is not None:
            return mapping[name]
        try:
            return pcbnew.GetLayer(name)
        except Exception:
            return None

    def attr_info(fp):
        value = fp.GetAttributes()
        flags = []
        for name, flag in (
            ("through_hole", getattr(pcbnew, "FP_THROUGH_HOLE", 0)),
            ("smd", getattr(pcbnew, "FP_SMD", 0)),
            ("exclude_from_pos_files", getattr(pcbnew, "FP_EXCLUDE_FROM_POS_FILES", 0)),
            ("exclude_from_bom", getattr(pcbnew, "FP_EXCLUDE_FROM_BOM", 0)),
            ("board_only", getattr(pcbnew, "FP_BOARD_ONLY", 0)),
            ("dnp", getattr(pcbnew, "FP_DNP", 0)),
        ):
            if flag and (value & flag):
                flags.append(name)
        return value, flags

    def pad_type(pad):
        attr = pad.GetAttribute()
        names = {
            getattr(pcbnew, "PAD_ATTRIB_PTH", -1): "through_hole",
            getattr(pcbnew, "PAD_ATTRIB_SMD", -1): "smd",
            getattr(pcbnew, "PAD_ATTRIB_NPTH", -1): "npth",
            getattr(pcbnew, "PAD_ATTRIB_CONN", -1): "conn",
        }
        return names.get(attr, str(attr))

    def zone_conn(pad):
        mode = pad.GetLocalZoneConnection()
        names = {
            getattr(pcbnew, "ZONE_CONNECTION_INHERITED", -1): "inherited",
            getattr(pcbnew, "ZONE_CONNECTION_NONE", -1): "none",
            getattr(pcbnew, "ZONE_CONNECTION_THERMAL", -1): "thermal",
            getattr(pcbnew, "ZONE_CONNECTION_FULL", -1): "full",
        }
        return names.get(mode, str(mode))

    def pad_dict(pad):
        pos = pad.GetPosition()
        sz = pad.GetSize()
        drill = pad.GetDrillSize()
        bb = pad.GetBoundingBox()
        layers = [layer_name(l) for l in pad.GetLayerSet().Seq()]
        try:
            pin_function = pad.GetPinFunction() or ""
        except Exception:
            pin_function = ""
        return {
            "number": str(pad.GetNumber()),
            "net": pad.GetNetname(),
            "type": pad_type(pad),
            "position_mm": [round(pos.x / MM, 4), round(pos.y / MM, 4)],
            "size_mm": [round(sz.x / MM, 4), round(sz.y / MM, 4)],
            "drill_mm": [round(drill.x / MM, 4), round(drill.y / MM, 4)],
            "layers": layers,
            "zone_connection": zone_conn(pad),
            "pin_function": pin_function,
            "bbox_mm": [round(bb.GetLeft() / MM, 4), round(bb.GetTop() / MM, 4),
                        round(bb.GetRight() / MM, 4), round(bb.GetBottom() / MM, 4)],
        }

    def fp_dict(fp):
        pos = fp.GetPosition()
        bb = fp.GetBoundingBox(False, False)
        attrs, flags = attr_info(fp)
        fields = {}
        for name in ("Reference", "Value", "LCSC", "LCSC Part", "MPN",
                     "Manufacturer", "Supplier", "Supplier Part", "Stock", "Datasheet"):
            try:
                fields[name] = fp.GetFieldText(name)
            except Exception:
                fields[name] = ""
        try:
            models = [{"filename": str(model.m_Filename)} for model in fp.Models()]
        except Exception:
            models = []
        return {
            "reference": fp.GetReference(),
            "lib_id": fp.GetFPIDAsString(),
            "value": fp.GetValue(),
            "layer": layer_name(fp.GetLayer()),
            "position_mm": [round(pos.x / MM, 4), round(pos.y / MM, 4)],
            "orientation_deg": fp.GetOrientationDegrees(),
            "attributes": attrs,
            "attribute_flags": flags,
            "bbox_mm": [round(bb.GetLeft() / MM, 4), round(bb.GetTop() / MM, 4),
                        round(bb.GetRight() / MM, 4), round(bb.GetBottom() / MM, 4)],
            "fields": fields,
            "models": models,
            "pads": [pad_dict(pad) for pad in fp.Pads()],
        }

    def in_bbox(item, box):
        if not box:
            return True
        bb = item.GetBoundingBox()
        return not (
            bb.GetRight() < box[0] * MM
            or bb.GetLeft() > box[2] * MM
            or bb.GetBottom() < box[1] * MM
            or bb.GetTop() > box[3] * MM
        )

    if kind == "footprint":
        fp = board.FindFootprintByReference(p["ref"])
        if fp is None:
            out = {"error": "footprint_not_found", "ref": p["ref"]}
        else:
            out = fp_dict(fp)
    elif kind == "pads":
        fp = board.FindFootprintByReference(p["ref"])
        if fp is None:
            out = {"error": "footprint_not_found", "ref": p["ref"]}
        else:
            out = {"reference": fp.GetReference(), "pads": [pad_dict(pad) for pad in fp.Pads()]}
    elif kind == "bbox":
        fp = board.FindFootprintByReference(p["ref"])
        if fp is None:
            out = {"error": "footprint_not_found", "ref": p["ref"]}
        else:
            bb = fp.GetBoundingBox(False, False)
            out = {
                "reference": fp.GetReference(),
                "position_mm": [round(fp.GetPosition().x / MM, 4), round(fp.GetPosition().y / MM, 4)],
                "orientation_deg": fp.GetOrientationDegrees(),
                "layer": layer_name(fp.GetLayer()),
                "bbox_mm": [round(bb.GetLeft() / MM, 4), round(bb.GetTop() / MM, 4),
                            round(bb.GetRight() / MM, 4), round(bb.GetBottom() / MM, 4)],
            }
    elif kind == "tracks":
        net = p.get("net")
        layer = p.get("layer")
        box = p.get("bbox")
        tracks = []
        vias = []
        for item in board.GetTracks():
            if net and item.GetNetname() != net and item.GetNetname().lstrip("/") != net.lstrip("/"):
                continue
            if isinstance(item, pcbnew.PCB_VIA):
                if layer and not item.GetLayerSet().Contains(layer_id(layer)):
                    continue
                if not in_bbox(item, box):
                    continue
                pos = item.GetPosition()
                vias.append({
                    "uuid": item.m_Uuid.AsString(),
                    "net": item.GetNetname(),
                    "position_mm": [round(pos.x / MM, 4), round(pos.y / MM, 4)],
                    "diameter_mm": round(item.GetFrontWidth() / MM, 4),
                    "drill_mm": round(item.GetDrillValue() / MM, 4),
                    "layers": [layer_name(l) for l in item.GetLayerSet().Seq()],
                })
                continue
            if layer and item.GetLayerName() != layer:
                continue
            if not in_bbox(item, box):
                continue
            start, end = item.GetStart(), item.GetEnd()
            tracks.append({
                "uuid": item.m_Uuid.AsString(),
                "net": item.GetNetname(),
                "layer": item.GetLayerName(),
                "width_mm": round(item.GetWidth() / MM, 4),
                "start_mm": [round(start.x / MM, 4), round(start.y / MM, 4)],
                "end_mm": [round(end.x / MM, 4), round(end.y / MM, 4)],
            })
        out = {
            "tracks": tracks,
            "vias": vias,
            "track_count": len(tracks),
            "via_count": len(vias),
        }
    else:
        out = {"error": "bad_kind", "kind": kind}
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""


_DSN_EXPORT_SCRIPT = r"""
import json, sys
import pcbnew

p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}
try:
    board = pcbnew.LoadBoard(p["pcb"])
    ok = pcbnew.ExportSpecctraDSN(board, p["dsn"])
    out = {"exported": bool(ok), "dsn": p["dsn"]}
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""

_SES_IMPORT_SCRIPT = r"""
import json, sys
import pcbnew

p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}
try:
    board = pcbnew.LoadBoard(p["pcb"])
    ok = pcbnew.ImportSpecctraSES(board, p["ses"])
    pcbnew.SaveBoard(p["pcb"], board)
    tracks = [t for t in board.GetTracks() if isinstance(t, pcbnew.PCB_TRACK)]
    vias = [t for t in board.GetTracks() if isinstance(t, pcbnew.PCB_VIA)]
    out = {"imported": bool(ok), "tracks": len(tracks), "vias": len(vias)}
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""

_REFILL_SCRIPT = r"""
import json, sys
import pcbnew

p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}
try:
    board = pcbnew.LoadBoard(p["pcb"])
    zones = board.Zones()
    filler = pcbnew.ZONE_FILLER(board)
    ok = filler.Fill(zones)
    pcbnew.SaveBoard(p["pcb"], board)
    out = {"refilled": bool(ok), "zone_count": len(list(zones))}
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""

_ISLANDS_SCRIPT = r"""
import json, math, sys
import pcbnew

MM = 1e6
EPS = 0.05
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}

try:
    board = pcbnew.LoadBoard(p["pcb"])
    net_name = p["net"]

    pads, vias, tracks = [], [], []
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            pos = pad.GetPosition()
            pads.append({
                "id": ("pad", fp.GetReference(), pad.GetPadName()),
                "x": pos.x / MM, "y": pos.y / MM,
                "hw": max(pad.GetSizeX(), pad.GetSizeY()) / 2.0 / MM,
                "net": pad.GetNetname(),
            })
    for t in board.GetTracks():
        if t.Type() == pcbnew.PCB_TRACE_T:
            s, e = t.GetStart(), t.GetEnd()
            tracks.append({
                "id": ("trk", len(tracks)),
                "x1": s.x / MM, "y1": s.y / MM, "x2": e.x / MM, "y2": e.y / MM,
                "layer": pcbnew.LayerName(t.GetLayer()),
                "net": t.GetNetname(),
            })
        else:
            pos = t.GetPosition()
            vias.append({
                "id": ("via", round(pos.x / MM, 3), round(pos.y / MM, 3)),
                "x": pos.x / MM, "y": pos.y / MM,
                "hw": t.GetWidth(pcbnew.F_Cu) / 2.0 / MM,
                "net": t.GetNetname(),
            })
    items = [i for i in (pads + vias + tracks) if str(i["net"]).lstrip("/") == str(net_name).lstrip("/")]

    islands = []
    copper_lids = [lid for lid in range(32) if pcbnew.IsCopperLayer(lid)]
    for zi, zone in enumerate(board.Zones()):
        for lid in copper_lids:
            if not zone.IsOnLayer(lid):
                continue
            polys = zone.GetFilledPolysList(lid)
            for k in range(polys.OutlineCount()):
                bb = polys.BBox(k)
                p0, p1 = bb.GetPosition(), bb.GetEnd()
                try:
                    area = abs(polys.COutline(k).Area()) / MM / MM
                except Exception:
                    area = max(0.0, (p1.x - p0.x) / MM) * max(0.0, (p1.y - p0.y) / MM)
                islands.append({
                    "zone_index": zi, "layer": pcbnew.LayerName(lid), "island": k,
                    "polys": polys,
                    "bbox": [p0.x / MM, p0.y / MM, p1.x / MM, p1.y / MM],
                    "area": area,
                })

    def inside(isl, x, y):
        try:
            return bool(isl["polys"].Contains(
                pcbnew.VECTOR2I(int(round(x * MM)), int(round(y * MM))), isl["island"]))
        except Exception:
            return False

    def circle_touch(isl, item):
        if inside(isl, item["x"], item["y"]):
            return True
        # ring just inside the copper edge catches solid fill overlap...
        r = item["hw"] * 0.99
        for a in range(8):
            ang = a * math.pi / 4.0
            if inside(isl, item["x"] + r * math.cos(ang), item["y"] + r * math.sin(ang)):
                return True
        # ...and a ring slightly outside the copper edge crosses thermal spokes,
        # which span the clearance annulus; stays inside the clearance gap
        # (default 0.2 mm) so an unconnected pad/via is never a false hit
        r = item["hw"] + 0.1
        for a in range(36):
            ang = a * math.pi / 18.0
            if inside(isl, item["x"] + r * math.cos(ang), item["y"] + r * math.sin(ang)):
                return True
        return False

    def track_touch(isl, trk):
        # zone fill keeps a clearance slot around tracks, so only the endpoints
        # (pad/via centers) can be inside the fill - sample those
        return inside(isl, trk["x1"], trk["y1"]) or inside(isl, trk["x2"], trk["y2"])

    island_items = [[] for _ in islands]
    item_touched = [False] * len(items)
    for ii, isl in enumerate(islands):
        for idx, item in enumerate(items):
            touched = track_touch(isl, item) if "x1" in item else circle_touch(isl, item)
            if touched:
                island_items[ii].append(idx)
                item_touched[idx] = True

    # spatial hash over point contact sites for item-item connectivity
    CELL = 2.0

    def cell_of(x, y):
        return (int(x // CELL), int(y // CELL))

    grid = {}

    def add_point_site(x, y, idx):
        grid.setdefault(cell_of(x, y), []).append(idx)

    def near_nodes(x, y):
        cx, cy = cell_of(x, y)
        res = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                res.extend(grid.get((cx + dx, cy + dy), []))
        return res

    for idx, it in enumerate(items):
        if "x1" in it:
            x0, x1 = min(it["x1"], it["x2"]), max(it["x1"], it["x2"])
            y0, y1 = min(it["y1"], it["y2"]), max(it["y1"], it["y2"])
            cells = set()
            for cx in range(int(x0 // CELL) - 1, int(x1 // CELL) + 2):
                for cy in range(int(y0 // CELL) - 1, int(y1 // CELL) + 2):
                    cells.add((cx, cy))
            if len(cells) <= 256:
                for c in cells:
                    grid.setdefault(c, []).append(idx)
            else:
                add_point_site(it["x1"], it["y1"], idx)
                add_point_site(it["x2"], it["y2"], idx)
        else:
            add_point_site(it["x"], it["y"], idx)

    def dist_point_seg(px, py, x1, y1, x2, y2):
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        if L2 == 0.0:
            return math.hypot(px - x1, py - y1)
        t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L2))
        return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))

    parent = list(range(len(islands) + len(items)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    ISL_OFF = len(items)
    for ii, idxs in enumerate(island_items):
        for idx in idxs:
            union(ISL_OFF + ii, idx)

    for i, it in enumerate(items):
        if "x1" in it:
            cand = set(near_nodes(it["x1"], it["y1"])) | set(near_nodes(it["x2"], it["y2"]))
        else:
            cand = set(near_nodes(it["x"], it["y"]))
        cand.discard(i)
        for j in cand:
            other = items[j]
            if "x1" in it and "x1" in other:
                d = min(
                    dist_point_seg(it["x1"], it["y1"], other["x1"], other["y1"], other["x2"], other["y2"]),
                    dist_point_seg(it["x2"], it["y2"], other["x1"], other["y1"], other["x2"], other["y2"]),
                )
            elif "x1" in it:
                d = dist_point_seg(other["x"], other["y"], it["x1"], it["y1"], it["x2"], it["y2"])
            elif "x1" in other:
                d = dist_point_seg(it["x"], it["y"], other["x1"], other["y1"], other["x2"], other["y2"])
            else:
                d = math.hypot(it["x"] - other["x"], it["y"] - other["y"])
            if d <= EPS:
                union(i, j)

    comps = {}
    for a in range(len(parent)):
        comps.setdefault(find(a), []).append(a)

    def item_label(iid):
        if iid[0] == "pad":
            return "{}.{}".format(iid[1], iid[2])
        if iid[0] == "via":
            return "via@({:.2f},{:.2f})".format(iid[1], iid[2])
        return "trk{}".format(iid[1])

    out_groups = []
    for members in comps.values():
        isl_idx = [m - ISL_OFF for m in members if m >= ISL_OFF]
        item_idx = [m for m in members if m < ISL_OFF]
        g_pads, g_vias = set(), set()
        g_trk = 0
        area = 0.0
        for ii in isl_idx:
            area += islands[ii]["area"]
            for idx in island_items[ii]:
                iid = items[idx]["id"]
                if iid[0] == "pad":
                    g_pads.add(item_label(iid))
                elif iid[0] == "via":
                    g_vias.add(item_label(iid))
                else:
                    g_trk += 1
        for m in item_idx:
            iid = items[m]["id"]
            if iid[0] == "pad":
                g_pads.add(item_label(iid))
            elif iid[0] == "via":
                g_vias.add(item_label(iid))
            else:
                g_trk += 1
        out_groups.append({
            "island_count": len(isl_idx),
            "islands": [
                {"layer": islands[ii]["layer"], "island": islands[ii]["island"],
                 "zone_index": islands[ii]["zone_index"], "bbox_mm": islands[ii]["bbox"]}
                for ii in isl_idx
            ],
            "pads": sorted(g_pads),
            "vias": sorted(g_vias),
            "track_count": g_trk,
            "fill_area_mm2": round(area, 2),
        })

    if out_groups:
        main = max(range(len(out_groups)),
                   key=lambda i: (out_groups[i]["fill_area_mm2"],
                                  len(out_groups[i]["pads"]) + len(out_groups[i]["vias"])))
        for gi, g in enumerate(out_groups):
            g["is_main"] = gi == main
            g["isolated"] = gi != main
        out_groups.sort(key=lambda g: (not g["is_main"], -g["fill_area_mm2"]))

    out = {
        "net": net_name,
        "island_count": len(islands),
        "group_count": len(out_groups),
        "isolated_group_count": max(0, len(out_groups) - 1) if out_groups else 0,
        "groups": out_groups,
        "islands_detail": [
            {
                "layer": islands[ii]["layer"], "island": islands[ii]["island"],
                "zone_index": islands[ii]["zone_index"], "area_mm2": round(islands[ii]["area"], 2),
                "bbox_mm": islands[ii]["bbox"],
                "items": [item_label(items[idx]["id"]) for idx in island_items[ii]],
            }
            for ii in range(len(islands))
        ],
        "items_without_island": [item_label(items[i]["id"]) for i in range(len(items)) if not item_touched[i]],
    }
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))

"""

# Runs inside KiCad's Python, which may not see the host path of a library:
# the KiCad Flatpak mounts its footprint libraries under its own root.  Only
# libraries from a global root are remapped; a missing project library must
# fail instead of silently loading a stock library with the same name.
_FP_LIB_HELPER = r"""
import os


def fp_lib_path(op):
    lib_path = op["lib_path"]
    if os.path.isdir(lib_path) or not op.get("global_lib"):
        return lib_path
    name = os.path.basename(os.path.normpath(lib_path))
    for root in (os.environ.get("KICAD10_FOOTPRINT_DIR"),
                 "/app/extensions/Library/footprints",  # Flatpak org.kicad.KiCad
                 "/usr/share/kicad/footprints"):
        candidate = os.path.join(root, name) if root else ""
        if candidate and os.path.isfile(os.path.join(candidate, op["name"] + ".kicad_mod")):
            return candidate
    return lib_path
"""

_BATCH_SCRIPT = _FP_LIB_HELPER + r"""
import json, math, re, sys, traceback
import pcbnew

MM = 1e6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {"operations": [], "ok": True}
_KEEP_ALIVE = []

_LAYERS = {
    "F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu,
    "F.SilkS": pcbnew.F_SilkS, "B.SilkS": pcbnew.B_SilkS,
    "F.Mask": pcbnew.F_Mask, "B.Mask": pcbnew.B_Mask,
    "F.Paste": pcbnew.F_Paste, "B.Paste": pcbnew.B_Paste,
    "F.Adhes": pcbnew.F_Adhes, "B.Adhes": pcbnew.B_Adhes,
    "Edge.Cuts": pcbnew.Edge_Cuts, "F.CrtYd": pcbnew.F_CrtYd,
    "B.CrtYd": pcbnew.B_CrtYd, "F.Fab": pcbnew.F_Fab, "B.Fab": pcbnew.B_Fab,
}

# Inner copper layers (In1.Cu .. In30.Cu) exist only in multi-layer boards.
for _i in range(1, 31):
    _key = "In%d.Cu" % _i
    _attr = "In%d_Cu" % _i
    if hasattr(pcbnew, _attr):
        _LAYERS[_key] = getattr(pcbnew, _attr)

_CONNECTION = {
    "full": pcbnew.ZONE_CONNECTION_FULL,
    "thermal": pcbnew.ZONE_CONNECTION_THERMAL,
    "none": pcbnew.ZONE_CONNECTION_NONE,
    "tht_thermal": pcbnew.ZONE_CONNECTION_THT_THERMAL,
    "inherited": pcbnew.ZONE_CONNECTION_INHERITED,
}

_ISLAND = {
    "always": pcbnew.ISLAND_REMOVAL_MODE_ALWAYS,
    "area": pcbnew.ISLAND_REMOVAL_MODE_AREA,
    "never": pcbnew.ISLAND_REMOVAL_MODE_NEVER,
}


def mm(value):
    return int(round(float(value) * MM))


def layer_id(name):
    if name in _LAYERS:
        return _LAYERS[name]
    return pcbnew.GetLayer(name)


def layer_name(layer):
    # FOOTPRINT.GetLayerName() returns top_layer/bottom_layer in KiCad 10;
    # map the numeric layer id to the board copper layer name instead.
    try:
        return pcbnew.LayerName(layer)
    except Exception:
        return str(layer)


def layer_set(names):
    result = pcbnew.LSET()
    for name in names:
        result.AddLayer(layer_id(name))
    return result


def pad_type(pad):
    attr = pad.GetAttribute()
    names = {
        getattr(pcbnew, "PAD_ATTRIB_PTH", -1): "through_hole",
        getattr(pcbnew, "PAD_ATTRIB_SMD", -1): "smd",
        getattr(pcbnew, "PAD_ATTRIB_NPTH", -1): "npth",
        getattr(pcbnew, "PAD_ATTRIB_CONN", -1): "conn",
    }
    return names.get(attr, str(attr))


def zone_conn(pad):
    mode = pad.GetLocalZoneConnection()
    names = {
        getattr(pcbnew, "ZONE_CONNECTION_INHERITED", -1): "inherited",
        getattr(pcbnew, "ZONE_CONNECTION_NONE", -1): "none",
        getattr(pcbnew, "ZONE_CONNECTION_THERMAL", -1): "thermal",
        getattr(pcbnew, "ZONE_CONNECTION_FULL", -1): "full",
    }
    return names.get(mode, str(mode))


def pad_dict(pad):
    pos = pad.GetPosition()
    sz = pad.GetSize()
    drill = pad.GetDrillSize()
    bb = pad.GetBoundingBox()
    layers = [layer_name(l) for l in pad.GetLayerSet().Seq()]
    try:
        pin_function = pad.GetPinFunction() or ""
    except Exception:
        pin_function = ""
    return {
        "number": str(pad.GetNumber()),
        "net": pad.GetNetname(),
        "type": pad_type(pad),
        "position_mm": [round(pos.x / MM, 4), round(pos.y / MM, 4)],
        "size_mm": [round(sz.x / MM, 4), round(sz.y / MM, 4)],
        "drill_mm": [round(drill.x / MM, 4), round(drill.y / MM, 4)],
        "layers": layers,
        "zone_connection": zone_conn(pad),
        "pin_function": pin_function,
        "bbox_mm": [round(bb.GetLeft() / MM, 4), round(bb.GetTop() / MM, 4),
                    round(bb.GetRight() / MM, 4), round(bb.GetBottom() / MM, 4)],
    }


_NEW_NETS = {}

def _net_candidates(name):
    value = str(name)
    if value.startswith("/"):
        return [value, value[1:]]
    return [value, "/" + value]


def net_matches(value, wanted):
    # Compare net names with or without KiCad's leading sheet-path slash.
    if not wanted:
        return True
    left, right = str(value), str(wanted)
    return left == right or left.lstrip("/") == right.lstrip("/")


def find_net(name):
    for candidate in _net_candidates(name):
        net = board.FindNet(candidate)
        if net is not None:
            return net
    if name in _NEW_NETS:
        return _NEW_NETS[name]
    net = pcbnew.NETINFO_ITEM(board, name)
    board.Add(net)
    _NEW_NETS[name] = net
    return net


def find_net_strict(name):
    # Resolve an existing net by name; never create a new net.
    # FindNet can return a net whose stored name differs from the requested
    # name (for example a sheet-path prefix).  For tracks and vias a silent
    # mismatch corrupts the netlist, so verify the resolved name and fail loudly.
    for candidate in _net_candidates(name):
        net = board.FindNet(candidate)
        if net is not None and net_matches(net.GetNetname(), name):
            return net
    raise ValueError("net_not_found: {}".format(name))


def find_fp(ref):
    for fp in board.GetFootprints():
        if fp.GetReference() == ref:
            return fp
    raise ValueError("footprint_not_found: {}".format(ref))


def find_pad(fp, number):
    for pad in fp.Pads():
        if str(pad.GetNumber()) == str(number):
            return pad
    raise ValueError("pad_not_found: {} pad {}".format(fp.GetReference(), number))


def zone_at(index):
    zones = list(board.Zones())
    if index is None or index < 0 or index >= len(zones):
        raise ValueError("zone_index_out_of_range: {}".format(index))
    return zones[index]


def poly_from_points(points):
    poly = pcbnew.SHAPE_POLY_SET()
    poly.NewOutline()
    for point in points:
        poly.Append(pcbnew.VECTOR2I(mm(point[0]), mm(point[1])))
    return poly


def select_texts(op):
    # Find board texts by uuid or by content/layer/coordinates.
    target_uuid = op.get("uuid")
    wanted = op.get("text")
    layer_filter = op.get("layer")
    x_filter = op.get("x")
    y_filter = op.get("y")
    tol = float(op.get("tolerance_mm", 0.05))
    if not target_uuid and wanted is None and x_filter is None and y_filter is None:
        raise ValueError("text_match_required: give uuid, text or coordinates")
    matches = []
    for item in board.GetDrawings():
        if not isinstance(item, pcbnew.PCB_TEXT):
            continue
        if target_uuid:
            if item.m_Uuid.AsString() != str(target_uuid):
                continue
        else:
            if wanted is not None and item.GetText() != str(wanted):
                continue
            if layer_filter and layer_name(item.GetLayer()) != str(layer_filter):
                continue
            pos = item.GetPosition()
            if x_filter is not None and abs(pos.x / MM - float(x_filter)) > tol:
                continue
            if y_filter is not None and abs(pos.y / MM - float(y_filter)) > tol:
                continue
        matches.append(item)
    if not matches:
        raise ValueError("board_text_not_found")
    return matches


def apply(op):
    kind = op["kind"]
    if kind == "add_tracks":
        net = find_net(op["net"]) if op.get("create_net") else find_net_strict(op["net"])
        lid = layer_id(op["layer"])
        points = op["points"]
        if len(points) < 2:
            raise ValueError("add_tracks needs at least 2 points")
        uuids = []
        for i in range(len(points) - 1):
            track = pcbnew.PCB_TRACK(board)
            track.SetStart(pcbnew.VECTOR2I(mm(points[i][0]), mm(points[i][1])))
            track.SetEnd(pcbnew.VECTOR2I(mm(points[i + 1][0]), mm(points[i + 1][1])))
            track.SetWidth(mm(op["width"]))
            track.SetLayer(lid)
            track.SetNetCode(net.GetNetCode())
            board.Add(track)
            _KEEP_ALIVE.append(track)
            if not net_matches(track.GetNetname(), op["net"]):
                board.Remove(track)
                raise ValueError(
                    "net_mismatch: requested {} got {}".format(op["net"], track.GetNetname())
                )
            uuids.append(track.m_Uuid.AsString())
        return {"added_segments": len(uuids), "uuids": uuids, "net": net.GetNetname()}
    if kind == "add_via":
        net = find_net(op["net"]) if op.get("create_net") else find_net_strict(op["net"])
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(pcbnew.VECTOR2I(mm(op["x"]), mm(op["y"])))
        via.SetWidth(mm(op.get("diameter", 0.6)))
        via.SetDrill(mm(op.get("drill", 0.3)))
        via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        via.SetNetCode(net.GetNetCode())
        board.Add(via)
        _KEEP_ALIVE.append(via)
        if not net_matches(via.GetNetname(), op["net"]):
            board.Remove(via)
            raise ValueError(
                "net_mismatch: requested {} got {}".format(op["net"], via.GetNetname())
            )
        return {"via_added": True, "uuid": via.m_Uuid.AsString(), "net": net.GetNetname()}
    if kind == "delete_tracks":
        targets = {t.m_Uuid.AsString(): t for t in board.GetTracks()}
        removed, missing = [], []
        for uuid in op["uuids"]:
            item = targets.get(uuid)
            if item is None:
                missing.append(uuid)
            else:
                board.Remove(item)
                _KEEP_ALIVE.append(item)
                removed.append(uuid)
        return {"removed": removed, "removed_count": len(removed), "missing": missing}
    if kind == "trim_track":
        target = None
        for track in board.GetTracks():
            if track.Type() == pcbnew.PCB_VIA_T:
                continue
            if track.m_Uuid.AsString() == op["uuid"]:
                target = track
                break
        if target is None:
            raise ValueError("track_not_found: {}".format(op["uuid"]))
        start, end = target.GetStart(), target.GetEnd()
        sx, sy = pcbnew.ToMM(start.x), pcbnew.ToMM(start.y)
        ex, ey = pcbnew.ToMM(end.x), pcbnew.ToMM(end.y)
        frm = op["from_mm"]
        ds = (sx - frm[0]) ** 2 + (sy - frm[1]) ** 2
        de = (ex - frm[0]) ** 2 + (ey - frm[1]) ** 2
        if min(ds, de) > 0.25 ** 2:
            raise ValueError(
                "from_not_on_track: {} is not within 0.25mm of an endpoint".format(frm)
            )
        to = op["to_mm"]
        keep = op.get("keep_mm")
        if keep is not None:
            ks = (sx - keep[0]) ** 2 + (sy - keep[1]) ** 2
            ke = (ex - keep[0]) ** 2 + (ey - keep[1]) ** 2
            if ks <= ke:
                target.SetEnd(pcbnew.VECTOR2I(mm(to[0]), mm(to[1])))
                moved, kept = "end", "start"
            else:
                target.SetStart(pcbnew.VECTOR2I(mm(to[0]), mm(to[1])))
                moved, kept = "start", "end"
        else:
            if ds <= de:
                target.SetStart(pcbnew.VECTOR2I(mm(to[0]), mm(to[1])))
                moved, kept = "start", "end"
            else:
                target.SetEnd(pcbnew.VECTOR2I(mm(to[0]), mm(to[1])))
                moved, kept = "end", "start"
        ns, ne = target.GetStart(), target.GetEnd()
        nx1, ny1 = pcbnew.ToMM(ns.x), pcbnew.ToMM(ns.y)
        nx2, ny2 = pcbnew.ToMM(ne.x), pcbnew.ToMM(ne.y)
        length = ((nx2 - nx1) ** 2 + (ny2 - ny1) ** 2) ** 0.5
        if length < 0.01:
            raise ValueError("trim_would_collapse: resulting track length {:.4f}mm".format(length))
        return {
            "trimmed": True,
            "uuid": op["uuid"],
            "moved_end": moved,
            "kept_end": kept,
            "start_mm": [round(nx1, 4), round(ny1, 4)],
            "end_mm": [round(nx2, 4), round(ny2, 4)],
            "length_mm": round(length, 4),
        }
    if kind == "set_track":
        target = None
        for track in board.GetTracks():
            if track.Type() == pcbnew.PCB_VIA_T:
                continue
            if track.m_Uuid.AsString() == op["uuid"]:
                target = track
                break
        if target is None:
            raise ValueError("track_not_found: {}".format(op["uuid"]))
        start = op["start_mm"]
        end = op["end_mm"]
        target.SetStart(pcbnew.VECTOR2I(mm(start[0]), mm(start[1])))
        target.SetEnd(pcbnew.VECTOR2I(mm(end[0]), mm(end[1])))
        length = (
            (float(end[0]) - float(start[0])) ** 2
            + (float(end[1]) - float(start[1])) ** 2
        ) ** 0.5
        if length < 0.01:
            raise ValueError("set_track_would_collapse: resulting track length {:.4f}mm".format(length))
        return {
            "uuid": op["uuid"],
            "start_mm": [float(start[0]), float(start[1])],
            "end_mm": [float(end[0]), float(end[1])],
            "length_mm": round(length, 4),
        }
    if kind == "set_pad_net":
        fp = find_fp(op["ref"])
        pad = find_pad(fp, op["pad"])
        net = find_net(op["net"])
        pad.SetNet(net)
        return {"ref": op["ref"], "pad": op["pad"], "net": net.GetNetname()}
    if kind == "set_footprint_value":
        fp = find_fp(op["ref"])
        fp.SetValue(str(op["value"]))
        return {"ref": op["ref"], "value": fp.GetValue()}
    if kind == "set_footprint_fields":
        fp = find_fp(op["ref"])
        fields = op.get("fields") or {}
        visible = bool(op.get("visible", False))
        for name, value in fields.items():
            fp.SetField(str(name), str(value))
            # New footprint fields default to visible on F.Silkscreen; sourcing
            # metadata such as LCSC codes must not be printed on the board.
            fp.GetField(str(name)).SetVisible(visible)
        return {
            "ref": op["ref"],
            "fields": {str(name): fp.GetFieldText(str(name)) for name in fields},
            "visible": visible,
        }
    if kind == "move_footprint_silk":
        refs = {str(ref) for ref in (op.get("refs") or [])}
        direction = str(op.get("direction") or "to_fab").lower()
        include_text = bool(op.get("include_text", False))
        if direction in ("to_fab", "fab", "hide"):
            to_fab = True
        elif direction in ("from_fab", "to_silk", "silk", "show"):
            to_fab = False
        else:
            raise ValueError("bad_direction: {} (use to_fab or from_fab)".format(direction))
        moved = 0
        touched = []
        for fp in board.GetFootprints():
            ref = fp.GetReference()
            if refs and ref not in refs:
                continue
            front = fp.GetLayer() == pcbnew.F_Cu
            src_layer = (
                pcbnew.F_SilkS if to_fab else pcbnew.F_Fab
            ) if front else (
                pcbnew.B_SilkS if to_fab else pcbnew.B_Fab
            )
            dst_layer = (
                pcbnew.F_Fab if to_fab else pcbnew.F_SilkS
            ) if front else (
                pcbnew.B_Fab if to_fab else pcbnew.B_SilkS
            )
            count = 0
            for item in list(fp.GraphicalItems()):
                if item.GetLayer() != src_layer:
                    continue
                if not to_fab and not include_text and item.GetClass() == "PCB_TEXT":
                    continue
                item.SetLayer(dst_layer)
                moved += 1
                count += 1
            if count:
                touched.append(ref)
        missing = sorted(refs - set(touched)) if refs else []
        return {
            "direction": "to_fab" if to_fab else "from_fab",
            "moved": moved,
            "refs": sorted(touched),
            "include_text": include_text,
            "unmatched_refs": missing,
        }
    if kind == "set_footprint_fields_style":
        refs = {str(ref) for ref in (op.get("refs") or [])}
        wanted_fields = [
            str(name).lower()
            for name in (op.get("fields") or ["reference", "value"])
        ]
        layer_opt = op.get("layer")
        visible = op.get("visible")
        changed = 0
        touched = []
        for fp in board.GetFootprints():
            ref = fp.GetReference()
            if refs and ref not in refs:
                continue
            front = fp.GetLayer() == pcbnew.F_Cu
            for name in wanted_fields:
                if name in ("reference", "ref"):
                    field = fp.Reference()
                elif name == "value":
                    field = fp.Value()
                else:
                    field = fp.GetField(str(name))
                    if field is None:
                        continue
                if layer_opt is not None:
                    low = str(layer_opt).lower()
                    if low == "fab":
                        target = pcbnew.F_Fab if front else pcbnew.B_Fab
                    elif low in ("silk", "silkscreen"):
                        target = pcbnew.F_SilkS if front else pcbnew.B_SilkS
                    else:
                        target = layer_id(str(layer_opt))
                    field.SetLayer(target)
                    changed += 1
                if visible is not None:
                    field.SetVisible(bool(visible))
                    changed += 1
            touched.append(ref)
        return {
            "changed": changed,
            "refs": sorted(touched),
            "fields": wanted_fields,
            "layer": layer_opt,
            "visible": visible,
        }
    if kind == "replace_footprint":
        old = find_fp(op["ref"])
        io = pcbnew.PCB_IO_KICAD_SEXPR()
        lib_path = fp_lib_path(op)
        new = io.FootprintLoad(lib_path, op["name"])
        if new is None:
            raise ValueError("footprint_load_failed: {} {}".format(lib_path, op["name"]))
        new.SetFPIDAsString(op.get("lib_id") or op["name"])
        new.SetReference(old.GetReference())
        new.SetValue(old.GetValue() if op.get("keep_value", True) else str(op.get("value", old.GetValue())))
        pos = old.GetPosition()
        target_layer = old.GetLayer()
        new.SetPosition(pos)
        new.SetOrientation(old.GetOrientation())
        if op.get("transfer_nets", True):
            old_nets = {pad.GetNumber(): pad.GetNetname() for pad in old.Pads()}
            for pad in new.Pads():
                netname = old_nets.get(pad.GetNumber())
                if netname:
                    net = board.FindNet(netname)
                    if net is not None:
                        pad.SetNet(net)
        ref = old.GetReference()
        fpid = new.GetFPIDAsString()
        value = new.GetValue()
        pad_count = new.GetPadCount()
        board.Remove(old)
        _KEEP_ALIVE.append(old)
        board.Add(new)
        _KEEP_ALIVE.append(new)
        # Flip invalidates the Python proxy for this footprint in some KiCad
        # builds, so capture everything we need before calling it.  Only flip
        # when the loaded footprint is not already on the requested side
        # (bottom-authored library files load with pads on B.Cu).
        if new.GetLayer() != target_layer:
            if target_layer in (pcbnew.F_Cu, pcbnew.B_Cu) and new.GetLayer() in (pcbnew.F_Cu, pcbnew.B_Cu):
                new.Flip(pos, False)
            else:
                new.SetLayer(target_layer)
        return {"ref": ref, "footprint": fpid, "value": value, "pads": pad_count,
                "layer": pcbnew.LayerName(target_layer)}
    if kind == "place_footprint":
        io = pcbnew.PCB_IO_KICAD_SEXPR()
        lib_path = fp_lib_path(op)
        fp = io.FootprintLoad(lib_path, op["name"])
        if fp is None:
            raise ValueError("footprint_load_failed: {} {}".format(lib_path, op["name"]))
        fp.SetFPIDAsString(op.get("lib_id") or op["name"])
        fp.SetReference(str(op["reference"]))
        fp.SetValue(str(op.get("value", "")))
        pos = pcbnew.VECTOR2I(mm(op["x"]), mm(op["y"]))
        fp.SetPosition(pos)
        fp.SetOrientationDegrees(float(op.get("rotation", 0)))
        target_layer = layer_id(op.get("layer", "F.Cu"))
        # Pad nets must be assigned before flipping: Flip invalidates the
        # Python proxy for this footprint in some KiCad builds.
        for pad_number, net_name in (op.get("pad_nets") or {}).items():
            pad = find_pad(fp, pad_number)
            pad.SetNet(find_net(net_name))
        fpid = fp.GetFPIDAsString()
        pad_count = fp.GetPadCount()
        board.Add(fp)
        _KEEP_ALIVE.append(fp)
        if fp.GetLayer() != target_layer:
            if target_layer in (pcbnew.F_Cu, pcbnew.B_Cu) and fp.GetLayer() in (pcbnew.F_Cu, pcbnew.B_Cu):
                fp.Flip(pos, False)
            else:
                fp.SetLayer(target_layer)
        return {"reference": str(op["reference"]), "footprint": fpid,
                "pad_count": pad_count, "pads": [pad_dict(pad) for pad in fp.Pads()],
                "layer": pcbnew.LayerName(target_layer)}
    if kind == "delete_footprint":
        fp = find_fp(op["ref"])
        ref = fp.GetReference()
        board.Remove(fp)
        _KEEP_ALIVE.append(fp)
        return {"deleted": ref, "ref": ref}
    if kind == "update_text":
        matches = select_texts(op)
        item = matches[0]
        if op.get("new_text") is not None:
            item.SetText(str(op["new_text"]))
        if op.get("size_mm") is not None:
            size = float(op["size_mm"])
            item.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
        if op.get("thickness_mm") is not None:
            item.SetTextThickness(mm(float(op["thickness_mm"])))
        if op.get("new_x") is not None or op.get("new_y") is not None:
            pos = item.GetPosition()
            nx = float(op["new_x"]) if op.get("new_x") is not None else pos.x / MM
            ny = float(op["new_y"]) if op.get("new_y") is not None else pos.y / MM
            item.SetPosition(pcbnew.VECTOR2I(mm(nx), mm(ny)))
        if op.get("new_layer") is not None:
            item.SetLayer(layer_id(op["new_layer"]))
        if op.get("visible") is not None:
            item.SetVisible(bool(op["visible"]))
        if op.get("rotation_deg") is not None:
            try:
                item.SetTextAngle(
                    pcbnew.EDA_ANGLE(float(op["rotation_deg"]), pcbnew.DEGREES_T)
                )
            except Exception:
                pass
        pos = item.GetPosition()
        return {
            "text": item.GetText(),
            "layer": layer_name(item.GetLayer()),
            "position_mm": [pos.x / MM, pos.y / MM],
            "size_mm": item.GetTextHeight() / MM,
            "visible": bool(item.IsVisible()),
            "uuid": item.m_Uuid.AsString(),
        }
    if kind == "set_ref_visible":
        fp = find_fp(op["ref"])
        visible = bool(op.get("visible", False))
        fp.Reference().SetVisible(visible)
        return {"ref": op["ref"], "visible": visible}
    if kind == "place_fiducial":
        side = str(op.get("side", "F")).upper()
        cu = pcbnew.F_Cu if side == "F" else pcbnew.B_Cu
        mask = pcbnew.F_Mask if side == "F" else pcbnew.B_Mask
        fp = pcbnew.FOOTPRINT(board)
        fp.SetPosition(pcbnew.VECTOR2I(mm(op["x"]), mm(op["y"])))
        fp.SetLayer(cu)
        fp.SetReference(str(op.get("reference") or "FID?"))
        fp.SetValue(str(op.get("value") or "Fiducial"))
        fp.SetAttributes(
            fp.GetAttributes()
            | getattr(pcbnew, "FP_EXCLUDE_FROM_BOM", 0)
            | getattr(pcbnew, "FP_EXCLUDE_FROM_POS_FILES", 0)
        )
        pad = pcbnew.PAD(fp)
        pad.SetNumber("1")
        pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        diameter = float(op.get("diameter_mm", 1.0))
        pad.SetSize(pcbnew.VECTOR2I(mm(diameter), mm(diameter)))
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        lset = pcbnew.LSET()
        lset.AddLayer(cu)
        lset.AddLayer(mask)
        pad.SetLayerSet(lset)
        pad.SetLocalSolderMaskMargin(mm(float(op.get("mask_margin_mm", 0.5))))
        pad.SetPosition(pcbnew.VECTOR2I(mm(op["x"]), mm(op["y"])))
        fp.Add(pad)
        fp.Reference().SetVisible(bool(op.get("show_reference", False)))
        fp.Value().SetVisible(False)
        board.Add(fp)
        _KEEP_ALIVE.append(fp)
        return {
            "reference": fp.GetReference(),
            "side": side,
            "position_mm": [float(op["x"]), float(op["y"])],
            "diameter_mm": diameter,
        }
    if kind == "set_track_width":
        uuids = set(op.get("uuids") or [])
        net_filter = op.get("net")
        layer_filter = op.get("layer")
        width = mm(op["width"])
        changed = []
        for item in board.GetTracks():
            uid = item.m_Uuid.AsString()
            if uuids:
                if uid not in uuids:
                    continue
            else:
                if not net_matches(item.GetNetname(), net_filter):
                    continue
                if layer_filter and isinstance(item, pcbnew.PCB_TRACK) and item.GetLayerName() != layer_filter:
                    continue
            item.SetWidth(width)
            changed.append(uid)
        return {"changed": len(changed), "uuids": changed, "width_mm": op["width"]}
    if kind == "set_zone_connection":
        mode_name = str(op.get("mode", "inherited"))
        if mode_name not in _CONNECTION:
            raise ValueError("mode must be one of {}".format(sorted(_CONNECTION)))
        mode = _CONNECTION[mode_name]
        if op.get("target") == "pad":
            fp = find_fp(op["ref"])
            pad = find_pad(fp, op["pad"])
            pad.SetLocalZoneConnection(mode)
            return {"target": "pad", "ref": op["ref"], "pad": op["pad"], "mode": op.get("mode")}
        zone = zone_at(op.get("zone_index"))
        zone.SetPadConnection(mode)
        return {"target": "zone", "zone_index": op.get("zone_index"), "mode": op.get("mode")}
    if kind == "add_zone":
        pad_connection = str(op.get("pad_connection", "thermal"))
        if pad_connection not in _CONNECTION:
            raise ValueError("pad_connection must be one of {}".format(sorted(_CONNECTION)))
        island_removal = str(op.get("island_removal", "always"))
        if island_removal not in _ISLAND:
            raise ValueError("island_removal must be one of {}".format(sorted(_ISLAND)))
        zone = pcbnew.ZONE(board)
        zone.SetLayerSet(layer_set(op["layers"]))
        zone.SetNet(find_net(op["net"]))
        zone.SetAssignedPriority(int(op.get("priority", 0)))
        zone.SetLocalClearance(mm(op.get("clearance", 0.2)))
        zone.SetMinThickness(mm(op.get("min_thickness", 0.25)))
        zone.SetPadConnection(_CONNECTION[pad_connection])
        zone.SetFillMode(
            pcbnew.ZONE_FILL_MODE_HATCH_PATTERN
            if op.get("fill_mode") == "hatch"
            else pcbnew.ZONE_FILL_MODE_POLYGONS
        )
        zone.SetIslandRemovalMode(_ISLAND[island_removal])
        zone.SetMinIslandArea(int(mm(op.get("min_island_area_mm2", 1.0)) * MM))
        outline = poly_from_points(op["points"])
        zone.SetOutline(outline)
        _KEEP_ALIVE.append(outline)
        board.Add(zone)
        _KEEP_ALIVE.append(zone)
        return {"zone_added": True, "net": zone.GetNetname(), "layers": op["layers"]}
    if kind == "add_keepout":
        zone = pcbnew.ZONE(board)
        zone.SetLayerSet(layer_set(op["layers"]))
        zone.SetIsRuleArea(True)
        zone.SetDoNotAllowTracks(bool(op.get("tracks", True)))
        zone.SetDoNotAllowVias(bool(op.get("vias", True)))
        zone.SetDoNotAllowPads(bool(op.get("pads", True)))
        zone.SetDoNotAllowZoneFills(bool(op.get("zone_fills", True)))
        zone.SetDoNotAllowFootprints(bool(op.get("footprints", False)))
        outline = poly_from_points(op["points"])
        zone.SetOutline(outline)
        _KEEP_ALIVE.append(outline)
        board.Add(zone)
        _KEEP_ALIVE.append(zone)
        return {"keepout_added": True, "layers": op["layers"]}
    if kind == "set_zone_priority":
        zone = zone_at(op["zone_index"])
        zone.SetAssignedPriority(int(op["priority"]))
        return {"zone_index": op["zone_index"], "priority": zone.GetAssignedPriority()}
    if kind == "remove_islands":
        net_name = op.get("net")
        mode = _ISLAND[str(op.get("mode", "always"))]
        min_area = int(mm(op.get("min_area_mm2", 1.0)) * MM)
        touched = 0
        for zone in board.Zones():
            if not net_matches(zone.GetNetname(), net_name):
                continue
            zone.SetIslandRemovalMode(mode)
            zone.SetMinIslandArea(min_area)
            touched += 1
        return {"zones_touched": touched, "net": net_name, "mode": op.get("mode", "always")}
    if kind == "delete_zone":
        zone = zone_at(op["zone_index"])
        board.Remove(zone)
        _KEEP_ALIVE.append(zone)
        return {"zone_deleted": True, "zone_index": op["zone_index"]}
    if kind == "refill":
        ok = pcbnew.ZONE_FILLER(board).Fill(board.Zones())
        return {"refilled": bool(ok), "zone_count": len(list(board.Zones()))}
    if kind == "set_footprint_attributes":
        fp = find_fp(op["ref"])
        flags = {
            "through_hole": getattr(pcbnew, "FP_THROUGH_HOLE", 0),
            "smd": getattr(pcbnew, "FP_SMD", 0),
            "exclude_from_pos_files": getattr(pcbnew, "FP_EXCLUDE_FROM_POS_FILES", 0),
            "exclude_from_bom": getattr(pcbnew, "FP_EXCLUDE_FROM_BOM", 0),
            "board_only": getattr(pcbnew, "FP_BOARD_ONLY", 0),
            "dnp": getattr(pcbnew, "FP_DNP", 0),
        }
        selected = 0
        for name in op.get("attributes") or []:
            key = str(name).strip().lower()
            if key not in flags or not flags[key]:
                raise ValueError("unknown_attribute: {}".format(name))
            selected |= flags[key]
        mode = str(op.get("mode", "add")).lower()
        value = fp.GetAttributes()
        if mode == "add":
            value |= selected
        elif mode == "remove":
            value &= ~selected
        elif mode == "set":
            value = selected
        else:
            raise ValueError("bad_mode: {}".format(mode))
        fp.SetAttributes(value)
        result_flags = [
            name for name, flag in flags.items() if flag and (value & flag)
        ]
        return {
            "ref": fp.GetReference(),
            "attributes": value,
            "attribute_flags": result_flags,
        }
    if kind == "set_footprint_lib_id":
        fp = find_fp(op["ref"])
        old = fp.GetFPIDAsString()
        fp.SetFPIDAsString(str(op["lib_id"]))
        return {"ref": fp.GetReference(), "old_lib_id": old, "lib_id": fp.GetFPIDAsString()}
    if kind == "move_footprint":
        fp = find_fp(op["ref"])
        if op.get("x") is not None or op.get("y") is not None:
            pos = fp.GetPosition()
            x = float(op["x"]) if op.get("x") is not None else pcbnew.ToMM(pos.x)
            y = float(op["y"]) if op.get("y") is not None else pcbnew.ToMM(pos.y)
            fp.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
        if op.get("rotation") is not None:
            fp.SetOrientationDegrees(float(op["rotation"]))
        if op.get("layer") is not None:
            lid = layer_id(op["layer"])
            if fp.GetLayer() != lid:
                pos = fp.GetPosition()
                if fp.GetLayer() in (pcbnew.F_Cu, pcbnew.B_Cu) and lid in (pcbnew.F_Cu, pcbnew.B_Cu):
                    fp.Flip(pos, False)
                else:
                    fp.SetLayer(lid)
        pos = fp.GetPosition()
        return {
            "ref": fp.GetReference(),
            "position_mm": [round(pcbnew.ToMM(pos.x), 4), round(pcbnew.ToMM(pos.y), 4)],
            "orientation_deg": round(fp.GetOrientationDegrees(), 4),
            "layer": layer_name(fp.GetLayer()),
            "pads": [pad_dict(pad) for pad in fp.Pads()],
        }
    if kind == "set_via_size":
        uuids = set(op.get("uuids") or [])
        net_filter = op.get("net")
        diameter = op.get("diameter")
        drill = op.get("drill")
        if diameter is None and drill is None:
            raise ValueError("set_via_size needs diameter and/or drill")
        changed = []
        for item in board.GetTracks():
            if not isinstance(item, pcbnew.PCB_VIA):
                continue
            uid = item.m_Uuid.AsString()
            if uuids:
                if uid not in uuids:
                    continue
            elif not net_matches(item.GetNetname(), net_filter):
                continue
            if diameter is not None:
                item.SetWidth(mm(diameter))
            if drill is not None:
                item.SetDrill(mm(drill))
            changed.append(uid)
        return {
            "changed": len(changed),
            "uuids": changed,
            "diameter_mm": diameter,
            "drill_mm": drill,
        }
    if kind == "clear_routing":
        net_filter = op.get("net")
        layer_filter = op.get("layer")
        removed_tracks = 0
        removed_vias = 0
        for item in list(board.GetTracks()):
            if not net_matches(item.GetNetname(), net_filter):
                continue
            if isinstance(item, pcbnew.PCB_VIA):
                if layer_filter:
                    # A via spans both copper layers; a layer filter does not
                    # select vias unless the filter is the via layer pair.
                    continue
                board.Remove(item)
                _KEEP_ALIVE.append(item)
                removed_vias += 1
            else:
                if layer_filter and item.GetLayerName() != layer_filter:
                    continue
                board.Remove(item)
                _KEEP_ALIVE.append(item)
                removed_tracks += 1
        return {
            "removed_tracks": removed_tracks,
            "removed_vias": removed_vias,
            "removed_total": removed_tracks + removed_vias,
            "net": net_filter,
            "layer": layer_filter,
        }
    if kind in ("add_board_text", "add_text"):
        text = pcbnew.PCB_TEXT(board)
        text.SetText(str(op["text"]))
        text.SetLayer(layer_id(op.get("layer", "F.SilkS")))
        text.SetPosition(pcbnew.VECTOR2I(mm(op["x"]), mm(op["y"])))
        size = float(op.get("size", op.get("size_mm", 1.0)))
        text.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
        thickness = op.get("thickness", op.get("thickness_mm", 0.15))
        text.SetTextThickness(mm(float(thickness)))
        rotation = op.get("rotation", op.get("rotation_deg", 0.0))
        text.SetTextAngleDegrees(float(rotation or 0.0))
        justify = str(op.get("justify") or "").lower()
        align = {
            "left": getattr(pcbnew, "GR_TEXT_H_ALIGN_LEFT", None),
            "center": getattr(pcbnew, "GR_TEXT_H_ALIGN_CENTER", None),
            "right": getattr(pcbnew, "GR_TEXT_H_ALIGN_RIGHT", None),
        }.get(justify)
        if align is not None:
            text.SetHorizJustify(align)
        if op.get("mirror"):
            text.SetMirrored(True)
        board.Add(text)
        _KEEP_ALIVE.append(text)
        return {
            "uuid": text.m_Uuid.AsString(),
            "text": text.GetText(),
            "layer": text.GetLayerName(),
            "position_mm": [float(op["x"]), float(op["y"])],
            "size_mm": size,
        }
    if kind == "move_board_text":
        target = None
        for item in board.GetDrawings():
            if isinstance(item, pcbnew.PCB_TEXT) and item.m_Uuid.AsString() == op["uuid"]:
                target = item
                break
        if target is None:
            raise ValueError("board_text_not_found: {}".format(op["uuid"]))
        if op.get("x") is not None or op.get("y") is not None:
            pos = target.GetPosition()
            x = float(op["x"]) if op.get("x") is not None else pcbnew.ToMM(pos.x)
            y = float(op["y"]) if op.get("y") is not None else pcbnew.ToMM(pos.y)
            target.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
        if op.get("rotation") is not None:
            target.SetTextAngleDegrees(float(op["rotation"]))
        pos = target.GetPosition()
        return {
            "uuid": op["uuid"],
            "text": target.GetText(),
            "position_mm": [round(pcbnew.ToMM(pos.x), 4), round(pcbnew.ToMM(pos.y), 4)],
            "rotation_deg": round(target.GetTextAngleDegrees(), 4),
        }
    if kind in ("delete_board_text", "delete_text"):
        matches = select_texts(op)
        uuids = []
        texts = []
        for target in matches:
            uuids.append(target.m_Uuid.AsString())
            texts.append(target.GetText())
            board.Remove(target)
            _KEEP_ALIVE.append(target)
        if len(uuids) == 1:
            return {"deleted": uuids[0], "text": texts[0]}
        return {"deleted": len(uuids), "uuids": uuids, "texts": texts}
    if kind == "widen_net":
        net_name = op["net"]
        width = mm(op["width"])
        layer_filter = op.get("layer")
        min_width = op.get("min_width_mm")
        changed = []
        for item in board.GetTracks():
            if isinstance(item, pcbnew.PCB_VIA):
                continue
            if not net_matches(item.GetNetname(), net_name):
                continue
            if layer_filter and item.GetLayerName() != layer_filter:
                continue
            if min_width is not None and pcbnew.ToMM(item.GetWidth()) < float(min_width):
                continue
            item.SetWidth(width)
            changed.append(item.m_Uuid.AsString())
        return {
            "net": net_name,
            "width_mm": op["width"],
            "changed": len(changed),
            "uuids": changed,
        }
    if kind == "set_pads_zone_connection":
        mode = _CONNECTION[str(op.get("mode", "full"))]
        net_name = op.get("net")
        refs = {str(ref) for ref in (op.get("refs") or [])}
        changed = []
        for fp in board.GetFootprints():
            if refs and fp.GetReference() not in refs:
                continue
            for pad in fp.Pads():
                if not net_matches(pad.GetNetname(), net_name):
                    continue
                pad.SetLocalZoneConnection(mode)
                changed.append({"ref": fp.GetReference(), "pad": str(pad.GetNumber())})
        return {
            "changed": len(changed),
            "pads": changed,
            "net": net_name,
            "mode": op.get("mode", "full"),
        }
    if kind == "move_footprints":
        moved = []
        for entry in op["moves"]:
            fp = find_fp(entry["ref"])
            if entry.get("x") is not None or entry.get("y") is not None:
                pos = fp.GetPosition()
                x = float(entry["x"]) if entry.get("x") is not None else pcbnew.ToMM(pos.x)
                y = float(entry["y"]) if entry.get("y") is not None else pcbnew.ToMM(pos.y)
                fp.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
            if entry.get("rotation") is not None:
                fp.SetOrientationDegrees(float(entry["rotation"]))
            if entry.get("layer") is not None:
                lid = layer_id(entry["layer"])
                if fp.GetLayer() != lid:
                    pos = fp.GetPosition()
                    if fp.GetLayer() in (pcbnew.F_Cu, pcbnew.B_Cu) and lid in (pcbnew.F_Cu, pcbnew.B_Cu):
                        fp.Flip(pos, False)
                    else:
                        fp.SetLayer(lid)
            pos = fp.GetPosition()
            moved.append({
                "ref": fp.GetReference(),
                "position_mm": [round(pcbnew.ToMM(pos.x), 4), round(pcbnew.ToMM(pos.y), 4)],
            })
        return {"moved": len(moved), "footprints": moved}
    if kind == "resize_via_uuid":
        # resize a single via by uuid with explicit diameter/drill
        target = None
        for item in board.GetTracks():
            if isinstance(item, pcbnew.PCB_VIA) and item.m_Uuid.AsString() == op["uuid"]:
                target = item
                break
        if target is None:
            raise ValueError("via_not_found: {}".format(op["uuid"]))
        if op.get("diameter") is not None:
            target.SetWidth(mm(op["diameter"]))
        if op.get("drill") is not None:
            target.SetDrill(mm(op["drill"]))
        return {
            "uuid": op["uuid"],
            "diameter_mm": op.get("diameter"),
            "drill_mm": op.get("drill"),
        }
    if kind == "delete_zone_uuid":
        target = None
        for zone in board.Zones():
            if zone.m_Uuid.AsString() == op["uuid"]:
                target = zone
                break
        if target is None:
            raise ValueError("zone_not_found: {}".format(op["uuid"]))
        board.Remove(target)
        _KEEP_ALIVE.append(target)
        return {"zone_deleted": True, "uuid": op["uuid"]}
    if kind == "edit_zone_polygon":
        target = None
        for zone in board.Zones():
            if zone.m_Uuid.AsString() == op["uuid"]:
                target = zone
                break
        if target is None:
            raise ValueError("zone_not_found: {}".format(op["uuid"]))
        outline = poly_from_points(op["points"])
        target.SetOutline(outline)
        _KEEP_ALIVE.append(outline)
        return {"zone_edited": True, "uuid": op["uuid"], "points": len(op["points"])}
    if kind == "snap_footprints_to_grid":
        grid = float(op.get("grid_mm", 1.27))
        refs = {str(r) for r in (op.get("refs") or [])}
        pattern = op.get("pattern")
        snapped = []
        for fp in board.GetFootprints():
            ref = fp.GetReference()
            if refs and ref not in refs:
                continue
            if pattern and not re.match(pattern, ref):
                continue
            pos = fp.GetPosition()
            x_mm = pcbnew.ToMM(pos.x)
            y_mm = pcbnew.ToMM(pos.y)
            nx = round(x_mm / grid) * grid
            ny = round(y_mm / grid) * grid
            if abs(nx - x_mm) > 0.001 or abs(ny - y_mm) > 0.001:
                fp.SetPosition(pcbnew.VECTOR2I(mm(nx), mm(ny)))
                snapped.append({"ref": ref, "from": [round(x_mm, 3), round(y_mm, 3)],
                                "to": [round(nx, 3), round(ny, 3)]})
        return {"snapped": len(snapped), "footprints": snapped, "grid_mm": grid}
    if kind == "predict_width_impact":
        # clearance prediction for a net width change (analysis only)
        net_name = op["net"]
        new_width = float(op["width"])
        half_new = new_width / 2.0
        clearance = float(op.get("clearance_mm", 0.12))
        target_segs = []
        other_segs = []
        for item in board.GetTracks():
            if isinstance(item, pcbnew.PCB_VIA):
                continue
            if not net_matches(item.GetNetname(), net_name):
                continue
            s, e = item.GetStart(), item.GetEnd()
            seg = {
                "a": (pcbnew.ToMM(s.x), pcbnew.ToMM(s.y)),
                "b": (pcbnew.ToMM(e.x), pcbnew.ToMM(e.y)),
                "w": pcbnew.ToMM(item.GetWidth()),
                "layer": item.GetLayerName(),
            }
            target_segs.append(seg)
        for item in board.GetTracks():
            if isinstance(item, pcbnew.PCB_VIA):
                continue
            if net_matches(item.GetNetname(), net_name):
                continue
            s, e = item.GetStart(), item.GetEnd()
            seg = {
                "a": (pcbnew.ToMM(s.x), pcbnew.ToMM(s.y)),
                "b": (pcbnew.ToMM(e.x), pcbnew.ToMM(e.y)),
                "w": pcbnew.ToMM(item.GetWidth()),
                "layer": item.GetLayerName(),
                "net": item.GetNetname(),
            }
            other_segs.append(seg)

        def pt_seg_dist(px, py, ax, ay, bx, by):
            dx, dy = bx - ax, by - ay
            if dx == dy == 0:
                return math.hypot(px - ax, py - ay)
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
            return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

        violations = 0
        checked = 0
        examples = []
        for seg in target_segs:
            half_old = seg["w"] / 2.0
            added = half_new - half_old
            if added <= 0:
                continue
            checked += 1
            for other in other_segs:
                if other["layer"] != seg["layer"]:
                    continue
                d = min(
                    pt_seg_dist(seg["a"][0], seg["a"][1], other["a"][0], other["a"][1], other["b"][0], other["b"][1]),
                    pt_seg_dist(seg["b"][0], seg["b"][1], other["a"][0], other["a"][1], other["b"][0], other["b"][1]),
                    pt_seg_dist(other["a"][0], other["a"][1], seg["a"][0], seg["a"][1], seg["b"][0], seg["b"][1]),
                    pt_seg_dist(other["b"][0], other["b"][1], seg["a"][0], seg["a"][1], seg["b"][0], seg["b"][1]),
                )
                if d - other["w"] / 2.0 < added + clearance:
                    violations += 1
                    if len(examples) < 5:
                        examples.append({
                            "segment_mm": [[round(seg["a"][0], 2), round(seg["a"][1], 2)],
                                           [round(seg["b"][0], 2), round(seg["b"][1], 2)]],
                            "against_net": other["net"],
                            "layer": other["layer"],
                        })
                    break
        return {
            "net": net_name,
            "new_width_mm": new_width,
            "segments_checked": checked,
            "predicted_violations": violations,
            "examples": examples,
            "recommendation": (
                "reroute with the new width (clear_routing + autoroute)"
                if violations > 20 else
                "in-place widening is feasible"
                if violations == 0 else
                "minor rerouting needed"
            ),
        }
    raise ValueError("unknown_operation: {}".format(kind))


try:
    board = pcbnew.LoadBoard(p["pcb"])
    for op in p["operations"]:
        try:
            result = apply(op)
            out["operations"].append({"kind": op["kind"], "ok": True, "result": result})
        except Exception as exc:
            out["operations"].append({"kind": op["kind"], "ok": False,
                                      "error": "{}: {}".format(type(exc).__name__, exc)})
            out["ok"] = False
            out["error"] = "{}: {}".format(type(exc).__name__, exc)
            break
    if out["ok"] and p.get("refill"):
        ok = pcbnew.ZONE_FILLER(board).Fill(board.Zones())
        out["refill"] = {"refilled": bool(ok), "zone_count": len(list(board.Zones()))}
    out["stats"] = {
        "tracks": len(board.GetTracks()),
        "footprints": len(board.GetFootprints()),
        "zones": len(list(board.Zones())),
        "pads": len(board.GetPads()),
    }
    # Guard against coordinate-scale mistakes (a 10x SES unit error used to put
    # tracks far outside the board and still report success).
    try:
        edges = board.GetBoardEdgesBoundingBox()
        bx0, by0 = edges.GetLeft() / 1e6, edges.GetTop() / 1e6
        bx1, by1 = edges.GetRight() / 1e6, edges.GetBottom() / 1e6
        outside = 0
        minx = miny = 1e9
        maxx = maxy = -1e9
        for item in board.GetTracks():
            if isinstance(item, pcbnew.PCB_VIA):
                pts = [item.GetPosition()]
            else:
                pts = [item.GetStart(), item.GetEnd()]
            for pt in pts:
                x, y = pt.x / 1e6, pt.y / 1e6
                minx, maxx = min(minx, x), max(maxx, x)
                miny, maxy = min(miny, y), max(maxy, y)
                if (x < bx0 - 0.05 or x > bx1 + 0.05
                        or y < by0 - 0.05 or y > by1 + 0.05):
                    outside += 1
        out["bounds"] = {
            "board_bbox_mm": [round(v, 3) for v in (bx0, by0, bx1, by1)],
            "copper_bbox_mm": [round(v, 3) for v in (minx, miny, maxx, maxy)],
            "outside_board_points": outside,
        }
        if outside:
            out["bounds"]["warning"] = (
                "copper extends outside the board outline; check the coordinate "
                "scale of the input (mm vs um) before committing"
            )
    except Exception as exc:
        out["bounds"] = {"error": "{}: {}".format(type(exc).__name__, exc)}
    if out["ok"] and not p.get("dry_run"):
        pcbnew.SaveBoard(p["pcb"], board)
        out["saved"] = True
    else:
        out["saved"] = False
except Exception as exc:
    out["ok"] = False
    out["error"] = "{}: {}".format(type(exc).__name__, exc)
    out["traceback"] = traceback.format_exc()
print(json.dumps(out))
"""

_DUPLICATE_TRACKS_SCRIPT = r"""
import json, math, sys
import pcbnew

MM = 1e6
EPS_MM = 1e-4
PARALLEL_REL = 1e-6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}

try:
    board = pcbnew.LoadBoard(p["pcb"])
    net_filter = p.get("net") or None
    max_gap = float(p.get("max_gap_mm", 1.0))
    min_overlap = float(p.get("min_overlap_mm", 2.0))

    segs, vias, arc_count = [], [], 0
    for t in board.GetTracks():
        ttype = t.Type()
        if ttype == pcbnew.PCB_VIA_T:
            pos = t.GetPosition()
            vias.append({
                "uuid": t.m_Uuid.AsString(),
                "x_nm": int(pos.x), "y_nm": int(pos.y),
                "x_mm": pos.x / MM, "y_mm": pos.y / MM,
                "diameter_nm": int(t.GetFrontWidth()),
                "diameter_mm": t.GetFrontWidth() / MM,
                "drill_nm": int(t.GetDrillValue()),
                "drill_mm": t.GetDrillValue() / MM,
                "layers": [pcbnew.LayerName(t.TopLayer()), pcbnew.LayerName(t.BottomLayer())],
                "net": t.GetNetname(),
            })
        elif ttype == pcbnew.PCB_TRACE_T:
            s, e = t.GetStart(), t.GetEnd()
            segs.append({
                "uuid": t.m_Uuid.AsString(),
                "x1_nm": int(s.x), "y1_nm": int(s.y),
                "x2_nm": int(e.x), "y2_nm": int(e.y),
                "x1_mm": s.x / MM, "y1_mm": s.y / MM,
                "x2_mm": e.x / MM, "y2_mm": e.y / MM,
                "width_nm": int(t.GetWidth()),
                "width_mm": t.GetWidth() / MM,
                "layer": pcbnew.LayerName(t.GetLayer()),
                "net": t.GetNetname(),
            })
        elif ttype == pcbnew.PCB_ARC_T:
            arc_count += 1

    if net_filter is not None:
        segs = [s for s in segs if s["net"] == net_filter]
        vias = [v for v in vias if v["net"] == net_filter]

    exact = []
    groups = {}
    for s in segs:
        ends = tuple(sorted(((s["x1_nm"], s["y1_nm"]), (s["x2_nm"], s["y2_nm"]))))
        key = (s["layer"], s["net"], s["width_nm"], ends)
        groups.setdefault(key, []).append(s)
    for g in groups.values():
        if len(g) < 2:
            continue
        a = g[0]
        exact.append({
            "layer": a["layer"], "net": a["net"], "width_mm": a["width_mm"],
            "start_mm": [a["x1_mm"], a["y1_mm"]], "end_mm": [a["x2_mm"], a["y2_mm"]],
            "count": len(g), "uuids": [x["uuid"] for x in g],
        })
    exact.sort(key=lambda r: (-r["count"], r["net"], r["layer"]))

    dup_vias = []
    vgroups = {}
    for v in vias:
        key = (v["net"], v["x_nm"], v["y_nm"], v["diameter_nm"], v["drill_nm"], tuple(v["layers"]))
        vgroups.setdefault(key, []).append(v)
    for g in vgroups.values():
        if len(g) < 2:
            continue
        a = g[0]
        dup_vias.append({
            "net": a["net"], "at_mm": [a["x_mm"], a["y_mm"]],
            "diameter_mm": a["diameter_mm"], "drill_mm": a["drill_mm"],
            "layers": a["layers"], "count": len(g), "uuids": [x["uuid"] for x in g],
        })

    zero = [{"layer": s["layer"], "net": s["net"], "width_mm": s["width_mm"],
             "at_mm": [s["x1_mm"], s["y1_mm"]], "uuid": s["uuid"]}
            for s in segs if s["x1_nm"] == s["x2_nm"] and s["y1_nm"] == s["y2_nm"]]

    def geom(s):
        dx = s["x2_mm"] - s["x1_mm"]
        dy = s["y2_mm"] - s["y1_mm"]
        return dx, dy, math.hypot(dx, dy)

    def seg_info(s):
        return {"uuid": s["uuid"], "start_mm": [s["x1_mm"], s["y1_mm"]],
                "end_mm": [s["x2_mm"], s["y2_mm"]], "width_mm": s["width_mm"]}

    collinear = []
    cgroups = {}
    for s in segs:
        cgroups.setdefault((s["layer"], s["net"], s["width_nm"]), []).append(s)
    for (layer, net, width_nm), arr in cgroups.items():
        for i in range(len(arr)):
            s1 = arr[i]
            dx1, dy1, L1 = geom(s1)
            if L1 <= EPS_MM:
                continue
            ux, uy = dx1 / L1, dy1 / L1
            for j in range(i + 1, len(arr)):
                s2 = arr[j]
                dx2, dy2, L2 = geom(s2)
                if L2 <= EPS_MM:
                    continue
                if abs(dx1 * dy2 - dy1 * dx2) > PARALLEL_REL * L1 * L2:
                    continue
                off1 = abs((s2["x1_mm"] - s1["x1_mm"]) * uy - (s2["y1_mm"] - s1["y1_mm"]) * ux)
                off2 = abs((s2["x2_mm"] - s1["x1_mm"]) * uy - (s2["y2_mm"] - s1["y1_mm"]) * ux)
                if max(off1, off2) > EPS_MM:
                    continue
                t3 = (s2["x1_mm"] - s1["x1_mm"]) * ux + (s2["y1_mm"] - s1["y1_mm"]) * uy
                t4 = (s2["x2_mm"] - s1["x1_mm"]) * ux + (s2["y2_mm"] - s1["y1_mm"]) * uy
                lo = max(min(t3, t4), 0.0)
                hi = min(max(t3, t4), L1)
                ov = hi - lo
                if ov > EPS_MM:
                    collinear.append({"layer": layer, "net": net,
                                      "width_mm": width_nm / MM,
                                      "overlap_mm": round(ov, 4),
                                      "a": seg_info(s1), "b": seg_info(s2)})
    collinear.sort(key=lambda r: -r["overlap_mm"])

    parallel = []
    pgroups = {}
    for s in segs:
        pgroups.setdefault((s["layer"], s["net"]), []).append(s)
    for (layer, net), arr in pgroups.items():
        for i in range(len(arr)):
            s1 = arr[i]
            dx1, dy1, L1 = geom(s1)
            if L1 <= EPS_MM:
                continue
            ux, uy = dx1 / L1, dy1 / L1
            for j in range(i + 1, len(arr)):
                s2 = arr[j]
                dx2, dy2, L2 = geom(s2)
                if L2 <= EPS_MM:
                    continue
                if abs(dx1 * dy2 - dy1 * dx2) > PARALLEL_REL * L1 * L2:
                    continue
                off1 = (s2["x1_mm"] - s1["x1_mm"]) * uy - (s2["y1_mm"] - s1["y1_mm"]) * ux
                off2 = (s2["x2_mm"] - s1["x1_mm"]) * uy - (s2["y2_mm"] - s1["y1_mm"]) * ux
                gap = (abs(off1) + abs(off2)) / 2.0
                if gap <= EPS_MM or gap > max_gap:
                    continue
                if abs(abs(off1) - abs(off2)) > 1e-3:
                    continue
                t3 = (s2["x1_mm"] - s1["x1_mm"]) * ux + (s2["y1_mm"] - s1["y1_mm"]) * uy
                t4 = (s2["x2_mm"] - s1["x1_mm"]) * ux + (s2["y2_mm"] - s1["y1_mm"]) * uy
                lo = max(min(t3, t4), 0.0)
                hi = min(max(t3, t4), L1)
                ov = hi - lo
                if ov < min_overlap:
                    continue
                parallel.append({
                    "layer": layer, "net": net,
                    "gap_mm": round(gap, 4),
                    "copper_gap_mm": round(gap - (s1["width_mm"] + s2["width_mm"]) / 2.0, 4),
                    "overlap_mm": round(ov, 4),
                    "a": seg_info(s1), "b": seg_info(s2),
                })
    parallel.sort(key=lambda r: (-r["overlap_mm"], r["gap_mm"]))

    dangling = []
    single_layer_vias = []
    isolated_vias = []
    item_by_uuid = {}
    conn = None
    try:
        conn = board.GetConnectivity()
        conn.Build(board)
        for t in board.GetTracks():
            item_by_uuid[t.m_Uuid.AsString()] = t
        for s in segs:
            t = item_by_uuid.get(s["uuid"])
            if t is None:
                continue
            pos = pcbnew.VECTOR2I(0, 0)
            try:
                if conn.TestTrackEndpointDangling(t, False, pos):
                    dangling.append({
                        "layer": s["layer"], "net": s["net"], "uuid": s["uuid"],
                        "dangling_end_mm": [pos.x / MM, pos.y / MM],
                        "start_mm": [s["x1_mm"], s["y1_mm"]],
                        "end_mm": [s["x2_mm"], s["y2_mm"]],
                    })
            except Exception:
                pass
        for v in vias:
            obj = item_by_uuid.get(v["uuid"])
            if obj is None:
                continue
            layers = []
            try:
                if conn.IsConnectedOnLayer(obj, pcbnew.F_Cu):
                    layers.append("F.Cu")
                if conn.IsConnectedOnLayer(obj, pcbnew.B_Cu):
                    layers.append("B.Cu")
            except Exception:
                continue
            rec = {
                "net": v["net"], "uuid": v["uuid"],
                "at_mm": [v["x_mm"], v["y_mm"]],
                "connected_layers": layers,
            }
            if len(layers) == 1:
                single_layer_vias.append(rec)
            elif len(layers) == 0:
                isolated_vias.append(rec)
    except Exception:
        conn = None

    # classify parallel pairs: "loop" (cycle) vs "series" (bridge/jog)
    if conn is not None and parallel:
        try:
            sys.setrecursionlimit(20000)

            def _net_graph(net_name):
                adj = {}
                for s in segs:
                    if s["net"] == net_name:
                        adj.setdefault(s["uuid"], set())
                for v in vias:
                    if v["net"] == net_name:
                        adj.setdefault(v["uuid"], set())
                for fp in board.GetFootprints():
                    for pad in fp.Pads():
                        if pad.GetNetname() == net_name:
                            adj.setdefault(pad.m_Uuid.AsString(), set())
                for u in list(adj.keys()):
                    obj = item_by_uuid.get(u)
                    if obj is None:
                        continue
                    for nb in conn.GetConnectedTracks(obj):
                        w = nb.m_Uuid.AsString()
                        if w in adj:
                            adj[u].add(w)
                            adj[w].add(u)
                    for pad in conn.GetConnectedPads(obj):
                        w = pad.m_Uuid.AsString()
                        if w in adj:
                            adj[u].add(w)
                            adj[w].add(u)
                return adj

            def _biconnected(adj):
                disc = {}
                low = {}
                parent = {}
                stack = []
                comps = []
                counter = [0]

                def dfs(u):
                    disc[u] = low[u] = counter[0]
                    counter[0] += 1
                    for w in adj.get(u, ()):
                        if w not in disc:
                            parent[w] = u
                            stack.append((u, w))
                            dfs(w)
                            low[u] = min(low[u], low[w])
                            if low[w] >= disc[u]:
                                comp = []
                                while True:
                                    e = stack.pop()
                                    comp.append(e)
                                    if e == (u, w):
                                        break
                                comps.append(comp)
                        elif w != parent.get(u) and disc[w] < disc[u]:
                            stack.append((u, w))
                            low[u] = min(low[u], disc[w])

                for u in adj:
                    if u not in disc:
                        dfs(u)
                vert_comps = {}
                for i, comp in enumerate(comps):
                    verts = set()
                    for a, b in comp:
                        verts.add(a)
                        verts.add(b)
                    for v in verts:
                        vert_comps.setdefault(v, set()).add(i)
                return vert_comps, comps

            graphs = {}
            for pair in parallel:
                graphs.setdefault(pair["net"], _net_graph(pair["net"]))
            classified = {}
            for net_name, adj in graphs.items():
                classified[net_name] = _biconnected(adj)

            for pair in parallel:
                vert_comps, comps = classified[pair["net"]]
                ca = vert_comps.get(pair["a"]["uuid"], set())
                cb = vert_comps.get(pair["b"]["uuid"], set())
                shared = ca & cb
                is_loop = any(len(comps[i]) >= 2 for i in shared)
                pair["classification"] = "loop" if is_loop else "series"
        except Exception:
            for pair in parallel:
                pair.setdefault("classification", "unknown")

    out = {
        "pcb": p["pcb"],
        "net_filter": net_filter,
        "params": {"max_gap_mm": max_gap, "min_overlap_mm": min_overlap},
        "summary": {
            "segment_count": len(segs),
            "via_count": len(vias),
            "arc_count": arc_count,
            "exact_duplicate_groups": len(exact),
            "duplicate_via_groups": len(dup_vias),
            "collinear_overlap_pairs": len(collinear),
            "parallel_pair_count": len(parallel),
            "zero_length_count": len(zero),
            "dangling_end_count": len(dangling),
            "single_layer_via_count": len(single_layer_vias),
            "isolated_via_count": len(isolated_vias),
        },
        "exact_duplicate_segments": exact,
        "duplicate_vias": dup_vias,
        "collinear_overlap_pairs": collinear,
        "parallel_pairs": parallel,
        "zero_length_segments": zero,
        "dangling_ends": dangling,
        "single_layer_vias": single_layer_vias,
        "isolated_vias": isolated_vias,
    }
    limitations = []
    if arc_count:
        limitations.append("{} arc track(s) not analyzed".format(arc_count))
    if parallel:
        limitations.append("parallel-pair classification uses track/via/pad connectivity; zone connections are not included")
    if limitations:
        out["limitations"] = limitations
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))

"""

_DELETE_TRACKS_SCRIPT = r"""
import json, sys
import pcbnew

p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}
try:
    board = pcbnew.LoadBoard(p["pcb"])
    targets = {}
    for t in board.GetTracks():
        targets[t.m_Uuid.AsString()] = t
    removed = []
    missing = []
    for u in p["uuids"]:
        t = targets.get(u)
        if t is None:
            missing.append(u)
        else:
            board.Remove(t)
            removed.append(u)
    pcbnew.SaveBoard(p["pcb"], board)
    out = {"removed": removed, "removed_count": len(removed), "missing": missing}
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""

_TRIM_TRACK_SCRIPT = r"""
import json, sys
import pcbnew

MM = 1e6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}
try:
    board = pcbnew.LoadBoard(p["pcb"])
    target = None
    for t in board.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T:
            continue
        if t.m_Uuid.AsString() == p["uuid"]:
            target = t
            break
    if target is None:
        out = {"error": "track_not_found", "uuid": p["uuid"]}
    else:
        s, e = target.GetStart(), target.GetEnd()
        frm = p["from_mm"]
        to = p["to_mm"]
        ds = (pcbnew.ToMM(s.x) - frm[0]) ** 2 + (pcbnew.ToMM(s.y) - frm[1]) ** 2
        de = (pcbnew.ToMM(e.x) - frm[0]) ** 2 + (pcbnew.ToMM(e.y) - frm[1]) ** 2
        if ds <= de:
            target.SetStart(pcbnew.VECTOR2I(int(round(to[0] * MM)), int(round(to[1] * MM))))
            which = "start"
        else:
            target.SetEnd(pcbnew.VECTOR2I(int(round(to[0] * MM)), int(round(to[1] * MM))))
            which = "end"
        pcbnew.SaveBoard(p["pcb"], board)
        out = {
            "trimmed": True, "uuid": p["uuid"], "endpoint": which,
            "start_mm": [pcbnew.ToMM(target.GetStart().x), pcbnew.ToMM(target.GetStart().y)],
            "end_mm": [pcbnew.ToMM(target.GetEnd().x), pcbnew.ToMM(target.GetEnd().y)],
        }
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""

_PRUNE_ONE_SCRIPT = r"""
import json, sys
import pcbnew

p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}
try:
    board = pcbnew.LoadBoard(p["pcb"])
    conn = board.GetConnectivity()
    conn.Build(board)
    protect_pads = bool(p.get("protect_pads", True))
    victim = None
    for t in board.GetTracks():
        if t.Type() != pcbnew.PCB_TRACE_T:
            continue
        if protect_pads:
            try:
                if conn.GetConnectedPads(t):
                    continue
            except Exception:
                pass
        pos = pcbnew.VECTOR2I(0, 0)
        try:
            if conn.TestTrackEndpointDangling(t, False, pos):
                victim = t
                break
        except Exception:
            pass
    if victim is None:
        out = {"pruned": False, "uuid": None}
    else:
        uid = victim.m_Uuid.AsString()
        board.Remove(victim)
        pcbnew.SaveBoard(p["pcb"], board)
        out = {"pruned": True, "uuid": uid}
except Exception as exc:
    out = {"error": "exception", "message": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""


def _run_script(script: str, params: dict, timeout: float = _DEFAULT_TIMEOUT) -> dict:
    tmp_dir = Path(tempfile.gettempdir()) / "kicad-mcp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    script_path = tmp_dir / f"pcb_{token}.py"
    params_path = tmp_dir / f"pcb_{token}.json"
    script_path.write_text(_SCRIPT_PREAMBLE + script, encoding="utf-8")
    params_path.write_text(json.dumps(params), encoding="utf-8")
    kpython = kicad_cli.find_kicad_python()
    try:
        proc = subprocess.run(
            [str(kpython), str(script_path), str(params_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        result = {
            "ok": False,
            "timed_out": True,
            "timeout_s": float(timeout),
            "error": f"pcbnew subprocess timed out after {timeout:g}s",
            "returncode": None,
            "stderr": None,
        }
        return result
    finally:
        for f in (script_path, params_path):
            try:
                f.unlink()
            except OSError:
                pass
    result: dict = {"returncode": proc.returncode, "stderr": proc.stderr or None}
    stdout_lines = [line for line in (proc.stdout or "").strip().splitlines() if line.strip()]
    parsed = None
    for line in reversed(stdout_lines):
        try:
            parsed = json.loads(line)
            break
        except json.JSONDecodeError:
            continue
    if parsed is None:
        result["ok"] = False
        result["stdout"] = (proc.stdout or "")[-2000:]
        return result
    result["ok"] = parsed.get("error") is None
    result["result"] = parsed
    return result


def _require_pcb(path: str | Path) -> Path:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"pcb not found: {p}")
    if p.suffix.lower() not in (".kicad_pcb", ".bak"):
        raise ValueError(f"expected .kicad_pcb file, got: {p.name}")
    return p


def _run_on_pcb(script: str, pcb: Path, params: dict, timeout: float, write_back: bool) -> dict:
    """Run a pcbnew script against a local staging copy of the board.

    pcbnew.SaveBoard is unstable when it writes directly to a Korean UNC path
    (observed 0xC0000005 crashes).  Every run therefore loads and saves a
    local ``.kicad_pcb`` staging file and, for edits, atomically replaces the
    original only after the script succeeded.
    """
    staging = paths.stage_local(pcb, suffix=".kicad_pcb")
    try:
        result = _run_script(script, {**params, "pcb": str(staging)}, timeout=timeout)
        if write_back and result.get("ok"):
            paths.atomic_copy(staging, pcb)
        return result
    finally:
        try:
            staging.unlink()
        except OSError:
            pass
        try:
            staging.with_suffix(".kicad_pro").unlink()
        except OSError:
            pass


def _backup(pcb: Path) -> str | None:
    return paths.backup_file(pcb)


def resolve_footprint(footprint: str, base_dir: str | Path | None = None) -> dict:
    """Resolve ``Library:Footprint`` or a bare name to a .pretty library.

    ``base_dir`` is the directory of the PCB being edited; it lets the resolver
    use the project's ``fp-lib-table`` and resolve project-relative paths.
    """
    from . import library

    return library.resolve_footprint(footprint, base_dir=base_dir)


def _lookup_fp_lib(table_path: Path, nickname: str) -> str | None:
    text = table_path.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(
        r'\(lib\s+\(name\s+"([^"]+)"\).*?\(uri\s+"([^"]+)"\)',
        re.S,
    )
    for match in pattern.finditer(text):
        if match.group(1) == nickname:
            return match.group(2)
    return None


def _resolve_footprint_op(op: dict, pcb: Path) -> dict:
    """Resolve ``lib_id`` through the project fp-lib-table, then the folders of
    ``library.footprint_dirs()``."""
    if op.get("kind") != "place_footprint":
        return op
    if op.get("lib_path") and op.get("name"):
        return op
    lib_id = str(op.get("lib_id") or "")
    if ":" not in lib_id:
        raise ValueError(
            "place_footprint needs lib_id 'Library:Footprint' or lib_path+name"
        )
    nickname, name = lib_id.split(":", 1)
    for parent in [pcb.parent, *pcb.parent.parents]:
        table = parent / "fp-lib-table"
        if not table.is_file():
            continue
        uri = _lookup_fp_lib(table, nickname)
        if uri:
            expanded = os.path.expandvars(
                uri.replace("${KIPRJMOD}", str(parent)).replace("$(KIPRJMOD)", str(parent))
            )
            resolved = dict(op)
            resolved["lib_path"] = expanded
            resolved["name"] = name
            return resolved
    from . import library

    try:
        found = library.resolve_footprint(lib_id)
    except FileNotFoundError as exc:
        raise ValueError(
            f"footprint not found in project fp-lib-table "
            f"or global footprint folders: {lib_id} ({exc})"
        ) from exc
    return {**op, "lib_path": found["lib_path"], "name": found["name"]}


def _mark_global_footprint_lib(op: dict) -> dict:
    """Flag a footprint library from a global root for ``fp_lib_path``."""
    if op.get("kind") not in ("replace_footprint", "place_footprint") or not op.get("lib_path"):
        return op
    from . import library

    roots = {root.resolve() for root in library.footprint_dirs()}
    # Resolve the root, not the .pretty itself: it may be a symlink elsewhere.
    if Path(op["lib_path"]).expanduser().absolute().parent.resolve() in roots:
        return {**op, "global_lib": True}
    return op


def pcb_batch(
    pcb_path: str | Path,
    operations: list[dict],
    dry_run: bool = False,
    backup: bool = True,
    expected_revision: str | None = None,
    refill: bool = False,
    timeout: float = 600.0,
    verify: bool = False,
    schematic_path: str | Path | None = None,
) -> dict:
    """Apply a list of PCB operations in one pcbnew process and save once.

    The board is loaded and saved on a local staging copy; the original is
    replaced atomically only after every operation succeeds.  dry_run applies
    the operations in memory and returns the planned result without writing.
    With ``verify=True`` a compact board_validate summary is returned in
    ``post_validation`` after a committed edit.
    """
    pcb = _require_pcb(pcb_path)
    if not isinstance(operations, list) or not operations:
        raise ValueError("operations must be a non-empty list")
    with paths.locked(pcb):
        if expected_revision and not paths.revision_matches(pcb, expected_revision):
            raise RuntimeError(
                "revision mismatch: pcb changed since it was read "
                f"(expected {expected_revision})"
            )
        staging = paths.stage_local(pcb, suffix=".kicad_pcb")
        try:
            result = _run_script(
                _BATCH_SCRIPT,
                {
                    "pcb": str(staging),
                    "operations": [
                        _mark_global_footprint_lib(_resolve_footprint_op(op, pcb))
                        for op in operations
                    ],
                    "dry_run": bool(dry_run),
                    "refill": bool(refill),
                },
                timeout=timeout,
            )
            if not result.get("ok"):
                payload = result.get("result") or {}
                failed = [
                    op for op in payload.get("operations", []) if not op.get("ok")
                ]
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "error": payload.get("error") or result.get("error"),
                    "failed_operations": failed,
                    "result": payload or result,
                    "revision": paths.file_revision(pcb),
                }
            parsed = result.get("result") or {}
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "result": parsed,
                    "revision": paths.file_revision(pcb),
                }
            commit = paths.commit_staged(
                staging,
                pcb,
                backup=backup,
                expected_revision=expected_revision,
            )
            response = {
                "ok": True,
                "dry_run": False,
                "result": parsed,
                "backup": commit.get("backup"),
                "revision": commit.get("revision"),
            }
            if verify:
                from .services import validation as validation_service

                sch = (
                    paths.normalize_path(schematic_path)
                    if schematic_path
                    else pcb.with_suffix(".kicad_sch")
                )
                validation = validation_service.board_validate(
                    pcb,
                    sch if sch.is_file() else None,
                    include_items=False,
                )
                response["post_validation"] = {
                    "ok": validation.get("ok"),
                    "drc": (validation.get("summary") or {}).get("drc"),
                    "drc_unconnected": (validation.get("summary") or {}).get("drc_unconnected"),
                    "parity": (validation.get("summary") or {}).get("parity"),
                    "silk": (validation.get("summary") or {}).get("silk"),
                    "warnings": (validation.get("summary") or {}).get("warnings") or [],
                    "drc_error_items": validation.get("drc_error_items") or [],
                }
            return response
        finally:
            try:
                staging.unlink()
            except OSError:
                pass
            try:
                staging.with_suffix(".kicad_pro").unlink()
            except OSError:
                pass


def pcb_revision(pcb_path: str | Path) -> dict:
    pcb = _require_pcb(pcb_path)
    return paths.file_revision(pcb)


def set_pad_net(
    pcb_path: str | Path,
    ref: str,
    pad: str,
    net: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    return pcb_batch(
        pcb_path,
        [{"kind": "set_pad_net", "ref": ref, "pad": str(pad), "net": net}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def set_footprint_value(
    pcb_path: str | Path,
    ref: str,
    value: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    return pcb_batch(
        pcb_path,
        [{"kind": "set_footprint_value", "ref": ref, "value": value}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def set_footprint_fields(
    pcb_path: str | Path,
    ref: str,
    fields: dict[str, str],
    visible: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "set_footprint_fields",
                "ref": ref,
                "fields": fields,
                "visible": visible,
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def replace_footprint(
    pcb_path: str | Path,
    ref: str,
    footprint: str,
    keep_value: bool = True,
    transfer_nets: bool = True,
    value: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    resolved = resolve_footprint(footprint, base_dir=Path(pcb_path).expanduser().parent)
    operation = {
        "kind": "replace_footprint",
        "ref": ref,
        "keep_value": bool(keep_value),
        "transfer_nets": bool(transfer_nets),
        **resolved,
    }
    if value is not None:
        operation["value"] = value
    return pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def replace_footprints(
    pcb_path: str | Path,
    replacements: list[dict],
    keep_value: bool = True,
    transfer_nets: bool = True,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Replace several footprints in one board load/save.

    Each replacement is ``{ref, footprint, value?, keep_value?, transfer_nets?}``.
    Footprint resolution happens once per entry; every replace then runs in a
    single pcbnew batch, which avoids one load/save per part.
    """
    if not isinstance(replacements, list) or not replacements:
        raise ValueError("replacements must be a non-empty list")
    base_dir = Path(pcb_path).expanduser().parent
    operations = []
    resolved_refs = []
    for item in replacements:
        ref = str(item.get("ref") or "").strip()
        footprint = str(item.get("footprint") or "").strip()
        if not ref or not footprint:
            raise ValueError("each replacement needs ref and footprint")
        resolved = resolve_footprint(footprint, base_dir=base_dir)
        operation = {
            "kind": "replace_footprint",
            "ref": ref,
            "keep_value": bool(item.get("keep_value", keep_value)),
            "transfer_nets": bool(item.get("transfer_nets", transfer_nets)),
            **resolved,
        }
        if item.get("value") is not None:
            operation["value"] = item["value"]
        operations.append(operation)
        resolved_refs.append({"ref": ref, "lib_id": resolved.get("lib_id"), "name": resolved.get("name")})
    result = pcb_batch(
        pcb_path,
        operations,
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )
    result["replacements"] = resolved_refs
    return result


def move_footprint(
    pcb_path: str | Path,
    ref: str,
    x_mm: float | None = None,
    y_mm: float | None = None,
    rotation: float | None = None,
    layer: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    operation = {"kind": "move_footprint", "ref": ref}
    if x_mm is not None:
        operation["x"] = float(x_mm)
    if y_mm is not None:
        operation["y"] = float(y_mm)
    if rotation is not None:
        operation["rotation"] = float(rotation)
    if layer is not None:
        operation["layer"] = str(layer)
    return pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def move_footprints(
    pcb_path: str | Path,
    moves: list[dict],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
    refill: bool = False,
) -> dict:
    """Move/rotate/flip several footprints in one transaction.

    Each entry in ``moves`` is ``{ref, x_mm?, y_mm?, rotation?, layer?}``.
    One revision guard, one save — much faster than repeated
    ``move_footprint`` calls for bulk placement work.
    """
    if not isinstance(moves, list) or not moves:
        raise ValueError("moves must be a non-empty list")
    operations = []
    for entry in moves:
        op = {"kind": "move_footprint", "ref": str(entry["ref"])}
        if entry.get("x_mm") is not None:
            op["x"] = float(entry["x_mm"])
        if entry.get("y_mm") is not None:
            op["y"] = float(entry["y_mm"])
        if entry.get("rotation") is not None:
            op["rotation"] = float(entry["rotation"])
        if entry.get("layer") is not None:
            op["layer"] = str(entry["layer"])
        operations.append(op)
    return pcb_batch(
        pcb_path,
        operations,
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
        refill=refill,
    )


def predict_width_impact(
    pcb_path: str | Path,
    net: str,
    width: float,
    clearance_mm: float = 0.12,
) -> dict:
    """Predict clearance violations before changing a net's track width.

    Returns the number of segments that would violate clearance at the new
    width, so the caller knows whether in-place widening works or a reroute
    is needed.
    """
    return pcb_batch(
        pcb_path,
        [{"kind": "predict_width_impact", "net": net, "width": float(width),
          "clearance_mm": float(clearance_mm)}],
        dry_run=True,
        backup=False,
    )


def set_footprint_attributes(
    pcb_path: str | Path,
    ref: str,
    attributes: list[str],
    mode: str = "add",
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add, remove or set footprint attribute flags.

    ``attributes`` accepts through_hole, smd, exclude_from_pos_files,
    exclude_from_bom, board_only and dnp.  ``mode`` is add, remove or set.
    """
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "set_footprint_attributes",
                "ref": ref,
                "attributes": attributes,
                "mode": mode,
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def set_footprint_lib_id(
    pcb_path: str | Path,
    ref: str,
    lib_id: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Change a placed footprint's library id without touching its geometry."""
    return pcb_batch(
        pcb_path,
        [{"kind": "set_footprint_lib_id", "ref": ref, "lib_id": lib_id}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def set_via_size(
    pcb_path: str | Path,
    uuids: list[str] | None = None,
    net: str | None = None,
    diameter: float | None = None,
    drill: float | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Resize vias by UUID list or by net; diameter/drill are in mm."""
    operation = {"kind": "set_via_size", "uuids": uuids or [], "net": net}
    if diameter is not None:
        operation["diameter"] = float(diameter)
    if drill is not None:
        operation["drill"] = float(drill)
    return pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def clear_routing(
    pcb_path: str | Path,
    net: str | None = None,
    layer: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Remove tracks (and vias when no layer filter is given).

    With no net/layer filter every track and via on the board is removed;
    zones and footprints are left untouched.
    """
    return pcb_batch(
        pcb_path,
        [{"kind": "clear_routing", "net": net, "layer": layer}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def add_board_text(
    pcb_path: str | Path,
    text: str,
    x_mm: float,
    y_mm: float,
    layer: str = "F.SilkS",
    size_mm: float = 1.0,
    thickness_mm: float = 0.15,
    rotation: float = 0.0,
    mirror: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add board-level text (silkscreen, fab layer or copper)."""
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "add_board_text",
                "text": text,
                "x": float(x_mm),
                "y": float(y_mm),
                "layer": layer,
                "size": float(size_mm),
                "thickness": float(thickness_mm),
                "rotation": float(rotation),
                "mirror": bool(mirror),
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def move_board_text(
    pcb_path: str | Path,
    uuid: str,
    x_mm: float | None = None,
    y_mm: float | None = None,
    rotation: float | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Move/rotate an existing board-level text by UUID (silkscreen/fab/copper)."""
    operation = {"kind": "move_board_text", "uuid": str(uuid)}
    if x_mm is not None:
        operation["x"] = float(x_mm)
    if y_mm is not None:
        operation["y"] = float(y_mm)
    if rotation is not None:
        operation["rotation"] = float(rotation)
    return pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def delete_board_text(
    pcb_path: str | Path,
    uuid: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Delete an existing board-level text by UUID."""
    return pcb_batch(
        pcb_path,
        [{"kind": "delete_board_text", "uuid": str(uuid)}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def widen_net(
    pcb_path: str | Path,
    net: str,
    width_mm: float,
    layer: str | None = None,
    min_width_mm: float | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set the width of every track on a net (optionally one layer).

    ``min_width_mm`` skips tracks already wider than the requested width, which
    keeps a manual widening pass from narrowing a fat power segment.
    """
    operation = {
        "kind": "widen_net",
        "net": net,
        "width": float(width_mm),
        "layer": layer,
    }
    if min_width_mm is not None:
        operation["min_width_mm"] = float(min_width_mm)
    return pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def fix_starved_thermals(
    pcb_path: str | Path,
    net: str = "GND",
    refs: list[str] | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set pads on a net to a full zone connection (no thermal spokes).

    This is the bulk form of the manual fix used when a GND pad is connected
    through thin thermal spokes; it reports every pad it changed.
    """
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "set_pads_zone_connection",
                "net": net,
                "refs": refs or [],
                "mode": "full",
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def place_footprint(
    pcb_path: str | Path,
    footprint: str,
    reference: str,
    value: str,
    x_mm: float,
    y_mm: float,
    layer: str = "F.Cu",
    rotation: float = 0.0,
    pad_nets: dict | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    resolved = resolve_footprint(footprint, base_dir=Path(pcb_path).expanduser().parent)
    operation = {
        "kind": "place_footprint",
        "reference": reference,
        "value": value,
        "x": float(x_mm),
        "y": float(y_mm),
        "layer": layer,
        "rotation": float(rotation),
        "pad_nets": pad_nets or {},
        **resolved,
    }
    return pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def delete_footprint(
    pcb_path: str | Path,
    ref: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Delete one footprint by reference designator."""
    return pcb_batch(
        pcb_path,
        [{"kind": "delete_footprint", "ref": ref}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def set_track_width(
    pcb_path: str | Path,
    width: float,
    uuids: list[str] | None = None,
    net: str | None = None,
    layer: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set the width of tracks/vias selected by UUID, or by net and/or layer."""
    operation = {
        "kind": "set_track_width",
        "width": float(width),
        "uuids": list(uuids or []),
        "net": net,
        "layer": layer,
    }
    return pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def export_dsn(
    pcb_path: str | Path,
    dsn_path: str | Path,
    timeout: float = 120.0,
) -> dict:
    """Export a Specctra DSN file for an external autorouter.

    The board is staged locally with its project file so the exported
    netclasses match the KiCad project (not the board's embedded defaults).
    """
    pcb = _require_pcb(pcb_path)
    dsn = paths.normalize_path(dsn_path)
    dsn.parent.mkdir(parents=True, exist_ok=True)
    result = _run_on_pcb(_DSN_EXPORT_SCRIPT, pcb, {"dsn": str(dsn)}, timeout, write_back=False)
    if not result.get("ok"):
        raise RuntimeError(f"DSN export failed: {result}")
    return {"ok": True, "dsn": str(dsn), "result": result.get("result")}


def import_ses(
    pcb_path: str | Path,
    ses_path: str | Path,
    backup: bool = True,
    expected_revision: str | None = None,
    timeout: float = 120.0,
) -> dict:
    """Import a Specctra SES routing result into the board."""
    pcb = _require_pcb(pcb_path)
    ses = paths.normalize_path(ses_path)
    if not ses.is_file():
        raise FileNotFoundError(f"ses not found: {ses}")
    with paths.locked(pcb):
        if expected_revision and not paths.revision_matches(pcb, expected_revision):
            raise RuntimeError("revision mismatch: pcb changed since it was read")
        staging = paths.stage_local(pcb, suffix=".kicad_pcb")
        try:
            result = _run_script(_SES_IMPORT_SCRIPT, {"pcb": str(staging), "ses": str(ses)}, timeout)
            if not result.get("ok"):
                raise RuntimeError(f"SES import failed: {result}")
            commit = paths.commit_staged(
                staging, pcb, backup=backup, expected_revision=expected_revision
            )
            return {
                "ok": True,
                "result": result.get("result"),
                "backup": commit.get("backup"),
                "revision": commit.get("revision"),
            }
        finally:
            try:
                staging.unlink()
            except OSError:
                pass
            try:
                staging.with_suffix(".kicad_pro").unlink()
            except OSError:
                pass


def set_zone_connection(
    pcb_path: str | Path,
    mode: str,
    ref: str | None = None,
    pad: str | None = None,
    zone_index: int | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    if mode not in _CONNECTION_MODES:
        raise ValueError(
            "mode must be one of {}".format(sorted(_CONNECTION_MODES))
        )
    if ref is not None and pad is not None:
        operation = {
            "kind": "set_zone_connection",
            "target": "pad",
            "ref": ref,
            "pad": str(pad),
            "mode": mode,
        }
    elif zone_index is not None:
        operation = {
            "kind": "set_zone_connection",
            "target": "zone",
            "zone_index": int(zone_index),
            "mode": mode,
        }
    else:
        raise ValueError("set_zone_connection needs ref+pad or zone_index")
    return pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def add_zone(
    pcb_path: str | Path,
    net: str,
    layers: list[str],
    points: list[list[float]],
    priority: int = 0,
    clearance: float = 0.2,
    min_thickness: float = 0.25,
    fill_mode: str = "polygons",
    pad_connection: str = "thermal",
    island_removal: str = "always",
    min_island_area_mm2: float = 1.0,
    refill: bool = True,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "add_zone",
                "net": net,
                "layers": layers,
                "points": points,
                "priority": priority,
                "clearance": clearance,
                "min_thickness": min_thickness,
                "fill_mode": fill_mode,
                "pad_connection": pad_connection,
                "island_removal": island_removal,
                "min_island_area_mm2": min_island_area_mm2,
            }
        ],
        refill=refill,
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def add_keepout(
    pcb_path: str | Path,
    layers: list[str],
    points: list[list[float]],
    tracks: bool = True,
    vias: bool = True,
    pads: bool = True,
    zone_fills: bool = True,
    footprints: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "add_keepout",
                "layers": layers,
                "points": points,
                "tracks": tracks,
                "vias": vias,
                "pads": pads,
                "zone_fills": zone_fills,
                "footprints": footprints,
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def add_text(
    pcb_path: str | Path,
    text: str,
    x: float,
    y: float,
    layer: str = "F.SilkS",
    size_mm: float = 1.0,
    thickness_mm: float = 0.15,
    rotation_deg: float | None = None,
    justify: str | None = None,
    visible: bool = True,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add a board text (silk or any layer) with an explicit size and position."""
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "add_text",
                "text": text,
                "x": float(x),
                "y": float(y),
                "layer": layer,
                "size_mm": float(size_mm),
                "thickness_mm": float(thickness_mm),
                "rotation_deg": rotation_deg,
                "justify": justify,
                "visible": bool(visible),
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def update_text(
    pcb_path: str | Path,
    uuid: str | None = None,
    text: str | None = None,
    x: float | None = None,
    y: float | None = None,
    new_text: str | None = None,
    new_x: float | None = None,
    new_y: float | None = None,
    new_layer: str | None = None,
    size_mm: float | None = None,
    thickness_mm: float | None = None,
    rotation_deg: float | None = None,
    visible: bool | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Update one board text, selected by uuid or by text/position.

    ``x``/``y`` match the current position; ``new_x``/``new_y`` set the new one.
    """
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "update_text",
                "uuid": uuid,
                "text": text,
                "x": x,
                "y": y,
                "new_text": new_text,
                "new_x": new_x,
                "new_y": new_y,
                "new_layer": new_layer,
                "size_mm": size_mm,
                "thickness_mm": thickness_mm,
                "rotation_deg": rotation_deg,
                "visible": visible,
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def delete_text(
    pcb_path: str | Path,
    uuid: str | None = None,
    text: str | None = None,
    x: float | None = None,
    y: float | None = None,
    layer: str | None = None,
    tolerance_mm: float = 0.05,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Delete board texts by uuid or by text/position.

    KiCad 10 does not persist ``SetVisible(False)`` on board texts, so deleting
    is the reliable way to remove one (a backup is written first by default).
    """
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "delete_text",
                "uuid": uuid,
                "text": text,
                "x": x,
                "y": y,
                "layer": layer,
                "tolerance_mm": float(tolerance_mm),
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def set_ref_visible(
    pcb_path: str | Path,
    ref: str,
    visible: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Show or hide a footprint's reference designator."""
    return pcb_batch(
        pcb_path,
        [{"kind": "set_ref_visible", "ref": ref, "visible": bool(visible)}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def place_fiducial(
    pcb_path: str | Path,
    x: float,
    y: float,
    side: str = "F",
    diameter_mm: float = 1.0,
    mask_margin_mm: float = 0.5,
    reference: str | None = None,
    show_reference: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Place a fiducial (copper dot + solder-mask opening) excluded from BOM/CPL."""
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "place_fiducial",
                "x": float(x),
                "y": float(y),
                "side": side,
                "diameter_mm": float(diameter_mm),
                "mask_margin_mm": float(mask_margin_mm),
                "reference": reference,
                "show_reference": bool(show_reference),
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def add_keepout_circle(
    pcb_path: str | Path,
    x: float,
    y: float,
    radius_mm: float,
    layers: list[str],
    segments: int = 48,
    tracks: bool = True,
    vias: bool = True,
    pads: bool = True,
    zone_fills: bool = True,
    footprints: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add a circular rule area (keepout) — useful around fiducials/antennas."""
    import math

    points = []
    count = max(12, int(segments))
    for index in range(count):
        angle = 2.0 * math.pi * index / count
        points.append(
            [
                float(x) + float(radius_mm) * math.cos(angle),
                float(y) + float(radius_mm) * math.sin(angle),
            ]
        )
    return add_keepout(
        pcb_path,
        layers,
        points,
        tracks=tracks,
        vias=vias,
        pads=pads,
        zone_fills=zone_fills,
        footprints=footprints,
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def set_zone_priority(
    pcb_path: str | Path,
    zone_index: int,
    priority: int,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    return pcb_batch(
        pcb_path,
        [{"kind": "set_zone_priority", "zone_index": int(zone_index), "priority": int(priority)}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def remove_islands(
    pcb_path: str | Path,
    net: str | None = None,
    mode: str = "always",
    min_area_mm2: float = 1.0,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "remove_islands",
                "net": net,
                "mode": mode,
                "min_area_mm2": min_area_mm2,
            }
        ],
        refill=True,
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def delete_zone(
    pcb_path: str | Path,
    zone_index: int,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    return pcb_batch(
        pcb_path,
        [{"kind": "delete_zone", "zone_index": int(zone_index)}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def _board_query(pcb_path: str | Path, params: dict) -> dict:
    pcb = _require_pcb(pcb_path)
    result = _run_on_pcb(
        _BOARD_QUERY_SCRIPT, pcb, params, _DEFAULT_TIMEOUT, write_back=False
    )
    if not result.get("ok"):
        raise RuntimeError(
            "board query failed: {}".format(result.get("result") or result.get("stderr"))
        )
    return result["result"]


def board_footprint_info(pcb_path: str | Path, ref: str) -> dict:
    """Read one board footprint: pads, nets, attributes, fields, models and bbox.

    ``models`` entries carry the raw ``filename`` plus an ``expanded`` path with
    ``${KIPRJMOD}`` and ``${KICAD*_3DMODEL_DIR}`` resolved, and ``exists``.
    """
    data = _board_query(pcb_path, {"kind": "footprint", "ref": ref})
    project_dir = paths.normalize_path(pcb_path).parent
    from . import mechanical

    for model in data.get("models", []):
        expanded = mechanical._expand_model(model.get("filename") or "", project_dir)
        model["expanded"] = expanded
        model["exists"] = bool(expanded and Path(expanded).is_file())
    return data


def pad_info(pcb_path: str | Path, ref: str) -> dict:
    """Read the pads of one board footprint (number, net, type, size, drill)."""
    return _board_query(pcb_path, {"kind": "pads", "ref": ref})


def list_tracks(
    pcb_path: str | Path,
    net: str | None = None,
    layer: str | None = None,
    bbox: list[float] | None = None,
) -> dict:
    """List board tracks and vias, optionally filtered by net, layer or bbox.

    ``bbox`` is ``[min_x, min_y, max_x, max_y]`` in mm.
    """
    return _board_query(
        pcb_path, {"kind": "tracks", "net": net, "layer": layer, "bbox": bbox}
    )


def footprint_bbox(pcb_path: str | Path, ref: str) -> dict:
    """Read a footprint position, orientation, layer and bounding box."""
    return _board_query(pcb_path, {"kind": "bbox", "ref": ref})


def add_tracks(pcb_path: str | Path, points: list, layer: str, width: float, net: str,
               backup: bool = True) -> dict:
    """Add track segments along a polyline. points=[[x,y],...] in mm, layer like 'F.Cu'/'B.Cu', width in mm, net by name. Saves in place (timestamped .bak first by default)."""
    pcb = _require_pcb(pcb_path)
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("points must be a polyline with at least 2 [x, y] pairs (mm)")
    for pt in points:
        if not (isinstance(pt, (list, tuple)) and len(pt) == 2):
            raise ValueError(f"bad point: {pt!r} (expected [x, y] in mm)")
    bak = _backup(pcb) if backup else None
    result = _run_on_pcb(_ADD_TRACKS_SCRIPT, pcb, {
        "points": [[float(pt[0]), float(pt[1])] for pt in points],
        "layer": layer, "width": float(width), "net": net,
    }, timeout=_DEFAULT_TIMEOUT, write_back=True)
    result["backup"] = bak
    return result


def add_via(pcb_path: str | Path, x: float, y: float, net: str, diameter: float = 0.6,
            drill: float = 0.3, backup: bool = True) -> dict:
    """Add a through via at (x, y) mm with the given net. Saves in place (timestamped .bak first by default)."""
    pcb = _require_pcb(pcb_path)
    bak = _backup(pcb) if backup else None
    result = _run_on_pcb(_ADD_VIA_SCRIPT, pcb, {
        "x": float(x), "y": float(y), "net": net,
        "diameter": float(diameter), "drill": float(drill),
    }, timeout=_DEFAULT_TIMEOUT, write_back=True)
    result["backup"] = bak
    return result


def refill_zones(pcb_path: str | Path, backup: bool = True) -> dict:
    """Re-fill all copper zones (ZONE_FILLER) and save. Run after any routing change before DRC/exports. Saves in place (timestamped .bak first by default)."""
    pcb = _require_pcb(pcb_path)
    bak = _backup(pcb) if backup else None
    result = _run_on_pcb(_REFILL_SCRIPT, pcb, {}, timeout=_DEFAULT_TIMEOUT, write_back=True)
    result["backup"] = bak
    return result


def find_isolated_islands(pcb_path: str | Path, net: str = "GND") -> dict:
    """Analyze zone fill connectivity of a net: groups fill islands together with same-net pads/vias/tracks they touch and reports groups isolated from the main plane. Read-only. Zone fills must be current (run refill_zones first if stale)."""
    pcb = _require_pcb(pcb_path)
    return _run_on_pcb(_ISLANDS_SCRIPT, pcb, {"net": net}, timeout=600.0, write_back=False)


def find_duplicate_tracks(pcb_path: str | Path, net: str | None = None,
                          max_gap_mm: float = 1.0, min_overlap_mm: float = 2.0) -> dict:
    """Detect duplicate and redundant track geometry: exact duplicate segments,
    duplicate vias, collinear overlapping segments, parallel same-net pairs
    (gap <= max_gap_mm and projected overlap >= min_overlap_mm), zero-length
    segments and dangling track ends (KiCad connectivity). Read-only; run
    refill_zones first so zone fills are current."""
    pcb = _require_pcb(pcb_path)
    if max_gap_mm <= 0:
        raise ValueError("max_gap_mm must be > 0")
    if min_overlap_mm < 0:
        raise ValueError("min_overlap_mm must be >= 0")
    return _run_on_pcb(_DUPLICATE_TRACKS_SCRIPT, pcb, {
        "net": net, "max_gap_mm": float(max_gap_mm), "min_overlap_mm": float(min_overlap_mm),
    }, timeout=600.0, write_back=False)


def delete_tracks(pcb_path: str | Path, uuids: list[str], backup: bool = True) -> dict:
    """Delete track and via items by UUID. Saves in place (timestamped .bak first by default)."""
    pcb = _require_pcb(pcb_path)
    if not isinstance(uuids, list) or not uuids:
        raise ValueError("uuids must be a non-empty list of UUID strings")
    for u in uuids:
        if not isinstance(u, str) or not u.strip():
            raise ValueError(f"bad uuid: {u!r}")
    bak = _backup(pcb) if backup else None
    result = _run_on_pcb(_DELETE_TRACKS_SCRIPT, pcb, {"uuids": [u.strip() for u in uuids]},
                         timeout=_DEFAULT_TIMEOUT, write_back=True)
    result["backup"] = bak
    return result


def trim_track(
    pcb_path: str | Path,
    uuid: str,
    from_mm: list[float],
    to_mm: list[float],
    keep_mm: list[float] | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Move one endpoint of a track to ``to_mm``.

    By default the endpoint nearest ``from_mm`` is moved and the other end is
    kept.  Pass ``keep_mm`` to name the endpoint that must stay fixed; the
    other endpoint is moved to ``to_mm``.  This avoids accidentally keeping the
    wrong end when both ends are close to the requested coordinates.
    """
    if not (isinstance(from_mm, (list, tuple)) and len(from_mm) == 2):
        raise ValueError("from_mm must be [x, y] in mm")
    if not (isinstance(to_mm, (list, tuple)) and len(to_mm) == 2):
        raise ValueError("to_mm must be [x, y] in mm")
    operation = {
        "kind": "trim_track",
        "uuid": str(uuid),
        "from_mm": [float(from_mm[0]), float(from_mm[1])],
        "to_mm": [float(to_mm[0]), float(to_mm[1])],
    }
    if keep_mm is not None:
        if not (isinstance(keep_mm, (list, tuple)) and len(keep_mm) == 2):
            raise ValueError("keep_mm must be [x, y] in mm")
        operation["keep_mm"] = [float(keep_mm[0]), float(keep_mm[1])]
    batch = pcb_batch(
        pcb_path,
        [operation],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )
    if batch.get("ok"):
        operations = (batch.get("result") or {}).get("operations") or []
        if operations and operations[0].get("result"):
            operation_result = operations[0]["result"]
            batch["result"].update(operation_result)
            batch.update(operation_result)
    return batch


def set_track(
    pcb_path: str | Path,
    uuid: str,
    start_mm: list[float],
    end_mm: list[float],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set both endpoints of a track explicitly (safer than trim_track)."""
    if not (isinstance(start_mm, (list, tuple)) and len(start_mm) == 2):
        raise ValueError("start_mm must be [x, y] in mm")
    if not (isinstance(end_mm, (list, tuple)) and len(end_mm) == 2):
        raise ValueError("end_mm must be [x, y] in mm")
    return pcb_batch(
        pcb_path,
        [
            {
                "kind": "set_track",
                "uuid": str(uuid),
                "start_mm": [float(start_mm[0]), float(start_mm[1])],
                "end_mm": [float(end_mm[0]), float(end_mm[1])],
            }
        ],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


def prune_dangling(pcb_path: str | Path, backup: bool = True, protect_pads: bool = True,
                   max_iterations: int = 200) -> dict:
    """Remove track segments whose endpoint is dangling (KiCad connectivity), one at a time, until none remain. With protect_pads (default) tracks connected to a pad are skipped so a pad's only connection is never removed. Saves in place (timestamped .bak first by default)."""
    pcb = _require_pcb(pcb_path)
    if max_iterations < 1:
        raise ValueError("max_iterations must be >= 1")
    bak = _backup(pcb) if backup else None
    removed = []
    iterations = 0
    while iterations < max_iterations:
        iterations += 1
        res = _run_on_pcb(_PRUNE_ONE_SCRIPT, pcb, {"protect_pads": bool(protect_pads)},
                          timeout=_DEFAULT_TIMEOUT, write_back=True)
        if not res.get("ok"):
            return {
                "ok": False, "result": res.get("result") or res,
                "backup": bak, "iterations": iterations, "removed": removed,
            }
        uid = (res.get("result") or {}).get("uuid")
        if not uid:
            break
        removed.append(uid)
    return {
        "ok": True,
        "result": {"pruned_count": len(removed), "removed": removed,
                   "iterations": iterations, "protect_pads": bool(protect_pads)},
        "backup": bak,
    }


def edit_begin(pcb_path: str | Path) -> dict:
    """Copy a PCB to a fast local staging file for editing (useful for slow/network paths). Edit the staging copy, then commit it with edit_commit.

    The sibling ``.kicad_pro`` is copied alongside the staged PCB so DRC and
    zone refill use the project netclasses/design rules instead of built-in
    defaults.  This is the same staging helper used by ``pcb_batch``.
    """
    pcb = _require_pcb(pcb_path)
    staging = paths.stage_local(pcb)
    sidecar = staging.with_suffix(staging.suffix + ".src.json")
    sidecar.write_text(json.dumps({"source": str(pcb)}), encoding="utf-8")
    return {"source": str(pcb), "staging": str(staging)}


def edit_commit(
    staging_path: str | Path,
    target_path: str | Path | None = None,
    backup: bool = True,
    expected_revision: str | None = None,
) -> dict:
    """Atomically copy an edited staging PCB over its source (edit_begin) or target."""
    staging = paths.normalize_path(staging_path)
    if not staging.is_file():
        raise FileNotFoundError(f"staging pcb not found: {staging}")
    sidecar = staging.with_suffix(staging.suffix + ".src.json")
    if target_path is None:
        if not sidecar.is_file():
            raise ValueError("target_path not given and no edit_begin sidecar found; pass target_path")
        target = paths.normalize_path(json.loads(sidecar.read_text(encoding="utf-8"))["source"])
    else:
        target = paths.normalize_path(target_path)
    if not target.is_file():
        raise FileNotFoundError(f"target pcb not found: {target}")
    commit = paths.commit_staged(
        staging,
        target,
        backup=backup,
        expected_revision=expected_revision,
    )
    try:
        sidecar.unlink()
    except OSError:
        pass
    try:
        staging.with_suffix(".kicad_pro").unlink()
    except OSError:
        pass
    return {
        "committed": True,
        "target": str(target),
        "backup": commit.get("backup"),
        "revision": commit.get("revision"),
        "staging_removed": True,
    }
