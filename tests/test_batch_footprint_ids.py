"""lib_id of place_footprint operations in pcb_batch (no KiCad needed)."""

from pathlib import Path

import pytest

from kicad_mcp import pcb_edit


def _library(root: Path, nickname: str, footprint: str = "C_Axial") -> Path:
    lib = root / f"{nickname}.pretty"
    lib.mkdir(parents=True)
    (lib / f"{footprint}.kicad_mod").write_text("(footprint)", encoding="utf-8")
    return lib


def _board(tmp_path: Path, table_uri: str | None = None) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir()
    pcb = proj / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)", encoding="utf-8")
    if table_uri:
        (proj / "fp-lib-table").write_text(
            f'(fp_lib_table (version 7)\n  (lib (name "Caps")(type "KiCad")(uri "{table_uri}")(options "")(descr ""))\n)\n',
            encoding="utf-8",
        )
    return pcb


def _op(lib_id: str) -> dict:
    return {"kind": "place_footprint", "lib_id": lib_id, "reference": "C1"}


def _globals(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "global"
    monkeypatch.setenv("KICAD_FOOTPRINT_DIR", str(root))
    monkeypatch.delenv("KICAD10_FOOTPRINT_DIR", raising=False)
    return root


def test_project_table_uri_expands_environment(tmp_path, monkeypatch):
    lib = _library(tmp_path / "shared", "Caps")
    monkeypatch.setenv("MY_TEST_FOOTPRINTS", str(lib.parent))
    pcb = _board(tmp_path, "${MY_TEST_FOOTPRINTS}/Caps.pretty")

    resolved = pcb_edit._resolve_footprint_op(_op("Caps:C_Axial"), pcb)

    assert Path(resolved["lib_path"]) == lib


def test_stock_lib_id_resolves_through_global_libraries(tmp_path, monkeypatch):
    lib = _library(_globals(tmp_path, monkeypatch), "Capacitor_THT")
    pcb = _board(tmp_path)

    resolved = pcb_edit._resolve_footprint_op(_op("Capacitor_THT:C_Axial"), pcb)

    assert Path(resolved["lib_path"]) == lib
    assert resolved["name"] == "C_Axial"


def test_project_nickname_wins_over_global_library(tmp_path, monkeypatch):
    # Guard: KiCad resolves a project nickname before the global table.
    _library(_globals(tmp_path, monkeypatch), "Caps")
    pcb = _board(tmp_path, "${KIPRJMOD}/libs/Caps.pretty")
    project_lib = _library(pcb.parent / "libs", "Caps")

    resolved = pcb_edit._resolve_footprint_op(_op("Caps:C_Axial"), pcb)

    assert Path(resolved["lib_path"]) == project_lib


def test_missing_footprint_in_global_library_is_named(tmp_path, monkeypatch):
    _library(_globals(tmp_path, monkeypatch), "Capacitor_THT")
    pcb = _board(tmp_path)

    with pytest.raises(ValueError, match="Capacitor_THT:Nope") as error:
        pcb_edit._resolve_footprint_op(_op("Capacitor_THT:Nope"), pcb)
    assert "library not found" not in str(error.value)
