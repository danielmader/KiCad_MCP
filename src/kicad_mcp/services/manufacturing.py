"""Manufacturing release services."""

from __future__ import annotations

import json
import time
import zipfile
from datetime import datetime
from pathlib import Path

from .. import cpl, manufacturing, paths
from ..adapters import metrics
from . import audit as audit_service


def build(
    pcb_path: str | Path,
    schematic_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    profile: str = "generic",
    include_step: bool = True,
    include_pdf: bool = True,
    include_bom: bool = True,
    include_cpl: bool = True,
    refill_first: bool = False,
    verify_after_build: bool = False,
) -> dict:
    started = time.perf_counter()
    pcb = paths.normalize_path(pcb_path)
    result = manufacturing.manufacturing_profile(
        pcb,
        schematic_path=paths.normalize_path(schematic_path) if schematic_path else None,
        output_dir=paths.normalize_path(output_dir) if output_dir else None,
        profile=profile,
        include_step=include_step,
        include_pdf=include_pdf,
        include_bom=include_bom,
        include_cpl=include_cpl,
        refill_first=refill_first,
    )
    # The manifest is written before the zip exists, and a previous run's zip
    # would leave a stale hash in it. Refresh the manifest and the zip together
    # so verify never fails on its own archive. The zip and manifest are both
    # excluded from the manifest file list.
    result["repack"] = repack(
        pcb, result["output_dir"], manifest_path=result.get("manifest_path")
    )
    result["zip"] = result["repack"]["zip"]
    result["files"] = result["repack"]["files"]
    if verify_after_build:
        exports = result.get("exports") or {}
        cpl_output = (exports.get("cpl") or {}).get("output")
        bom_output = (exports.get("bom") or {}).get("output")
        cpl_file = Path(cpl_output) if cpl_output else None
        bom_file = Path(bom_output) if bom_output else None
        result["verify"] = verify(
            pcb_path,
            result["output_dir"],
            schematic_path=schematic_path,
            manifest_path=result.get("manifest_path"),
            cpl_path=cpl_file if cpl_file and cpl_file.is_file() else None,
            bom_path=bom_file if bom_file and bom_file.is_file() else None,
        )
        result["ok"] = bool(result.get("ok")) and bool(
            (result["verify"] or {}).get("ok")
        )
    metrics.record(
        "service",
        service="manufacturing_build",
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
        ok=bool(result.get("ok")),
    )
    return result


def verify(
    pcb_path: str | Path,
    output_dir: str | Path,
    schematic_path: str | Path | None = None,
    manifest_path: str | Path | None = None,
    cpl_path: str | Path | None = None,
    bom_path: str | Path | None = None,
    fabricator: str = "jlcpcb",
) -> dict:
    pcb = paths.normalize_path(pcb_path)
    mfg = manufacturing.verify_manufacturing_output(
        paths.normalize_path(output_dir),
        paths.normalize_path(manifest_path) if manifest_path else None,
    )
    cpl_result = None
    if cpl_path and bom_path:
        cpl_result = cpl.verify_cpl(
            pcb,
            paths.normalize_path(cpl_path),
            paths.normalize_path(bom_path),
            paths.normalize_path(schematic_path) if schematic_path else None,
            rotation_map_path=cpl.default_rotation_map(pcb),
        )
    dfm_result = audit_service.via_dfm_check(pcb, fabricator=fabricator)
    ok = (
        bool(mfg.get("ok"))
        and (cpl_result is None or bool(cpl_result.get("ok")))
        and bool(dfm_result.get("ok"))
    )
    if cpl_result is not None:
        cpl_result["warning_summary"] = _summarise_cpl_warnings(
            cpl_result.get("warnings") or []
        )
    return {
        "ok": ok,
        "manufacturing": mfg,
        "cpl": cpl_result,
        "dfm": dfm_result,
        "classification": _classify_verify(mfg),
    }


def _summarise_cpl_warnings(warnings: list[dict]) -> dict:
    """Group CPL warnings by kind so 23 rotation notes do not hide the count."""
    by_kind: dict[str, int] = {}
    by_type: dict[str, int] = {}
    refs: dict[str, list[str]] = {}
    for warning in warnings or []:
        kind = str(warning.get("kind") or "unknown")
        wtype = str(warning.get("type") or "unknown")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        by_type[wtype] = by_type.get(wtype, 0) + 1
        ref = warning.get("ref")
        if ref:
            refs.setdefault(kind, []).append(str(ref))
    return {
        "total": len(warnings or []),
        "by_kind": by_kind,
        "by_type": by_type,
        "refs_by_kind": {kind: sorted(set(values)) for kind, values in refs.items()},
    }


def _classify_verify(mfg: dict) -> dict:
    """Separate stale manifest bookkeeping from real data problems.

    A hash mismatch on a regenerated CSV does not make the fabrication data
    wrong, while a missing layer or drill file does. Reporting them as one
    ``ok:false`` hides that difference.
    """
    checks = mfg.get("checks") or {}
    missing_layers = list(checks.get("missing_layers") or [])
    missing = list(mfg.get("missing") or [])
    mismatched = list(mfg.get("mismatched") or [])
    extra = list(mfg.get("extra") or [])
    drill_present = bool(checks.get("drill_present"))

    data_errors: list[dict] = []
    for entry in missing:
        data_errors.append({"kind": "missing_file", "path": entry})
    for layer in missing_layers:
        data_errors.append({"kind": "missing_layer", "layer": layer})
    if not drill_present:
        data_errors.append({"kind": "missing_drill"})

    stale = [
        {
            "path": entry.get("path"),
            "expected": entry.get("expected"),
            "actual": entry.get("actual"),
        }
        for entry in mismatched
    ]
    return {
        "data_errors": data_errors,
        "stale_manifest_files": stale,
        "extra_files": extra,
        "manifest_stale": bool(stale),
        "verdict": (
            "data_error"
            if data_errors
            else "stale_manifest"
            if stale
            else "ok"
        ),
        "note": (
            "stale_manifest means the manifest hashes no longer match files "
            "that were regenerated after the build; run manufacturing_repack "
            "to refresh them. data_error means an artifact is missing."
        ),
    }


def repack(
    pcb_path: str | Path,
    output_dir: str | Path,
    manifest_path: str | Path | None = None,
) -> dict:
    """Refresh manifest hashes and the manufacturing zip after manual edits.

    Use this after correcting a CPL rotation or replacing a BOM by hand so the
    manifest no longer reports stale hashes and the zip contains the corrected
    files.  Backup files (``*.bak``) are excluded from both.
    """
    pcb = paths.normalize_path(pcb_path)
    out = paths.normalize_path(output_dir)
    manifest_file = (
        paths.normalize_path(manifest_path)
        if manifest_path
        else out / "manifest.json"
    )
    if not manifest_file.is_file():
        raise FileNotFoundError(f"manifest not found: {manifest_file}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    files = [
        entry
        for entry in manufacturing._collect_files(
            out, exclude={"manifest.json"}
        )
        if not entry["path"].endswith("-manufacturing.zip")
    ]
    manifest["files"] = files
    manifest["generated_at"] = datetime.now().isoformat(timespec="seconds")
    manifest["checks"] = manufacturing._gerber_check(
        out, manifest.get("layers") or []
    )
    paths.atomic_write_text(
        manifest_file, json.dumps(manifest, indent=2, ensure_ascii=False)
    )
    zip_path = out / f"{pcb.stem}-manufacturing.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for file in out.rglob("*"):
            if not file.is_file() or file == zip_path:
                continue
            if file.name.endswith(".bak") or ".bak." in file.name:
                continue
            archive.write(file, file.relative_to(out))
    return {
        "ok": True,
        "manifest_path": str(manifest_file),
        "zip": str(zip_path),
        "files": files,
    }


def release(
    pcb_path: str | Path,
    schematic_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    profile: str = "generic",
    include_step: bool = True,
    include_pdf: bool = True,
    include_bom: bool = True,
    include_cpl: bool = True,
    refill_first: bool = False,
    cpl_path: str | Path | None = None,
    bom_path: str | Path | None = None,
    fabricator: str = "jlcpcb",
) -> dict:
    started = time.perf_counter()
    build_result = build(
        pcb_path,
        schematic_path=schematic_path,
        output_dir=output_dir,
        profile=profile,
        include_step=include_step,
        include_pdf=include_pdf,
        include_bom=include_bom,
        include_cpl=include_cpl,
        refill_first=refill_first,
    )
    # build() refreshes the manifest and the zip together; reuse its result.
    repack_result = build_result.get("repack") or {}
    verify_result = verify(
        pcb_path,
        build_result["output_dir"],
        schematic_path=schematic_path,
        manifest_path=build_result.get("manifest_path"),
        cpl_path=cpl_path,
        bom_path=bom_path,
        fabricator=fabricator,
    )
    ok = bool(build_result.get("ok")) and bool(verify_result.get("ok"))
    metrics.record(
        "service",
        service="manufacturing_release",
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
        ok=ok,
    )
    return {
        "ok": ok,
        "build": build_result,
        "repack": repack_result,
        "verify": verify_result,
    }
