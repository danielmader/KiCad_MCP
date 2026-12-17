"""Schematic editing through KiCad's text format.

The editor preserves the parsed tree order and quotes only the tokens that
KiCad writes as strings.  Every write is backed up, re-parsed and validated
before it replaces the original file.
"""

from __future__ import annotations

import math
import uuid
from pathlib import Path

from . import library, paths, sexpr

_KIND_TAGS = {
    "local": "label",
    "global": "global_label",
    "hierarchical": "hierarchical_label",
}


def _q(value) -> sexpr.Quoted:
    return sexpr.Quoted(str(value))


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _at_xy(node: list):
    """Return the ``(x, y)`` placement of a schematic node, if present."""
    at = sexpr.get_first(node, "at")
    if at and len(at) >= 3:
        return float(at[1]), float(at[2])
    return None


def _get_attribute(symbol: list, name: str):
    for child in symbol:
        if isinstance(child, list) and len(child) >= 2 and child[0] == name:
            return child
    return None


def _as_bool(value, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("no", "false", "0", "")


def _set_attribute(symbol: list, name: str, value) -> list:
    value = _as_bool(value, default=True)
    child = _get_attribute(symbol, name)
    text = "yes" if value else "no"
    if child is None:
        child = [name, text]
        symbol.append(child)
    else:
        child[1] = text
    return child


def _load(path: str | Path) -> tuple[Path, list]:
    sch = paths.normalize_path(path)
    if not sch.is_file():
        raise FileNotFoundError(f"schematic not found: {sch}")
    if sch.suffix.lower() != ".kicad_sch":
        raise ValueError(f"expected .kicad_sch file, got: {sch.name}")
    tree = sexpr.load_file_checked(sch)
    if not tree or tree[0] != "kicad_sch":
        raise ValueError(f"not a kicad_sch file: {sch.name}")
    return sch, tree


def _insert_node(tree: list, node: list) -> None:
    for key in ("sheet_instances", "embedded_fonts"):
        anchor = sexpr.get_first(tree, key)
        if anchor is not None:
            tree.insert(tree.index(anchor), node)
            return
    tree.append(node)


def _project_name(sch_path: Path | None) -> str:
    """KiCad project name for a schematic: the stem of its .kicad_pro."""
    if sch_path is None:
        return "kicad_project"
    sch_path = Path(sch_path)
    pros = sorted(sch_path.parent.glob("*.kicad_pro"))
    for pro in pros:
        if pro.stem == sch_path.stem:
            return pro.stem
    if len(pros) == 1:
        return pros[0].stem
    return sch_path.stem


def _project_context(tree: list, sch_path: Path | None = None) -> tuple[str, str]:
    # An existing instance is authoritative; an empty schematic falls back to
    # the project file next to it (KiCad shows "?" references on a mismatch).
    for symbol in sexpr.get_all(tree, "symbol"):
        instances = sexpr.get_first(symbol, "instances")
        if not instances:
            continue
        project = sexpr.get_first(instances, "project")
        if not project or len(project) < 2:
            continue
        path_node = sexpr.get_first(project, "path")
        if not path_node or len(path_node) < 2:
            continue
        return str(project[1]), str(path_node[1])
    name = _project_name(sch_path)
    root_uuid = sexpr.get_value(tree, "uuid")
    if root_uuid:
        return name, f"/{root_uuid}"
    return name, "/"


def _find_symbol(tree: list, ref: str) -> list:
    for symbol in sexpr.get_all(tree, "symbol"):
        prop = _get_property(symbol, "Reference")
        if prop is not None and str(prop[2]) == ref:
            return symbol
    raise ValueError(f"symbol not found: {ref}")


def _get_property(symbol: list, name: str) -> list | None:
    for prop in sexpr.get_all(symbol, "property"):
        if len(prop) > 2 and str(prop[1]) == name:
            return prop
    return None


def _set_property(symbol: list, name: str, value: str) -> list:
    prop = _get_property(symbol, name)
    if prop is not None:
        if len(prop) > 2:
            prop[2] = _q(value)
        else:
            prop.append(_q(value))
        return prop
    at = sexpr.get_first(symbol, "at")
    x = str(at[1]) if at and len(at) > 1 else "0"
    y = str(at[2]) if at and len(at) > 2 else "0"
    prop = [
        "property",
        _q(name),
        _q(value),
        ["at", x, y, "0"],
        ["effects", ["font", ["size", "1.27", "1.27"]], ["hide", "yes"]],
    ]
    symbol.append(prop)
    return prop


def _pinout_from_node(node: list, lib_id: str) -> dict:
    """Read pins from an embedded ``lib_symbols`` node.

    Placed symbols can reference a project-local library (for example
    ``pic_programmer:DB9``) that is not installed globally; the schematic's
    embedded copy is the authoritative definition in that case.
    """
    name = (
        str(node[1])
        if len(node) > 1 and not isinstance(node[1], list)
        else lib_id.split(":", 1)[-1]
    )
    pins: list[dict] = []

    def add_pins(parent: list, unit, style) -> None:
        for pin in sexpr.get_all(parent, "pin"):
            if len(pin) < 3:
                continue
            at = sexpr.get_first(pin, "at")
            length = sexpr.get_value(pin, "length")
            name_node = sexpr.get_first(pin, "name")
            number_node = sexpr.get_first(pin, "number")
            pins.append(
                {
                    "number": str(number_node[1]) if number_node and len(number_node) > 1 else None,
                    "name": str(name_node[1]) if name_node and len(name_node) > 1 else None,
                    "type": str(pin[1]),
                    "shape": str(pin[2]),
                    "unit": unit,
                    "style": style,
                    "position_mm": [str(v) for v in at[1:4]] if at else None,
                    "length_mm": length,
                }
            )

    add_pins(node, None, None)
    for child in sexpr.get_all(node, "symbol"):
        child_name = str(child[1]) if len(child) > 1 else ""
        suffix = child_name[len(name) + 1:] if child_name.startswith(name + "_") else ""
        unit = None
        style = None
        if suffix:
            parts = suffix.split("_")
            if len(parts) >= 2:
                try:
                    unit = int(parts[0])
                    style = int(parts[1])
                except ValueError:
                    pass
        add_pins(child, unit, style)
    return {"lib_id": lib_id, "pin_count": len(pins), "pins": pins}


def _embedded_pinout(tree: list, lib_id: str) -> dict | None:
    lib_symbols = sexpr.get_first(tree, "lib_symbols")
    if lib_symbols is None:
        return None
    for node in sexpr.get_all(lib_symbols, "symbol"):
        if len(node) > 1 and str(node[1]) == lib_id:
            pinout = _pinout_from_node(node, lib_id)
            return pinout if pinout["pins"] else None
    return None


def _pin_positions(
    pinout: dict,
    x: float,
    y: float,
    rotation: float = 0,
    mirror: str | None = None,
    unit: int | None = None,
) -> list[dict]:
    """Map library pin coordinates to schematic sheet coordinates.

    Library symbols store Y up; the schematic sheet stores Y down.  The
    placement angle is counter-clockwise on screen, and ``mirror x`` flips
    top/bottom while ``mirror y`` flips left/right.  Pins from other units are
    excluded when ``unit`` is given.
    """
    import math

    theta = math.radians(float(rotation))
    cos_t, sin_t = math.cos(theta), math.sin(theta)
    result = []
    for pin in pinout.get("pins") or []:
        pin_unit = pin.get("unit")
        if unit is not None and pin_unit is not None and int(pin_unit) != int(unit):
            continue
        pos = pin.get("position_mm")
        if not pos or len(pos) < 2:
            continue
        lx, ly = float(pos[0]), float(pos[1])
        sx, sy = lx, -ly
        if mirror == "x":
            sy = -sy
        elif mirror == "y":
            sx = -sx
        rx = sx * cos_t + sy * sin_t
        ry = -sx * sin_t + sy * cos_t
        result.append(
            {
                "number": pin.get("number"),
                "name": pin.get("name"),
                "type": pin.get("type"),
                "lib_position_mm": [lx, ly],
                "position_mm": [round(x + rx, 4), round(y + ry, 4)],
            }
        )
    return result


def _save(
    sch: Path,
    tree: list,
    backup: bool,
    dry_run: bool,
    expected_revision: str | None,
) -> dict:
    if expected_revision and not paths.revision_matches(sch, expected_revision):
        raise RuntimeError(
            "revision mismatch: schematic changed since it was read "
            f"(expected {expected_revision})"
        )
    text = sexpr.dump(tree) + "\n"
    # Validate before touching the file.
    parsed = sexpr.parse(text)
    if not parsed or parsed[0][0] != "kicad_sch":
        raise RuntimeError("serialized schematic failed validation")
    if dry_run:
        return {
            "dry_run": True,
            "would_write": True,
            "bytes": len(text.encode("utf-8")),
            "revision": paths.file_revision(sch),
        }
    backup_path = paths.backup_file(sch) if backup else None
    paths.atomic_write_text(sch, text)
    revision = paths.file_revision(sch)
    return {
        "dry_run": False,
        "would_write": True,
        "backup": backup_path,
        "revision": revision,
    }


def sch_revision(sch_path: str | Path) -> dict:
    sch, _ = _load(sch_path)
    return paths.file_revision(sch)


def _add_wire_nodes(tree: list, points: list[list[float]]) -> list[str]:
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("points must contain at least 2 [x, y] pairs")
    uuids = []
    for index in range(len(points) - 1):
        p0, p1 = points[index], points[index + 1]
        if len(p0) != 2 or len(p1) != 2:
            raise ValueError(f"bad point: {p0!r} / {p1!r}")
        token = _new_uuid()
        node = [
            "wire",
            ["pts", ["xy", str(float(p0[0])), str(float(p0[1]))], ["xy", str(float(p1[0])), str(float(p1[1]))]],
            ["stroke", ["width", "0"], ["type", "solid"]],
            ["uuid", _q(token)],
        ]
        _insert_node(tree, node)
        uuids.append(token)
    return uuids


def _add_label_node(
    tree: list,
    text: str,
    x: float,
    y: float,
    kind: str = "local",
    rotation: float = 0,
    shape: str = "input",
) -> str:
    if kind not in _KIND_TAGS:
        raise ValueError("kind must be local, global or hierarchical")
    token = _new_uuid()
    tag = _KIND_TAGS[kind]
    node = [tag, _q(text)]
    if kind in ("global", "hierarchical"):
        node.append(["shape", shape])
    node.extend(
        [
            ["at", str(float(x)), str(float(y)), str(float(rotation))],
            [
                "effects",
                ["font", ["size", "1.27", "1.27"]],
                ["justify", "left", "bottom"],
            ],
            ["uuid", _q(token)],
        ]
    )
    _insert_node(tree, node)
    return token


def _add_no_connect_node(tree: list, x: float, y: float) -> str:
    token = _new_uuid()
    node = ["no_connect", ["at", str(float(x)), str(float(y))], ["uuid", _q(token)]]
    _insert_node(tree, node)
    return token


def sch_add_wire(
    sch_path: str | Path,
    points: list[list[float]],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    sch, tree = _load(sch_path)
    uuids = _add_wire_nodes(tree, points)
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update({"segments": len(uuids), "uuids": uuids})
    return result


def sch_add_label(
    sch_path: str | Path,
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
    sch, tree = _load(sch_path)
    token = _add_label_node(tree, text, x, y, kind=kind, rotation=rotation, shape=shape)
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update({"kind": kind, "text": text, "uuid": token})
    return result


def sch_add_no_connect(
    sch_path: str | Path,
    x: float,
    y: float,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    sch, tree = _load(sch_path)
    token = _add_no_connect_node(tree, x, y)
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update({"at_mm": [float(x), float(y)], "uuid": token})
    return result


def sch_set_value(
    sch_path: str | Path,
    ref: str,
    value: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    sch, tree = _load(sch_path)
    symbol = _find_symbol(tree, ref)
    _set_property(symbol, "Value", value)
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update({"ref": ref, "value": value})
    return result


def sch_set_property(
    sch_path: str | Path,
    ref: str,
    name: str,
    value: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    sch, tree = _load(sch_path)
    symbol = _find_symbol(tree, ref)
    _set_property(symbol, name, value)
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update({"ref": ref, "property": name, "value": value})
    return result


def sch_set_properties(
    sch_path: str | Path,
    updates: list[dict],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Apply property updates to several symbols in one save.

    Each update is ``{"ref": "R1", "properties": {"LCSC": "C25804", ...}}``.
    The schematic is loaded once, every symbol is updated in the parsed tree,
    and the file is written once (with a backup by default).
    """
    if not isinstance(updates, list) or not updates:
        raise ValueError("updates must be a non-empty list")
    sch, tree = _load(sch_path)
    applied: list[dict] = []
    for update in updates:
        ref = str(update.get("ref") or "").strip()
        if not ref:
            raise ValueError("each update needs a 'ref'")
        properties = update.get("properties") or {}
        if not isinstance(properties, dict) or not properties:
            raise ValueError(f"update for {ref} needs a non-empty 'properties' dict")
        symbol = _find_symbol(tree, ref)
        for name, value in properties.items():
            _set_property(symbol, str(name), str(value))
        applied.append({"ref": ref, "properties": sorted(str(name) for name in properties)})
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update({"updated": len(applied), "updates": applied})
    return result


def _add_symbol_node(
    tree: list,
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
    sch_path: str | Path | None = None,
) -> dict:
    """Insert a symbol instance into the parsed tree and return its metadata."""
    if ":" not in lib_id:
        raise ValueError("lib_id must be 'Library:Symbol'")
    lib_symbols = sexpr.get_first(tree, "lib_symbols")
    if lib_symbols is None:
        lib_symbols = ["lib_symbols"]
        _insert_node(tree, lib_symbols)

    lib_symbol_added = False
    existing = None
    for node in sexpr.get_all(lib_symbols, "symbol"):
        if len(node) > 1 and str(node[1]) == lib_id:
            existing = node
            break
    base_dir = paths.normalize_path(sch_path).parent if sch_path is not None else None
    if existing is None:
        data = library.get_symbol_node(lib_id, base_dir)
        lib_symbols.append(data["node"])
        lib_symbol_added = True
        embedded = data["node"]
    else:
        embedded = existing

    pinout = _pinout_from_node(embedded, lib_id)
    if not pinout["pins"]:
        try:
            pinout = library.get_pinout(lib_id, base_dir)
        except (FileNotFoundError, KeyError, ValueError):
            pass
    project_name, root_path = _project_context(tree, sch_path)
    token = _new_uuid()
    instance = [
        "symbol",
        ["lib_id", _q(lib_id)],
        ["at", str(float(x)), str(float(y)), str(float(rotation))],
    ]
    if mirror in ("x", "y"):
        instance.append(["mirror", mirror])
    instance.extend(
        [
            ["unit", str(int(unit))],
            ["exclude_from_sim", "yes" if exclude_from_sim else "no"],
            ["in_bom", "yes" if in_bom else "no"],
            ["on_board", "yes" if on_board else "no"],
            ["dnp", "yes" if dnp else "no"],
            ["uuid", _q(token)],
            [
                "property",
                _q("Reference"),
                _q(ref),
                ["at", str(float(x)), str(float(y) - 2.54), "0"],
                ["effects", ["font", ["size", "1.27", "1.27"]]],
            ],
            [
                "property",
                _q("Value"),
                _q(value),
                ["at", str(float(x)), str(float(y) + 2.54), "0"],
                ["effects", ["font", ["size", "1.27", "1.27"]]],
            ],
            [
                "property",
                _q("Footprint"),
                _q(footprint or ""),
                ["at", str(float(x)), str(float(y)), "0"],
                ["effects", ["font", ["size", "1.27", "1.27"]], ["hide", "yes"]],
            ],
            [
                "property",
                _q("Datasheet"),
                _q(""),
                ["at", str(float(x)), str(float(y)), "0"],
                ["effects", ["font", ["size", "1.27", "1.27"]], ["hide", "yes"]],
            ],
            [
                "property",
                _q("Description"),
                _q(""),
                ["at", str(float(x)), str(float(y)), "0"],
                ["effects", ["font", ["size", "1.27", "1.27"]], ["hide", "yes"]],
            ],
        ]
    )
    for pin in pinout["pins"]:
        number = pin.get("number")
        if number is None:
            continue
        instance.append(["pin", _q(str(number)), ["uuid", _q(_new_uuid())]])
    instance.append(
        [
            "instances",
            [
                "project",
                _q(project_name),
                [
                    "path",
                    _q(root_path),
                    ["reference", _q(ref)],
                    ["unit", str(int(unit))],
                ],
            ],
        ]
    )
    _insert_node(tree, instance)
    return {
        "uuid": token,
        "lib_id": lib_id,
        "ref": ref,
        "value": value,
        "unit": int(unit),
        "lib_symbol_added": lib_symbol_added,
        "pin_count": len(pinout["pins"]),
        "pins": _pin_positions(pinout, x, y, rotation, mirror, unit=unit),
    }


def sch_add_symbol(
    sch_path: str | Path,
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
    sch, tree = _load(sch_path)
    info = _add_symbol_node(
        tree, lib_id, ref, value, x, y,
        rotation=rotation, unit=unit, mirror=mirror,
        footprint=footprint, dnp=dnp, in_bom=in_bom, on_board=on_board,
        exclude_from_sim=exclude_from_sim, sch_path=sch_path,
    )
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update(info)
    return result


def sch_get_symbol_pins(sch_path: str | Path, ref: str) -> dict:
    """Return the sheet position of every pin of a placed symbol.

    The positions are derived from the library pin coordinates, the symbol's
    ``at`` placement and its mirror flag, so they can be used directly for
    wires, labels and no-connects.
    """
    sch, tree = _load(sch_path)
    symbol = _find_symbol(tree, ref)
    lib_id_node = sexpr.get_first(symbol, "lib_id")
    if not lib_id_node or len(lib_id_node) < 2:
        raise ValueError(f"symbol has no lib_id: {ref}")
    lib_id = str(lib_id_node[1])
    at = sexpr.get_first(symbol, "at")
    if not at or len(at) < 3:
        raise ValueError(f"symbol has no placement: {ref}")
    x, y = float(at[1]), float(at[2])
    rotation = float(at[3]) if len(at) > 3 else 0.0
    mirror_node = sexpr.get_first(symbol, "mirror")
    mirror = str(mirror_node[1]) if mirror_node and len(mirror_node) > 1 else None
    unit_node = sexpr.get_first(symbol, "unit")
    unit = int(unit_node[1]) if unit_node and len(unit_node) > 1 else 1
    pinout = _embedded_pinout(tree, lib_id)
    if pinout is None:
        pinout = library.get_pinout(lib_id, sch.parent)
    pins = _pin_positions(pinout, x, y, rotation, mirror, unit=unit)
    return {
        "ref": ref,
        "lib_id": lib_id,
        "position_mm": [x, y],
        "rotation_deg": rotation,
        "mirror": mirror,
        "unit": unit,
        "pin_count": len(pins),
        "pins": pins,
    }


def sch_batch(
    sch_path: str | Path,
    operations: list[dict],
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    """Apply several schematic edits in one load/save.

    Operation kinds: add_symbol, add_wire, move_wire_endpoint, set_wire,
    add_label, add_no_connect, add_property, delete_no_connect, move_label,
    delete_label, set_title_block, set_value, set_property and set_properties.
    A failure on any operation aborts the whole batch before the file is
    written.
    """
    if not isinstance(operations, list) or not operations:
        raise ValueError("operations must be a non-empty list")
    sch, tree = _load(sch_path)
    applied: list[dict] = []
    for op in operations:
        kind = str(op.get("kind") or "")
        if kind == "add_symbol":
            info = _add_symbol_node(
                tree,
                str(op["lib_id"]),
                str(op["ref"]),
                str(op.get("value", "")),
                float(op["x"]),
                float(op["y"]),
                rotation=float(op.get("rotation", 0)),
                unit=int(op.get("unit", 1)),
                mirror=op.get("mirror"),
                footprint=op.get("footprint"),
                dnp=_as_bool(op.get("dnp"), False),
                in_bom=_as_bool(op.get("in_bom"), True),
                on_board=_as_bool(op.get("on_board"), True),
                exclude_from_sim=_as_bool(op.get("exclude_from_sim"), False),
                sch_path=sch_path,
            )
            applied.append({"kind": kind, **info})
        elif kind == "add_wire":
            uuids = _add_wire_nodes(tree, op["points"])
            applied.append({"kind": kind, "segments": len(uuids), "uuids": uuids})
        elif kind in ("move_wire_endpoint", "set_wire"):
            target_uuid = str(op["uuid"])
            wire_node = None
            for node in sexpr.get_all(tree, "wire"):
                uu = sexpr.get_first(node, "uuid")
                if uu and len(uu) > 1 and str(uu[1]) == target_uuid:
                    wire_node = node
                    break
            if wire_node is None:
                raise ValueError(f"wire_not_found: {target_uuid}")
            pts = sexpr.get_first(wire_node, "pts")
            xys = [
                p for p in (pts[1:] if pts else [])
                if isinstance(p, list) and p and p[0] == "xy"
            ]
            if len(xys) != 2:
                raise ValueError(f"wire_needs_two_points: {target_uuid}")
            if kind == "set_wire":
                points = op["points"]
                if len(points) != 2:
                    raise ValueError("set_wire needs exactly two points")
                new_points = [
                    [float(points[0][0]), float(points[0][1])],
                    [float(points[1][0]), float(points[1][1])],
                ]
            else:
                end = str(op.get("end", "end"))
                to = op["to_mm"]
                new_points = [
                    [float(xys[0][1]), float(xys[0][2])],
                    [float(xys[1][1]), float(xys[1][2])],
                ]
                if end in ("start", "0"):
                    new_points[0] = [float(to[0]), float(to[1])]
                elif end in ("end", "1"):
                    new_points[1] = [float(to[0]), float(to[1])]
                else:
                    raise ValueError("end must be start or end")
            for xy, point in zip(xys, new_points):
                xy[1] = str(float(point[0]))
                xy[2] = str(float(point[1]))
            length = (
                (new_points[1][0] - new_points[0][0]) ** 2
                + (new_points[1][1] - new_points[0][1]) ** 2
            ) ** 0.5
            if length < 0.01:
                raise ValueError(f"wire_would_collapse: {target_uuid}")
            applied.append(
                {
                    "kind": kind,
                    "uuid": target_uuid,
                    "points": new_points,
                    "length_mm": round(length, 4),
                }
            )
        elif kind == "add_label":
            token = _add_label_node(
                tree,
                str(op["text"]),
                float(op["x"]),
                float(op["y"]),
                kind=str(op.get("label_kind", op.get("label_type", "local"))),
                rotation=float(op.get("rotation", 0)),
                shape=str(op.get("shape", "input")),
            )
            applied.append({"kind": kind, "text": op["text"], "uuid": token})
        elif kind == "add_no_connect":
            token = _add_no_connect_node(tree, float(op["x"]), float(op["y"]))
            applied.append({"kind": kind, "at_mm": [float(op["x"]), float(op["y"])], "uuid": token})
        elif kind == "set_value":
            symbol = _find_symbol(tree, str(op["ref"]))
            _set_property(symbol, "Value", str(op["value"]))
            applied.append({"kind": kind, "ref": op["ref"], "value": op["value"]})
        elif kind == "set_property":
            symbol = _find_symbol(tree, str(op["ref"]))
            _set_property(symbol, str(op["name"]), str(op["value"]))
            applied.append({"kind": kind, "ref": op["ref"], "property": op["name"]})
        elif kind == "set_properties":
            symbol = _find_symbol(tree, str(op["ref"]))
            properties = op.get("properties") or {}
            if not isinstance(properties, dict) or not properties:
                raise ValueError(f"set_properties for {op['ref']} needs a non-empty properties dict")
            for name, value in properties.items():
                _set_property(symbol, str(name), str(value))
            applied.append({"kind": kind, "ref": op["ref"], "properties": sorted(str(n) for n in properties)})
        elif kind == "set_symbol_attribute":
            symbol = _find_symbol(tree, str(op["ref"]))
            name = str(op["name"])
            if name not in ("exclude_from_sim", "in_bom", "on_board", "dnp"):
                raise ValueError(f"unsupported symbol attribute: {name}")
            _set_attribute(symbol, name, op.get("value", True))
            applied.append({"kind": kind, "ref": op["ref"], "attribute": name,
                            "value": _as_bool(op.get("value"), True)})
        elif kind == "add_property":
            symbol = _find_symbol(tree, str(op["ref"]))
            name = str(op["name"])
            value = str(op["value"])
            if _get_property(symbol, name) is not None:
                _set_property(symbol, name, value)
                applied.append({"kind": kind, "ref": op["ref"], "name": name, "value": value, "updated": True})
            else:
                at = _at_xy(symbol) or (0.0, 0.0)
                hidden = bool(op.get("hide", True))
                node = [
                    "property",
                    _q(name),
                    _q(value),
                    ["at", str(at[0]), str(at[1]), "0"],
                    ["effects", ["font", ["size", "1.27", "1.27"]]],
                ]
                if hidden:
                    node[4].append(["hide", "yes"])
                symbol.append(node)
                applied.append({"kind": kind, "ref": op["ref"], "name": name, "value": value, "updated": False})
        elif kind == "delete_no_connect":
            target_x = float(op["x"])
            target_y = float(op["y"])
            tol = float(op.get("tolerance_mm", 0.2))
            removed = 0
            for nc in list(sexpr.get_all(tree, "no_connect")):
                at = _at_xy(nc)
                if at and abs(at[0] - target_x) <= tol and abs(at[1] - target_y) <= tol:
                    parent = _find_parent(tree, nc)
                    if parent is not None:
                        sexpr.remove_child(parent, nc)
                        removed += 1
            if removed == 0:
                raise ValueError(f"no_connect_not_found near ({target_x}, {target_y})")
            applied.append({"kind": kind, "at_mm": [target_x, target_y], "removed": removed})
        elif kind == "move_label":
            target_uuid = str(op["uuid"])
            moved = 0
            for node in [*sexpr.get_all(tree, "global_label"),
                         *sexpr.get_all(tree, "label"),
                         *sexpr.get_all(tree, "hierarchical_label")]:
                uuid_node = sexpr.get_first(node, "uuid")
                if uuid_node and len(uuid_node) > 1 and str(uuid_node[1]) == target_uuid:
                    at = sexpr.get_first(node, "at")
                    if at and len(at) >= 4:
                        at[1] = str(float(op["x"]))
                        at[2] = str(float(op["y"]))
                        moved = 1
                    break
            if not moved:
                raise ValueError(f"label_not_found: {target_uuid}")
            applied.append({"kind": kind, "uuid": target_uuid, "pos_mm": [op["x"], op["y"]]})
        elif kind == "set_label_type":
            target_uuid = op.get("uuid")
            text = str(op["text"]) if "text" in op else None
            near = op.get("near_mm")
            tol = float(op.get("tolerance_mm", 0.5))
            label_kind = str(op.get("label_kind", op.get("label_type", "global")))
            tag = _KIND_TAGS.get(label_kind)
            if tag is None:
                raise ValueError(f"unsupported label kind: {label_kind}")
            shape = str(op.get("shape", "bidirectional"))
            changed = 0
            for node in [*sexpr.get_all(tree, "global_label"),
                         *sexpr.get_all(tree, "label"),
                         *sexpr.get_all(tree, "hierarchical_label")]:
                uuid_node = sexpr.get_first(node, "uuid")
                if target_uuid is not None:
                    if not uuid_node or len(uuid_node) < 2 or str(uuid_node[1]) != str(target_uuid):
                        continue
                else:
                    name = None
                    if len(node) > 1 and not isinstance(node[1], list):
                        name = str(node[1])
                    if name != text:
                        continue
                    if near is not None:
                        at = _at_xy(node)
                        if not at or math.hypot(at[0] - near[0], at[1] - near[1]) > tol:
                            continue
                node[0] = tag
                for child in list(node):
                    if isinstance(child, list) and child and child[0] == "shape":
                        node.remove(child)
                if tag in ("global_label", "hierarchical_label"):
                    node.insert(2, ["shape", shape])
                changed = 1
                break
            if not changed:
                raise ValueError(f"label_not_found: {target_uuid or text}")
            applied.append({"kind": kind, "uuid": target_uuid, "text": text,
                            "label_kind": label_kind, "shape": shape})
        elif kind == "delete_label":
            target_uuid = op.get("uuid")
            text = str(op["text"]) if "text" in op else None
            near = op.get("near_mm")
            tol = float(op.get("tolerance_mm", 0.5))
            removed = 0
            for node in [*sexpr.get_all(tree, "global_label"),
                         *sexpr.get_all(tree, "label"),
                         *sexpr.get_all(tree, "hierarchical_label")]:
                uuid_node = sexpr.get_first(node, "uuid")
                if target_uuid is not None:
                    if not uuid_node or len(uuid_node) < 2 or str(uuid_node[1]) != str(target_uuid):
                        continue
                else:
                    name = None
                    if len(node) > 1 and not isinstance(node[1], list):
                        name = str(node[1])
                    if name != text:
                        continue
                    if near is not None:
                        at = _at_xy(node)
                        if not at or math.hypot(at[0] - near[0], at[1] - near[1]) > tol:
                            continue
                parent = _find_parent(tree, node)
                if parent is not None:
                    sexpr.remove_child(parent, node)
                    removed += 1
                    if not op.get("all", False):
                        break
            if removed == 0:
                raise ValueError(f"label_not_found: {target_uuid or text}")
            applied.append({"kind": kind, "uuid": target_uuid, "text": text, "removed": removed})
        elif kind == "set_title_block":
            title = sexpr.get_first(tree, "title_block")
            if title is None:
                title = ["title_block"]
                tree.insert(1, title)
            for key in ("title", "date", "rev", "company"):
                if key in op:
                    existing = sexpr.get_first(title, key)
                    value = str(op[key])
                    if existing is not None:
                        existing[1] = _q(value)
                    else:
                        title.append([key, _q(value)])
            applied.append({"kind": kind, "updated": [k for k in ("title", "date", "rev", "company") if k in op]})
        else:
            raise ValueError(f"unknown_operation: {kind}")
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update({"operations": len(applied), "applied": applied})
    return result

def _find_parent(root, target):
    if not isinstance(root, list):
        return None
    for child in root:
        if child is target:
            return root
        found = _find_parent(child, target)
        if found is not None:
            return found
    return None


def sch_delete_item(
    sch_path: str | Path,
    item_uuid: str,
    backup: bool = True,
    dry_run: bool = False,
    expected_revision: str | None = None,
) -> dict:
    sch, tree = _load(sch_path)
    removed = 0
    for node in list(sexpr.walk(tree)):
        if node and node[0] in ("symbol", "wire", "label", "global_label", "hierarchical_label", "no_connect"):
            uuid_node = sexpr.get_first(node, "uuid")
            if uuid_node and len(uuid_node) > 1 and str(uuid_node[1]) == item_uuid:
                parent = _find_parent(tree, node)
                if parent is not None:
                    sexpr.remove_child(parent, node)
                    removed += 1
                    break
    if not removed:
        raise ValueError(f"item not found: {item_uuid}")
    result = _save(sch, tree, backup, dry_run, expected_revision)
    result.update({"removed": removed, "uuid": item_uuid})
    return result
