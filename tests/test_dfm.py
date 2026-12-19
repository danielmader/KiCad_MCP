"""Tests for supplier DFM checks on via drill/pad pairs."""

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from kicad_mcp import core_server, paths, pcb_edit  # noqa: E402
from kicad_mcp.services import audit, review  # noqa: E402
from paths import PCB, SCH  # noqa: E402


def _copy_board(tmp_path: Path) -> Path:
    target = tmp_path / "dfm_board.kicad_pcb"
    shutil.copy2(PCB, target)
    return target


def _mfg_dir(tmp_path: Path) -> Path:
    output = tmp_path / "mfg"
    output.mkdir()
    artifact = output / "artifact.txt"
    artifact.write_text("ok", encoding="utf-8")
    manifest = {
        "files": [{"path": "artifact.txt", "sha256": paths.sha256_file(artifact)}],
        "checks": {},
    }
    (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return output


def _resize_first_via(pcb: Path, diameter: float | None = None,
                      drill: float | None = None) -> str:
    via_uuid = audit._dump(pcb)["vias"][0]["uuid"]
    operation = {"kind": "set_via_size", "uuids": [via_uuid]}
    if diameter is not None:
        operation["diameter"] = diameter
    if drill is not None:
        operation["drill"] = drill
    result = pcb_edit.pcb_batch(pcb, [operation], backup=False)
    assert result["ok"] is True
    return via_uuid


def test_jlcpcb_kelvin_via_rule_detected_and_fixed(tmp_path):
    pcb = _copy_board(tmp_path)
    via_uuid = _resize_first_via(pcb, diameter=0.40, drill=0.20)

    check = audit.via_dfm_check(pcb)
    assert check["ok"] is False
    assert check["fabricator"] == "jlcpcb"
    assert check["supported"] is True
    assert len(check["issues"]) == 1
    issue = check["issues"][0]
    assert issue["rule"] == "jlcpcb_4wire_kelvin_test"
    assert issue["count"] == 1
    assert issue["drill_mm"] == 0.20
    assert issue["diameter_mm"] == 0.40
    assert issue["recommended_diameter_mm"] == 0.45
    assert issue["via_uuids"] == [via_uuid]
    assert check["via_sizes_dia_drill_mm"]["0.40/0.20"] == 1

    output = _mfg_dir(tmp_path)
    bad = core_server.manufacturing_verify(str(pcb), str(output))
    assert bad["ok"] is False
    assert bad["dfm"]["ok"] is False
    assert bad["dfm"]["issues"][0]["rule"] == "jlcpcb_4wire_kelvin_test"

    fix = pcb_edit.pcb_batch(
        pcb,
        [{"kind": "set_via_size", "uuids": [via_uuid], "diameter": 0.45}],
        backup=False,
    )
    assert fix["ok"] is True
    fixed = core_server.manufacturing_verify(str(pcb), str(output))
    assert fixed["ok"] is True
    assert fixed["dfm"]["ok"] is True
    assert fixed["dfm"]["issues"] == []
    assert fixed["dfm"]["via_sizes_dia_drill_mm"]["0.45/0.20"] == 1


def test_via_dfm_check_fabricator_selection():
    clean = audit.via_dfm_check(PCB)
    assert clean["ok"] is True
    assert clean["fabricator"] == "jlcpcb"
    assert clean["supported"] is True
    assert clean["issues"] == []

    alias = audit.via_dfm_check(PCB, fabricator="jlc")
    assert alias["fabricator"] == "jlcpcb"
    assert alias["supported"] is True

    unsupported = audit.via_dfm_check(PCB, fabricator="generic")
    assert unsupported["ok"] is True
    assert unsupported["supported"] is False
    assert "no DFM rules" in unsupported["note"]


def test_review_run_reports_dfm_condition(monkeypatch, tmp_path):
    pcb = _copy_board(tmp_path)
    _resize_first_via(pcb, diameter=0.40, drill=0.20)

    monkeypatch.setattr(
        review.validation,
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
                "keepout_violations": 0,
                "unconnected_zone_pairs": 0,
            },
            "unconnected": {"counts": {"pads": 0, "tracks": 0, "vias": 0}},
        },
    )
    monkeypatch.setattr(
        review.validation,
        "sch_validate",
        lambda *args, **kwargs: {
            "ok": True,
            "summary": {"erc": {"error": 0, "warning": 0}, "unconnected_count": 0},
        },
    )
    result = review.run(pcb, SCH)
    assert result["status"] == "CONDITIONAL"
    assert result["dfm"]["ok"] is False
    dfm_conditions = [
        condition for condition in result["conditions"] if condition["kind"] == "dfm"
    ]
    assert len(dfm_conditions) == 1
    condition = dfm_conditions[0]
    assert condition["fabricator"] == "jlcpcb"
    assert condition["issues"][0]["rule"] == "jlcpcb_4wire_kelvin_test"
    assert condition["issues"][0]["count"] == 1
