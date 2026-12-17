"""Freerouting plan/run/compare services."""

from __future__ import annotations

import json
import re
import tempfile
import time
from pathlib import Path

from .. import autoroute, paths, pcb_edit
from ..adapters import metrics


def _apply_layer_roles(dsn: Path, layer_roles: dict[str, str] | None) -> dict:
    """Delegate to the canonical implementation in ``autoroute``."""
    return autoroute.apply_layer_roles(dsn, layer_roles)


def plan(
    pcb_path: str | Path,
    passes: int = 100,
    use_project_rules: bool = True,
    ignore_net_classes: list[str] | None = None,
    priority_net_classes: list[str] | None = None,
    via_costs: int | None = None,
    plane_nets: list[str] | None = None,
    optimizer_patience: str | None = "balanced",
    layer_roles: dict[str, str] | None = None,
) -> dict:
    pcb = paths.normalize_path(pcb_path)
    dsn = Path(tempfile.gettempdir()) / "kicad-mcp" / "autoroute-plan" / f"{pcb.stem}.dsn"
    dsn.parent.mkdir(parents=True, exist_ok=True)
    export = pcb_edit.export_dsn(pcb, dsn)
    roles = _apply_layer_roles(dsn, layer_roles)
    design_inputs = autoroute._design_input(pcb, dsn, use_project_rules)
    return {
        "ok": True,
        "dsn": str(dsn),
        "design_inputs": design_inputs,
        "layer_roles": roles,
        "settings": {
            "passes": int(passes),
            "use_project_rules": bool(use_project_rules),
            "ignore_net_classes": list(ignore_net_classes or []),
            "priority_net_classes": list(priority_net_classes or []),
            "via_costs": via_costs,
            "plane_nets": list(plane_nets or []),
            "optimizer_patience": optimizer_patience,
        },
        "export": export,
    }


def run(pcb_path: str | Path, **kwargs) -> dict:
    started = time.perf_counter()
    result = autoroute.autoroute(paths.normalize_path(pcb_path), **kwargs)
    metrics.record(
        "service",
        service="autoroute_run",
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
        ok=bool(result.get("ok")),
    )
    return result


def compare(result_json_paths: list[str]) -> dict:
    runs = []
    for raw in result_json_paths:
        path = paths.normalize_path(raw)
        if not path.is_file():
            runs.append({"path": str(path), "error": "not_found"})
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            runs.append({"path": str(path), "error": f"{type(exc).__name__}: {exc}"})
            continue
        runs.append({"path": str(path), **(autoroute._routing_summary(data) or {})})
    return {"ok": True, "runs": runs}

