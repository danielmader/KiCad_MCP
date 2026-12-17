"""Tests for the compact core MCP profile."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from kicad_mcp import (  # noqa: E402
    __version__,
    board_parser,
    core_server,
    legacy,
    paths,
    sch_parser,
)
from kicad_mcp.adapters.cache import RevisionCache  # noqa: E402
from kicad_mcp.services import manufacturing as manufacturing_service  # noqa: E402
from kicad_mcp.services import validation as validation_service  # noqa: E402
from paths import PCB, SCH  # noqa: E402


def test_core_system_info_and_registry():
    info = core_server.system_info()
    assert info["ok"] is True
    assert info["profile"] == "core"
    assert info["version"] == __version__
    assert info["tool_count"] == len(legacy.CORE_TOOLS)
    assert info["autorouter"]["jar_version"] == "2.6.0"
    assert "cache" in info

    provider = getattr(core_server.mcp, "_local_provider", None)
    components = getattr(provider, "_components", {}) or {}
    tools = [key for key in components if str(key).startswith("tool:")]
    templates = [key for key in components if str(key).startswith("template:")]
    prompts = [key for key in components if str(key).startswith("prompt:")]
    assert len(tools) == len(legacy.CORE_TOOLS)
    assert len(templates) == 8
    assert len(prompts) == 4


def test_core_board_describe_returns_float_positions():
    result = core_server.board_describe(
        str(PCB), include_footprints=True, footprint_limit=3
    )
    assert result["ok"] is True
    assert result["revision"]["sha256"]
    footprints = result["data"]["footprints"]
    assert footprints
    for footprint in footprints:
        assert all(isinstance(value, float) for value in footprint["position_mm"])


def test_core_project_describe():
    result = core_server.project_describe(str(PCB), str(SCH))
    assert result["ok"] is True
    assert result["data"]["pcb"]["revision"]["sha256"]
    assert result["data"]["schematic"]["revision"]["sha256"]
    assert result["data"]["schematic"]["stats"]["components"] > 0


def test_core_board_footprint_and_sch_component():
    ref = board_parser.read_board(PCB)["footprints"][0]["reference"]
    footprint = core_server.board_footprint(str(PCB), ref)
    assert footprint["ok"] is True
    assert footprint["data"]["reference"] == ref

    sch_ref = sch_parser.list_components(SCH)[0]["reference"]
    component = core_server.sch_component(str(SCH), sch_ref)
    assert component["ok"] is True
    assert component["data"]["reference"] == sch_ref
    assert component["data"]["pins"]


def test_core_sch_describe():
    result = core_server.sch_describe(str(SCH), include_components=False)
    assert result["ok"] is True
    assert result["data"]["stats"]["components"] > 0
    assert result["revision"]["sha256"]


def test_core_board_net_summary():
    net = board_parser.read_board(PCB)["nets"][0]
    result = core_server.board_net(str(PCB), net, track_limit=5)
    assert result["ok"] is True
    assert result["data"]["net"] == net
    assert len(result["data"]["tracks"]) <= 5


def test_core_board_tracks_pagination():
    net = board_parser.read_board(PCB)["nets"][0]
    result = core_server.board_tracks(str(PCB), net=net, limit=5, offset=0)
    assert result["ok"] is True
    assert len(result["data"]["tracks"]) <= 5
    assert result["data"]["page"]["limit"] == 5


def test_core_autoroute_compare(tmp_path):
    result_json = tmp_path / "run.result.json"
    result_json.write_text(
        json.dumps(
            {
                "final_state": "COMPLETED",
                "normalized_score": 1000,
                "optimizer_score": 700,
                "board_statistics": {
                    "connections": {"incomplete_count": 0},
                    "clearance_violations": {"total_count": 0},
                    "traces": {"total_count": 10, "total_length_mm": 100.0},
                    "vias": {"total_count": 2},
                    "layers": {"total_count": 2},
                    "nets": {"total_count": 5},
                },
            }
        ),
        encoding="utf-8",
    )
    compared = core_server.autoroute_compare([str(result_json)])
    assert compared["ok"] is True
    run = compared["runs"][0]
    assert run["final_state"] == "COMPLETED"
    assert run["incomplete_connections"] == 0
    assert run["clearance_violations"] == 0


def test_core_manufacturing_verify(tmp_path):
    output = tmp_path / "mfg"
    output.mkdir()
    artifact = output / "artifact.txt"
    artifact.write_text("ok", encoding="utf-8")
    manifest = {
        "files": [{"path": "artifact.txt", "sha256": paths.sha256_file(artifact)}],
        "checks": {},
    }
    (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    result = core_server.manufacturing_verify(str(PCB), str(output))
    assert result["ok"] is True
    assert result["manufacturing"]["missing"] == []
    assert result["manufacturing"]["mismatched"] == []


def test_core_autoroute_plan(tmp_path):
    result = core_server.autoroute_plan(str(PCB), passes=5, use_project_rules=True)
    assert result["ok"] is True
    assert result["settings"]["passes"] == 5
    assert result["dsn"].endswith(".dsn")
    assert str(PCB.with_suffix(".dsn")) in result["design_inputs"] or result[
        "design_inputs"
    ].startswith(result["dsn"])


def test_core_edit_dry_run():
    board = core_server.board_edit(
        str(PCB),
        [
            {
                "kind": "add_board_text",
                "text": "CORE_TEST",
                "x": 5.0,
                "y": 5.0,
                "layer": "F.SilkS",
            }
        ],
        dry_run=True,
    )
    assert board["ok"] is True
    assert board["dry_run"] is True

    schematic = core_server.sch_edit(
        str(SCH),
        [{"kind": "add_label", "text": "CORE_TEST", "x": 10.0, "y": 10.0}],
        dry_run=True,
    )
    assert schematic["operations"] == 1


def test_core_project_diff_self():
    result = core_server.project_diff(str(PCB), str(PCB))
    assert result["ok"] is True
    assert result["board"]["footprints"]["added"] == []
    assert result["board"]["footprints"]["removed"] == []
    assert result["board"]["footprints"]["changed"] == []


def test_core_power_analyze():
    net = board_parser.read_board(PCB)["nets"][0]
    result = core_server.power_analyze(
        str(PCB),
        [{"net": net, "current_a": 0.1, "copper_oz": 1.0}],
    )
    assert "results" in result
    assert result["results"]
    assert result["results"][0]["status"] in ("PASS", "FAIL", "UNKNOWN")
    assert "assumptions" in result
    assert result["zone_analysis_included"] is True
    assert "effective_width_mm" in result["results"][0]


def test_core_stackup_analyze():
    result = core_server.stackup_analyze(str(PCB))
    assert result["stackup_source"] in ("board", "synthesized")
    assert result["layers"]
    assert result["assumptions"]["field_solver"] is False
    for layer in result["layers"]:
        assert "impedance_table" in layer


def test_core_thermal_via_analyze():
    ref = board_parser.read_board(PCB)["footprints"][0]["reference"]
    result = core_server.thermal_via_analyze(str(PCB), ref)
    assert result["reference"] == ref
    assert "via_count" in result
    assert result["status"] in ("PASS", "FAIL", "UNKNOWN")


def test_core_library_sync():
    result = core_server.library_sync(str(PCB))
    assert result["checked"] > 0
    assert "difference_counts" in result
    assert "out_of_sync_refs" in result


def test_revision_cache_roundtrip(tmp_path):
    cache = RevisionCache(tmp_path)
    calls = {"count": 0}

    def compute():
        calls["count"] += 1
        return {"value": 42}

    first = cache.get("test", "rev-1", {"a": 1}, compute)
    second = cache.get("test", "rev-1", {"a": 1}, compute)
    assert first["cached"] is False
    assert second["cached"] is True
    assert calls["count"] == 1
    assert second["data"]["value"] == 42
    assert cache.stats()["entries"] == 1


def test_core_parts_bom_validate(tmp_path):
    bom = tmp_path / "bom.csv"
    bom.write_text(
        "Designator,Footprint,Quantity,Value,MPN\n"
        "R1,R_0402,1,10k,RC0402FR-0710KL\n",
        encoding="utf-8",
    )
    result = core_server.parts_bom(action="validate", path=str(bom))
    assert result["row_count"] == 1
    assert "missing_mpn_count" in result


def test_core_manufacturing_release(monkeypatch, tmp_path):
    monkeypatch.setattr(
        manufacturing_service,
        "build",
        lambda *args, **kwargs: {
            "ok": True,
            "output_dir": str(tmp_path),
            "manifest_path": str(tmp_path / "manifest.json"),
        },
    )
    monkeypatch.setattr(
        manufacturing_service,
        "verify",
        lambda *args, **kwargs: {"ok": True},
    )
    result = core_server.manufacturing_release(str(PCB), confirm=True)
    assert result["ok"] is True
    assert result["build"]["ok"] is True
    assert result["verify"]["ok"] is True


def test_core_review_report(monkeypatch, tmp_path):
    monkeypatch.setattr(
        validation_service,
        "board_validate",
        lambda *args, **kwargs: {
            "ok": True,
            "summary": {
                "drc": {"error": 0, "warning": 0},
                "drc_unconnected": 0,
                "mechanical": {},
                "silk": {},
                "gnd_isolated_groups": 0,
                "copper_slivers": 0,
            },
        },
    )
    monkeypatch.setattr(
        validation_service,
        "sch_validate",
        lambda *args, **kwargs: {
            "ok": True,
            "summary": {
                "erc": {"error": 0, "warning": 0},
                "unconnected_count": 0,
            },
        },
    )
    result = core_server.review_run(str(PCB), report_dir=str(tmp_path))
    assert result["status"] == "PASS"
    assert Path(result["report"]["json"]).is_file()
    assert Path(result["report"]["markdown"]).is_file()
