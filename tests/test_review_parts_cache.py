"""Regression tests for the 0.10.1 review/parts/cache improvements."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from kicad_mcp import bom, kicad_cli  # noqa: E402
from kicad_mcp.adapters.cache import RevisionCache  # noqa: E402
from kicad_mcp.services import parts, review, validation  # noqa: E402


def test_expand_designator_ranges():
    assert (
        bom._expand_designators("C27-C30,R1,R5-R7")
        == "C27,C28,C29,C30,R1,R5,R6,R7"
    )
    # Different prefixes must not be merged into one range.
    assert bom._expand_designators("C1-R2") == "C1-R2"


def test_check_items_classifies_layer_net_and_length():
    violation = {
        "items": [
            {
                "description": "Track length 1.23 mm [SIG] on In1.Cu",
                "pos": {"x": 12.5, "y": 3.0},
                "uuid": "abc",
            }
        ]
    }
    item = kicad_cli._check_items(violation)[0]
    assert item["kind"] == "track"
    assert item["net"] == "SIG"
    assert item["layer"] == "In1.Cu"
    assert item["length_mm"] == 1.23
    assert item["pos_mm"] == [12.5, 3.0]


def test_edge_clearance_splits_connectors_from_real_overhangs():
    violations = [
        {"kind": "pad", "ref": "J1"},
        {"kind": "pad", "ref": "SW3"},
        {"kind": "pad", "ref": "U1"},
        {"kind": "track", "net": "GND"},
    ]
    footprints = [
        {"ref": "J1", "value": "USB_C"},
        {"ref": "SW3", "value": "SW_Push"},
        {"ref": "U1", "value": "ESP32"},
    ]
    split = validation._classify_edge_clearance(violations, footprints)
    assert [row["ref"] for row in split["intended"]] == ["J1", "SW3"]
    assert len(split["unintended"]) == 2
    assert split["intended_refs"] == ["J1", "SW3"]

    ignored = validation._classify_edge_clearance(
        violations, footprints, ignore_refs=["U1"]
    )
    assert "U1" in ignored["intended_refs"]


def test_review_conditions_explain_conditional_status():
    board = {
        "summary": {
            "drc": {"error": 0, "warning": 2},
            "gnd_isolated_groups": 0,
            "copper_slivers": 0,
            "keepout_violations": 0,
            "unconnected_zone_pairs": 0,
        },
        "drc": {
            "violations": [
                {"severity": "warning", "type": "silk_overlap"},
                {"severity": "warning", "type": "silk_overlap"},
            ]
        },
        "unconnected": {"counts": {"pads": 0, "tracks": 0, "vias": 0}},
    }
    conditions = review._conditions(board, None, None)
    assert conditions == [
        {
            "kind": "drc_warning",
            "count": 2,
            "types": {"silk_overlap": 2},
        }
    ]


def test_revision_cache_does_not_store_transient_failure(tmp_path: Path):
    cache = RevisionCache(tmp_path)
    calls: list[int] = []

    def compute() -> dict:
        calls.append(1)
        return {"report_failed": True}

    cache_if = lambda data: bool(data.get("counts"))  # noqa: E731
    cache.get("drc", "rev", {}, compute, cache_if=cache_if)
    cache.get("drc", "rev", {}, compute, cache_if=cache_if)
    assert len(calls) == 2
    assert list(tmp_path.glob("*.json")) == []


def test_revision_cache_stores_success(tmp_path: Path):
    cache = RevisionCache(tmp_path)
    calls: list[int] = []

    def compute() -> dict:
        calls.append(1)
        return {"counts": {"error": 0}}

    cache_if = lambda data: bool(data.get("counts"))  # noqa: E731
    first = cache.get("drc", "rev", {}, compute, cache_if=cache_if)
    second = cache.get("drc", "rev", {}, compute, cache_if=cache_if)
    assert first["cached"] is False
    assert second["cached"] is True
    assert len(calls) == 1


def test_parts_exact_lcsc_code(monkeypatch):
    monkeypatch.setattr(
        parts.lcsc,
        "product",
        lambda session, code: {"code": code, "mpn": "TPD4E05U06"},
    )
    result = parts.search(code="C138714")
    assert result["status"] == "ok"
    assert result["items"][0]["code"] == "C138714"


def test_parts_empty_result_is_not_backend_error(monkeypatch):
    monkeypatch.setattr(
        parts.lcsc,
        "search",
        lambda session, query, limit: {"items": [], "query": query},
    )
    result = parts.search("TPD4E05U06", site="lcsc", retries=0)
    assert result["status"] == "no_results"
    assert result["items"] == []


def test_parts_backend_failure_is_reported(monkeypatch):
    def boom(session, query, limit):
        raise RuntimeError("backend down")

    monkeypatch.setattr(parts.lcsc, "search", boom)
    result = parts.search("TPD4E05U06", site="lcsc", retries=0)
    assert result["status"] == "error"
    assert "backend down" in result["error"]
