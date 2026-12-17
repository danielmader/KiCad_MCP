"""Footprint libraries seen from KiCad's Python (no KiCad needed)."""

import os

import pytest

from kicad_mcp import pcb_edit

HOST_ONLY = "/var/lib/flatpak/runtime/does-not-exist/footprints/Capacitor_THT.pretty"


def _fp_lib_path():
    namespace: dict = {}
    exec(pcb_edit._FP_LIB_HELPER, namespace)
    return namespace["fp_lib_path"]


def _sandbox_library(tmp_path, monkeypatch):
    # The KiCad Flatpak mounts its footprint libraries under its own root, so
    # the host path of a .pretty does not exist inside KiCad's Python.
    lib = tmp_path / "sandbox" / "Capacitor_THT.pretty"
    lib.mkdir(parents=True)
    (lib / "C_Axial.kicad_mod").write_text("(footprint)", encoding="utf-8")
    monkeypatch.setenv("KICAD10_FOOTPRINT_DIR", str(lib.parent))
    return lib


def test_global_library_falls_back_to_interpreter_location(tmp_path, monkeypatch):
    lib = _sandbox_library(tmp_path, monkeypatch)
    op = {"lib_path": HOST_ONLY, "name": "C_Axial", "global_lib": True}
    assert _fp_lib_path()(op) == str(lib)


def test_fallback_needs_the_footprint_itself(tmp_path, monkeypatch):
    _sandbox_library(tmp_path, monkeypatch)
    op = {"lib_path": HOST_ONLY, "name": "Not_There", "global_lib": True}
    assert _fp_lib_path()(op) == HOST_ONLY


def test_missing_project_library_is_not_replaced_by_a_stock_one(tmp_path, monkeypatch):
    _sandbox_library(tmp_path, monkeypatch)
    assert _fp_lib_path()({"lib_path": HOST_ONLY, "name": "C_Axial"}) == HOST_ONLY


def test_host_marks_only_libraries_from_global_roots(tmp_path, monkeypatch):
    global_root = tmp_path / "global"
    (global_root / "Capacitor_THT.pretty").mkdir(parents=True)
    project_lib = tmp_path / "project" / "libs" / "Capacitor_THT.pretty"
    project_lib.mkdir(parents=True)
    monkeypatch.setenv("KICAD_FOOTPRINT_DIR", str(global_root))
    monkeypatch.delenv("KICAD10_FOOTPRINT_DIR", raising=False)

    marked = pcb_edit._mark_global_footprint_lib(
        {"kind": "replace_footprint", "lib_path": str(global_root / "Capacitor_THT.pretty")}
    )
    unmarked = pcb_edit._mark_global_footprint_lib(
        {"kind": "place_footprint", "lib_path": str(project_lib)}
    )

    assert marked["global_lib"] is True
    assert not unmarked.get("global_lib")


def test_batch_script_loads_footprints_through_the_helper():
    compile(pcb_edit._BATCH_SCRIPT, "<batch>", "exec")
    script = pcb_edit._BATCH_SCRIPT
    assert script.count("lib_path = fp_lib_path(op)") == 2
    assert script.count('FootprintLoad(lib_path, op["name"])') == 2
    assert script.count("FootprintLoad(") == 2


def _global_root(tmp_path, monkeypatch):
    root = tmp_path / "global"
    root.mkdir()
    monkeypatch.setenv("KICAD_FOOTPRINT_DIR", str(root))
    monkeypatch.delenv("KICAD10_FOOTPRINT_DIR", raising=False)
    return root


def test_host_marks_symlinked_library_in_global_root(tmp_path, monkeypatch):
    root = _global_root(tmp_path, monkeypatch)
    target = tmp_path / "elsewhere" / "Capacitor_THT.pretty"
    target.mkdir(parents=True)
    try:
        os.symlink(target, root / "Capacitor_THT.pretty", target_is_directory=True)
    except OSError:  # Windows without developer mode
        pytest.skip("symlinks not available")
    op = {"kind": "place_footprint", "lib_path": str(root / "Capacitor_THT.pretty")}
    assert pcb_edit._mark_global_footprint_lib(op).get("global_lib") is True


def test_host_marks_library_given_with_home_shorthand(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # expanduser on Windows
    root = _global_root(tmp_path, monkeypatch)
    (root / "Capacitor_THT.pretty").mkdir()
    op = {"kind": "place_footprint", "lib_path": "~/global/Capacitor_THT.pretty"}
    assert pcb_edit._mark_global_footprint_lib(op).get("global_lib") is True


def test_pcb_batch_sends_marked_operations(tmp_path, monkeypatch):
    root = _global_root(tmp_path, monkeypatch)
    (root / "Capacitor_THT.pretty").mkdir()
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb (version 20260206))", encoding="utf-8")
    sent = {}

    def fake_run(script, params, timeout=0):
        sent.update(params)
        return {"ok": False, "error": "stop"}

    monkeypatch.setattr(pcb_edit, "_run_script", fake_run)
    op = {
        "kind": "replace_footprint",
        "ref": "C1",
        "lib_path": str(root / "Capacitor_THT.pretty"),
        "name": "C_Axial",
    }
    pcb_edit.pcb_batch(pcb, [op], dry_run=True, backup=False)
    assert sent["operations"][0]["global_lib"] is True
