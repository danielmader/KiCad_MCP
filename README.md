# KiCad_MCP

MCP (Model Context Protocol) server for KiCad 10, built on the official
`kicad-python` bindings and `kicad-cli`. One server covers the whole
design-to-order loop: schematic analysis, netlist connectivity, ERC/DRC
validation, transactional PCB and schematic editing, library search, mechanical
and manufacturing checks, live IPC editing of the open board, **Freerouting
2.6.0 autoroute**, and **vendor part search / BOM purchase lists (DigiKey Korea,
IC Mart, LCSC)**.

Repository: https://github.com/skfine24/KiCad_MCP

Current release: **v0.11.3** adds LCSC/EasyEDA footprint orientation
cross-checking to CPL verification, auto-loads project rotation overrides, and
adds JLCPCB via DFM checks to manufacturing review.
Core: 38 tools, 8 resource templates, 4 prompts; full 139-tool legacy profile
remains available.

## What's new in v0.11.3

- **Supplier via DFM gate**: `manufacturing_verify`, `manufacturing_release`
  and `review_run` accept `fabricator` (default `jlcpcb`) and return a `dfm`
  block that flags 0.20 mm drill / 0.40 mm pad vias requiring JLCPCB's paid
  4-Wire Kelvin Test, with matching `via_uuids` and the recommended 0.45 mm
  pad diameter. `review_run` adds a `dfm` condition while issues remain and
  writes DFM details into its Markdown report; core `board_edit` docs list the
  via resize helpers and `refill`.
- **LCSC/EasyEDA CPL orientation audit**: `verify_cpl(..., check_lcsc=True,
  bom_path=...)` (and `cpl.audit_lcsc_orientation`) fetches each SMT part's
  LCSC/EasyEDA footprint pads and fits them against the PCB footprint in the
  assembly preview frame. Unique orientation mismatches (for example QFN/LGA
  pin-1 variants, switch and U.FL connector library rotations) are returned as
  blocking `lcsc_rotation_mismatch` errors with a signed
  `suggested_offset_deg` for the footprint's `FT Rotation Offset`. Two-pad
  symmetric packages are reported as `ambiguous` because pad geometry cannot
  verify polarity, and missing/unparseable EasyEDA models are reported as
  `unverified` (for example an LCSC part with no drawn footprint).
- **Project rotation overrides in direct CPL calls**: `export_cpl` and
  `verify_cpl` now auto-load the project-level `rotation_overrides.json` next
  to the PCB when `rotation_map_path` is omitted; the `verify_cpl` tool also
  accepts an explicit `rotation_map_path`.
- **Tests**: added parser, unique-rotation, symmetric-two-pad and BOM LCSC
  range mapping tests in `tests/test_cpl.py`.

## What's new in v0.11.2

- **Passive value vs MPN classification**: schematic values such as `0.47u`,
  `24n`, `2.7n`, `1.5p`, `22p`, `8.2n`, `40MHz`, `16MHz` and `600R` are no
  longer treated as manufacturer part numbers; they are searched and verified
  as component values/ratings.
- **Ferrite bead impedance matching**: a `600R` ferrite bead value is verified
  against the catalog impedance (`600Ω`), rejecting mismatched parts such as a
  120Ω bead of the same 0603 package.
- **`drc_fix_plan`**: uses `edge_clearance_unintended_count`, so intended
  connector/switch overhangs (J1/J7/J8/J9/SW3) are no longer listed as
  mechanical findings.
- **Tests**: added regression tests for value-like MPN detection and ferrite
  bead impedance matching.

## What's new in v0.11.1

- **Project symbol library precedence (#5)**: `sch_add_symbol` and
  `sch_get_symbol_pins` resolve project `sym-lib-table` libraries before global
  libraries with the same nickname (matching KiCad), expand environment
  variables in library URIs, and share `library.get_symbol_node()` with
  `get_pinout`.
- **Flatpak footprint resolution (#6)**: `replace_footprint` and
  `place_footprint` fall back to the KiCad Python sandbox footprint location
  (`/app/extensions/Library/footprints`, `KICAD10_FOOTPRINT_DIR` or standard
  system dirs) for global libraries while still failing on missing project
  libraries. `place_footprint` with only `lib_id` expands project
  `fp-lib-table` URIs and falls back to standard footprint directories; load
  errors now name the tried path or missing library.
- **Tests**: added `tests/test_project_context.py`,
  `tests/test_footprint_sandbox.py` and `tests/test_batch_footprint_ids.py`;
  merged tree passes **170 tests** (2 skipped).

## What's new in v0.11.0

- **Parametric LCSC/BOM matching**: `parts_bom(orderability)` verifies component
  family, value (SI quantity), package, tolerance, power/voltage/current
  ratings and MPN instead of substring matches. Unverified candidates are no
  longer returned as `selected`; each group now carries `candidate_checks` with
  reason codes such as `category_mismatch`, `resistance_mismatch` and
  `package_mismatch`. `verify_details=True` additionally checks the selected
  passive part against LCSC product detail parameters (cached per code).
- **Parametric search filters**: `parts_search` accepts `package`, `category`,
  `resistance`, `capacitance`, `inductance`, `tolerance_pct`, `power_w`,
  `voltage_v`, `current_a` and `mpn`; unrelated candidates are filtered out
  before results are reported.
- **Manual BOM overrides**: `prepare_orderable_bom` accepts
  `selected_codes={"R7": "C..."}` to apply a reviewed LCSC code to a group and
  reports `unused_selected_codes`.
- **Validation diagnostics**: `board_validate` reports `project_context` and
  `summary.warnings` when `.kicad_pro` rules are missing, accepts
  `project_path` for validation copies, lists
  `missing_3d_model_refs`/`footprints_without_model_refs` and model path
  details, adds an explicit `parity` summary (including `pad_not_in_symbol`
  classification), separates actionable GND islands/duplicate tracks from
  cosmetic metrics, and accepts `baseline_drc_report` for a `drc_delta` report.
- **Silkscreen/edit automation**: `board_edit` adds `move_footprint_silk`
  (`direction="to_fab"`/`"from_fab"`) and `set_footprint_fields_style`
  (bulk reference/value layer and visibility), plus `verify=True` returning a
  compact `post_validation` summary after commit.
- **Tool diagnostics**: a FastMCP middleware records every tool call (success
  or failure, duration, error type) as JSONL in `metrics.jsonl`; pcbnew
  subprocess timeouts return a structured `timed_out` response instead of an
  uncaught exception.
- **Tests**: regression coverage for previously observed LCSC mismatches
  (`27` -> capacitor, `0.01` -> capacitor, generic fuse/switch, manual code
  overrides), project-sidecar warnings, 3D model refs, parity classes, DRC
  delta, silkscreen batch ops and tool error metrics.

## What's new in v0.10.3

- **`kicad-mcp-wxguard`**: KiCad 10 shows a modal wxWidgets debug alert for
  deprecated pcbnew calls such as `PCB_VIA.GetWidth()` without a layer. The
  dialog waits for a click, so an unattended run stalls indefinitely. The MCP
  server has suppressed it for its own scripts since v0.10.2; this release adds
  an installer for scripts you launch directly:

  ```
  kicad-mcp-wxguard --install
  # PowerShell: $env:PYTHONPATH = "$HOME\.kicad-mcp\pysite"
  # bash:       export PYTHONPATH="$HOME/.kicad-mcp/pysite"
  ```

  The command writes `sitecustomize.py` into that folder (override with
  `--dir` or `KICAD_MCP_PYSITE`) and prints the `PYTHONPATH` line. `--remove`
  deletes it and `--path` prints the location.

## What's new in v0.10.2

- **No more modal assert dialogs**: every pcbnew script written by
  `pcb_edit._run_script` now starts with `import wx` / `wx.DisableAsserts()`.
  KiCad 10 raises a wxWidgets debug alert for deprecated calls such as
  `PCB_VIA.GetWidth()` without a layer argument; the dialog waits for a click
  and stalls the headless runner, which looked like a hung tool. The preamble
  suppresses the dialog while keeping the call path unchanged.

## What's new in v0.10.1

- **`manufacturing_release`**: `build` now refreshes the manifest and zip
  together (`repack`) before `verify`, so a release no longer fails on a stale
  zip hash; the zip and manifest are excluded from the manifest file list.
- **`review_run`**: adds `conditions[]` with `kind`, `count`, warning `types`
  and violation ids/refs, so a `CONDITIONAL`/`FAIL` verdict explains itself.
- **DRC robustness**: an empty or unparsable kicad-cli report is retried before
  it can become a false `0 errors`; transient failures are not cached; each
  violation item now carries `kind`, `net`, `layer`, `length_mm` and
  `pos_mm`. `board_validate` reports `drc_report_ok`.
- **Board text editing**: `board_edit` accepts `add_text`, `update_text`
  (match by uuid, text or coordinates), `delete_text` and `set_ref_visible`.
  KiCad 10 ignores `SetVisible(False)` on board text, so hiding a text means
  deleting it ??the tool documents and implements that path.
- **Mechanical**: `board_validate` classifies edge-clearance items into
  intended connector/switch overhangs and unintended violations, with
  `edge_clearance_ignore_refs` for explicit cases.
- **Parts**: `parts_search(code="C138714")` performs an exact LCSC lookup and
  reports `status` (`ok`/`no_results`/`error`) with one retry;
  `parts_bom(action="jlc")` writes the JLCPCB upload CSV with designator ranges
  expanded; `bom_enrich` fills blank Stock cells with `unknown`/`n/a`.
- **Rendering**: `render_pcb` accepts `side`, `quality`, `background`, `zoom`,
  `pivot` and `preset` for review close-ups.
- **Placement helpers**: `board_edit` accepts `place_fiducial` and
  `add_keepout_circle`.
- **Skill**: the KiCad skill documents the KiCad 10 SWIG rule ??never re-query
  `GetTracks`/`GetFootprints`/`GetDrawings` after an in-process change.

## What's new in v0.10.0

- **New audit tools**: `board_stats` (per-layer copper usage, width and via
  histograms, zones), `net_width_audit` (segments thinner than their net class,
  with coordinates) and `netlist_compare` (schematic netlist vs placed pads).
- **`sch_validate` load gate**: a schematic that kicad-cli cannot open is now
  reported as `SCHEMATIC_LOAD_FAILED` instead of `0 errors`; invalid
  `global_label`/`hierarchical_label` shapes are flagged.
- **`board_validate`**: `drc_severities="project"|"all"`, `drc_ruleset`,
  `schema_version`, and `unconnected_breakdown` separating floating pads from
  zone-to-zone artifacts.
- **Autorouting**: `autoroute_export_dsn`, `autoroute_import_ses`, and
  `layer_roles` (mark an inner layer as a DSN power plane); a timeout now
  reports the router's last output instead of a bare command dump.
- **Manufacturing**: `manufacturing_build(verify_after_build=True)`; verify
  distinguishes `stale_manifest` from `data_error` and groups CPL rotation
  warnings by kind.
- **Editing safety**: `board_edit` reports a `bounds` block so a coordinate-scale
  mistake cannot silently place copper outside the board.
- **Other**: `find_via(same_net_clearance_mm=...)`, `power_analyze`
  `narrowest_segments`, and a stated reference-plane assumption in
  `stackup_analyze`. Core tool count derives from one registry.

## What's new in v0.10.0

- **Public-release cleanup**: removed `log.md` from `MANIFEST.in`; the sdist
  now contains only package sources, tests and the public README.
- **Generic golden-board test**: replaced the board-specific fixture/test with
  an optional `KICAD_GOLDEN_PCB` smoke test; no board data is shipped.
- **Documentation cleanup**: genericized board names, component references and
  local-path examples in the README, docs and source comments.
- **No functional changes**: the core profile remains 38 tools and the full
  legacy profile remains 139 tools.

## What's new in v0.9.12

- **Schematic editing**: fixed `_at_xy` in `delete_no_connect`/`delete_label`;
  `delete_label` accepts a UUID or text+near; added `set_label_type` and
  `set_symbol_attribute`; `add_symbol` accepts `in_bom`, `on_board`,
  `exclude_from_sim` and `dnp`.
- **Board queries/validation**: `board_tracks` layer filtering works with
  `F.Cu`/`B.Cu`/inner layers; `board_validate` returns `drc_error_items`,
  classifies parity findings (`benign_net_prefix`, `benign_no_connect`,
  `metadata`, `mechanical_or_pad_only`) and reads
  `min_copper_edge_clearance` from the project file.
- **Board editing**: `place_footprint` resolves `Library:Footprint` through
  the project `fp-lib-table` and returns pad positions/nets;
  `move_footprint` returns pads; `add_tracks`/`add_via` accept
  `create_net=True`.
- **Geometry search**: new read-only `find_free_area`, `find_via` and
  `find_route` tools for placement, via and single-layer route candidates,
  with all-layer clearance, hole-clearance and keepout checks.
- **Power analysis**: `power_analyze` is zone-aware (per-layer filled area,
  equivalent width, min thickness) and estimates via-barrel ampacity; zone
  nets skip the track-only drop check.
- **Stackup/impedance**: new `stackup_analyze` reports IPC-2141
  microstrip/stripline impedance per copper layer, width tables and suggested
  widths for single-ended and differential targets.
- **Thermal vias**: new `thermal_via_analyze` finds same-net vias in/near a
  pad and estimates plated-barrel thermal resistance and required via count.
- **Library sync**: new `library_sync` compares board footprints with library
  definitions (pads, layers, SMD/THT flags), mirrors bottom-side pad layers
  and resolves project library nicknames through `fp-lib-table`.
- **Manufacturing**: project-level `rotation_overrides.json` is used by
  build/verify; `.bak` files are excluded from manifests/zips; new
  `manufacturing_repack` refreshes hashes and zip after manual CPL/BOM edits.
- **CPL**: polarity audit normalizes leading `/` net prefixes (removes false
  positives caused by sheet-path prefixes).
- **Fixes**: UTF-8 BOM `.kicad_pro` files are read correctly (netclasses);
  GND island/via metrics are marked approximate.
- **Core surface**: 38 tools, 8 resources, 4 prompts; full 139-tool profile
  remains available.

## What's new in v0.9.11

- **Revision cache**: `RevisionCache` (`adapters/cache.py`) stores board,
  netlist, DRC and ERC results keyed by file SHA + parameters; `system_info`
  reports cache stats. `board_describe`, `project_describe`, `board_net`,
  `board_validate` and `sch_validate` use the cache.
- **`project_diff`**: compares two PCB revisions (stats, board geometry,
  netclasses, nets, footprints) and optionally two schematic netlists.
- **`parts_search`**: DigiKey Korea / IC Mart / LCSC search (`site=all`).
- **`parts_bom`**: `validate` (MPN), `enrich` (schematic ??BOM), or
  `orderability` (LCSC sourcing report).
- **`power_analyze`**: IPC-2221 width and voltage-drop check for power nets;
  copper weight comes from the stackup when present, otherwise reported as an
  assumption. Never claims PASS without width/track data.
- **`drc_fix_plan`**: groups DRC, silk-over-pad, isolated GND, sliver, keepout,
  duplicate-track and edge-clearance findings with the next tool/params.
- **Stackup resource**: `kicad://stackup/{path}` returns stackup + netclasses.
- **pcbnew bundle**: islands, duplicate tracks, mechanical and silk checks run in
  one pcbnew process/board load; `board_validate` drops from ~20 s to ~3 s after
  the first DRC cache fill.
- **`manufacturing_release`**: build + verify + zip + manifest consistency in
  one call, returning PASS/FAIL with build and verification details.
- **Review report artifact**: `review_run(report_dir=...)` writes JSON and
  Markdown reports with the status and board/schematic/manufacturing summaries.
- **Service layer**: `domain/models.py` plus `services/board.py`,
  `schematic.py`, `validation.py`, `manufacturing.py`, `review.py`,
  `parts.py`, `autoroute.py`, `project.py`; core tools are thin wrappers.
- **Metrics**: `adapters/metrics.py` writes JSONL cache/tool/service timings;
  `system_info` reports `cache` and `metrics` summaries (hit/miss, avg/max ms
  for tools and services).
- **Contract tests**: `tests/test_core_contract.py` asserts the core response
  schemas; an optional golden-board smoke test (`KICAD_GOLDEN_PCB`) covers a
  real board without shipping board data.
- **Legacy full profile**: the core profile is the default; the 139-tool full
  profile remains available with `KICAD_MCP_PROFILE=full` for compatibility.
- **CI**: `.github/workflows/ci.yml` runs `scripts/ci_check.py` (compile,
  release metadata, skill validation, encoding and metrics tests).
- **Metrics expansion**: heavy core tools are wrapped with `@track`; the metrics
  summary includes cache hit rate and the slowest tools/services.
- **Cleanup**: legacy helper functions were removed from `core_server.py`; the
  core tools now call the service layer only.
- **Migration**: `docs/MIGRATION.md` maps full-profile tools to core equivalents;
  the full profile exposes `kicad://capabilities` with the map and core tools.
- **Packaging**: `scripts/package_release.py` builds wheel/sdist, verifies the
  wheel version against `__version__`, and writes `dist/SHA256SUMS.txt`; CI runs
  it after the metadata/skill checks.
- **KiCad CI**: `.github/workflows/kicad-ci.yml` (manual) installs KiCad and runs
  integration, core-contract and golden-board checks.
- **Full-server adoption**: `get_board_footprint_info`/`get_pad_info` now call
  the board service; the full profile remains a compatibility surface.
- **Core surface**: 26 tools, 8 resources, 4 prompts.
- **Services/adapters**: `services/diff.py`, `services/power.py`,
  `adapters/cache.py` added as the first layer-separation step.

## Older releases

Release notes before v0.9.11 are in [docs/VERSION_HISTORY.md](docs/VERSION_HISTORY.md).

## Requirements

- KiCad 10.0.x (tested with 10.0.8, API 10.0.6)
- Python 3.11+
- `uv`/`uvx` for the one-command install (or `pip`)
- For live IPC: KiCad GUI running with **Preferences > Plugins > Enable KiCad
  API server** on, and a PCB editor document open
- For DigiKey search: an API credential file (see below). IC Mart and LCSC need
  no credentials.
- For `autoroute`: Temurin 25.0.5.1+2 or newer (managed under
  `%USERPROFILE%\.kicad-mcp\jdk` or installed system-wide) and Freerouting
  2.6.0. Install it from Git with `scripts/install_freerouting_from_git.ps1`
  (preferred), or use the official KiCad Freerouting plugin /
  `FREEROUTING_JAR` / `FREEROUTING_JAVA` overrides.

## Installation

### opencode (recommended)

Add this to `~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "mcp": {
    "servers": {
      "kicad": {
        "type": "local",
        "command": [
          "uvx",
          "--from",
          "git+https://github.com/skfine24/KiCad_MCP.git@v0.11.3",
          "kicad-mcp"
        ]
      }
    }
  }
}
```

Restart opencode. `uvx` builds the package from the tagged GitHub source and
caches the environment; no local clone or virtualenv is required. Use `@main`
instead of `@v0.11.3` to track the latest commits.

After upgrading or adding tools, restart the MCP client (or reconnect the
server). A running client keeps the previous process, so newly added tools such
as `autoroute` do not appear until it reconnects. `doctor` reports the
registered tool count, the critical-tool check and the Freerouting JAR/Java
detection.

If you previously had a separate `parts` MCP entry, remove it ??v0.8.1 replaces
it.

### Install as a tool

```powershell
uv tool install git+https://github.com/skfine24/KiCad_MCP.git@v0.11.3
kicad-mcp
```

### pip

```powershell
pip install "kicad-mcp @ git+https://github.com/skfine24/KiCad_MCP.git@v0.11.3"
```

### Local development

```powershell
git clone https://github.com/skfine24/KiCad_MCP.git
cd KiCad_MCP
uv venv
uv pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m kicad_mcp
```

Windows note: an editable install on a network share whose path contains
non-ASCII characters can make Python fail while reading the generated `.pth`
file (`UnicodeDecodeError: 'cp949' codec ...`). Clone to a local ASCII path for
development; the `uvx` install is unaffected because it builds a wheel.

Source encoding: all source, test and documentation files are UTF-8 without BOM.
`.editorconfig` sets `charset = utf-8`, and `tests/test_encoding.py` fails the
suite if any file is not valid UTF-8.

## PCB engineering skills

The repository ships six OpenCode skills that encode the PCB engineering
workflow. Skills are instructions for the agent; they are not MCP tools. The
KiCad_MCP server remains responsible for KiCad operations.

| Skill | Scope |
|---|---|
| `general-pcb-design` | Foundational standard: schematic, component selection, placement, stackup, power/ground, routing, EMI, thermal, mechanical, DFM/DFA, verification and report format |
| `drone-pcb-design` | Flight-controller specialization: IMU/barometer/GPS, motor and battery current paths, vibration, EMI, flight-critical validation |
| `pcb-schematic-review` | Schematic electrical review and component selection before layout |
| `pcb-placement-review` | Placement, thermal, mechanical, edge and assembly review |
| `pcb-routing-review` | Routing, power capacity, return paths, signal integrity and DRC review |
| `pcb-manufacturing-review` | Gerber, drill, BOM, POS/CPL, polarity and release readiness |

### Skill layout

```text
skills/
????? general-pcb-design/SKILL.md
????? drone-pcb-design/SKILL.md
????? pcb-schematic-review/SKILL.md
????? pcb-placement-review/SKILL.md
????? pcb-routing-review/SKILL.md
?遺??? pcb-manufacturing-review/SKILL.md
```

### Install the skills

```powershell
git clone https://github.com/skfine24/KiCad_MCP.git
cd KiCad_MCP
.\scripts\install_skills.ps1                        # install missing skills
.\scripts\install_skills.ps1 -Mode Update           # update existing skills (prompts)
.\scripts\install_skills.ps1 -Mode Update -Force    # update without prompts
.\scripts\install_skills.ps1 -DryRun                # preview only
```

The installer writes to `%USERPROFILE%\.config\opencode\skills`. It never
touches unrelated skills, including `kicad`. Existing skills with the same name
are skipped in `Install` mode and replaced in `Update` mode only after approval
(`-Force` or an interactive prompt). Every installed `SKILL.md` is verified.

To keep the repository as the source of truth without copying, add the
repository `skills/` directory to the OpenCode `skills` config array instead
(relative paths resolve from the OpenCode working directory):

```jsonc
{
  "skills": ["./skills"]
}
```

Project-local `.opencode/skills` takes precedence over the global directory when
the same skill ID exists.

### Invoke a skill

In an OpenCode prompt, reference the skill ID directly:

```text
@pcb-routing-review review kicad/board.kicad_pcb
@drone-pcb-design check IMU placement and motor current paths
```

The agent can also load a skill with the `skill` tool:

```json
{ "id": "pcb-placement-review" }
```

### Skill workflow

1. Project inspection
2. Schematic review
3. Component selection review
4. Component placement review
5. Routing review
6. Electrical verification
7. Mechanical verification
8. Manufacturing verification
9. Final engineering report

Each specialized skill can run independently, but its report must state which
stages were not performed. See `docs/SKILLS.md` for the tool mapping, safety
rules and validation report.

### Skill safety

- Initial inspection is read-only.
- No PCB/schematic modification without explicit authorization.
- Authorized edits use `dry_run=True`, `expected_revision` and `backup=True`
  where supported, plus `confirm=True` where required.
- Never fabricate ERC/DRC results, component specifications, footprint
  approvals or manufacturing readiness.
## Linux (native packages and Flatpak)

KiCad paths are auto-detected under `C:\Program Files\KiCad` on Windows. On
Linux, set them through environment variables in the MCP client config:

| Variable | Used for | Default |
|---|---|---|
| `KICAD_CLI` | exports, ERC/DRC, netlists | `kicad-cli` on `PATH` |
| `KICAD_PYTHON` | file-based PCB editing via `pcbnew` | `python3` on `PATH` (non-Windows) |
| `KICAD_PCBNEW` | `ipc_open_board` | `pcbnew` on `PATH` |
| `KICAD_API_SOCKET` | live IPC | `ipc:///tmp/kicad/api.sock` |
| `KICAD_SYMBOL_DIR`, `KICAD_FOOTPRINT_DIR` | library search | none on Linux |
| `KICAD10_3DMODEL_DIR` | 3D body overlap check | none on Linux |
| `KICAD_MCP_NETLIST_DIR` | keep cached netlists (`list_nets`, `trace_net`, ...) out of the project folder (all platforms) | `<schematic>-netlist.net` beside the schematic |

Project symbol libraries listed in the project's `sym-lib-table` (with
`${KIPRJMOD}` and environment variables) are resolved by `sch_add_symbol`,
`sch_get_symbol_pins` and `get_pinout` (pass `project_dir`), on all platforms.
As in KiCad, a project library takes precedence over a global library with the
same nickname.

**Native packages** (`apt`/`dnf`/`zypper`): `kicad-cli` and a `python3` with
`pcbnew` are usually on `PATH` already; only the library directories need
setting, typically `/usr/share/kicad/{symbols,footprints,3dmodels}`.

**Flatpak** (`org.kicad.KiCad`) needs three adjustments, because the sandbox
cannot see the host's `/tmp` and its binaries are not on the host `PATH`:

1. Host wrappers, e.g. in `~/.local/bin` (`chmod +x` both):

   ```sh
   # ~/.local/bin/kicad-cli
   #!/bin/sh
   exec flatpak run --command=kicad-cli org.kicad.KiCad "$@"
   ```

   ```sh
   # ~/.local/bin/kicad-python
   #!/bin/sh
   exec flatpak run --command=python3 org.kicad.KiCad "$@"
   ```

2. `TMPDIR` pointing into `$HOME` (e.g. `~/.cache/kicad-mcp/tmp`), so that the
   generated `pcbnew` scripts and `kicad-cli` outputs are visible inside the
   sandbox.
3. The IPC socket lives at
   `~/.var/app/org.kicad.KiCad/cache/tmp/kicad/api.sock`.

Output and report paths passed to tools (`report_dir`, `output_png`, export
directories) must also be under `$HOME`. Otherwise `kicad-cli` writes them to
the sandbox's private `/tmp` and the tool reports `returncode: 0` with
`exists: false`.

Example (Claude Code, `~/.claude.json` → `mcpServers`; replace `/home/USER`):

```json
"kicad": {
  "type": "stdio",
  "command": "uvx",
  "args": ["--from", "git+https://github.com/skfine24/KiCad_MCP.git@main", "kicad-mcp"],
  "env": {
    "KICAD_CLI": "/home/USER/.local/bin/kicad-cli",
    "KICAD_PYTHON": "/home/USER/.local/bin/kicad-python",
    "KICAD_API_SOCKET": "ipc:///home/USER/.var/app/org.kicad.KiCad/cache/tmp/kicad/api.sock",
    "TMPDIR": "/home/USER/.cache/kicad-mcp/tmp",
    "KICAD_SYMBOL_DIR": "/var/lib/flatpak/runtime/org.kicad.KiCad.Library.Symbols/x86_64/stable/active/files/symbols",
    "KICAD_FOOTPRINT_DIR": "/var/lib/flatpak/runtime/org.kicad.KiCad.Library.Footprints/x86_64/stable/active/files/footprints",
    "KICAD10_3DMODEL_DIR": "/var/lib/flatpak/runtime/org.kicad.KiCad.Library.Packages3D/x86_64/stable/active/files/3dmodels"
  }
}
```

The library paths assume a system-wide Flatpak install with the
`org.kicad.KiCad.Library.*` extensions; for a `--user` install replace
`/var/lib/flatpak` with `~/.local/share/flatpak`. Create the `TMPDIR` directory
before the first start. To run the test suite, additionally set
`KICAD_DEMO_DIR` to
`/var/lib/flatpak/app/org.kicad.KiCad/current/active/files/share/kicad/demos/pic_programmer`.

Inside the sandbox, KiCad's Python sees the footprint and 3D-model libraries
under `/app/extensions/Library`, not at their host paths. For the global
libraries, footprint placement and replacement and the 3D body check fall back
to that location. A missing project library still fails.

Not covered on Linux yet: `ipc_open_board` cannot detect an already running
PCB editor (the check uses `tasklist`), so open the board in KiCad manually.

## Vendor part search setup

DigiKey credentials are read from
`C:\Users\<user>\.config\opencode\parts-purchase\digikey.json` by default
(outside the repository):

```json
{
  "client_id": "...",
  "client_secret": "...",
  "customer_id": "..."
}
```

Override the path with `PARTS_MCP_DIGIKEY_CREDENTIALS`. The file must not be
committed.

## Core profile (recommended for agents)

Set `KICAD_MCP_PROFILE=core` to expose a compact, capability-oriented surface
(38 tools) instead of the full 139-tool legacy profile. The full profile remains
available for compatibility.

| Area | Tools |
|---|---|
| System | `system_info`, `system_capabilities` |
| Project | `project_describe`, `project_diff` |
| Board | `board_describe`, `board_footprint`, `board_net`, `board_tracks`, `board_edit`, `board_validate`, `find_free_area`, `find_via`, `find_route`, `render_pcb` |
| Schematic | `sch_describe`, `sch_component`, `sch_edit`, `sch_validate` |
| Manufacturing | `manufacturing_build`, `manufacturing_verify`, `manufacturing_repack`, `manufacturing_release` |
| Autoroute | `autoroute_plan`, `autoroute_run`, `autoroute_compare` |
| Analysis | `power_analyze`, `stackup_analyze`, `thermal_via_analyze`, `library_sync` |
| Parts | `parts_search`, `parts_bom` |
| Review | `review_run`, `drc_fix_plan` |

Resources: `kicad://project/{path}`, `kicad://board/{path}`,
`kicad://schematic/{path}`, `kicad://netlist/{path}`, `kicad://stackup/{path}`,
`kicad://drc/{path}`, `kicad://erc/{path}`, `kicad://manufacturing/{dir}`.

Prompts: `review_board`, `release_board`, `autoroute_board`, `fix_drc`.

Example configuration:

```jsonc
{
  "mcp": {
    "servers": {
      "kicad": {
        "type": "local",
        "command": ["C:\\MCP\\kicad\\.venv\\Scripts\\python.exe", "-m", "kicad_mcp"],
        "environment": { "KICAD_MCP_PROFILE": "core" }
      }
    }
  }
}
```

`board_describe`/`project_describe` now return `position_mm` as floats.
`board_validate` combines DRC, mechanical, silk, GND-island, sliver, keepout and
duplicate-track checks; `sch_validate` combines ERC and connectivity;
`review_run` returns PASS/CONDITIONAL/FAIL. `manufacturing_verify` and
`review_run` also run fabricator via DFM checks (`fabricator="jlcpcb"` by
default; flags 0.20/0.40 mm vias requiring JLCPCB's paid 4-Wire Kelvin Test)
and return a `dfm` block with issues, matching `via_uuids` and the recommended
diameter; `review_run` adds a `dfm` condition while issues remain.

## Profile policy

- **core** (`KICAD_MCP_PROFILE=core`, default): 33 capability tools, 8 resources,
  4 prompts. New work should use this surface.
- **full** (`KICAD_MCP_PROFILE=full`, legacy): 139 tools retained for
  compatibility. It receives no new tools; duplicate/legacy names remain until a
  major-version removal, and are documented as legacy.
- Both profiles share the same service/adapters layer, cache and revision
  semantics.

## Tools (139)

Legacy full profile (`KICAD_MCP_PROFILE=full`); the core profile above is the
recommended default.

| Category | Tools |
|---|---|
| Project | `create_project`, `list_projects` |
| Schematic analysis | `read_schematic`, `list_components`, `sch_revision` |
| Connectivity | `export_netlist`, `list_nets`, `trace_net`, `trace_schematic_pin` (pin's net + all connected pins), `netlist_diff` (fresh export by default; `refresh`, `expected_revision`, mtime/hash metadata) |
| Validation | `run_erc`, `run_drc` (structured severity/type/net/items, `offset`/`limit`, filters, report SHA-256), `find_duplicate_tracks`, `find_isolated_islands` |
| PCB inspection | `get_board_info` (KiCad 10 pad-level nets, thickness, stackup, netclasses, unconnected pads, optional schematic net merge), `get_board_footprint_info` (placed footprint: pads, nets, attributes, fields, bbox, 3D models with `${KIPRJMOD}` expansion), `get_pad_info`, `list_tracks` (UUIDs, nets, layers, widths, endpoints, bbox filter), `get_footprint_bbox`, `pcb_revision`, `render_pcb` |
| PCB editing | `add_tracks`, `add_via`, `delete_tracks`, `trim_track` (`keep_mm` fixes the other endpoint), `set_track` (both endpoints), `prune_dangling`, `refill_zones`, `pcb_batch` (one transaction, dry-run, rollback, expected revision, local staging + atomic save, top-level `error`/`failed_operations`, strict net names), `set_pad_net`, `set_footprint_value`, `replace_footprint`, `replace_footprints` (bulk, one load/save), `place_footprint`, `delete_footprint`, `move_footprint` (with `layer` flip), `set_footprint_attributes`, `set_footprint_lib_id`, `set_track_width`, `set_via_size`, `clear_routing`, `add_board_text`, `move_board_text`, `delete_board_text`, `widen_net`, `fix_starved_thermals`, `set_zone_connection`, `add_zone`, `add_keepout`, `set_zone_priority`, `remove_islands`, `delete_zone` |
| Schematic editing | `sch_add_wire`, `sch_add_label`, `sch_add_no_connect`, `sch_set_value`, `sch_set_property`, `sch_add_symbol` (embeds/flattens lib_symbols, supports `extends`, returns pin sheet positions), `sch_get_symbol_pins`, `move_wire_endpoint`, `set_wire`, `sch_batch` (symbol + wire + label + no-connect + properties in one save), `sch_delete_item` |
| Library | `search_symbols`, `search_footprints`, `get_pinout`, `get_footprint_info`, `list_libraries` |
| Mechanical | `mechanical_check`, `check_courtyard`, `check_component_overlaps` (3D-model/fab body boxes: overlaps, near-touches, courtyard-only), `check_silk_overlaps` (silk overlaps, coincident duplicates, close pairs, silk over pads), `check_3d_models`, `board_edge_clearance` |
| Manufacturing | `export_gerbers` (optional standard profile with all inner copper layers, `stale_files`, SHA-256 manifest), `export_drill` (validated `map_format`), `export_bom`, `export_pos`, `export_cpl` (JLCPCB CPL + rotation corrections + polarity audit), `verify_cpl` (CPL/BOM/PCB placement, rotation and polarity check), `autoroute` (Freerouting 2.6.0 DSN/SES), `export_step`, `export_pdf`, `export_dsn` (Specctra DSN), `import_ses` (routed session import), `manufacturing_profile` (standard layers + drill/POS/BOM/CPL/STEP/PDF + SHA-256 manifest), `verify_manufacturing_output` |
| BOM / sourcing | `bom_enrich` (MPN/Manufacturer/Supplier/Stock/Alternate + database merge), `bom_validate_mpn`, `check_orderable_bom` (LCSC per-group orderability), `prepare_orderable_bom` (optionally writes LCSC fields back), `apply_lcsc_to_schematic`, `apply_lcsc_bom_to_schematic`, `apply_lcsc_bom_to_pcb`, `check_orderable_pcb_bom` |
| Vendor part search | `search_parts` (`digikey` default, `icmart`, `lcsc`, `all`), `search_digikey`, `search_icmart`, `search_lcsc` (catalog/package/stock filters), `search_lcsc_bom`, `compare_parts`, `get_part`, `get_digikey_product`, `get_icmart_product`, `get_lcsc_part` (`product_code`/`lcsc_id`/`code`), `get_lcsc_alternatives` (package/stock filters) |
| BOM purchasing | `bom_purchase_list` (per-item options, recommended option, availability, estimated KRW total), `check_digikey_bom` (strict MPN/stock check) |
| Staged editing | `edit_begin` (stages PCB + `.kicad_pro` + lib tables), `edit_commit` (atomic commit with backup/revision; `expected_revision` checks the target) |
| Live IPC | `ipc_open_board`, `ipc_board_info`, `ipc_get_schematic`, `ipc_list_nets`, `ipc_list_items`, `ipc_get_selection`, `ipc_items_at_point`, `ipc_add_track`, `ipc_add_via`, `ipc_batch` (one undo step via begin/push/drop commit), `ipc_delete_items`, `ipc_save`, `ipc_refill_zones`, `ipc_set_active_layer` |
| Status | `get_kicad_version`, `check_autorouter` (Freerouting 2.6.0+/Java 25+ readiness + manual install steps), `doctor` (tool registry count, critical-tool check, Freerouting version), `self_test` |

Resources: `kicad://board` (live IPC), `kicad://schematic` (live IPC),
`kicad://schematic-file/{path*}`, `kicad://project/{path*}`.

## BOM item shape for purchasing

`bom_purchase_list` accepts a list of objects:

```json
[
  {"name": "Schottky diode", "mpn": "SB540-E3/54", "digikey_pn": "SB540-E3/54GICT-ND", "qty": 2},
  {"name": "100nF", "mpn": "K104K15X7RF5TH5", "qty": 9},
  {"name": "10k", "mpn": "CFR-25JB-52-10K", "qty": 10}
]
```

`mpn`, `digikey_product_number`, `digikey_pn`, `digikey_mpn`, and `icmart_id`
are optional for `bom_purchase_list`; when absent the server searches the
selected site. Use exact MPNs or known product ids for deterministic results.
`check_digikey_bom` requires an exact MPN or DigiKey product number for every
non-module item; generic value-only items are rejected so a fuzzy match is never
reported as orderable.

## Safety

- `KICAD_MCP_SAFE_MODE=1` requires `confirm=True` on destructive tools.
- `dry_run` is available on PCB/schematic edit tools; `pcb_batch` rolls back on
  failure and checks `expected_revision`.
- Credentials live outside the repository.

## Live IPC connection (optional)

`get_kicad_version` reports a live IPC connection when:

1. KiCad GUI is running
2. Preferences > Plugins > "Enable KiCad API server" is on
3. A PCB editor document is open

Without it, all file-based tools still work headless via `kicad-cli`.

The KiCad IPC API has no open-document command. `ipc_open_board` therefore
launches `pcbnew.exe` with the PCB path when no PCB editor is running, and waits
until the document appears in IPC. If `pcbnew.exe` is already running it does
not launch a second editor; open the board manually in that case.

## Tests

```powershell
uv run --with pytest pytest -q            # 123 unit tests (core profile + contracts + golden-board smoke + migration map + edit safety + vendor parsers + autoroute + CPL + skills + UTF-8 guard); set KICAD_GOLDEN_PCB to include the golden-board test
python tests/integration_test.py          # 19 tool-level checks against a real KiCad demo project
python tests/stdio_test.py                # MCP stdio handshake, tools/list (139), sample calls
python scripts/ci_check.py                # CI subset: compile, release metadata, skills, encoding/metrics
python tests/smoke_live_parts.py          # live read-only DigiKey/IC Mart smoke test
```

The unit tests need no network and no KiCad install. `integration_test.py` copies
the KiCad `pic_programmer` demo project into a temp directory; override
`KICAD_DEMO_DIR` and `KICAD_MCP_TEST_DIR` if KiCad is installed elsewhere.
`smoke_live_parts.py` performs read-only searches and product lookups; DigiKey
requires the credential file above.

## Edit semantics

- **`expected_revision`**: pass the SHA-256 returned by `pcb_revision` /
  `sch_revision`. Every edit refuses to run when the file changed since it was
  read. For `edit_commit` the check is against the **target** file, not the
  staging copy.
- **`trim_track`**: `from_mm` names the endpoint to move and `to_mm` the new
  position; the other endpoint is kept. Pass `keep_mm` to state explicitly which
  endpoint must stay fixed ??safer when both ends are near the requested point.
  The call fails when `from_mm` is not within 0.25 mm of an endpoint or when the
  result would be shorter than 0.01 mm. `set_track` sets both endpoints
  explicitly.
- **Net names**: `add_tracks` / `add_via` require an existing net and verify the
  resolved net name after insertion. Unknown nets fail with `net_not_found` and
  the board is not modified.
- **Zone connection modes**: `set_zone_connection` accepts `full`, `thermal`,
  `none`, `tht_thermal`, `inherited`. Any other value is rejected (it is not
  silently ignored).
- **Gerber profiles**: `export_gerbers(profile="standard")` emits F.Cu, every
  inner copper layer (`In1.Cu` ??, B.Cu, silkscreen, mask, paste and Edge.Cuts.
  The response includes `files`, `stale_files` (present in the output dir but not
  regenerated) and a SHA-256 `manifest`. `export_drill(generate_map=True)`
  accepts `map_format` of `pdf`, `gerberx2`, `ps`, `dxf` or `svg`.
- **3D models**: `check_3d_models` verifies that referenced model files exist
  (with `${KIPRJMOD}` and `${KICAD*_3DMODEL_DIR}` expanded);
  `check_component_overlaps` uses those models plus fab outlines and pads for
  physical body/courtyard overlap checks. They answer different questions:
  model presence vs mechanical collision. `get_board_footprint_info` returns each
  footprint's raw model filename, expanded path and `exists`.

## Known limits

- Schematic editing is text-level (`.kicad_sch` S-expression editing); KiCad has
  no official schematic API. Re-run ERC after edits.
- `get_board_info` parses `.kicad_pcb` directly (fast); for design-rule-precise
  data prefer `run_drc`.
- Live IPC tools require the KiCad GUI, the API server, and an open PCB document.
- IC Mart parses server-rendered HTML; LCSC uses its public JSON API. A site
  redesign can break either. DigiKey uses a stable JSON API.
- DigiKey API quotas apply; requests are rate-limited and tokens cached.
- Module parts are excluded from purchase BOMs by default and are not orderable
  through these tools.
- No login, checkout or payment automation for any vendor.

## License

MIT
