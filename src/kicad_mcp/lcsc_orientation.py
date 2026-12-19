"""LCSC/EasyEDA footprint orientation lookup and geometry fit.

JLCPCB's assembly preview and SMT rotation baseline follow the LCSC/EasyEDA
PCB footprint orientation, which can differ from the KiCad footprint of the
same package name (for example SOT-23-6 ``-BL`` vs ``-TL`` variants, QFN
pin-1 variants, or a different vendor library for the same package).
This module fetches the EasyEDA footprint SVG metadata and fits its pad
centres against the PCB footprint pads using a rotation/scale search, so an
assembler can independently verify a CPL rotation before ordering.
"""

from __future__ import annotations

import math
import re

import requests

EASYEDA_SVGS_URL = "https://easyeda.com/api/products/{code}/svgs?version=6.4.19.5"
_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://jlcpcb.com/",
    "Origin": "https://jlcpcb.com",
}
_CACHE: dict[str, dict] = {}


def clear_cache() -> None:
    _CACHE.clear()


def _parse_footprint_pads(svg: str) -> list[dict]:
    pads: list[dict] = []
    for match in re.finditer(r'<g\b[^>]*c_partid="part_pad"[^>]*>', svg):
        tag = match.group(0)
        origin = re.search(r'c_origin="([\-0-9.]+),([\-0-9.]+)"', tag)
        number = re.search(r'number="([^"]*)"', tag)
        layer = re.search(r'layerid="([^"]*)"', tag)
        if not origin or not number:
            continue
        pads.append(
            {
                "number": number.group(1),
                "x": float(origin.group(1)),
                "y": float(origin.group(2)),
                "layer": layer.group(1) if layer else "",
            }
        )
    top = [pad for pad in pads if pad["layer"] == "1"]
    return top if top else pads


def fetch_easyeda_footprint(code: str, timeout: float = 20.0) -> dict:
    """Return ``{ok, code, pads, reason}`` for an LCSC code (cached)."""
    key = str(code or "").strip().upper()
    if not key:
        return {"ok": False, "code": key, "pads": [], "reason": "empty LCSC code"}
    if key in _CACHE:
        return _CACHE[key]
    try:
        response = requests.get(
            EASYEDA_SVGS_URL.format(code=key),
            headers=_HTTP_HEADERS,
            timeout=float(timeout),
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - report network/API failures
        return {
            "ok": False,
            "code": key,
            "pads": [],
            "reason": f"EasyEDA request failed: {exc}",
        }
    if not payload.get("success"):
        return {
            "ok": False,
            "code": key,
            "pads": [],
            "reason": str(payload.get("message") or "EasyEDA component not found"),
        }
    candidates = [
        item
        for item in (payload.get("result") or [])
        if item.get("docType") == 4 and item.get("svg") and "part_pad" in item["svg"]
    ]
    if not candidates:
        return {
            "ok": False,
            "code": key,
            "pads": [],
            "reason": "EasyEDA footprint SVG not available",
        }
    item = max(candidates, key=lambda value: value.get("updateTime", 0))
    pads = _parse_footprint_pads(item["svg"])
    if len(pads) < 2:
        return {
            "ok": False,
            "code": key,
            "pads": pads,
            "reason": "EasyEDA footprint has fewer than two pads",
        }
    result = {
        "ok": True,
        "code": key,
        "pads": pads,
        "package": _package_name(item["svg"]),
        "reason": None,
    }
    _CACHE[key] = result
    return result


def _package_name(svg: str) -> str | None:
    match = re.search(r"package`([^`]+)`", svg)
    return match.group(1) if match else None


def _center(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not points:
        return []
    cx = sum(point[0] for point in points) / len(points)
    cy = sum(point[1] for point in points) / len(points)
    return [(point[0] - cx, point[1] - cy) for point in points]


def _rotate_ccw(x: float, y: float, degrees: float) -> tuple[float, float]:
    # Screen/Y-down frame: positive rotation is counter-clockwise visually.
    rad = math.radians(degrees)
    c, s = math.cos(rad), math.sin(rad)
    return x * c + y * s, -x * s + y * c


def fit_rotation_to_board(
    easy_pads: list[dict],
    board_pads: list[dict],
    by_number: bool = False,
    max_rms_mm: float = 0.30,
    ambiguity_band_mm: float = 0.05,
    step_deg: int = 1,
) -> dict:
    """Fit a CPL rotation (CCW degrees) mapping EasyEDA pads to PCB preview pads.

    With ``by_number=True`` pads are matched by number, which breaks geometric
    symmetry on QFN/LGA/SOT footprints; otherwise they are compared as an
    unordered point cloud (needed for two-pad LEDs whose EasyEDA and KiCad pin
    numbers use opposite anode/cathode conventions).  Scale is fixed by the
    total centred radius, so it does not depend on pad ordering.
    """
    if len(easy_pads) < 2 or len(board_pads) != len(easy_pads):
        return {
            "ok": False,
            "reason": "pad_count_mismatch",
            "easy_pad_count": len(easy_pads),
            "board_pad_count": len(board_pads),
        }
    if by_number:
        easy_by = {str(p["number"]): p for p in easy_pads}
        board_by = {str(p["number"]): p for p in board_pads}
        if set(easy_by) != set(board_by) or len(easy_by) != len(easy_pads):
            return {"ok": False, "reason": "pad_number_mismatch"}
        ordered_numbers = sorted(easy_by)
        easy_points = [(float(easy_by[n]["x"]), float(easy_by[n]["y"])) for n in ordered_numbers]
        board_points = [(float(board_by[n]["x"]), float(board_by[n]["y"])) for n in ordered_numbers]
        easy = _center(easy_points)
        board = _center(board_points)
    else:
        easy = _center([(float(p["x"]), float(p["y"])) for p in easy_pads])
        board = _center([(float(p["x"]), float(p["y"])) for p in board_pads])
    easy_norm2 = sum(x * x + y * y for x, y in easy)
    board_norm2 = sum(x * x + y * y for x, y in board)
    if easy_norm2 <= 1e-12 or board_norm2 <= 1e-12:
        return {"ok": False, "reason": "degenerate_pads"}
    scale = math.sqrt(board_norm2 / easy_norm2)
    scores: dict[int, tuple[float, float]] = {}
    for angle in range(0, 360, max(1, int(step_deg))):
        rotated = [_rotate_ccw(x, y, angle) for x, y in easy]
        squared = 0.0
        if by_number:
            for (rx, ry), (bx, by) in zip(rotated, board):
                squared += (scale * rx - bx) ** 2 + (scale * ry - by) ** 2
        else:
            for rx, ry in rotated:
                px, py = scale * rx, scale * ry
                nearest = min(
                    (px - bx) ** 2 + (py - by) ** 2
                    for bx, by in board
                )
                squared += nearest
        rms = math.sqrt(squared / len(rotated))
        scores[angle] = (rms, scale)
    if not scores:
        return {"ok": False, "reason": "no_rotation_fit"}
    best_angle = min(scores, key=lambda angle: scores[angle][0])
    best_rms, best_scale = scores[best_angle]
    if best_rms > float(max_rms_mm):
        return {
            "ok": False,
            "reason": "geometry_mismatch",
            "best_angle": best_angle,
            "rms_mm": round(best_rms, 4),
            "max_rms_mm": float(max_rms_mm),
        }
    threshold = min(float(max_rms_mm), best_rms + float(ambiguity_band_mm))
    good = sorted(angle for angle, (rms, _) in scores.items() if rms <= threshold)
    # Cluster circularly adjacent angles and keep the best angle per cluster.
    clusters: list[list[int]] = []
    for angle in good:
        if clusters and angle - clusters[-1][-1] <= max(2, step_deg * 2):
            clusters[-1].append(angle)
        else:
            clusters.append([angle])
    if len(clusters) > 1 and 360 - clusters[-1][-1] + clusters[0][0] <= max(2, step_deg * 2):
        clusters[0] = clusters.pop() + clusters[0]
    candidates = []
    for cluster in clusters:
        representative = min(cluster, key=lambda angle: scores[angle % 360][0])
        candidates.append(
            {
                "angle": representative % 360,
                "rms_mm": round(scores[representative % 360][0], 4),
            }
        )
    candidates.sort(key=lambda item: item["rms_mm"])
    return {
        "ok": True,
        "best_angle": candidates[0]["angle"],
        "rms_mm": round(best_rms, 4),
        "scale": round(best_scale, 6),
        "candidates": candidates,
        "unique": len(candidates) == 1,
    }
