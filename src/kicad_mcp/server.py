import json
import os
import re
from pathlib import Path

from fastmcp import Context, FastMCP
from fastmcp.resources import ResourceSecurity

from . import backup, board_parser, bom, cpl, diagnostics, ipc, kicad_cli, legacy, library, manufacturing, mechanical, paths, pcb_edit, routing_diag, sch_edit, sch_parser, sourcing
from . import autoroute as freerouting
from .adapters import metrics
from .services import board as board_service
from .parts import purchase
from .parts.http import RateLimitedSession
from .parts.sites import digikey, icmart, lcsc

mcp = FastMCP(
    "kicad",
    instructions=(
        "KiCad MCP full profile (legacy compatibility surface, 139 tools). "
        "Prefer the core profile (KICAD_MCP_PROFILE=core, 26 tools) for new "
        "work; the full profile remains for legacy workflows.\n"
        "KiCad MCP server for schematic/PCB inspection, editing, DRC/ERC, JLCPCB "
        "manufacturing exports, LCSC sourcing, and Freerouting autorouting.\n"
        "WIRING RULES (critical for schematic editing):\n"
        "- Wire T-junctions do NOT auto-connect: every junction must be an "
        "endpoint-to-endpoint contact. Split an existing wire at the junction "
        "point so both segments share the endpoint.\n"
        "- Same-net track/wire crossings do NOT connect electrically.\n"
        "- Label anchors must exactly coincide with a wire endpoint to attach.\n"
        "- After wiring, always run validate_routing to catch unconnected pins "
        "before moving on; use find_near_miss to diagnose almost-connected "
        "endpoints.\n"
        "- Coordinate systems: schematic coordinates are mm with Y increasing "
        "downward; PCB coordinates are mm with Y increasing upward; footprint "
        "rotation is CCW degrees; the schematic grid is 1.27 mm (50 mil).\n"
        "Before using these tools for design or review work, load the matching "
        "OpenCode skills with the skill tool:\n"
        "- general-pcb-design: always load first; it is the baseline engineering "
        "standard (read-only first, FACT/ASSUMPTION/UNKNOWN evidence labels, "
        "authorization gate, severity scale, report format).\n"
        "- pcb-schematic-review: schematic review stages (ERC, pin mapping, power "
        "domains, BOM).\n"
        "- pcb-placement-review: before or while placing footprints "
        "(grouping, decoupling, thermal, mechanical clearances).\n"
        "- pcb-routing-review: before or while routing (power trace capacity, "
        "return paths, signal integrity, vias, DRC).\n"
        "- pcb-manufacturing-review: before generating or verifying Gerber, drill, "
        "BOM, CPL/POS and assembly deliverables.\n"
        "- drone-pcb-design: additionally for drone flight-controller boards "
        "(IMU, barometer, GPS, motor currents, vibration, EMI).\n"
        "reviews start read-only; present findings and a minimal change plan, wait "
        "for explicit approval, then edit with dry_run/expected_revision/backup "
        "(and confirm=True where the server requires it), one logical change at a "
        "time, re-running the affected checks afterwards.\n"
        "Prefer LCSC for component sourcing and footprints: pick parts that are "
        "LCSC-orderable (confirm stock and price with `search_lcsc` / "
        "`get_lcsc_part` / `check_orderable_pcb_bom` before claiming orderability), "
        "and prefer footprints available in KiCad's standard libraries that match "
        "the LCSC catalog package (verify pad geometry against the datasheet land "
        "pattern). Use DigiKey/IC Mart only as fallback when LCSC has no suitable "
        "or in-stock part, and record the supplier part number (LCSC part number "
        "preferred) on the schematic/PCB fields.\n"
        "Freerouting autoroute: run check_autorouter first; if it reports a "
        "missing/old JAR or java_security_ok=false (Temurin 25.0.5.1+2+ "
        "required), build Freerouting 2.6.0 from Git with "
        "scripts/install_freerouting_from_git.ps1 (preferred) or install the "
        "official KiCad plugin. autoroute requires confirm=True and writes the "
        "board.\n"
        "Treat ERC/DRC as necessary checks, not proof of electrical correctness. "
        "Never claim a part is orderable unless LCSC/DigiKey stock and price are "
        "confirmed by a tool result."
    ),
)

READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
WRITE = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}
READ_ONLY_NET = {**READ_ONLY, "openWorldHint": True}
WRITE_NET = {**WRITE, "openWorldHint": True}


def _object_schema(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "additionalProperties": True,
    }


_ARRAY_OBJECT = {"type": "array", "items": {"type": "object", "additionalProperties": True}}
_REVISION_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "exists": {"type": "boolean"},
        "mtime_ns": {"type": ["integer", "null"]},
        "size": {"type": ["integer", "null"]},
        "sha256": {"type": ["string", "null"]},
    },
    "additionalProperties": True,
}


mcp.add_middleware(metrics.ToolMetricsMiddleware())


def _resolve(path: str) -> Path:
    return paths.normalize_path(path)


def _safe_mode() -> bool:
    return os.environ.get("KICAD_MCP_SAFE_MODE", "").lower() in ("1", "true", "yes", "on")


def _require_confirm(confirm: bool, action: str) -> None:
    if _safe_mode() and not confirm:
        raise RuntimeError(
            f"{action} requires confirm=True because KICAD_MCP_SAFE_MODE is enabled"
        )


# Vendor part search sessions. No network request happens until a tool is called.
_IC_SESSION: RateLimitedSession = icmart.make_session()
_DK_SESSION = digikey.make_session()
_LC_SESSION: RateLimitedSession = lcsc.make_session()


def _safe(call, *args, **kwargs) -> dict:
    try:
        return call(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


@mcp.tool
def get_kicad_version() -> dict:
    """Get kicad-cli version and live KiCad IPC connection status."""
    result: dict = {"kicad_cli": kicad_cli._version()}
    result["ipc"] = _ipc_status_safe()
    return result


@mcp.tool(annotations=READ_ONLY_NET)
def validate_routing(schematic_path: str, refresh: bool = True) -> dict:
    """Connectivity self-check for a schematic wiring session.

    Re-exports the netlist and reports every symbol pin that has no netlist
    entry (i.e. no wire, label or no-connect marker).  Run this immediately
    after adding wires so unconnected pins are caught before placement —
    avoids the repeated wire-fix-retest loop.
    """
    return routing_diag.validate_routing(_resolve(schematic_path), refresh=refresh)


@mcp.tool(annotations=READ_ONLY_NET)
def find_near_miss(
    schematic_path: str,
    x: float,
    y: float,
    radius_mm: float = 0.5,
    min_gap_mm: float = 0.01,
) -> dict:
    """Find schematic wire/label endpoints near (x, y) that almost connect.

    Reports endpoints within ``radius_mm`` whose gap is at least
    ``min_gap_mm`` — the "I thought it was connected" failure mode.  Extend
    the wire or move the label by the reported gap to connect.
    """
    return routing_diag.find_near_miss(_resolve(schematic_path), x, y, radius_mm, min_gap_mm)


@mcp.tool(annotations=READ_ONLY_NET)
def explain_unconnected(pcb_path: str, ref: str, pad: str) -> dict:
    """Explain why a PCB pad is unconnected and suggest connection points.

    Locates the pad, finds the nearest same-net copper, lists obstacles
    within 2 mm, and returns the suggested route start coordinates.
    """
    return routing_diag.explain_unconnected(_resolve(pcb_path), ref, pad)


@mcp.tool(annotations=READ_ONLY_NET)
def check_keepout_violations(pcb_path: str) -> dict:
    """List tracks/vias that violate rule-area (keepout) zones.

    Autorouter output may place tracks inside keepouts; this tool detects
    the violations and suggests fixes (shrink the zone, delete the tracks,
    or remove the keepout).
    """
    return routing_diag.check_keepout_violations(_resolve(pcb_path))


@mcp.tool(annotations=READ_ONLY_NET)
def copper_sliver_locations(pcb_path: str) -> dict:
    """Locate copper sliver warnings with positions from a DRC run.

    Slivers are zone-fill edge fragments; positions let the caller clean
    them with remove_islands or a targeted refill.
    """
    return routing_diag.copper_sliver_locations(_resolve(pcb_path))


@mcp.tool(annotations=READ_ONLY_NET)
def predict_width_impact(pcb_path: str, net: str, width: float, clearance_mm: float = 0.12) -> dict:
    """Predict clearance violations before changing a net's track width.

    Returns how many track segments would violate clearance at the new
    width, so the caller knows whether in-place widening works or a
    clear_routing + autoroute reroute is needed.
    """
    return pcb_edit.predict_width_impact(_resolve(pcb_path), net, width, clearance_mm)


@mcp.tool(annotations=READ_ONLY_NET)
def suggest_stitching_vias(pcb_path: str, net: str = "GND") -> dict:
    """Analyse isolated GND islands and suggest stitching via placement.

    Returns each isolated island group with its fill area and guidance on
    which ones are worth reconnecting.
    """
    return routing_diag.suggest_stitching_vias(_resolve(pcb_path), net)


@mcp.tool
def move_footprints(
    pcb_path: str,
    moves: list[dict],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
    refill: bool = False,
) -> dict:
    """Move/rotate/flip several footprints in one transaction.

    Each entry in ``moves`` is ``{ref, x_mm?, y_mm?, rotation?, layer?}``.
    Single revision guard and single save — use this instead of repeated
    move_footprint calls for bulk placement.
    """
    return pcb_edit.move_footprints(
        _resolve(pcb_path), moves,
        backup=backup, dry_run=dry_run,
        expected_revision=expected_revision, refill=refill,
    )


@mcp.tool
def snap_to_grid(
    pcb_path: str,
    grid_mm: float = 1.27,
    refs: list[str] | None = None,
    pattern: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Snap footprint positions to a grid (default 1.27 mm = 50 mil).

    Useful for cleaning up ERC ``endpoint_off_grid`` warnings caused by
    symbols placed off-grid.  ``refs`` limits to specific designators;
    ``pattern`` is a regex on the reference (e.g. ``"C[45].*"``).
    """
    operations = [{"kind": "snap_footprints_to_grid", "grid_mm": grid_mm}]
    if refs:
        operations[0]["refs"] = refs
    if pattern:
        operations[0]["pattern"] = pattern
    return pcb_batch(
        _resolve(pcb_path), operations,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=READ_ONLY_NET)
def list_backups(file_path: str) -> dict:
    """List all backups for a KiCad design file, newest first.

    Each entry carries size, sha256, parenthesis-balance status and the
    inferred operation context, so the caller can pick a restore point
    without guessing which ``.bak`` is the latest valid state.
    """
    return backup.list_backups(_resolve(file_path))


@mcp.tool
def restore_backup(
    file_path: str,
    backup_path: str | None = None,
    backup_current: bool = True,
) -> dict:
    """Restore a KiCad design file from a backup.

    The backup's parenthesis balance is verified before restoring (corrupt
    backups are refused); the current file is preserved as
    ``<name>.pre_restore_<timestamp>`` by default.  Without ``backup_path``
    the latest valid backup is used.
    """
    return backup.restore_backup(
        _resolve(file_path),
        _resolve(backup_path) if backup_path else None,
        backup_current=backup_current,
    )


def _ipc_status_safe() -> dict:
    from . import ipc

    return ipc.get_status()


@mcp.tool
def list_projects(directory: str) -> dict:
    """List KiCad projects (*.kicad_pro) in a directory (non-recursive)."""
    root = _resolve(directory)
    if not root.is_dir():
        raise FileNotFoundError(f"directory not found: {root}")
    projects = sorted(str(p) for p in root.glob("*.kicad_pro"))
    return {"directory": str(root), "projects": projects, "count": len(projects)}


@mcp.tool
def create_project(project_path: str) -> dict:
    """Create a new KiCad project. project_path may be a directory (project name = folder name) or a path ending in .kicad_pro."""
    p = _resolve(project_path)
    if p.suffix.lower() == ".kicad_pro":
        base = p.with_suffix("")
    else:
        base = p
    base.parent.mkdir(parents=True, exist_ok=True)

    sch_path = base.with_suffix(".kicad_sch")
    pro_path = base.with_suffix(".kicad_pro")
    pcb_path = base.with_suffix(".kicad_pcb")

    if pro_path.exists() or sch_path.exists() or pcb_path.exists():
        raise FileExistsError(f"project files already exist: {base}")

    sch_content = (
        "(kicad_sch\n"
        "\t(version 20260101)\n"
        '\t(generator "eeschema")\n'
        '\t(generator_version "10.0")\n'
        "\t(uuid \"{}\")\n"
        '\t(paper "A4")\n'
        "\t(title_block)\n"
        "\t(lib_symbols)\n"
        "\t(sheet_instances\n"
        '\t\t(path "/"\n'
        '\t\t\t(page "1")\n'
        "\t\t)\n"
        "\t)\n"
        "\t(embedded_fonts no)\n"
        ")\n"
    ).format(_new_uuid())
    sch_path.write_text(sch_content, encoding="utf-8")

    board_result = kicad_cli.create_board_file(pcb_path)
    if not board_result["created"]:
        raise RuntimeError(f"failed to create board file: {board_result.get('stderr')}")

    project_json = {
        "board": {"design_settings": {}, "layer_presets": [], "viewports": []},
        "boards": [],
        "cvpcb": {"equivalence_files": []},
        "libraries": {"pinned_footprint_libs": [], "pinned_symbol_libs": []},
        "meta": {"filename": pro_path.name, "version": 3},
        "net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3}]},
        "schematic": {"drawing": {}, "legacy_lib_dir": "", "legacy_lib_list": []},
        "sheets": [],
        "text_variables": {},
    }
    pro_path.write_text(json.dumps(project_json, indent=2), encoding="utf-8")

    return {
        "project": str(pro_path),
        "files": {
            "schematic": str(sch_path),
            "pcb": str(pcb_path),
            "project": str(pro_path),
        },
    }


def _new_uuid() -> str:
    import uuid

    return str(uuid.uuid4())


@mcp.tool
def read_schematic(schematic_path: str) -> dict:
    """Read a KiCad schematic: title, component list, wires, labels, hierarchical sheets."""
    return sch_parser.read_schematic(_resolve(schematic_path))


@mcp.tool
def list_components(schematic_path: str, filter_text: str | None = None) -> dict:
    """List schematic components. Optional filter matches reference, value, lib_id or footprint (case-insensitive substring)."""
    comps = sch_parser.list_components(_resolve(schematic_path), filter_text)
    return {"count": len(comps), "components": comps}


@mcp.tool(annotations=READ_ONLY)
def sch_revision(schematic_path: str) -> dict:
    """Return mtime/size/SHA-256 revision for a schematic (use as expected_revision)."""
    return sch_edit.sch_revision(_resolve(schematic_path))


@mcp.tool(annotations=WRITE)
def sch_add_wire(
    schematic_path: str,
    points: list[list[float]],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add wire segments along a polyline (points in mm)."""
    return sch_edit.sch_add_wire(
        _resolve(schematic_path), points,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def sch_add_label(
    schematic_path: str,
    text: str,
    x: float,
    y: float,
    kind: str = "local",
    rotation: float = 0,
    shape: str = "input",
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add a local, global or hierarchical label."""
    return sch_edit.sch_add_label(
        _resolve(schematic_path), text, x, y, kind=kind, rotation=rotation, shape=shape,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def sch_add_no_connect(
    schematic_path: str,
    x: float,
    y: float,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add a no-connect marker at (x, y) mm."""
    return sch_edit.sch_add_no_connect(
        _resolve(schematic_path), x, y,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def sch_set_value(
    schematic_path: str,
    ref: str,
    value: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set a symbol's Value field."""
    return sch_edit.sch_set_value(
        _resolve(schematic_path), ref, value,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def sch_set_property(
    schematic_path: str,
    ref: str,
    name: str,
    value: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set or add a symbol property (MPN, Manufacturer, Supplier, ...)."""
    return sch_edit.sch_set_property(
        _resolve(schematic_path), ref, name, value,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def sch_add_symbol(
    schematic_path: str,
    lib_id: str,
    ref: str,
    value: str,
    x: float,
    y: float,
    rotation: float = 0,
    unit: int = 1,
    mirror: str | None = None,
    footprint: str | None = None,
    dnp: bool = False,
    in_bom: bool = True,
    on_board: bool = True,
    exclude_from_sim: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Place a symbol from a KiCad library (embeds/flattens the lib_symbols entry).

    The reply includes ``pins`` with each pin's sheet position so wires and
    labels can be placed without hand-computing the symbol transform.
    ``in_bom``/``on_board``/``exclude_from_sim``/``dnp`` set the symbol flags
    for pad-only or mechanical parts.
    """
    return sch_edit.sch_add_symbol(
        _resolve(schematic_path), lib_id, ref, value, x, y,
        rotation=rotation, unit=unit, mirror=mirror, footprint=footprint, dnp=dnp,
        in_bom=in_bom, on_board=on_board, exclude_from_sim=exclude_from_sim,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=READ_ONLY)
def sch_get_symbol_pins(schematic_path: str, ref: str) -> dict:
    """Return every pin of a placed symbol with its sheet position (mm).

    Use this instead of recomputing the library-to-sheet transform; the result
    accounts for the symbol's placement, rotation, mirror and unit.
    """
    return sch_edit.sch_get_symbol_pins(_resolve(schematic_path), ref)


@mcp.tool(annotations=WRITE)
def sch_batch(
    schematic_path: str,
    operations: list[dict],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Apply several schematic edits in one load/save.

    Operation kinds: add_symbol, add_wire, add_label, add_no_connect,
    delete_no_connect, move_label, delete_label, set_label_type,
    set_value, set_property, set_properties, set_symbol_attribute,
    add_property and set_title_block.  ``add_symbol`` accepts ``in_bom``,
    ``on_board``, ``exclude_from_sim`` and ``dnp`` flags; pad-only symbols can
    therefore be marked without a text edit.  Any failing operation aborts the
    batch before the file is written.
    """
    return sch_edit.sch_batch(
        _resolve(schematic_path), operations,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def move_wire_endpoint(
    schematic_path: str,
    uuid: str,
    to_mm: list[float],
    end: str = "end",
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Move one endpoint of an existing schematic wire (``end``: start or end)."""
    return sch_edit.sch_batch(
        _resolve(schematic_path),
        [{"kind": "move_wire_endpoint", "uuid": uuid, "to_mm": to_mm, "end": end}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def set_wire(
    schematic_path: str,
    uuid: str,
    points: list[list[float]],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set both endpoints of an existing schematic wire explicitly."""
    return sch_edit.sch_batch(
        _resolve(schematic_path),
        [{"kind": "set_wire", "uuid": uuid, "points": points}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def sch_delete_item(
    schematic_path: str,
    item_uuid: str | None = None,
    uuid: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Delete a schematic item by UUID (symbol/wire/label/no_connect).

    ``uuid`` is accepted as an alias for ``item_uuid`` so both spellings work.
    """
    target = item_uuid or uuid
    if not target:
        raise ValueError("item_uuid (or uuid) is required")
    return sch_edit.sch_delete_item(
        _resolve(schematic_path), target,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=READ_ONLY)
def search_symbols(
    query: str,
    library_name: str | None = None,
    limit: int = 50,
    refresh: bool = False,
) -> dict:
    """Search KiCad symbol libraries by name, description or keywords."""
    return library.search_symbols(query, library=library_name, limit=limit, refresh=refresh)


@mcp.tool(annotations=READ_ONLY)
def search_footprints(
    query: str,
    library_name: str | None = None,
    limit: int = 50,
    refresh: bool = False,
) -> dict:
    """Search KiCad footprint libraries by name, description or tags."""
    return library.search_footprints(query, library=library_name, limit=limit, refresh=refresh)


@mcp.tool(annotations=READ_ONLY)
def get_pinout(lib_id: str, project_dir: str | None = None) -> dict:
    """Return a symbol's pins (number, name, type, unit, position).

    project_dir (the folder with the project's sym-lib-table) also resolves
    project-specific symbol libraries.
    """
    return library.get_pinout(lib_id, _resolve(project_dir) if project_dir else None)


@mcp.tool(annotations=READ_ONLY)
def get_footprint_info(footprint: str) -> dict:
    """Return footprint pads, courtyard items and 3D model paths."""
    return library.get_footprint_info(footprint)


@mcp.tool(annotations=READ_ONLY)
def list_libraries(kind: str = "symbols") -> dict:
    """List installed symbol or footprint libraries."""
    return library.list_libraries(kind)


@mcp.tool
def export_netlist(schematic_path: str, output_path: str | None = None, refresh: bool = True) -> dict:
    """Export a KiCad netlist from a schematic (kicad-cli headless)."""
    return kicad_cli.export_netlist(_resolve(schematic_path), output_path, refresh=refresh)


def _netlist_for(sch: Path, refresh: bool = True, expected_revision: str | None = None) -> dict:
    if expected_revision and not paths.revision_matches(sch, expected_revision):
        raise RuntimeError(
            "revision mismatch: schematic changed since it was read "
            f"(expected {expected_revision})"
        )
    netlist_path = paths.netlist_path_for(sch)
    meta_path = netlist_path.with_name(netlist_path.name + ".meta.json")
    source_rev = paths.file_revision(sch)
    stale = False
    if netlist_path.is_file():
        stale = netlist_path.stat().st_mtime_ns < sch.stat().st_mtime_ns
        if not stale and meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta_source = meta.get("source_revision", {}).get("sha256")
                stale = bool(meta_source and meta_source != source_rev.get("sha256"))
            except Exception:
                stale = True
    export = refresh or not netlist_path.is_file() or stale
    export_result = kicad_cli.export_netlist(sch, netlist_path, refresh=export)
    return {
        "netlist": str(netlist_path),
        "meta": export_result.get("meta"),
        "meta_path": str(meta_path),
        "exported": export_result.get("exported", export),
        "stale": stale,
        "source_revision": source_rev,
        "netlist_revision": export_result.get("revision") or paths.file_revision(netlist_path),
    }


@mcp.tool(
    annotations=READ_ONLY,
    output_schema=_object_schema(
        {
            "net_count": {"type": "integer"},
            "component_count": {"type": "integer"},
            "nets": _ARRAY_OBJECT,
            "components": _ARRAY_OBJECT,
            "netlist": {"type": "string"},
            "exported": {"type": "boolean"},
            "stale": {"type": "boolean"},
            "source_revision": _REVISION_SCHEMA,
            "netlist_revision": _REVISION_SCHEMA,
        }
    ),
)
def list_nets(
    schematic_path: str,
    refresh: bool = True,
    expected_revision: str | None = None,
) -> dict:
    """List all nets with pin-level connections from a fresh netlist export.

    refresh=True (default) always re-exports the netlist. Set refresh=False to
    reuse the cached netlist only when its mtime/hash matches the schematic.
    expected_revision refuses to read when the schematic SHA-256 changed.
    """
    sch = _resolve(schematic_path)
    netlist = _netlist_for(sch, refresh=refresh, expected_revision=expected_revision)
    data = sch_parser.read_netlist(netlist["netlist"])
    return {
        "net_count": len(data["nets"]),
        "component_count": len(data["components"]),
        "nets": data["nets"],
        "components": [
            {"ref": c["ref"], "value": c["value"], "footprint": c["footprint"]}
            for c in data["components"]
        ],
        "netlist": netlist["netlist"],
        "netlist_meta": netlist["meta"],
        "exported": netlist["exported"],
        "stale": netlist["stale"],
        "source_revision": netlist["source_revision"],
        "netlist_revision": netlist["netlist_revision"],
    }


@mcp.tool(annotations=READ_ONLY)
def trace_net(
    schematic_path: str,
    net_name: str,
    refresh: bool = True,
    expected_revision: str | None = None,
) -> dict:
    """Trace all pin connections for a specific net by name (case-insensitive substring match)."""
    sch = _resolve(schematic_path)
    netlist = _netlist_for(sch, refresh=refresh, expected_revision=expected_revision)
    data = sch_parser.read_netlist(netlist["netlist"])
    needle = net_name.lower()
    matches = [n for n in data["nets"] if n["name"] and needle in n["name"].lower()]
    return {
        "query": net_name,
        "matches": matches,
        "match_count": len(matches),
        "netlist": netlist["netlist"],
        "exported": netlist["exported"],
        "stale": netlist["stale"],
        "source_revision": netlist["source_revision"],
        "netlist_revision": netlist["netlist_revision"],
    }


@mcp.tool(annotations=READ_ONLY)
def trace_schematic_pin(
    schematic_path: str,
    ref: str,
    pin: str,
    refresh: bool = True,
    expected_revision: str | None = None,
) -> dict:
    """Return the net and all connected pins for one schematic symbol pin.

    This is the pin-first counterpart of ``trace_net`` and is useful for
    finding hidden connections (for example a connector power pin wired
    directly to a regulator output).
    """
    sch = _resolve(schematic_path)
    netlist = _netlist_for(sch, refresh=refresh, expected_revision=expected_revision)
    data = sch_parser.read_netlist(netlist["netlist"])
    for net in data["nets"]:
        for node in net.get("nodes", []):
            if str(node.get("ref")) == str(ref) and str(node.get("pin")) == str(pin):
                return {
                    "ref": ref,
                    "pin": str(pin),
                    "net": net["name"],
                    "nodes": net["nodes"],
                    "netlist": netlist["netlist"],
                    "exported": netlist["exported"],
                    "stale": netlist["stale"],
                    "source_revision": netlist["source_revision"],
                    "netlist_revision": netlist["netlist_revision"],
                }
    return {
        "ref": ref,
        "pin": str(pin),
        "error": "pin_not_found",
        "netlist": netlist["netlist"],
        "exported": netlist["exported"],
        "stale": netlist["stale"],
        "source_revision": netlist["source_revision"],
        "netlist_revision": netlist["netlist_revision"],
    }


@mcp.tool(annotations=READ_ONLY)
def netlist_diff(old_netlist_path: str, new_netlist_path: str) -> dict:
    """Compare two KiCad netlist files and report added/removed/changed nets."""
    return sch_parser.diff_netlists(
        _resolve(old_netlist_path), _resolve(new_netlist_path)
    )


@mcp.tool(annotations=READ_ONLY)
def run_erc(
    schematic_path: str,
    report_dir: str | None = None,
    offset: int = 0,
    limit: int = 200,
    severity: str | None = None,
    type_filter: str | None = None,
    net: str | None = None,
    include_items: bool = True,
    summary_only: bool = False,
    ctx: Context | None = None,
) -> dict:
    """Run ERC and return structured, paginated violations.

    severity/type_filter/net accept comma-separated or substring values.
    limit=0 returns every matching row. summary_only omits the rows and keeps
    the summary, counts and report path.
    """
    if ctx is not None:
        ctx.report_progress(0, 100, "running ERC")
    result = kicad_cli.run_erc(
        _resolve(schematic_path),
        report_dir,
        offset=offset,
        limit=limit,
        severity=severity,
        type_filter=type_filter,
        net=net,
        include_items=include_items,
        summary_only=summary_only,
    )
    if ctx is not None:
        ctx.report_progress(100, 100, "ERC complete")
    return result


@mcp.tool(
    annotations=READ_ONLY,
    output_schema=_object_schema(
        {
            "command": {"type": "string"},
            "source": {"type": "string"},
            "source_revision": _REVISION_SCHEMA,
            "report": {"type": "string"},
            "report_revision": _REVISION_SCHEMA,
            "counts": {"type": "object", "additionalProperties": True},
            "summary": {"type": "object", "additionalProperties": True},
            "violations": _ARRAY_OBJECT,
            "unconnected_items": _ARRAY_OBJECT,
            "page": {"type": "object", "additionalProperties": True},
            "unconnected_page": {"type": "object", "additionalProperties": True},
        }
    ),
)
def run_drc(
    pcb_path: str,
    report_dir: str | None = None,
    schematic_parity: bool = False,
    refill_first: bool = False,
    offset: int = 0,
    limit: int = 200,
    severity: str | None = None,
    type_filter: str | None = None,
    net: str | None = None,
    include_items: bool = True,
    summary_only: bool = False,
    ctx: Context | None = None,
) -> dict:
    """Run DRC and return structured, paginated violations.

    Each violation carries id/severity/type/nets/items (uuid, pos_mm, net).
    limit=0 returns every matching row; summary_only omits the rows.
    """
    pcb = _resolve(pcb_path)
    refill = None
    if refill_first:
        if ctx is not None:
            ctx.report_progress(0, 100, "refilling zones")
        refill = pcb_edit.refill_zones(pcb, backup=False)
    if ctx is not None:
        ctx.report_progress(10, 100, "running DRC")
    result = kicad_cli.run_drc(
        pcb,
        report_dir,
        schematic_parity=schematic_parity,
        offset=offset,
        limit=limit,
        severity=severity,
        type_filter=type_filter,
        net=net,
        include_items=include_items,
        summary_only=summary_only,
    )
    if refill is not None:
        result["refill"] = refill.get("result") if refill.get("ok") else refill
    if ctx is not None:
        ctx.report_progress(100, 100, "DRC complete")
    return result


@mcp.tool(annotations=READ_ONLY)
def export_gerbers(
    pcb_path: str,
    output_dir: str | None = None,
    layers: str | None = None,
    profile: str | None = None,
    board_plot_params: bool = False,
    check_zones: bool = False,
) -> dict:
    """Export Gerber files from a PCB.

    layers is a comma-separated list. profile='standard' selects the
    manufacturing layer set (no Adhesive/Courtyard/Fab/Margin/User layers) and
    automatically includes every inner copper layer (In1.Cu, In2.Cu, ...).
    layers=None with profile=None keeps kicad-cli's default (all layers).
    The result includes a manifest and stale_files for output cleanup.
    """
    return kicad_cli.export_gerbers(
        _resolve(pcb_path),
        output_dir,
        layers,
        profile=profile,
        board_plot_params=board_plot_params,
        check_zones=check_zones,
    )


@mcp.tool(annotations=READ_ONLY)
def export_drill(
    pcb_path: str,
    output_dir: str | None = None,
    generate_map: bool = False,
    map_format: str = "pdf",
    separate_th: bool = False,
    generate_report: bool = False,
    report_path: str | None = None,
) -> dict:
    """Export Excellon drill files from a PCB.

    When ``generate_map`` is true, ``map_format`` must be one of
    ``pdf``, ``gerberx2``, ``ps``, ``dxf`` or ``svg``.
    """
    return kicad_cli.export_drill(
        _resolve(pcb_path),
        output_dir,
        generate_map,
        map_format=map_format,
        separate_th=separate_th,
        generate_report=generate_report,
        report_path=report_path,
    )


@mcp.tool(annotations=READ_ONLY)
def export_bom(
    schematic_path: str,
    output_path: str | None = None,
    exclude_power: bool = True,
    exclude_dnp: bool = False,
    fields: str | None = None,
    labels: str | None = None,
    group_by: str = "Value",
) -> dict:
    """Export a grouped CSV BOM.

    PWR_FLAG symbols are removed by default. exclude_dnp=True also removes
    DNP rows. fields/labels allow MPN and supplier columns.
    """
    return kicad_cli.export_bom(
        _resolve(schematic_path),
        output_path,
        exclude_power=exclude_power,
        exclude_dnp=exclude_dnp,
        fields=fields,
        labels=labels,
        group_by=group_by,
    )


@mcp.tool(annotations=READ_ONLY)
def export_step(
    pcb_path: str,
    output_path: str | None = None,
    subst_models: bool = True,
    no_dnp: bool = False,
    include_tracks: bool = False,
    include_zones: bool = False,
) -> dict:
    """Export a STEP model from a PCB (kicad-cli pcb export step)."""
    return kicad_cli.export_step(
        _resolve(pcb_path),
        output_path,
        subst_models=subst_models,
        no_dnp=no_dnp,
        include_tracks=include_tracks,
        include_zones=include_zones,
    )


@mcp.tool(annotations=READ_ONLY)
def export_pdf(
    source_path: str,
    output_path: str | None = None,
    layers: str | None = None,
    mode: str = "single",
    black_and_white: bool = False,
) -> dict:
    """Export a PCB or schematic PDF. The source suffix selects the command."""
    return kicad_cli.export_pdf(
        _resolve(source_path),
        output_path,
        layers=layers,
        mode=mode,
        black_and_white=black_and_white,
    )


@mcp.tool(annotations=WRITE)
def bom_enrich(
    schematic_path: str,
    output_path: str | None = None,
    database_path: str | None = None,
    exclude_power: bool = True,
    exclude_dnp: bool = False,
) -> dict:
    """Export an enriched BOM with MPN/Manufacturer/Supplier/Stock/Alternate.

    database_path may be a CSV or JSON keyed by MPN or Value. Missing MPNs and
    duplicate MPNs are reported.
    """
    return bom.bom_enrich(
        _resolve(schematic_path),
        output_path,
        database_path=database_path,
        exclude_power=exclude_power,
        exclude_dnp=exclude_dnp,
    )


@mcp.tool(annotations=READ_ONLY)
def bom_validate_mpn(bom_path: str) -> dict:
    """Validate that a BOM has an MPN column with no missing or duplicate MPNs."""
    return bom.bom_validate_mpn(_resolve(bom_path))


@mcp.tool(annotations=WRITE_NET)
def prepare_orderable_bom(
    schematic_path: str,
    limit: int = 100,
    apply: bool = False,
    strict: bool = False,
    allow_generic: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    confirm: bool = False,
    expected_revision: str | None = None,
    verify_details: bool = False,
    selected_codes: dict[str, str] | None = None,
) -> dict:
    """Search LCSC for every schematic component and optionally write orderable part metadata.

    Reads the schematic, groups components by value/footprint/MPN/LCSC, searches
    LCSC for each group, and classifies it as orderable, needs_review, low_stock,
    not_found or not_orderable against the BOM quantity. With apply=True it writes
    LCSC, MPN, Manufacturer, Supplier, Supplier Part, Stock and Datasheet
    properties back to every symbol in the group in one save.

    strict=True blocks all writes unless every group is exactly orderable.
    Generic-value matches stay needs_review; use allow_generic=True to apply them
    when the selected candidate has enough stock. Use check_orderable_bom for a
    read-only report.
    """
    if apply:
        _require_confirm(confirm, "prepare_orderable_bom")
    return sourcing.prepare_orderable_bom(
        _resolve(schematic_path),
        limit=limit,
        apply=apply,
        strict=strict,
        allow_generic=allow_generic,
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
        verify_details=verify_details,
        selected_codes=selected_codes,
    )


@mcp.tool(annotations=READ_ONLY_NET)
def check_orderable_bom(
    schematic_path: str,
    limit: int = 100,
    verify_details: bool = False,
) -> dict:
    """Read-only LCSC sourcing report for a schematic (no schematic writes)."""
    return sourcing.prepare_orderable_bom(
        _resolve(schematic_path),
        limit=limit,
        apply=False,
        strict=False,
        allow_generic=False,
        verify_details=verify_details,
    )


@mcp.tool(annotations=WRITE_NET)
def apply_lcsc_to_schematic(
    schematic_path: str,
    ref: str,
    lcsc_code: str,
    backup: bool = True,
    dry_run: bool = False,
    confirm: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set LCSC/MPN/Manufacturer/Supplier/Stock properties for one symbol from an LCSC code."""
    _require_confirm(confirm, "apply_lcsc_to_schematic")
    detail = lcsc.product(_LC_SESSION, lcsc_code)
    properties = {
        "LCSC": detail.get("code") or lcsc_code,
        "MPN": detail.get("model") or "",
        "Manufacturer": detail.get("brand") or "",
        "Supplier": "LCSC",
        "Supplier Part": detail.get("code") or lcsc_code,
        "Stock": str(detail.get("stock") if detail.get("stock") is not None else ""),
    }
    if detail.get("pdf_url"):
        properties["Datasheet"] = detail["pdf_url"]
    result = sch_edit.sch_set_properties(
        _resolve(schematic_path),
        [{"ref": ref, "properties": properties}],
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )
    result.update({"ref": ref, "lcsc": detail.get("code"), "mpn": detail.get("model")})
    return result


@mcp.tool(annotations=WRITE)
def apply_lcsc_bom_to_schematic(
    schematic_path: str,
    bom_path: str,
    backup: bool = True,
    dry_run: bool = False,
    confirm: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Apply LCSC/MPN/Manufacturer metadata from a BOM file to schematic symbols.

    Accepts JLCPCB/LCSC BOM columns (Designator/Refs + LCSC Part #) and the
    LCSC template where Customer Part Number holds the designators. All matched
    symbols are updated in one save; unmatched refs are reported in skipped.
    """
    _require_confirm(confirm, "apply_lcsc_bom_to_schematic")
    return sourcing.apply_lcsc_bom_to_schematic(
        _resolve(schematic_path),
        _resolve(bom_path),
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=READ_ONLY_NET)
def check_orderable_pcb_bom(
    pcb_path: str,
    limit: int = 100,
    verify_details: bool = False,
) -> dict:
    """Read-only LCSC sourcing report for a PCB (no PCB writes).

    Uses footprint Value/Footprint and optional LCSC/MPN fields; mounting holes
    and footprints excluded from POS files are skipped.
    """
    return sourcing.check_orderable_pcb_bom(
        _resolve(pcb_path), limit=limit, verify_details=verify_details
    )


@mcp.tool(annotations=WRITE)
def apply_lcsc_bom_to_pcb(
    pcb_path: str,
    bom_path: str,
    backup: bool = True,
    dry_run: bool = False,
    confirm: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Apply LCSC/MPN/Manufacturer metadata from a BOM file to PCB footprints.

    Accepts the same BOM columns as apply_lcsc_bom_to_schematic. Each matched
    footprint gets LCSC, Supplier, Supplier Part and, when present, MPN,
    Manufacturer and Stock fields. All footprints are updated in one pcbnew
    batch save.
    """
    _require_confirm(confirm, "apply_lcsc_bom_to_pcb")
    return sourcing.apply_lcsc_bom_to_pcb(
        _resolve(pcb_path),
        _resolve(bom_path),
        backup=backup,
        dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def manufacturing_profile(
    pcb_path: str,
    schematic_path: str | None = None,
    output_dir: str | None = None,
    profile: str = "generic",
    layers: list[str] | None = None,
    include_step: bool = True,
    include_pdf: bool = True,
    include_bom: bool = True,
    include_cpl: bool = True,
    refill_first: bool = False,
    ctx: Context | None = None,
) -> dict:
    """Export Gerbers/drill/POS/BOM/CPL/STEP/PDF and a SHA-256 manifest.

    The standard layer set excludes Adhesive/Courtyard/Fab/Margin/User.  The
    CPL export includes the vendor rotation corrections and a polarity audit.
    """
    if ctx is not None:
        ctx.report_progress(0, 100, "exporting manufacturing files")
    result = manufacturing.manufacturing_profile(
        _resolve(pcb_path),
        schematic_path=_resolve(schematic_path) if schematic_path else None,
        output_dir=output_dir,
        profile=profile,
        layers=layers,
        include_step=include_step,
        include_pdf=include_pdf,
        include_bom=include_bom,
        include_cpl=include_cpl,
        refill_first=refill_first,
    )
    if ctx is not None:
        ctx.report_progress(100, 100, "manufacturing profile complete")
    return result


@mcp.tool(annotations=READ_ONLY)
def verify_manufacturing_output(output_dir: str, manifest_path: str | None = None) -> dict:
    """Verify a manufacturing manifest: missing files, checksum mismatches, extras."""
    return manufacturing.verify_manufacturing_output(_resolve(output_dir), manifest_path)


@mcp.tool(annotations=READ_ONLY)
def doctor() -> dict:
    """Check kicad-cli, pcbnew, IPC, libraries, temp-dir writes and S-expression round-trip."""
    return diagnostics.doctor()


@mcp.tool
def self_test(ctx: Context | None = None) -> dict:
    """Run a small end-to-end test on a temporary copy of the KiCad demo project."""
    if ctx is not None:
        ctx.report_progress(0, 100, "starting self test")
    result = diagnostics.self_test()
    if ctx is not None:
        ctx.report_progress(100, 100, "self test complete")
    return result


@mcp.tool
def export_pos(pcb_path: str, output_path: str | None = None) -> dict:
    """Export component placement (pick & place) CSV from a PCB."""
    return kicad_cli.export_pos(_resolve(pcb_path), output_path)


@mcp.tool
def export_cpl(
    pcb_path: str,
    output_path: str | None = None,
    bom_path: str | None = None,
    schematic_path: str | None = None,
    origin: str = "aux",
    include_tht: bool = False,
    rotation_map_path: str | None = None,
    strict: bool = False,
) -> dict:
    """Export a JLCPCB-ready CPL with rotation corrections and a polarity audit.

    ``origin`` is ``aux`` (KiCad auxiliary/drill origin, Y-up; matches the
    Gerbers) or ``lower-left``.  The rotation applies the bottom-side mirror
    and the vendor correction database, plus per-footprint ``FT Rotation
    Offset`` / ``Rotation Offset`` fields.  The report lists every polarized
    or pin-1 footprint with its pad-1 net, pad-1 board/view position and the
    correction applied, and flags footprints whose vendor zero orientation is
    unknown.  ``bom_path`` enables a BOM/CPL designator match; ``strict``
    raises on a blocking mismatch.
    """
    return cpl.export_cpl(
        _resolve(pcb_path),
        output_path=_resolve(output_path) if output_path else None,
        bom_path=_resolve(bom_path) if bom_path else None,
        schematic_path=_resolve(schematic_path) if schematic_path else None,
        origin=origin,
        include_tht=include_tht,
        rotation_map_path=_resolve(rotation_map_path) if rotation_map_path else None,
        strict=strict,
    )


@mcp.tool(annotations=READ_ONLY)
def verify_cpl(
    pcb_path: str,
    cpl_path: str,
    bom_path: str | None = None,
    schematic_path: str | None = None,
    origin: str = "auto",
    include_tht: bool = False,
    position_tolerance_mm: float = 0.01,
    rotation_tolerance_deg: float = 0.1,
    cpl_format: str = "auto",
    units: str = "mm",
    strict: bool = False,
    check_lcsc: bool = False,
    lcsc_timeout_s: float = 20.0,
    rotation_map_path: str | None = None,
) -> dict:
    """Verify a CPL file against the PCB, BOM and optional schematic netlist.

    Checks designator coverage, duplicates, mid X/Y, rotation (bottom-side
    mirror + vendor correction), layer, and pin-1/polarity orientation.  The
    CPL format is auto-detected (JLCPCB ``Designator/Mid X/Mid Y`` or KiCad
    POS ``Ref/PosX/PosY``); ``origin="auto"`` selects the aux or lower-left
    frame by best position fit.  ``no_rotation_correction`` items are
    warnings for the assembly preview, not blocking errors.  When
    ``check_lcsc=True`` and ``bom_path`` is given, each SMT rotation is also
    verified against the LCSC/EasyEDA footprint geometry; mismatches are
    returned as blocking ``lcsc_rotation_mismatch`` errors with a suggested
    ``FT Rotation Offset`` delta.
    """
    return cpl.verify_cpl(
        _resolve(pcb_path),
        _resolve(cpl_path),
        bom_path=_resolve(bom_path) if bom_path else None,
        schematic_path=_resolve(schematic_path) if schematic_path else None,
        origin=origin,
        include_tht=include_tht,
        position_tolerance_mm=position_tolerance_mm,
        rotation_tolerance_deg=rotation_tolerance_deg,
        cpl_format=cpl_format,
        units=units,
        strict=strict,
        check_lcsc=check_lcsc,
        lcsc_timeout_s=lcsc_timeout_s,
        rotation_map_path=_resolve(rotation_map_path) if rotation_map_path else None,
    )


@mcp.tool
def render_pcb(pcb_path: str, output_png: str | None = None, width: int = 1280, height: int = 720) -> dict:
    """Render a PCB to a PNG image (3D view via kicad-cli)."""
    return kicad_cli.render_pcb(_resolve(pcb_path), output_png, width, height)


@mcp.tool(
    annotations=READ_ONLY,
    output_schema=_object_schema(
        {
            "file": {"type": "string"},
            "revision": _REVISION_SCHEMA,
            "board_thickness_mm": {"type": ["number", "null"]},
            "stackup": {"type": ["array", "null"], "items": {"type": "object"}},
            "netclasses": _ARRAY_OBJECT,
            "layers": {"type": "array", "items": {"type": "string"}},
            "copper_layers": {"type": "integer"},
            "nets": {"type": "array", "items": {"type": "string"}},
            "net_count": {"type": "integer"},
            "unconnected_pads": _ARRAY_OBJECT,
            "unconnected_pad_count": {"type": "integer"},
            "stats": {"type": "object", "additionalProperties": True},
            "footprints": _ARRAY_OBJECT,
            "board_size": {"type": ["object", "null"], "additionalProperties": True},
        }
    ),
)
def get_board_info(
    pcb_path: str,
    include_schematic_nets: bool = False,
    refresh_netlist: bool = False,
) -> dict:
    """Inspect a PCB file: nets, thickness, stackup, netclasses, footprints, counts and board size.

    KiCad 10 stores net names on pads/tracks/vias/zones; the parser handles
    both that form and the KiCad 7-9 root net table. include_schematic_nets
    merges the matching schematic netlist (52 nets in the v5 project) and
    reports the unconnected pseudo-nets.
    """
    return board_parser.read_board(
        _resolve(pcb_path),
        include_schematic_nets=include_schematic_nets,
        refresh_netlist=refresh_netlist,
    )


@mcp.tool(annotations=READ_ONLY)
def get_board_footprint_info(pcb_path: str, ref: str) -> dict:
    """Read a board footprint (not a library footprint): pads, nets, attributes, fields and bbox.

    Use this for a placed reference such as ``R16`` or ``J4``.  For a library
    footprint definition use ``get_footprint_info``.  Legacy full-profile tool;
    prefer ``board_footprint`` in the core profile.
    """
    return board_service.footprint(_resolve(pcb_path), ref)["data"]


@mcp.tool(annotations=READ_ONLY)
def get_pad_info(pcb_path: str, ref: str) -> dict:
    """Read the pads of one placed footprint: number, net, type, size, drill and zone connection.

    Legacy full-profile tool; prefer ``board_footprint`` in the core profile.
    """
    data = board_service.footprint(_resolve(pcb_path), ref)["data"]
    return {"reference": data.get("reference"), "pads": data.get("pads")}


@mcp.tool(annotations=READ_ONLY)
def list_tracks(
    pcb_path: str,
    net: str | None = None,
    layer: str | None = None,
    bbox: list[float] | None = None,
) -> dict:
    """List tracks and vias with UUIDs, nets, layers, widths and endpoints.

    ``bbox`` is ``[min_x, min_y, max_x, max_y]`` in mm.  This is the headless
    counterpart of the IPC item list; it does not need the KiCad GUI.
    """
    return pcb_edit.list_tracks(_resolve(pcb_path), net=net, layer=layer, bbox=bbox)


@mcp.tool(annotations=READ_ONLY)
def get_footprint_bbox(pcb_path: str, ref: str) -> dict:
    """Read a placed footprint's position, orientation, layer and bounding box."""
    return pcb_edit.footprint_bbox(_resolve(pcb_path), ref)


@mcp.tool(annotations=READ_ONLY)
def mechanical_check(pcb_path: str, min_edge_clearance_mm: float = 0.5) -> dict:
    """Check courtyards, 3D model presence, edge clearance and connector access.

    Connector access is a position/edge heuristic, not a 3D clearance simulation.
    """
    return mechanical.mechanical_check(_resolve(pcb_path), min_edge_clearance_mm)


@mcp.tool(annotations=READ_ONLY)
def check_courtyard(pcb_path: str) -> dict:
    """Detect courtyard overlaps, missing courtyards and courtyards outside the board."""
    return mechanical.check_courtyard(_resolve(pcb_path))


@mcp.tool(annotations=READ_ONLY)
def check_3d_models(pcb_path: str) -> dict:
    """List missing 3D model files and footprints without a model."""
    return mechanical.check_3d_models(_resolve(pcb_path))


@mcp.tool(annotations=READ_ONLY)
def board_edge_clearance(pcb_path: str, min_mm: float = 0.5) -> dict:
    """Report pads/tracks/vias/courtyards within min_mm of the board edge."""
    return mechanical.board_edge_clearance(_resolve(pcb_path), min_mm)


@mcp.tool(annotations=READ_ONLY)
def check_component_overlaps(pcb_path: str, min_gap_mm: float = 0.0) -> dict:
    """Detect physical component body overlaps and near-touches.

    Body boxes use each footprint's 3D model vertex bounding box (leads included)
    when it is consistent with the fab outline, otherwise its fab outline, then
    its pads. Same-side pairs whose body boxes intersect are reported as
    body_overlaps. With min_gap_mm > 0, remaining pairs closer than that are
    listed as close_pairs. Courtyard overlaps where the bodies do NOT touch are
    returned separately as cosmetic.
    """
    return mechanical.check_component_overlaps(_resolve(pcb_path), min_gap_mm)


@mcp.tool(annotations=READ_ONLY)
def check_silk_overlaps(
    pcb_path: str, min_gap_mm: float = 0.0, include_text: bool = True
) -> dict:
    """Detect silkscreen overlaps, coincident duplicates, close pairs and silk over pads.

    Checks footprint silk graphics, visible text fields (Reference, Value and
    custom properties such as LCSC/MPN) and board-level silk texts on the same
    side. silk_duplicates are coincident items (stacked labels), silk_overlaps
    are partial intersections, silk_close_pairs are non-touching items closer
    than min_gap_mm, and silk_over_pads are silk items crossing a pad.
    """
    return mechanical.check_silk_overlaps(
        _resolve(pcb_path), min_gap_mm, include_text
    )


@mcp.tool(annotations=READ_ONLY)
def pcb_revision(pcb_path: str) -> dict:
    """Return mtime/size/SHA-256 revision for a PCB (use as expected_revision)."""
    return pcb_edit.pcb_revision(_resolve(pcb_path))


@mcp.tool(
    annotations=WRITE,
    output_schema=_object_schema(
        {
            "ok": {"type": "boolean"},
            "dry_run": {"type": "boolean"},
            "result": {"type": "object", "additionalProperties": True},
            "backup": {"type": ["string", "null"]},
            "revision": _REVISION_SCHEMA,
        }
    ),
)
def pcb_batch(
    pcb_path: str,
    operations: list[dict],
    dry_run: bool = False,
    backup: bool = True,
    expected_revision: str | None = None,
    refill: bool = False,
    confirm: bool = False,
    ctx: Context | None = None,
) -> dict:
    """Apply PCB operations in one transaction.

    Supported kinds and their parameters:

    - ``add_tracks``: points ([[x,y],...]), layer, width, net (must exist)
    - ``add_via``: x, y, net (must exist), diameter, drill
    - ``delete_tracks``: uuids
    - ``trim_track``: uuid, from_mm, to_mm, keep_mm (optional)
    - ``set_track``: uuid, start_mm, end_mm
    - ``set_track_width``: width, and uuids, or net/layer filters
    - ``set_pad_net``: ref, pad, net
    - ``set_footprint_value``: ref, value
    - ``set_footprint_fields``: ref, fields, visible
    - ``replace_footprint``: ref, lib_path, name, lib_id, keep_value, transfer_nets, value
    - ``place_footprint``: lib_path, name, lib_id, reference, value, x, y, layer,
      rotation, pad_nets ({"1": "GND"}). A footprint placed on ``B.Cu`` is flipped
      so pads and graphics move to the back layers.
    - ``delete_footprint``: ref
    - ``move_board_text``: uuid, x, y, rotation
    - ``delete_board_text``: uuid
    - ``set_zone_connection``: mode (full/thermal/none/tht_thermal/inherited),
      target (pad: ref/pad, or zone: zone_index)
    - ``add_zone``: net, layers, points, priority, clearance, min_thickness,
      fill_mode, pad_connection, island_removal, min_island_area_mm2
    - ``add_keepout``: layers, points, tracks, vias, pads, zone_fills, footprints
    - ``set_zone_priority``: zone_index, priority
    - ``remove_islands``: net, mode, min_area_mm2
    - ``delete_zone``: zone_index
    - ``refill``: no parameters

    All copper layers (F.Cu, In1.Cu..In30.Cu, B.Cu) are accepted. The board is
    edited on a local staging copy and saved once; any failure leaves the
    original untouched. dry_run returns the planned result without writing. In
    safe mode, confirm=True is required unless dry_run is used.
    """
    if not dry_run:
        _require_confirm(confirm, "pcb_batch")
    if ctx is not None:
        ctx.report_progress(0, 100, "applying PCB batch")
    result = pcb_edit.pcb_batch(
        _resolve(pcb_path),
        operations,
        dry_run=dry_run,
        backup=backup,
        expected_revision=expected_revision,
        refill=refill,
    )
    if ctx is not None:
        ctx.report_progress(100, 100, "PCB batch complete")
    return result


@mcp.tool(annotations=WRITE)
def set_pad_net(
    pcb_path: str,
    ref: str,
    pad: str,
    net: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Assign a pad to a net by footprint reference and pad number."""
    return pcb_edit.set_pad_net(
        _resolve(pcb_path), ref, pad, net,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def set_footprint_value(
    pcb_path: str,
    ref: str,
    value: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set a footprint's Value field."""
    return pcb_edit.set_footprint_value(
        _resolve(pcb_path), ref, value,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def replace_footprint(
    pcb_path: str,
    ref: str,
    footprint: str,
    keep_value: bool = True,
    transfer_nets: bool = True,
    value: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Replace a footprint, preserving position/orientation and pad nets by number.

    footprint accepts 'Library:Footprint' or a path to a .kicad_mod file.
    """
    return pcb_edit.replace_footprint(
        _resolve(pcb_path), ref, footprint,
        keep_value=keep_value, transfer_nets=transfer_nets, value=value,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def replace_footprints(
    pcb_path: str,
    replacements: list[dict],
    keep_value: bool = True,
    transfer_nets: bool = True,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Replace several footprints in one board load/save.

    Each entry is ``{ref, footprint, value?, keep_value?, transfer_nets?}``;
    footprint accepts 'Library:Footprint' or a .kicad_mod path.
    """
    return pcb_edit.replace_footprints(
        _resolve(pcb_path), replacements,
        keep_value=keep_value, transfer_nets=transfer_nets,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def move_footprint(
    pcb_path: str,
    ref: str,
    x_mm: float | None = None,
    y_mm: float | None = None,
    rotation: float | None = None,
    layer: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Move/rotate/flip a placed footprint.

    Omitted coordinates keep the current value.  ``rotation`` is absolute in
    degrees (counter-clockwise), not a delta.  Passing ``layer`` moves the
    footprint to F.Cu or B.Cu and flips pads/graphics to that side.
    """
    return pcb_edit.move_footprint(
        _resolve(pcb_path), ref, x_mm=x_mm, y_mm=y_mm, rotation=rotation,
        layer=layer, backup=backup, dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def set_footprint_attributes(
    pcb_path: str,
    ref: str,
    attributes: list[str],
    mode: str = "add",
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add, remove or set footprint attribute flags.

    Attributes: through_hole, smd, exclude_from_pos_files, exclude_from_bom,
    board_only, dnp.  ``mode`` is add, remove or set.  This is the bulk fix for
    older footprints whose THT/SMD flag was never written, which otherwise
    breaks CPL THT filtering and BOM parity.
    """
    return pcb_edit.set_footprint_attributes(
        _resolve(pcb_path), ref, attributes, mode=mode,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def set_footprint_lib_id(
    pcb_path: str,
    ref: str,
    lib_id: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Change a placed footprint's library id without touching its geometry or pads."""
    return pcb_edit.set_footprint_lib_id(
        _resolve(pcb_path), ref, lib_id,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def set_via_size(
    pcb_path: str,
    uuids: list[str] | None = None,
    net: str | None = None,
    diameter: float | None = None,
    drill: float | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Resize vias by UUID list or by net; diameter/drill are in mm.

    With no UUIDs, every via on ``net`` (or every via when net is omitted) is
    changed.  Tracks are never modified.
    """
    return pcb_edit.set_via_size(
        _resolve(pcb_path), uuids=uuids, net=net, diameter=diameter, drill=drill,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def clear_routing(
    pcb_path: str,
    net: str | None = None,
    layer: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Remove tracks (and vias when no layer filter is given).

    Zones and footprints are left untouched.  With no filter the whole routing
    is cleared, which is the batch replacement for deleting tracks one by one
    before a fresh Freerouting pass.
    """
    return pcb_edit.clear_routing(
        _resolve(pcb_path), net=net, layer=layer,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def add_board_text(
    pcb_path: str,
    text: str,
    x_mm: float,
    y_mm: float,
    layer: str = "F.SilkS",
    size_mm: float = 1.0,
    thickness_mm: float = 0.15,
    rotation: float = 0.0,
    mirror: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add board-level text to a silkscreen, fab or copper layer.

    Use this for polarity marks (+/−), connector labels and revision text; it
    is a PCB_TEXT item, not a footprint field.
    """
    return pcb_edit.add_board_text(
        _resolve(pcb_path), text, x_mm, y_mm, layer=layer,
        size_mm=size_mm, thickness_mm=thickness_mm, rotation=rotation,
        mirror=mirror, backup=backup, dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def move_board_text(
    pcb_path: str,
    uuid: str,
    x_mm: float | None = None,
    y_mm: float | None = None,
    rotation: float | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Move/rotate an existing board-level text by UUID."""
    return pcb_edit.move_board_text(
        _resolve(pcb_path), uuid, x_mm=x_mm, y_mm=y_mm, rotation=rotation,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def delete_board_text(
    pcb_path: str,
    uuid: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Delete an existing board-level text by UUID."""
    return pcb_edit.delete_board_text(
        _resolve(pcb_path), uuid, backup=backup, dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def widen_net(
    pcb_path: str,
    net: str,
    width_mm: float,
    layer: str | None = None,
    min_width_mm: float | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set the width of every track on a net, optionally on one layer.

    ``min_width_mm`` skips tracks already wider than that value so a power
    widening pass never narrows a fat segment.
    """
    return pcb_edit.widen_net(
        _resolve(pcb_path), net, width_mm, layer=layer,
        min_width_mm=min_width_mm,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def fix_starved_thermals(
    pcb_path: str,
    net: str = "GND",
    refs: list[str] | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set pads on a net to a full zone connection (no thermal spokes).

    This is the bulk fix for starved GND thermals; every changed pad is
    reported so the caller can verify the affected footprints.
    """
    return pcb_edit.fix_starved_thermals(
        _resolve(pcb_path), net=net, refs=refs,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def place_footprint(
    pcb_path: str,
    footprint: str,
    reference: str,
    value: str,
    x_mm: float,
    y_mm: float,
    layer: str = "F.Cu",
    rotation: float = 0.0,
    pad_nets: dict | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Place a footprint from a KiCad library onto a PCB."""
    return pcb_edit.place_footprint(
        _resolve(pcb_path), footprint, reference, value, x_mm, y_mm,
        layer=layer, rotation=rotation, pad_nets=pad_nets,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def delete_footprint(
    pcb_path: str,
    ref: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Delete a footprint by reference designator.

    Uses a staged pcbnew process; the board is replaced atomically after the
    footprint is removed.
    """
    return pcb_edit.delete_footprint(
        _resolve(pcb_path), ref,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def set_track_width(
    pcb_path: str,
    width: float,
    uuids: list[str] | None = None,
    net: str | None = None,
    layer: str | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set track/via width by UUID list, or by net and/or layer.

    Without ``uuids`` every track/via matching ``net``/``layer`` is changed.
    """
    return pcb_edit.set_track_width(
        _resolve(pcb_path), width, uuids=uuids, net=net, layer=layer,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def export_dsn(pcb_path: str, dsn_path: str) -> dict:
    """Export a Specctra DSN file for an external autorouter.

    The board is staged with its .kicad_pro so netclasses in the DSN match the
    KiCad project instead of the board's embedded defaults.
    """
    return pcb_edit.export_dsn(_resolve(pcb_path), _resolve(dsn_path))


@mcp.tool(annotations=WRITE)
def import_ses(
    pcb_path: str,
    ses_path: str,
    backup: bool = True,
    expected_revision: str | None = None,
) -> dict:
    """Import a Specctra SES routing result into the board."""
    return pcb_edit.import_ses(
        _resolve(pcb_path), _resolve(ses_path),
        backup=backup, expected_revision=expected_revision,
    )


@mcp.tool(annotations=READ_ONLY)
def check_autorouter() -> dict:
    """Check Freerouting 2.6.0+ and Java 25+ readiness with install guidance.

    Use this before ``autoroute``.  ``ok:false`` means the JAR is missing or
    older than 2.6.0, or Java is older than 25; follow ``install_guide``.
    ``install_source`` is ``git`` when the JAR was built by
    ``scripts/install_freerouting_from_git.ps1`` (metadata in ``install``),
    otherwise ``kicad-plugin``, ``managed`` or ``override``.
    ``autoroute`` refuses to run with an older JAR.
    """
    return freerouting.check_autorouter()


@mcp.tool(annotations=WRITE)
def autoroute(
    pcb_path: str,
    passes: int = 100,
    timeout_seconds: float = 600.0,
    dsn_path: str | None = None,
    ses_path: str | None = None,
    backup: bool = True,
    use_project_rules: bool = True,
    ignore_net_classes: list[str] | None = None,
    priority_net_classes: list[str] | None = None,
    via_costs: int | None = None,
    plane_via_costs: int | None = None,
    plane_nets: list[str] | None = None,
    optimizer_enabled: bool = True,
    optimizer_patience: str | None = "balanced",
    optimizer_max_passes: int | None = None,
    optimizer_improvement_threshold: float | None = None,
    optimizer_via_nudge: bool = False,
    plane_as_priority: bool = False,
    plane_share_gap_um: int | None = None,
    stagnation_pass_limit: int | None = None,
    max_threads: int | None = None,
    seed: int | None = None,
    refill: bool = True,
    disable_analytics: bool = True,
    language: str = "en",
    confirm: bool = False,
) -> dict:
    r"""Route a PCB with Freerouting 2.6.0 and import the SES result.

    Exports a Specctra DSN, runs the Freerouting 2.6.0 executable JAR with a
    Java 25+ runtime, imports the SES back into the board, and (by default)
    refills copper zones. The JAR is auto-detected from the MCP-managed Git
    install (``%USERPROFILE%\.kicad-mcp\freerouting``) or the official KiCad
    plugin; override with FREEROUTING_JAR and FREEROUTING_JAVA. The tool
    refuses a JAR older than 2.6.0; run ``check_autorouter`` first.

    Recommended usage:
    - ``use_project_rules=True`` (default) passes the DSN plus the
      ``.kicad_pcb`` / ``.kicad_pro`` / ``.kicad_dru`` files, so Freerouting
      honours zone clearances, copper-to-edge/hole clearances, minimum track
      width and KiCad custom rules (the DSN alone carries net-class clearances
      only).
    - ``ignore_net_classes=["GND"]`` when GND is handled by copper zones;
      ``priority_net_classes`` routes critical nets (USB, analog) first.
    - ``plane_as_priority=True`` routes plane-net SMD pads to their plane first
      (useful for GND pours); ``plane_share_gap_um`` lets adjacent plane pads
      share one via.
    - ``optimizer_patience`` is ``balanced`` (default), ``patient`` (congested
      boards) or ``exhaustive`` (quality, long runtime). ``optimizer_via_nudge``
      can reduce vias further.
    - ``refill=True`` refills zones after import; run ``run_drc`` afterwards.
    - ``seed`` makes the item order reproducible; ``via_costs`` (default 50)
      controls via usage.
    - The response includes ``routing_result`` from Freerouting's
      ``--router.result_json`` manifest when available.

    ``autoroute`` passes ``-XX:-UseBASE64Intrinsics`` to the JVM to mitigate
    the OpenJDK Base64 intrinsics advisory (CVE-2026-114938). After import the
    response includes a keepout violation check — if the router placed tracks
    inside rule-area zones, ``keepout_violations`` lists them with suggested
    fixes.
    """
    _require_confirm(confirm, "autoroute")
    result = freerouting.autoroute(
        _resolve(pcb_path),
        passes=passes,
        timeout_seconds=timeout_seconds,
        dsn_path=_resolve(dsn_path) if dsn_path else None,
        ses_path=_resolve(ses_path) if ses_path else None,
        backup=backup,
        use_project_rules=use_project_rules,
        ignore_net_classes=ignore_net_classes,
        priority_net_classes=priority_net_classes,
        via_costs=via_costs,
        plane_via_costs=plane_via_costs,
        plane_nets=plane_nets,
        optimizer_enabled=optimizer_enabled,
        optimizer_patience=optimizer_patience,
        optimizer_max_passes=optimizer_max_passes,
        optimizer_improvement_threshold=optimizer_improvement_threshold,
        optimizer_via_nudge=optimizer_via_nudge,
        plane_as_priority=plane_as_priority,
        plane_share_gap_um=plane_share_gap_um,
        stagnation_pass_limit=stagnation_pass_limit,
        max_threads=max_threads,
        seed=seed,
        refill=refill,
        disable_analytics=disable_analytics,
        language=language,
    )
    # post-import keepout violation check (Freerouting may ignore KiCad
    # rule-area zones depending on version/settings)
    try:
        result["keepout_check"] = routing_diag.check_keepout_violations(
            _resolve(pcb_path)
        )
    except Exception as exc:
        result["keepout_check"] = {"error": str(exc)}
    return result


@mcp.tool(annotations=WRITE)
def set_zone_connection(
    pcb_path: str,
    mode: str,
    ref: str | None = None,
    pad: str | None = None,
    zone_index: int | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set a pad's local zone connection or a zone's pad connection.

    mode: full, thermal, none, tht_thermal, inherited.
    """
    return pcb_edit.set_zone_connection(
        _resolve(pcb_path), mode, ref=ref, pad=pad, zone_index=zone_index,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def add_zone(
    pcb_path: str,
    net: str,
    layers: list[str],
    points: list[list[float]],
    priority: int = 0,
    clearance: float = 0.2,
    min_thickness: float = 0.25,
    fill_mode: str = "polygons",
    pad_connection: str = "thermal",
    island_removal: str = "always",
    min_island_area_mm2: float = 1.0,
    refill: bool = True,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add a copper zone from a polygon (points in mm) and optionally refill."""
    return pcb_edit.add_zone(
        _resolve(pcb_path), net, layers, points,
        priority=priority, clearance=clearance, min_thickness=min_thickness,
        fill_mode=fill_mode, pad_connection=pad_connection,
        island_removal=island_removal, min_island_area_mm2=min_island_area_mm2,
        refill=refill, backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def add_keepout(
    pcb_path: str,
    layers: list[str],
    points: list[list[float]],
    tracks: bool = True,
    vias: bool = True,
    pads: bool = True,
    zone_fills: bool = True,
    footprints: bool = False,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Add a rule-area keepout from a polygon (points in mm)."""
    return pcb_edit.add_keepout(
        _resolve(pcb_path), layers, points,
        tracks=tracks, vias=vias, pads=pads, zone_fills=zone_fills,
        footprints=footprints, backup=backup, dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def set_zone_priority(
    pcb_path: str,
    zone_index: int,
    priority: int,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set a zone's assigned priority."""
    return pcb_edit.set_zone_priority(
        _resolve(pcb_path), zone_index, priority,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def remove_islands(
    pcb_path: str,
    net: str | None = None,
    mode: str = "always",
    min_area_mm2: float = 1.0,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
    confirm: bool = False,
) -> dict:
    """Set island removal on matching zones and refill the board."""
    if not dry_run:
        _require_confirm(confirm, "remove_islands")
    return pcb_edit.remove_islands(
        _resolve(pcb_path), net=net, mode=mode, min_area_mm2=min_area_mm2,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def delete_zone(
    pcb_path: str,
    zone_index: int,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
    confirm: bool = False,
) -> dict:
    """Delete a zone by index."""
    if not dry_run:
        _require_confirm(confirm, "delete_zone")
    return pcb_edit.delete_zone(
        _resolve(pcb_path), zone_index,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def add_tracks(
    pcb_path: str,
    points: list[list[float]],
    layer: str,
    width: float,
    net: str,
    backup: bool = True,
    expected_revision: str | None = None,
) -> dict:
    """Add track segments along a polyline to a PCB. points=[[x,y],...] in mm (at least 2 points), layer 'F.Cu' or 'B.Cu', width in mm, net by name. Saves in place with a timestamped .bak backup (default). Run refill_zones afterwards."""
    pcb = _resolve(pcb_path)
    if expected_revision and not paths.revision_matches(pcb, expected_revision):
        raise RuntimeError("revision mismatch: pcb changed since it was read")
    return pcb_edit.add_tracks(pcb, points, layer, width, net, backup=backup)


@mcp.tool(annotations=WRITE)
def add_via(
    pcb_path: str,
    x: float,
    y: float,
    net: str,
    diameter: float = 0.6,
    drill: float = 0.3,
    backup: bool = True,
    expected_revision: str | None = None,
) -> dict:
    """Add a through via at (x, y) mm with the given net (default 0.6 mm / 0.3 mm drill). Saves in place with a timestamped .bak backup (default)."""
    pcb = _resolve(pcb_path)
    if expected_revision and not paths.revision_matches(pcb, expected_revision):
        raise RuntimeError("revision mismatch: pcb changed since it was read")
    return pcb_edit.add_via(pcb, x, y, net, diameter=diameter, drill=drill, backup=backup)


@mcp.tool(annotations=WRITE)
def refill_zones(
    pcb_path: str,
    backup: bool = True,
    expected_revision: str | None = None,
) -> dict:
    """Re-fill all copper zones (ZONE_FILLER) and save. Run after any routing change and before DRC/exports. Writes a timestamped .bak backup by default."""
    pcb = _resolve(pcb_path)
    if expected_revision and not paths.revision_matches(pcb, expected_revision):
        raise RuntimeError("revision mismatch: pcb changed since it was read")
    return pcb_edit.refill_zones(pcb, backup=backup)


@mcp.tool
def find_isolated_islands(pcb_path: str, net: str = "GND") -> dict:
    """Analyze zone fill connectivity for a net: groups fill islands together with same-net pads/vias/tracks they touch and reports groups isolated from the main plane. Read-only; zone fills must be current (run refill_zones after routing changes)."""
    return pcb_edit.find_isolated_islands(_resolve(pcb_path), net)


@mcp.tool
def find_duplicate_tracks(pcb_path: str, net: str | None = None, max_gap_mm: float = 1.0,
                          min_overlap_mm: float = 2.0) -> dict:
    """Detect duplicate and redundant track geometry: exact duplicate segments, duplicate vias, collinear overlapping segments, parallel same-net pairs (gap <= max_gap_mm, projected overlap >= min_overlap_mm; classified loop vs series), zero-length segments, dangling track ends, single-layer/isolated vias. Read-only; run refill_zones first so zone fills are current."""
    return pcb_edit.find_duplicate_tracks(_resolve(pcb_path), net, max_gap_mm=max_gap_mm, min_overlap_mm=min_overlap_mm)


@mcp.tool(annotations=WRITE)
def delete_tracks(
    pcb_path: str,
    uuids: list[str],
    backup: bool = True,
    expected_revision: str | None = None,
    confirm: bool = False,
) -> dict:
    """Delete track and via items by UUID (batch). Saves in place with a timestamped .bak backup by default."""
    _require_confirm(confirm, "delete_tracks")
    pcb = _resolve(pcb_path)
    if expected_revision and not paths.revision_matches(pcb, expected_revision):
        raise RuntimeError("revision mismatch: pcb changed since it was read")
    return pcb_edit.delete_tracks(pcb, uuids, backup=backup)


@mcp.tool(annotations=WRITE)
def trim_track(
    pcb_path: str,
    uuid: str,
    from_mm: list[float],
    to_mm: list[float],
    keep_mm: list[float] | None = None,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Move one endpoint of a track to ``to_mm``.

    By default the endpoint nearest ``from_mm`` is moved and the other end is
    kept.  Pass ``keep_mm`` to specify the endpoint that must stay fixed; the
    other endpoint is moved to ``to_mm``.  The operation fails if ``from_mm``
    is not within 0.25 mm of an endpoint or if the result would collapse.
    """
    pcb = _resolve(pcb_path)
    if expected_revision and not paths.revision_matches(pcb, expected_revision):
        raise RuntimeError("revision mismatch: pcb changed since it was read")
    return pcb_edit.trim_track(
        pcb, uuid, from_mm, to_mm, keep_mm=keep_mm,
        backup=backup, dry_run=dry_run, expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def set_track(
    pcb_path: str,
    uuid: str,
    start_mm: list[float],
    end_mm: list[float],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Set both endpoints of a track explicitly (safer than trim_track)."""
    pcb = _resolve(pcb_path)
    if expected_revision and not paths.revision_matches(pcb, expected_revision):
        raise RuntimeError("revision mismatch: pcb changed since it was read")
    return pcb_edit.set_track(
        pcb, uuid, start_mm, end_mm, backup=backup, dry_run=dry_run,
        expected_revision=expected_revision,
    )


@mcp.tool(annotations=WRITE)
def prune_dangling(
    pcb_path: str,
    backup: bool = True,
    protect_pads: bool = True,
    max_iterations: int = 200,
    expected_revision: str | None = None,
    confirm: bool = False,
) -> dict:
    """Remove dangling track segments (KiCad connectivity) one at a time until none remain. protect_pads (default) skips tracks connected to a pad so a pad's only connection is never removed. Saves in place with a timestamped .bak backup by default."""
    _require_confirm(confirm, "prune_dangling")
    pcb = _resolve(pcb_path)
    if expected_revision and not paths.revision_matches(pcb, expected_revision):
        raise RuntimeError("revision mismatch: pcb changed since it was read")
    return pcb_edit.prune_dangling(pcb, backup=backup, protect_pads=protect_pads, max_iterations=max_iterations)


@mcp.tool
def edit_begin(pcb_path: str) -> dict:
    """Copy a PCB to a fast local staging file for editing (useful for slow or network paths).

    The sibling ``.kicad_pro`` and ``fp-lib-table``/``sym-lib-table`` are copied
    alongside so DRC and zone refill use the project's netclasses and design
    rules. Edit the staging copy, then apply it with ``edit_commit``.
    """
    return pcb_edit.edit_begin(_resolve(pcb_path))


@mcp.tool(annotations=WRITE)
def edit_commit(
    staging_path: str,
    target_path: str | None = None,
    backup: bool = True,
    expected_revision: str | None = None,
    confirm: bool = False,
) -> dict:
    """Atomically copy an edited staging PCB back over its source/target.

    ``expected_revision`` is checked against the **target** file, not the
    staging file.  A timestamped backup of the target is created by default.
    """
    _require_confirm(confirm, "edit_commit")
    return pcb_edit.edit_commit(
        staging_path,
        target_path,
        backup=backup,
        expected_revision=expected_revision,
    )


@mcp.tool
def ipc_open_board(pcb_path: str, timeout_seconds: float = 30.0) -> dict:
    """Open a PCB in the KiCad PCB editor (launches pcbnew.exe) and wait until the IPC document is available. Use before live IPC tools when no board is open."""
    return ipc.open_board(str(_resolve(pcb_path)), timeout_seconds=timeout_seconds)


@mcp.tool(annotations=READ_ONLY)
def ipc_board_info(timeout_seconds: float = 3.0) -> dict:
    """Live board summary from the open KiCad GUI via IPC: project, title block, layers and item counts. Requires KiCad GUI with the API server enabled and a PCB open."""
    return ipc.board_info(timeout_seconds)


@mcp.tool(annotations=READ_ONLY)
def ipc_get_schematic(timeout_seconds: float = 3.0) -> dict:
    """Live schematic summary from the open KiCad GUI via IPC."""
    return ipc.get_schematic(timeout_seconds)


@mcp.tool
def ipc_list_nets(netclass_filter: str | None = None, timeout_seconds: float = 3.0) -> dict:
    """List nets (and netclasses) on the open KiCad board via IPC. netclass_filter is an optional netclass name."""
    return ipc.list_nets(timeout_seconds, netclass_filter=netclass_filter)


@mcp.tool
def ipc_list_items(kind: str = "tracks", net: str | None = None, layer: str | None = None,
                   timeout_seconds: float = 3.0) -> dict:
    """List items on the open KiCad board via IPC. kind: footprints, tracks, vias, pads, zones, dimensions, text, shapes. Optional net and layer filters."""
    return ipc.list_items(kind, net=net, layer=layer, timeout_seconds=timeout_seconds)


@mcp.tool
def ipc_get_selection(timeout_seconds: float = 3.0) -> dict:
    """Get the current selection in the open KiCad board via IPC."""
    return ipc.get_selection(timeout_seconds)


@mcp.tool
def ipc_items_at_point(x_mm: float, y_mm: float, tolerance_mm: float = 0.0,
                       timeout_seconds: float = 3.0) -> dict:
    """Find tracks, vias and pads at a point (mm) on the open KiCad board via IPC. Pad hits are bounding-box based."""
    return ipc.items_at_point(x_mm, y_mm, tolerance_mm=tolerance_mm, timeout_seconds=timeout_seconds)


@mcp.tool
def ipc_add_track(points: list[list[float]], layer: str, width_mm: float, net: str,
                  timeout_seconds: float = 5.0) -> dict:
    """Add track segments along a polyline to the open KiCad board via IPC. points=[[x,y],...] in mm; commits immediately (undoable in KiCad)."""
    return ipc.add_track(points, layer, width_mm, net, timeout_seconds=timeout_seconds)


@mcp.tool
def ipc_add_via(x_mm: float, y_mm: float, net: str, diameter_mm: float = 0.6,
                drill_mm: float = 0.3, timeout_seconds: float = 5.0) -> dict:
    """Add a through via to the open KiCad board via IPC. Commits immediately (undoable in KiCad)."""
    return ipc.add_via(x_mm, y_mm, net, diameter_mm=diameter_mm, drill_mm=drill_mm, timeout_seconds=timeout_seconds)


@mcp.tool(annotations=WRITE)
def ipc_batch(
    operations: list[dict],
    dry_run: bool = False,
    message: str = "kicad-mcp batch",
    timeout_seconds: float = 10.0,
    confirm: bool = False,
) -> dict:
    """Apply live-board IPC operations as one undo step.

    Supported kinds: add_tracks, add_via, delete_items, set_pad_net,
    set_footprint_value. dry_run opens and drops the commit without changes.
    """
    if not dry_run:
        _require_confirm(confirm, "ipc_batch")
    return ipc.batch(
        operations,
        dry_run=dry_run,
        message=message,
        timeout_seconds=timeout_seconds,
    )


@mcp.tool(annotations=WRITE)
def ipc_delete_items(
    ids: list[str],
    timeout_seconds: float = 5.0,
    confirm: bool = False,
) -> dict:
    """Delete board items by their IPC IDs (from ipc_list_items or ipc_get_selection) on the open KiCad board."""
    _require_confirm(confirm, "ipc_delete_items")
    return ipc.delete_items(ids, timeout_seconds=timeout_seconds)


@mcp.tool
def ipc_save(timeout_seconds: float = 10.0) -> dict:
    """Save the open KiCad board via IPC (writes the document to its file)."""
    return ipc.save_board(timeout_seconds)


@mcp.tool
def ipc_refill_zones(timeout_seconds: float = 30.0) -> dict:
    """Refill all copper zones on the open KiCad board via IPC (blocks until complete)."""
    return ipc.refill_zones_live(timeout_seconds)


@mcp.tool
def ipc_set_active_layer(layer_name: str, timeout_seconds: float = 3.0) -> dict:
    """Set the active layer of the open KiCad board via IPC (for example 'F.Cu')."""
    return ipc.set_active_layer(layer_name, timeout_seconds)


@mcp.tool(annotations=READ_ONLY_NET)
def search_parts(query: str, site: str = "digikey", limit: int = 10) -> dict:
    """Search vendor sites for parts; site is 'digikey', 'icmart', 'lcsc', or 'all'.

    DigiKey Korea (default) returns KRW price, stock, MOQ/order multiple and the
    exact DigiKey product number. 'all' searches every site and tolerates a
    failing site.
    """
    site = site.lower().strip()
    if site == "digikey":
        return digikey.search(_DK_SESSION, query, limit)
    if site == "icmart":
        return icmart.search(_IC_SESSION, query, limit)
    if site == "lcsc":
        return lcsc.search(_LC_SESSION, query, limit)
    if site == "all":
        return {
            "digikey": _safe(digikey.search, _DK_SESSION, query, limit),
            "icmart": _safe(icmart.search, _IC_SESSION, query, limit),
            "lcsc": _safe(lcsc.search, _LC_SESSION, query, limit),
        }
    raise ValueError("site must be 'digikey', 'icmart', 'lcsc', or 'all'")


@mcp.tool(annotations=READ_ONLY_NET)
def search_digikey(query: str, limit: int = 10, offset: int = 0) -> dict:
    """Search DigiKey Korea for orderable parts with KRW price and stock."""
    return digikey.search(_DK_SESSION, query, limit, offset)


@mcp.tool(annotations=READ_ONLY_NET)
def search_icmart(query: str, limit: int = 20) -> dict:
    """Search IC Mart for parts. Returns product name, code, price, and URL."""
    return icmart.search(_IC_SESSION, query, limit)


def _package_key(value: str) -> str:
    """Normalize a package string to its numeric dimensions.

    LCSC writes ``SMD,D6.3xL7.7mm`` while a caller asks for ``6.3x7.7``;
    stripping letters and punctuation makes both forms comparable.
    """
    return re.sub(r"[^0-9.x]", "", str(value).lower())


@mcp.tool(annotations=READ_ONLY_NET)
def search_lcsc(
    query: str,
    limit: int = 20,
    page: int = 1,
    catalog_ids: list[int] | None = None,
    package: str | None = None,
    min_stock: int = 0,
    basic_only: bool = False,
    basic_parts: list[str] | None = None,
) -> dict:
    """Search LCSC for parts with optional catalog/package/stock filters.

    The query can be a keyword (e.g. 'ESP32-S3-WROOM-1U'), a value/package
    ('100nF 0805'), or an LCSC part number ('C3013946'). The public LCSC search
    API works without login.

    ``catalog_ids`` restricts the search to LCSC catalogs (for example
    ``lcsc.CATALOG_ALUMINUM_ELECTROLYTIC`` or
    ``lcsc.CATALOG_ALUMINUM_POLYMER``).
    ``package``/``min_stock`` filter the returned rows. ``basic_only`` filters
    to ``basic_parts`` when a JLCPCB Basic list is supplied; the LCSC public API
    does not expose the JLCPCB Basic/Extended flag itself, so without a list
    the result carries a ``basic_filter_unavailable`` warning.
    """
    result = lcsc.search(_LC_SESSION, query, limit, page, catalog_ids=catalog_ids)
    items = list(result.get("items") or [])
    if package:
        needle = _package_key(package)
        if needle:
            items = [item for item in items if needle in _package_key(item.get("package") or "")]
    if min_stock > 0:
        items = [item for item in items if int(item.get("stock") or 0) >= int(min_stock)]
    warnings: list[str] = []
    if basic_only:
        known = {str(code).strip().upper() for code in (basic_parts or []) if str(code).strip()}
        if not known:
            warnings.append(
                "basic_filter_unavailable: pass basic_parts=[...] with JLCPCB Basic LCSC codes"
            )
        else:
            items = [item for item in items if str(item.get("code") or "").upper() in known]
    result["items"] = items
    result["filtered_total"] = len(items)
    if warnings:
        result["warnings"] = warnings
    return result


@mcp.tool(annotations=READ_ONLY_NET)
def search_lcsc_bom(items: list[dict], limit: int = 3) -> dict:
    """Search LCSC for every BOM item and return candidate matches with USD price, stock, and URL.

    Each item may contain name/value/mpn/package/qty and an optional lcsc_code
    (or lcsc/lcsc_part_number). With lcsc_code the exact product is fetched;
    otherwise the MPN or name/value is searched. The recommended candidate is
    the first one with enough stock for the BOM quantity.
    """
    return lcsc.bom_search(_LC_SESSION, items, limit)


@mcp.tool(annotations=READ_ONLY_NET)
def get_part(product_id: str, site: str = "digikey") -> dict:
    """Get vendor product details by site and product id, MPN, or URL. DigiKey is the default."""
    site = site.lower().strip()
    if site == "digikey":
        return digikey.product(_DK_SESSION, product_id)
    if site == "icmart":
        return icmart.product(_IC_SESSION, product_id)
    if site == "lcsc":
        return lcsc.product(_LC_SESSION, product_id)
    raise ValueError("site must be 'digikey', 'icmart', or 'lcsc'")


@mcp.tool(annotations=READ_ONLY_NET)
def get_digikey_product(product_number: str) -> dict:
    """Get DigiKey product details by MPN, DigiKey product number, or URL (parameters, tiers, lead time)."""
    return digikey.product(_DK_SESSION, product_number)


@mcp.tool(annotations=READ_ONLY_NET)
def get_icmart_product(product_id: str) -> dict:
    """Get IC Mart product details: price, stock, quantity discounts, and inquiry URL."""
    return icmart.product(_IC_SESSION, product_id)


@mcp.tool(annotations=READ_ONLY_NET)
def get_lcsc_part(
    product_code: str | None = None,
    lcsc_id: str | None = None,
    code: str | None = None,
) -> dict:
    """Get LCSC product details by LCSC part number (e.g. 'C3013946') or product URL.

    ``product_code``, ``lcsc_id`` and ``code`` are accepted aliases. Returns
    MPN, manufacturer, package, USD price tiers, stock, MOQ/pack size,
    parameters, datasheet URL, and images.
    """
    value = product_code or lcsc_id or code
    if not value:
        raise ValueError("product_code (or lcsc_id/code) is required")
    return lcsc.product(_LC_SESSION, value)


@mcp.tool(annotations=READ_ONLY_NET)
def get_lcsc_alternatives(
    product_code: str | None = None,
    lcsc_id: str | None = None,
    code: str | None = None,
    limit: int = 10,
    package: str | None = None,
    min_stock: int = 0,
) -> dict:
    """Return LCSC's alternative-part list with optional package/stock filters."""
    value = product_code or lcsc_id or code
    if not value:
        raise ValueError("product_code (or lcsc_id/code) is required")
    result = lcsc.alternatives(_LC_SESSION, value, limit)
    items = list(result.get("items") or [])
    if package:
        needle = _package_key(package)
        if needle:
            items = [item for item in items if needle in _package_key(item.get("package") or "")]
    if min_stock > 0:
        items = [item for item in items if int(item.get("stock") or 0) >= int(min_stock)]
    result["items"] = items
    result["filtered_total"] = len(items)
    return result


@mcp.tool(annotations=READ_ONLY_NET)
def compare_parts(query: str, limit: int = 5) -> dict:
    """Search DigiKey, IC Mart, and LCSC and return side-by-side results."""
    return {
        "query": query,
        "digikey": _safe(digikey.search, _DK_SESSION, query, limit),
        "icmart": _safe(icmart.search, _IC_SESSION, query, limit),
        "lcsc": _safe(lcsc.search, _LC_SESSION, query, limit),
    }


@mcp.tool(annotations=READ_ONLY_NET)
def bom_purchase_list(
    items: list[dict],
    site: str = "digikey",
    limit: int = 5,
    include_modules: bool = False,
) -> dict:
    """Build a purchase list from BOM items using DigiKey by default.

    Each item may contain name/value/mpn, qty, optional digikey_product_number,
    digikey_pn, digikey_mpn, and icmart_id. site is 'digikey', 'icmart', or
    'all'. Returns per-item purchase options with availability, price, stock,
    URL, and a recommended option. Modules (Pico, VL53L0X/L1X/L5CX, TTP223
    module, WS2812B strip) are excluded from the purchase BOM by default; set
    include_modules=True to include them.
    """
    return purchase.build_purchase_list(
        items,
        _IC_SESSION,
        site,
        limit,
        include_modules,
        dk_session=_DK_SESSION,
    )


@mcp.tool(annotations=READ_ONLY_NET)
def check_digikey_bom(items: list[dict], limit: int = 3, include_modules: bool = False) -> dict:
    """Check that every non-module BOM item has an exact DigiKey MPN and stock.

    Each non-module item must provide mpn, digikey_product_number, digikey_pn,
    or digikey_mpn. Generic value-only items are rejected so the result cannot
    claim an exact part is orderable when only a fuzzy search match exists.
    """
    missing_mpn: list[str] = []
    for item in items:
        if not include_modules and purchase._is_module(item):
            continue
        if not (
            item.get("mpn")
            or item.get("digikey_product_number")
            or item.get("digikey_pn")
            or item.get("digikey_mpn")
        ):
            missing_mpn.append(
                str(item.get("name") or item.get("value") or item.get("part") or "?")
            )
    if missing_mpn:
        return {
            "all_orderable": False,
            "missing_mpn": missing_mpn,
            "summary": {
                "total_items": len(items),
                "missing_mpn_items": len(missing_mpn),
            },
            "items": [],
            "excluded": [],
        }

    result = purchase.build_purchase_list(
        items,
        _IC_SESSION,
        "digikey",
        limit,
        include_modules,
        dk_session=_DK_SESSION,
    )
    return {
        "all_orderable": result["summary"]["unavailable_items"] == 0,
        "summary": result["summary"],
        "items": [
            {
                "name": item["name"],
                "qty": item["qty"],
                "mpn": item.get("mpn"),
                "available": item["available"],
                "recommended": item["recommended"],
                "errors": item["errors"],
            }
            for item in result["items"]
        ],
        "excluded": result["excluded"],
    }


@mcp.resource("kicad://board")
def live_board_resource() -> str:
    """Live board summary from the open KiCad GUI (IPC)."""
    try:
        return json.dumps(ipc.board_info(), ensure_ascii=False)
    except Exception as exc:
        return json.dumps(
            {"connected": False, "error": f"{type(exc).__name__}: {exc}"},
            ensure_ascii=False,
        )


@mcp.resource("kicad://schematic")
def live_schematic_resource() -> str:
    """Live schematic summary from the open KiCad GUI (IPC)."""
    try:
        return json.dumps(ipc.get_schematic(), ensure_ascii=False)
    except Exception as exc:
        return json.dumps(
            {"connected": False, "error": f"{type(exc).__name__}: {exc}"},
            ensure_ascii=False,
        )


@mcp.resource(
    "kicad://schematic-file/{path*}",
    security=ResourceSecurity(exempt_params={"path"}),
)
def schematic_resource(path: str) -> str:
    """Read-only schematic JSON for the given path."""
    return json.dumps(sch_parser.read_schematic(_resolve(path)), ensure_ascii=False)


@mcp.resource(
    "kicad://project/{path*}",
    security=ResourceSecurity(exempt_params={"path"}),
)
def project_resource(path: str) -> str:
    """PCB plus merged schematic net inventory for the given PCB path."""
    return json.dumps(
        board_parser.read_board(_resolve(path), include_schematic_nets=True),
        ensure_ascii=False,
    )


@mcp.resource("kicad://capabilities")
def capabilities_resource() -> str:
    """Full-profile capabilities and the core-profile compatibility map."""
    return json.dumps(
        {
            "profile": "full",
            "tool_count": 139,
            "core_profile": "KICAD_MCP_PROFILE=core",
            "core_tools": legacy.CORE_TOOLS,
            "legacy_map": legacy.LEGACY_TOOL_MAP,
        },
        ensure_ascii=False,
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
