"""Constraint-aware geometry search for placement, vias and routes.

The helpers are read-only: they load a staging copy of the board and return
candidate positions/paths.  They intentionally use conservative bounding-box
and segment-distance checks; a candidate is a starting point for
``board_edit``, not a replacement for DRC.
"""

from __future__ import annotations

from pathlib import Path

from . import pcb_edit


def _payload(result: dict) -> dict:
    payload = result.get("result")
    return payload if isinstance(payload, dict) else result


_FREE_AREA_SCRIPT = r"""
import json, math, sys
import pcbnew

MM = 1e6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}

def layer_id(name):
    mapping = {
        "F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu,
        "In1.Cu": pcbnew.In1_Cu, "In2.Cu": pcbnew.In2_Cu,
        "In3.Cu": getattr(pcbnew, "In3_Cu", None),
        "In4.Cu": getattr(pcbnew, "In4_Cu", None),
    }
    if name in mapping and mapping[name] is not None:
        return mapping[name]
    return pcbnew.GetLayer(name)

def bbox_mm(item):
    bb = item.GetBoundingBox()
    return [bb.GetLeft() / MM, bb.GetTop() / MM, bb.GetRight() / MM, bb.GetBottom() / MM]

def rect_intersects(a, b, clearance):
    return not (
        a[2] + clearance < b[0] or a[0] - clearance > b[2] or
        a[3] + clearance < b[1] or a[1] - clearance > b[3]
    )

def rect_distance(a, b):
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)

def frange(start, stop, step):
    value = start
    while value <= stop + 1e-9:
        yield value
        value += step

try:
    board = pcbnew.LoadBoard(p["pcb"])
    layer = layer_id(p["layer"])
    width = float(p["width_mm"])
    height = float(p["height_mm"])
    clearance = float(p["clearance_mm"])
    edge_clear = p.get("edge_clearance_mm")
    if edge_clear is None:
        edge_clear = board.GetDesignSettings().m_CopperEdgeClearance / MM
    edge_clear = float(edge_clear)
    step = max(0.1, float(p.get("step_mm") or 0.5))
    limit = max(1, int(p.get("limit") or 20))

    edges = board.GetBoardEdgesBoundingBox()
    bx0, by0 = edges.GetLeft() / MM, edges.GetTop() / MM
    bx1, by1 = edges.GetRight() / MM, edges.GetBottom() / MM

    obstacles = []
    for fp in board.GetFootprints():
        if fp.GetLayer() == layer:
            obstacles.append({"kind": "footprint", "ref": fp.GetReference(), "bbox": bbox_mm(fp)})
        for pad in fp.Pads():
            if pad.IsOnLayer(layer):
                obstacles.append({"kind": "pad", "ref": fp.GetReference(),
                                  "pad": str(pad.GetNumber()), "bbox": bbox_mm(pad)})
    for item in board.GetTracks():
        if isinstance(item, pcbnew.PCB_VIA):
            if item.GetLayerSet().Contains(layer):
                obstacles.append({"kind": "via", "net": item.GetNetname(), "bbox": bbox_mm(item)})
        elif item.GetLayer() == layer:
            obstacles.append({"kind": "track", "net": item.GetNetname(), "bbox": bbox_mm(item)})
    for zone in board.Zones():
        if zone.GetIsRuleArea() and zone.IsOnLayer(layer):
            obstacles.append({"kind": "keepout", "bbox": bbox_mm(zone)})

    x_min = p.get("x_min")
    x_max = p.get("x_max")
    y_min = p.get("y_min")
    y_max = p.get("y_max")
    x0 = max(bx0 + edge_clear + width / 2.0, float(x_min) if x_min is not None else bx0)
    x1 = min(bx1 - edge_clear - width / 2.0, float(x_max) if x_max is not None else bx1)
    y0 = max(by0 + edge_clear + height / 2.0, float(y_min) if y_min is not None else by0)
    y1 = min(by1 - edge_clear - height / 2.0, float(y_max) if y_max is not None else by1)

    candidates = []
    for x in frange(x0, x1, step):
        for y in frange(y0, y1, step):
            rect = [x - width / 2.0, y - height / 2.0,
                    x + width / 2.0, y + height / 2.0]
            blocked = False
            for obstacle in obstacles:
                if rect_intersects(rect, obstacle["bbox"], clearance):
                    blocked = True
                    break
            if blocked:
                continue
            score = min((rect_distance(rect, o["bbox"]) for o in obstacles), default=999.0)
            candidates.append({
                "x": round(x, 4), "y": round(y, 4),
                "bbox": [round(v, 4) for v in rect],
                "score": round(score, 4),
            })
    candidates.sort(key=lambda item: item["score"], reverse=True)
    out = {
        "ok": True,
        "layer": p["layer"],
        "width_mm": width,
        "height_mm": height,
        "clearance_mm": clearance,
        "edge_clearance_mm": edge_clear,
        "board_bbox": [round(bx0, 4), round(by0, 4), round(bx1, 4), round(by1, 4)],
        "obstacle_count": len(obstacles),
        "candidate_count": len(candidates),
        "candidates": candidates[:limit],
    }
except Exception as exc:
    out = {"ok": False, "error": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""


_FIND_VIA_SCRIPT = r"""
import json, math, sys
import pcbnew

MM = 1e6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}

def layer_id(name):
    mapping = {
        "F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu,
        "In1.Cu": pcbnew.In1_Cu, "In2.Cu": pcbnew.In2_Cu,
        "In3.Cu": getattr(pcbnew, "In3_Cu", None),
        "In4.Cu": getattr(pcbnew, "In4_Cu", None),
    }
    if name in mapping and mapping[name] is not None:
        return mapping[name]
    return pcbnew.GetLayer(name)

def point_segment_distance(px, py, x1, y1, x2, y2):
    dx = x2 - x1
    dy = y2 - y1
    if dx == 0 and dy == 0:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))

def frange(start, stop, step):
    value = start
    while value <= stop + 1e-9:
        yield value
        value += step

try:
    board = pcbnew.LoadBoard(p["pcb"])
    net = str(p.get("net") or "")
    diameter = float(p.get("diameter_mm") or 0.6)
    drill = float(p.get("drill_mm") or 0.3)
    clearance = float(p.get("clearance_mm") or 0.2)
    hole_clearance = float(p.get("hole_clearance_mm") or 0.2)
    edge_clear = p.get("edge_clearance_mm")
    if edge_clear is None:
        edge_clear = board.GetDesignSettings().m_CopperEdgeClearance / MM
    edge_clear = float(edge_clear)
    step = max(0.1, float(p.get("step_mm") or 0.5))
    limit = max(1, int(p.get("limit") or 20))
    same_net_clear = float(p.get("same_net_clearance_mm") or 0.0)
    radius = diameter / 2.0
    drill_radius = drill / 2.0

    edges = board.GetBoardEdgesBoundingBox()
    bx0, by0 = edges.GetLeft() / MM, edges.GetTop() / MM
    bx1, by1 = edges.GetRight() / MM, edges.GetBottom() / MM
    x0 = max(bx0 + edge_clear + radius, float(p.get("x_min")) if p.get("x_min") is not None else bx0)
    x1 = min(bx1 - edge_clear - radius, float(p.get("x_max")) if p.get("x_max") is not None else bx1)
    y0 = max(by0 + edge_clear + radius, float(p.get("y_min")) if p.get("y_min") is not None else by0)
    y1 = min(by1 - edge_clear - radius, float(p.get("y_max")) if p.get("y_max") is not None else by1)

    tracks = []
    vias = []
    pads = []
    keepouts = []
    for item in board.GetTracks():
        if isinstance(item, pcbnew.PCB_VIA):
            pos = item.GetPosition()
            vias.append({
                "x": pos.x / MM, "y": pos.y / MM,
                "radius": item.GetFrontWidth() / 2.0 / MM,
                "drill_radius": item.GetDrillValue() / 2.0 / MM,
                "net": item.GetNetname(),
            })
        else:
            start = item.GetStart()
            end = item.GetEnd()
            tracks.append({
                "layer": item.GetLayer(),
                "x1": start.x / MM, "y1": start.y / MM,
                "x2": end.x / MM, "y2": end.y / MM,
                "width": item.GetWidth() / MM,
                "net": item.GetNetname(),
            })
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            bb = pad.GetBoundingBox()
            pads.append({
                "bbox": [bb.GetLeft() / MM, bb.GetTop() / MM,
                         bb.GetRight() / MM, bb.GetBottom() / MM],
                "net": pad.GetNetname(),
                "layers": [pcbnew.LayerName(l) for l in pad.GetLayerSet().Seq()],
            })
    for zone in board.Zones():
        if zone.GetIsRuleArea():
            bb = zone.GetBoundingBox()
            keepouts.append([bb.GetLeft() / MM, bb.GetTop() / MM,
                             bb.GetRight() / MM, bb.GetBottom() / MM])

    candidates = []
    for x in frange(x0, x1, step):
        for y in frange(y0, y1, step):
            blocked = False
            nearest = 999.0
            for track in tracks:
                if track["net"] == net:
                    continue
                distance = point_segment_distance(
                    x, y, track["x1"], track["y1"], track["x2"], track["y2"]
                )
                gap = distance - radius - track["width"] / 2.0
                nearest = min(nearest, gap)
                if gap < clearance:
                    blocked = True
                    break
            if blocked:
                continue
            for via in vias:
                if via["net"] == net:
                    if same_net_clear > 0:
                        gap = math.hypot(x - via["x"], y - via["y"]) - radius - via["radius"]
                        if gap < same_net_clear:
                            blocked = True
                            break
                    continue
                distance = math.hypot(x - via["x"], y - via["y"])
                gap = distance - radius - via["radius"]
                hole_gap = distance - drill_radius - via["drill_radius"]
                nearest = min(nearest, gap, hole_gap)
                if gap < clearance or hole_gap < hole_clearance:
                    blocked = True
                    break
            if blocked:
                continue
            for pad in pads:
                if pad["net"] == net:
                    if same_net_clear > 0:
                        bb = pad["bbox"]
                        dx = max(bb[0] - x, 0.0, x - bb[2])
                        dy = max(bb[1] - y, 0.0, y - bb[3])
                        if math.hypot(dx, dy) - radius < same_net_clear:
                            blocked = True
                            break
                    continue
                bb = pad["bbox"]
                if (x + radius + clearance > bb[0] and x - radius - clearance < bb[2]
                        and y + radius + clearance > bb[1] and y - radius - clearance < bb[3]):
                    blocked = True
                    break
            if blocked:
                continue
            for bb in keepouts:
                if (x + radius > bb[0] and x - radius < bb[2]
                        and y + radius > bb[1] and y - radius < bb[3]):
                    blocked = True
                    break
            if blocked:
                continue
            candidates.append({
                "x": round(x, 4), "y": round(y, 4),
                "score": round(nearest, 4),
            })
    near = p.get("near_mm")
    if near:
        nx, ny = float(near[0]), float(near[1])
        candidates.sort(key=lambda item: math.hypot(item["x"] - nx, item["y"] - ny))
    else:
        candidates.sort(key=lambda item: item["score"], reverse=True)
    out = {
        "ok": True,
        "net": net,
        "diameter_mm": diameter,
        "drill_mm": drill,
        "clearance_mm": clearance,
        "hole_clearance_mm": hole_clearance,
        "edge_clearance_mm": edge_clear,
        "board_bbox": [round(bx0, 4), round(by0, 4), round(bx1, 4), round(by1, 4)],
        "candidate_count": len(candidates),
        "candidates": candidates[:limit],
    }
except Exception as exc:
    out = {"ok": False, "error": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""


_FIND_ROUTE_SCRIPT = r"""
import heapq, json, math, sys
import pcbnew

MM = 1e6
p = json.load(open(sys.argv[1], encoding="utf-8"))
out = {}

def layer_id(name):
    mapping = {
        "F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu,
        "In1.Cu": pcbnew.In1_Cu, "In2.Cu": pcbnew.In2_Cu,
        "In3.Cu": getattr(pcbnew, "In3_Cu", None),
        "In4.Cu": getattr(pcbnew, "In4_Cu", None),
    }
    if name in mapping and mapping[name] is not None:
        return mapping[name]
    return pcbnew.GetLayer(name)

def point_segment_distance(px, py, x1, y1, x2, y2):
    dx = x2 - x1
    dy = y2 - y1
    if dx == 0 and dy == 0:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))

try:
    board = pcbnew.LoadBoard(p["pcb"])
    layer = layer_id(p["layer"])
    net = str(p.get("net") or "")
    width = float(p.get("width_mm") or 0.15)
    clearance = float(p.get("clearance_mm") or 0.2)
    grid = max(0.2, float(p.get("grid_mm") or 0.5))
    margin = max(1.0, float(p.get("margin_mm") or 5.0))
    start = [float(p["start_mm"][0]), float(p["start_mm"][1])]
    end = [float(p["end_mm"][0]), float(p["end_mm"][1])]
    edge_clear = p.get("edge_clearance_mm")
    if edge_clear is None:
        edge_clear = board.GetDesignSettings().m_CopperEdgeClearance / MM
    edge_clear = float(edge_clear)
    radius = width / 2.0

    edges = board.GetBoardEdgesBoundingBox()
    bx0, by0 = edges.GetLeft() / MM, edges.GetTop() / MM
    bx1, by1 = edges.GetRight() / MM, edges.GetBottom() / MM
    gx0 = max(bx0 + edge_clear + radius, min(start[0], end[0]) - margin)
    gx1 = min(bx1 - edge_clear - radius, max(start[0], end[0]) + margin)
    gy0 = max(by0 + edge_clear + radius, min(start[1], end[1]) - margin)
    gy1 = min(by1 - edge_clear - radius, max(start[1], end[1]) + margin)
    cols = int(math.floor((gx1 - gx0) / grid)) + 1
    rows = int(math.floor((gy1 - gy0) / grid)) + 1

    tracks = []
    vias = []
    pads = []
    keepouts = []
    for item in board.GetTracks():
        if isinstance(item, pcbnew.PCB_VIA):
            pos = item.GetPosition()
            vias.append({
                "x": pos.x / MM, "y": pos.y / MM,
                "radius": item.GetFrontWidth() / 2.0 / MM,
                "net": item.GetNetname(),
            })
        elif item.GetLayer() == layer:
            s = item.GetStart()
            e = item.GetEnd()
            tracks.append({
                "x1": s.x / MM, "y1": s.y / MM,
                "x2": e.x / MM, "y2": e.y / MM,
                "width": item.GetWidth() / MM,
                "net": item.GetNetname(),
            })
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if not pad.IsOnLayer(layer):
                continue
            bb = pad.GetBoundingBox()
            pads.append({
                "bbox": [bb.GetLeft() / MM, bb.GetTop() / MM,
                         bb.GetRight() / MM, bb.GetBottom() / MM],
                "net": pad.GetNetname(),
            })
    for zone in board.Zones():
        if zone.GetIsRuleArea():
            bb = zone.GetBoundingBox()
            keepouts.append([bb.GetLeft() / MM, bb.GetTop() / MM,
                             bb.GetRight() / MM, bb.GetBottom() / MM])

    def node_xy(c, r):
        return gx0 + c * grid, gy0 + r * grid

    def blocked(c, r):
        x, y = node_xy(c, r)
        for track in tracks:
            if track["net"] == net:
                continue
            distance = point_segment_distance(x, y, track["x1"], track["y1"],
                                              track["x2"], track["y2"])
            if distance < radius + track["width"] / 2.0 + clearance:
                return True
        for via in vias:
            if via["net"] == net:
                continue
            if math.hypot(x - via["x"], y - via["y"]) < radius + via["radius"] + clearance:
                return True
        for pad in pads:
            if pad["net"] == net:
                continue
            bb = pad["bbox"]
            if (x + radius + clearance > bb[0] and x - radius - clearance < bb[2]
                    and y + radius + clearance > bb[1] and y - radius - clearance < bb[3]):
                return True
        for bb in keepouts:
            if x + radius > bb[0] and x - radius < bb[2] and y + radius > bb[1] and y - radius < bb[3]:
                return True
        return False

    start_c = int(round((start[0] - gx0) / grid))
    start_r = int(round((start[1] - gy0) / grid))
    end_c = int(round((end[0] - gx0) / grid))
    end_r = int(round((end[1] - gy0) / grid))
    start_c = max(0, min(cols - 1, start_c))
    start_r = max(0, min(rows - 1, start_r))
    end_c = max(0, min(cols - 1, end_c))
    end_r = max(0, min(rows - 1, end_r))

    blocked_cache = {}
    def is_blocked(c, r):
        key = (c, r)
        if key not in blocked_cache:
            blocked_cache[key] = blocked(c, r)
        return blocked_cache[key]

    open_heap = [(0.0, start_c, start_r)]
    came_from = {}
    cost = {(start_c, start_r): 0.0}
    visited = 0
    found = False
    while open_heap:
        _, c, r = heapq.heappop(open_heap)
        if (c, r) == (end_c, end_r):
            found = True
            break
        visited += 1
        if visited > int(p.get("max_nodes") or 20000):
            break
        for dc, dr, step_cost in ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
                                  (1, 1, math.sqrt(2)), (1, -1, math.sqrt(2)),
                                  (-1, 1, math.sqrt(2)), (-1, -1, math.sqrt(2))):
            nc, nr = c + dc, r + dr
            if nc < 0 or nr < 0 or nc >= cols or nr >= rows:
                continue
            if is_blocked(nc, nr):
                continue
            new_cost = cost[(c, r)] + step_cost
            if new_cost >= cost.get((nc, nr), 1e18):
                continue
            cost[(nc, nr)] = new_cost
            came_from[(nc, nr)] = (c, r)
            h = math.hypot(nc - end_c, nr - end_r)
            heapq.heappush(open_heap, (new_cost + h, nc, nr))

    if not found:
        out = {"ok": False, "reason": "no_path", "visited": visited,
               "grid": [cols, rows], "blocked_nodes": sum(1 for v in blocked_cache.values() if v)}
    else:
        path = []
        node = (end_c, end_r)
        while True:
            path.append(node)
            if node == (start_c, start_r):
                break
            node = came_from[node]
        path.reverse()
        points = [list(node_xy(c, r)) for c, r in path]
        points[0] = start
        points[-1] = end
        simplified = [points[0]]
        for point in points[1:]:
            if len(simplified) >= 2:
                ax, ay = simplified[-2]
                bx, by = simplified[-1]
                cx, cy = point
                if abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) < 1e-6:
                    simplified[-1] = point
                    continue
            simplified.append(point)
        out = {"ok": True, "path": [[round(x, 4), round(y, 4)] for x, y in simplified],
               "visited": visited, "grid": [cols, rows],
               "blocked_nodes": sum(1 for v in blocked_cache.values() if v)}
except Exception as exc:
    out = {"ok": False, "error": "{}: {}".format(type(exc).__name__, exc)}
print(json.dumps(out))
"""


def find_free_area(
    pcb_path: str | Path,
    width_mm: float,
    height_mm: float,
    layer: str = "F.Cu",
    clearance_mm: float = 0.2,
    edge_clearance_mm: float | None = None,
    step_mm: float = 0.5,
    x_range: list[float] | None = None,
    y_range: list[float] | None = None,
    limit: int = 20,
) -> dict:
    """Find rectangular free areas on one layer."""
    pcb = pcb_edit._require_pcb(pcb_path)
    params = {
        "layer": layer,
        "width_mm": float(width_mm),
        "height_mm": float(height_mm),
        "clearance_mm": float(clearance_mm),
        "edge_clearance_mm": edge_clearance_mm,
        "step_mm": float(step_mm),
        "limit": int(limit),
    }
    if x_range:
        params["x_min"], params["x_max"] = float(x_range[0]), float(x_range[1])
    if y_range:
        params["y_min"], params["y_max"] = float(y_range[0]), float(y_range[1])
    return _payload(pcb_edit._run_on_pcb(
        _FREE_AREA_SCRIPT, pcb, params, timeout=600.0, write_back=False
    ))


def find_via(
    pcb_path: str | Path,
    net: str,
    x_range: list[float],
    y_range: list[float],
    diameter_mm: float = 0.6,
    drill_mm: float = 0.3,
    clearance_mm: float = 0.2,
    hole_clearance_mm: float = 0.2,
    edge_clearance_mm: float | None = None,
    step_mm: float = 0.5,
    near_mm: list[float] | None = None,
    limit: int = 20,
    same_net_clearance_mm: float = 0.0,
) -> dict:
    """Find legal through-via positions for a net inside a region.

    Rules applied on every copper layer: ``clearance_mm`` to other-net tracks and
    pads, ``hole_clearance_mm`` between drilled holes, ``edge_clearance_mm`` to
    the board edge and keepout areas honoured. Copper of the same net is ignored
    by default, which is why a candidate can sit on top of the net's own pad
    (via-in-pad) or next to its own via; raise ``same_net_clearance_mm`` to
    reject those too.
    """
    pcb = pcb_edit._require_pcb(pcb_path)
    params = {
        "net": net,
        "x_min": float(x_range[0]),
        "x_max": float(x_range[1]),
        "y_min": float(y_range[0]),
        "y_max": float(y_range[1]),
        "diameter_mm": float(diameter_mm),
        "drill_mm": float(drill_mm),
        "clearance_mm": float(clearance_mm),
        "hole_clearance_mm": float(hole_clearance_mm),
        "edge_clearance_mm": edge_clearance_mm,
        "step_mm": float(step_mm),
        "near_mm": near_mm,
        "limit": int(limit),
        "same_net_clearance_mm": float(same_net_clearance_mm),
    }
    return _payload(pcb_edit._run_on_pcb(
        _FIND_VIA_SCRIPT, pcb, params, timeout=600.0, write_back=False
    ))


def find_route(
    pcb_path: str | Path,
    net: str,
    layer: str,
    start_mm: list[float],
    end_mm: list[float],
    width_mm: float = 0.15,
    clearance_mm: float = 0.2,
    edge_clearance_mm: float | None = None,
    grid_mm: float = 0.5,
    margin_mm: float = 5.0,
    max_nodes: int = 20000,
) -> dict:
    """Find a legal single-layer track path between two points."""
    pcb = pcb_edit._require_pcb(pcb_path)
    params = {
        "net": net,
        "layer": layer,
        "start_mm": [float(start_mm[0]), float(start_mm[1])],
        "end_mm": [float(end_mm[0]), float(end_mm[1])],
        "width_mm": float(width_mm),
        "clearance_mm": float(clearance_mm),
        "edge_clearance_mm": edge_clearance_mm,
        "grid_mm": float(grid_mm),
        "margin_mm": float(margin_mm),
        "max_nodes": int(max_nodes),
    }
    return _payload(pcb_edit._run_on_pcb(
        _FIND_ROUTE_SCRIPT, pcb, params, timeout=600.0, write_back=False
    ))
