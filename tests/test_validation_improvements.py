"""Tests for validation project context, 3D model refs, parity summary,
DRC delta, and silkscreen batch edit helpers."""

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from kicad_mcp import board_parser, pcb_edit  # noqa: E402
from kicad_mcp.services import validation  # noqa: E402
from paths import PCB, SCH  # noqa: E402


def _copy_project(tmp_path: Path, include_project: bool = True, name: str = "board") -> tuple[Path, Path]:
    dst_pcb = tmp_path / f"{name}.kicad_pcb"
    dst_sch = tmp_path / f"{name}.kicad_sch"
    shutil.copy2(PCB, dst_pcb)
    shutil.copy2(SCH, dst_sch)
    if include_project:
        project = PCB.with_suffix(".kicad_pro")
        if project.is_file():
            shutil.copy2(project, dst_pcb.with_suffix(".kicad_pro"))
    return dst_pcb, dst_sch


def test_project_sidecar_missing_reports_warning(tmp_path):
    pcb, sch = _copy_project(tmp_path, include_project=False)
    result = validation.board_validate(pcb, sch, include_items=False)
    context = result["project_context"]
    assert context["kicad_pro_found"] is False
    assert context["ruleset_source"] == "kicad_defaults"
    assert any("project_rules_not_found" in item for item in result["summary"]["warnings"])
    assert result["summary"]["project_context"] == context


def test_project_path_applies_external_project_rules(tmp_path):
    pcb, sch = _copy_project(tmp_path, include_project=False)
    project = PCB.with_suffix(".kicad_pro")
    result = validation.board_validate(
        pcb,
        sch,
        include_items=False,
        project_path=project,
    )
    context = result["project_context"]
    assert context["kicad_pro_found"] is True
    assert context["ruleset_source"] == "project"
    assert context["kicad_pro"] == str(project.resolve())
    assert not any("project_rules_not_found" in item for item in result["summary"]["warnings"])


def test_missing_3d_model_refs_and_details(tmp_path):
    pcb, sch = _copy_project(tmp_path, include_project=True, name="models")
    text = pcb.read_text(encoding="utf-8")
    old = "${KIPRJMOD}/libs/3d_shapes/textool_40.wrl"
    assert old in text
    pcb.write_text(text.replace(old, "${KIPRJMOD}/libs/3d_shapes/missing_mcp_test.step", 1), encoding="utf-8")
    result = validation.board_validate(pcb, sch, include_items=False)
    summary = result["summary"]["mechanical"]
    assert summary["missing_3d_model_count"] >= 1
    assert summary["missing_3d_model_refs"]
    details = result["mechanical"]["missing_3d_models"]
    missing_one = [
        item for item in details if item["filename"].endswith("missing_mcp_test.step")
    ]
    assert missing_one and missing_one[0]["ref"] in summary["missing_3d_model_refs"]
    assert missing_one[0]["reason"] == "file_not_found"
    assert summary["footprints_without_model_refs"]
    assert "JP1" in summary["footprints_without_model_refs"]


def test_parity_summary_and_pad_classification():
    entries = [
        {
            "type": "net_conflict",
            "description": "회로도에 해당하는 패드를 찾을 수 없습니다",
            "items": [{"description": "패드 B11"}],
        },
        {
            "type": "net_conflict",
            "description": "Net conflict on net A",
            "items": [{"description": "pad 1 net A"}, {"description": "pad 2 net B"}],
        },
        {"type": "extra_footprint", "description": "Extra footprint", "items": []},
    ]
    counts = validation._classify_parity(entries)
    assert counts["pad_not_in_symbol"] == 1
    assert counts["net_conflict"] == 1
    assert counts["mechanical_or_pad_only"] == 1

    result = validation.board_validate(PCB, SCH, include_items=False)
    parity = result["summary"]["parity"]
    assert parity["checked"] is True
    assert parity["actionable_conflicts"] == parity["by_class"].get("net_conflict", 0)


def test_gnd_island_and_duplicate_actionable_summary():
    result = validation.board_validate(PCB, None, include_items=False)
    summary = result["summary"]
    assert "gnd_isolated_with_pads_count" in summary
    assert "gnd_isolated_copper_only_count" in summary
    assert "actionable" in summary["duplicate_tracks"]
    assert "informational_collinear_overlap_pairs" in summary["duplicate_tracks"]


def test_drc_delta_helper(tmp_path):
    baseline = {
        "violations": [
            {"type": "clearance", "severity": "error", "description": "old", "items": []},
            {"type": "clearance", "severity": "error", "description": "same", "items": []},
        ]
    }
    report = tmp_path / "baseline.json"
    report.write_text(json.dumps(baseline), encoding="utf-8")
    current = {
        "violations": [
            {"type": "clearance", "severity": "error", "description": "same", "items": []},
            {"type": "silk_over_pad", "severity": "warning", "description": "new", "items": []},
        ]
    }
    delta = validation._drc_diff(current, report)
    assert delta["new_count"] == 1
    assert delta["resolved_count"] == 1
    assert delta["unchanged_count"] == 1
    assert delta["new_violations"][0]["type"] == "silk_over_pad"


def test_drc_fix_plan_ignores_intended_edge_overhang(monkeypatch):
    fake = {
        "summary": {},
        "drc": {"violations": []},
        "silk": {"summary": {}},
        "gnd_islands": {"summary": {"isolated_with_pads_count": 0}},
        "copper_slivers": {"sliver_count": 0},
        "keepout": {"violation_count": 0},
        "duplicate_tracks": {"summary": {"actionable": {"actionable_count": 0}}},
        "mechanical": {
            "summary": {
                "edge_clearance_violation_count": 5,
                "edge_clearance_intended_count": 5,
                "edge_clearance_unintended_count": 0,
            }
        },
    }
    monkeypatch.setattr(validation, "board_validate", lambda *args, **kwargs: fake)
    result = validation.drc_fix_plan(PCB, SCH)
    assert not [f for f in result["findings"] if f["type"] == "edge_clearance"]


def test_silk_batch_ops_dry_run_and_post_validation(tmp_path):
    pcb, sch = _copy_project(tmp_path, include_project=True, name="silk")
    ref = board_parser.read_board(pcb)["footprints"][0]["reference"]
    dry = pcb_edit.pcb_batch(
        pcb,
        [
            {"kind": "move_footprint_silk", "direction": "to_fab"},
            {
                "kind": "set_footprint_fields_style",
                "fields": ["reference", "value"],
                "layer": "fab",
                "visible": False,
            },
        ],
        dry_run=True,
        verify=False,
    )
    assert dry["ok"], dry
    operations = dry["result"]["operations"]
    assert operations[0]["result"]["direction"] == "to_fab"
    assert operations[0]["result"]["moved"] > 0
    assert operations[1]["result"]["layer"] == "fab"
    assert operations[1]["result"]["visible"] is False

    edit = pcb_edit.pcb_batch(
        pcb,
        [
            {
                "kind": "move_footprint_silk",
                "refs": [ref],
                "direction": "to_fab",
            },
            {
                "kind": "set_footprint_fields_style",
                "refs": [ref],
                "fields": ["reference", "value"],
                "layer": "fab",
                "visible": False,
            },
        ],
        backup=True,
        verify=True,
        schematic_path=sch,
    )
    assert edit["ok"], edit
    assert edit["backup"] and Path(edit["backup"]).is_file()
    post = edit["post_validation"]
    assert "drc" in post and "silk" in post and "parity" in post
    assert post["parity"]["checked"] is True

    reverse = pcb_edit.pcb_batch(
        pcb,
        [{"kind": "move_footprint_silk", "refs": [ref], "direction": "from_fab"}],
        dry_run=True,
    )
    assert reverse["ok"], reverse
    assert reverse["result"]["operations"][0]["result"]["direction"] == "from_fab"


def test_pcb_subprocess_timeout_returns_structured_error(monkeypatch):
    import subprocess

    from kicad_mcp import kicad_cli

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout"))

    monkeypatch.setattr(kicad_cli, "find_kicad_python", lambda: Path(sys.executable))
    monkeypatch.setattr(subprocess, "run", boom)
    result = pcb_edit._run_script("print(1)", {}, timeout=5)
    assert result["ok"] is False
    assert result["timed_out"] is True
    assert result["timeout_s"] == 5.0
