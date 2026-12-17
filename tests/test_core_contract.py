"""Contract tests for the core profile response schemas."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from kicad_mcp import board_parser, core_server, legacy, sch_parser  # noqa: E402
from paths import PCB, SCH  # noqa: E402


def test_system_contract():
    info = core_server.system_info()
    for key in (
        "ok",
        "profile",
        "version",
        "tool_count",
        "kicad_cli",
        "autorouter",
        "cache",
        "metrics",
    ):
        assert key in info
    assert info["profile"] == "core"
    assert info["tool_count"] == len(legacy.CORE_TOOLS)

    caps = core_server.system_capabilities()
    assert len(caps["tools"]) == len(legacy.CORE_TOOLS)
    assert len(caps["resources"]) == 8
    assert len(caps["prompts"]) == 4


def test_board_describe_contract():
    result = core_server.board_describe(
        str(PCB), include_footprints=True, footprint_limit=2
    )
    assert set(result) >= {"ok", "revision", "data"}
    data = result["data"]
    for key in (
        "board_size",
        "board_thickness_mm",
        "stackup",
        "layers",
        "copper_layers",
        "net_count",
        "nets",
        "netclasses",
        "stats",
        "footprint_count",
        "unconnected_pad_count",
    ):
        assert key in data
    assert len(data["footprints"]) <= 2
    for footprint in data["footprints"]:
        assert all(isinstance(value, float) for value in footprint["position_mm"])
    assert set(data["unconnected"]) >= {
        "total",
        "mechanical_or_shield",
        "no_pad_number",
        "candidate_unrouted",
    }


def test_board_tracks_contract():
    net = board_parser.read_board(PCB)["nets"][0]
    result = core_server.board_tracks(str(PCB), net=net, limit=5, offset=0)
    assert result["ok"] is True
    data = result["data"]
    assert "tracks" in data and "vias" in data
    assert set(data["page"]) == {
        "offset",
        "limit",
        "track_total",
        "via_total",
        "has_more",
    }


def test_board_validate_contract():
    result = core_server.board_validate(str(PCB), str(SCH), include_items=False)
    assert set(result) >= {
        "ok",
        "summary",
        "drc",
        "mechanical",
        "silk",
        "gnd_islands",
        "copper_slivers",
        "keepout",
        "duplicate_tracks",
    }
    summary = result["summary"]
    for key in (
        "drc",
        "drc_unconnected",
        "mechanical",
        "silk",
        "gnd_isolated_groups",
        "gnd_island_count",
        "copper_slivers",
        "keepout_violations",
        "duplicate_tracks",
    ):
        assert key in summary


def test_schematic_contract():
    described = core_server.sch_describe(str(SCH), include_components=False)
    assert set(described) >= {"ok", "revision", "data"}
    assert "stats" in described["data"]
    ref = sch_parser.list_components(SCH)[0]["reference"]
    component = core_server.sch_component(str(SCH), ref)
    assert component["ok"] is True
    assert component["data"]["reference"] == ref
    assert "pins" in component["data"]


def test_power_and_diff_contract():
    net = board_parser.read_board(PCB)["nets"][0]
    power = core_server.power_analyze(
        str(PCB),
        [{"net": net, "current_a": 0.1, "copper_oz": 1.0}],
    )
    for key in ("ok", "results", "failed_nets", "unknown_nets", "assumptions"):
        assert key in power
    assert power["results"][0]["status"] in ("PASS", "FAIL", "UNKNOWN")

    diff = core_server.project_diff(str(PCB), str(PCB))
    assert diff["ok"] is True
    assert "board" in diff
    assert "schematic" in diff
