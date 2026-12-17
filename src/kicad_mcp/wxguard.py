"""Install a ``sitecustomize.py`` that disables KiCad's wxWidgets assert dialogs.

KiCad 10 raises a modal "wxWidgets Debug Alert" for deprecated pcbnew calls, for
example ``PCB_VIA.GetWidth()`` without a layer argument. The dialog waits for a
click and stalls any headless script that touches the board.

The MCP server already prepends the guard to every script it runs (see
``pcb_edit._SCRIPT_PREAMBLE``), so tools such as ``board_edit`` or
``board_validate`` never show it. This helper covers the other case: scripts you
launch yourself with KiCad's bundled python.

Usage::

    kicad-mcp-wxguard --install

    # Windows PowerShell
    $env:PYTHONPATH = "$HOME\\.kicad-mcp\\pysite"

    # bash
    export PYTHONPATH="$HOME/.kicad-mcp/pysite"

After that, any KiCad python process started from that shell loads
``sitecustomize`` at startup and suppresses the dialog.

Set ``KICAD_MCP_PYSITE`` to choose a different folder.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys

GUARD_SOURCE = '''\
# Written by kicad-mcp-wxguard.
# KiCad's bundled pcbnew raises a modal wxWidgets assert dialog for deprecated
# calls (for example PCB_VIA.GetWidth without a layer). A dialog blocks headless
# scripts, so the assert handler is disabled as early as possible.
try:
    import wx

    wx.DisableAsserts()
except Exception:
    pass
'''

FILENAME = "sitecustomize.py"


def target_dir() -> pathlib.Path:
    """Folder that must appear on PYTHONPATH (default ``~/.kicad-mcp/pysite``)."""
    override = os.environ.get("KICAD_MCP_PYSITE")
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / ".kicad-mcp" / "pysite"


def install(directory: pathlib.Path | None = None) -> pathlib.Path:
    """Write the guard and return its path."""
    base = pathlib.Path(directory) if directory is not None else target_dir()
    base.mkdir(parents=True, exist_ok=True)
    path = base / FILENAME
    path.write_text(GUARD_SOURCE, encoding="utf-8")
    return path


def uninstall(directory: pathlib.Path | None = None) -> bool:
    """Remove the guard; returns True when a file was deleted."""
    base = pathlib.Path(directory) if directory is not None else target_dir()
    path = base / FILENAME
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kicad-mcp-wxguard",
        description="Suppress KiCad's modal wxWidgets assert dialogs for direct pcbnew scripts.",
    )
    parser.add_argument("--install", action="store_true", help="write the guard (default action)")
    parser.add_argument("--remove", action="store_true", help="delete the guard")
    parser.add_argument("--path", action="store_true", help="print the guard path without writing")
    parser.add_argument("--dir", default=None, help="use this folder instead of the default")
    args = parser.parse_args(argv)

    directory = pathlib.Path(args.dir).expanduser() if args.dir else target_dir()

    if args.remove:
        removed = uninstall(directory)
        print("removed" if removed else "not installed", directory / FILENAME)
        return 0

    if args.path:
        print(directory / FILENAME)
        return 0

    path = install(directory)
    quoted = str(path.parent)
    print(f"guard installed: {path}")
    print("add this folder to PYTHONPATH before running KiCad python:")
    print(f'  PowerShell: $env:PYTHONPATH = "{quoted}"')
    print(f'  bash:       export PYTHONPATH="{quoted}"')
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
