"""Freerouting autoroute integration.

Exports a Specctra DSN, runs the Freerouting executable JAR with a Java runtime
that meets ``MIN_JAVA_MAJOR``, and imports the resulting SES back into the board.

The JAR is auto-detected from the official KiCad Freerouting plugin
(``Documents/KiCad/<version>/3rdparty/plugins/app_freerouting_kicad-plugin``)
or from ``~/.kicad-mcp/freerouting.jar``.  Override with ``FREEROUTING_JAR``
and ``FREEROUTING_JAVA``.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

from . import paths, pcb_edit

MIN_JAVA_MAJOR = 25
MIN_FREEROUTING_VERSION = (2, 6, 0)
MIN_FREEROUTING_VERSION_TEXT = ".".join(
    str(part) for part in MIN_FREEROUTING_VERSION
)
JAVA_DOWNLOAD_URL = (
    f"https://adoptium.net/temurin/releases/?version={MIN_JAVA_MAJOR}"
)
JAVA_SECURITY_MIN = (25, 0, 5, 1)
JAVA_SECURITY_NOTE = (
    "OpenJDK Base64 intrinsics advisory CVE-2026-114938: use Temurin "
    "25.0.5.1+2 or newer. autoroute applies -XX:-UseBASE64Intrinsics as a "
    "local mitigation until the runtime is updated."
)
FREEROUTING_DOWNLOAD_URL = (
    "https://github.com/freerouting/freerouting/releases/tag/"
    f"v{MIN_FREEROUTING_VERSION_TEXT}"
)
FREEROUTING_GIT_URL = "https://github.com/freerouting/freerouting"
FREEROUTING_GIT_INSTALL_SCRIPT = "scripts/install_freerouting_from_git.ps1"
# Mitigation for the OpenJDK Base64 intrinsics advisory (CVE-2026-114938).
# Safe on HotSpot 25; Freerouting does not depend on the intrinsic path.
JAVA_SAFETY_ARGS = ("-XX:-UseBASE64Intrinsics",)
JAVA_VENDOR_DIRS = (
    "Eclipse Adoptium",
    "Java",
    "Microsoft",
    "Zulu",
    "Amazon Corretto",
    "BellSoft",
    "Semeru",
)
INSTALL_GUIDE = (
    f"Freerouting {MIN_FREEROUTING_VERSION_TEXT} is required. "
    "Preferred: build it from the official Git repository with "
    f"{FREEROUTING_GIT_INSTALL_SCRIPT} "
    f"(git clone {FREEROUTING_GIT_URL} tag v{MIN_FREEROUTING_VERSION_TEXT}, "
    "then the Gradle wrapper task executableJar); it installs to "
    "%USERPROFILE%\\.kicad-mcp\\freerouting\\freerouting-2.6.0.jar. "
    f"Manual alternative: download freerouting-{MIN_FREEROUTING_VERSION_TEXT}.jar "
    f"from {FREEROUTING_DOWNLOAD_URL} and place it in the same directory, or "
    "install the official Freerouting plugin in KiCad's Plugin and Content "
    "Manager (auto-detected under "
    "Documents/KiCad/<version>/3rdparty/plugins/app_freerouting_kicad-plugin/jar). "
    f"Install Eclipse Temurin JDK {MIN_JAVA_MAJOR}+ ({JAVA_DOWNLOAD_URL}); "
    "use 25.0.5.1+2 or newer for the CVE-2026-114938 Base64 fix. "
    "Set FREEROUTING_JAR / FREEROUTING_JAVA to override the detected paths. "
    "Run check_autorouter to verify."
)


def _version_key(path: Path) -> tuple[int, ...]:
    match = re.search(r"freerouting-(\d+(?:\.\d+)*)\.jar$", path.name)
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def _version_tuple(value: str | None) -> tuple[int, ...]:
    if not value:
        return (0,)
    parts = re.findall(r"\d+", str(value))
    return tuple(int(part) for part in parts) if parts else (0,)


def jar_version(path: str | Path) -> str | None:
    """Return the Freerouting version from the file name or JAR manifest.

    The official JAR is named ``freerouting-<version>.jar``.  A renamed JAR (for
    example ``%USERPROFILE%\\.kicad-mcp\\freerouting.jar``) is read from
    ``META-INF/MANIFEST.MF`` instead.
    """
    jar = Path(path)
    match = re.search(
        r"freerouting-(\d+(?:\.\d+)*)\.jar$", jar.name, re.IGNORECASE
    )
    if match:
        return match.group(1)
    try:
        with zipfile.ZipFile(jar) as archive:
            manifest = archive.read("META-INF/MANIFEST.MF").decode(
                "utf-8", "replace"
            )
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    for line in manifest.splitlines():
        key, _, value = line.partition(":")
        if key.strip().lower() in (
            "implementation-version",
            "bundle-version",
            "specification-version",
        ):
            value = value.strip()
            if value:
                return value
    return None


def find_freerouting_jar() -> Path:
    """Return the newest Freerouting executable JAR available.

    Search order: FREEROUTING_JAR override, the MCP-managed Git install
    (``~/.kicad-mcp/freerouting``), the official KiCad plugin, then the legacy
    ``~/.kicad-mcp/freerouting.jar``.  Ties are resolved in that order.
    """
    override = os.environ.get("FREEROUTING_JAR", "").strip()
    if override:
        path = Path(override)
        if path.is_file():
            return path
        raise FileNotFoundError(f"FREEROUTING_JAR does not exist: {path}")

    candidates: list[Path] = []
    home = Path.home()
    managed = home / ".kicad-mcp" / "freerouting"
    if managed.is_dir():
        candidates.extend(managed.glob("freerouting-*.jar"))
    for root in (home / "Documents" / "KiCad", home / "AppData" / "Roaming" / "kicad"):
        if root.is_dir():
            candidates.extend(
                root.glob(
                    "*/3rdparty/plugins/app_freerouting_kicad-plugin/jar/freerouting-*.jar"
                )
            )
    legacy = home / ".kicad-mcp" / "freerouting.jar"
    if legacy.is_file():
        candidates.append(legacy)

    if not candidates:
        raise FileNotFoundError(
            "Freerouting JAR not found. Run "
            f"{FREEROUTING_GIT_INSTALL_SCRIPT}, install the official Freerouting "
            "plugin in KiCad's Plugin and Content Manager, or set FREEROUTING_JAR."
        )
    return max(candidates, key=_version_key)


def install_metadata(jar: str | Path | None = None) -> dict | None:
    """Return the Git-install metadata recorded next to a managed JAR.

    ``scripts/install_freerouting_from_git.ps1`` writes ``install.json`` with
    the tag, commit, SHA-256, Java home and build time.  Returns ``None`` when
    the JAR was not installed by that script.
    """
    jar_path = Path(jar) if jar is not None else None
    if jar_path is None:
        try:
            jar_path = find_freerouting_jar()
        except Exception:
            return None
    meta_path = jar_path.parent / "install.json"
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    recorded = data.get("jar")
    if recorded and Path(str(recorded)).name != jar_path.name:
        return None
    return data


def _java_info(java: Path) -> tuple[int, tuple[int, ...]]:
    """Return (major, full version tuple) for a Java executable."""
    try:
        proc = subprocess.run(
            [str(java), "-version"],
            capture_output=True,
            check=False,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return 0, ()
    text = proc.stderr or proc.stdout or ""
    match = re.search(r'version "([^"]+)"', text)
    if not match:
        return 0, ()
    parts = tuple(int(part) for part in re.findall(r"\d+", match.group(1)))
    return (parts[0] if parts else 0), parts


def _java_major(java: Path) -> int:
    return _java_info(java)[0]


def _java_version(java: Path) -> str:
    major, parts = _java_info(java)
    return ".".join(str(part) for part in parts) if major else ""


def _java_binary_name() -> str:
    return "java.exe" if os.name == "nt" else "java"


def _java_candidates() -> list[Path]:
    """Collect Java candidates from JAVA_HOME, Program Files, the managed
    ``~/.kicad-mcp/jdk`` install, ``<repo>/tools/jdk*`` and PATH."""
    candidates: list[Path] = []
    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        candidates.append(Path(java_home) / "bin" / _java_binary_name())

    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    for vendor in JAVA_VENDOR_DIRS:
        for pattern in (
            program_files / vendor / "jdk-*" / "bin" / _java_binary_name(),
            program_files / vendor / "jdk*" / "bin" / _java_binary_name(),
        ):
            candidates.extend(Path(path) for path in glob.glob(str(pattern)))

    managed_jdk = Path.home() / ".kicad-mcp" / "jdk"
    if managed_jdk.is_dir():
        candidates.extend(
            Path(path)
            for path in glob.glob(str(managed_jdk / "*" / "bin" / _java_binary_name()))
        )

    repo_tools = Path(__file__).resolve().parents[2] / "tools"
    if repo_tools.is_dir():
        candidates.extend(
            Path(path)
            for path in glob.glob(str(repo_tools / "jdk*" / "bin" / _java_binary_name()))
        )

    on_path = shutil.which("java")
    if on_path:
        candidates.append(Path(on_path))

    seen: set[str] = set()
    unique: list[Path] = []
    for candidate in candidates:
        key = str(candidate).lower()
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def find_java() -> Path:
    """Return the newest Java runtime that meets ``MIN_JAVA_MAJOR``.

    Candidates are ranked by their full version (major.minor.patch...), so a
    managed Temurin 25.0.5.1+2 install wins over an older JDK 25 in Program
    Files.
    """
    override = os.environ.get("FREEROUTING_JAVA", "").strip()
    if override:
        path = Path(override)
        if not path.is_file():
            raise FileNotFoundError(f"FREEROUTING_JAVA does not exist: {path}")
        return path

    viable: list[tuple[Path, tuple[int, ...]]] = []
    for java in _java_candidates():
        if not java.is_file():
            continue
        major, version = _java_info(java)
        if major >= MIN_JAVA_MAJOR:
            viable.append((java, version))
    if not viable:
        raise RuntimeError(
            f"Freerouting {MIN_FREEROUTING_VERSION_TEXT} needs Java "
            f"{MIN_JAVA_MAJOR}+. Install Temurin {MIN_JAVA_MAJOR} "
            f"({JAVA_DOWNLOAD_URL}) or set FREEROUTING_JAVA."
        )
    viable.sort(key=lambda item: item[1], reverse=True)
    return viable[0][0]


def check_autorouter() -> dict:
    """Check Freerouting and Java readiness with install guidance."""
    result = {
        "ok": False,
        "version_ok": False,
        "java_ok": False,
        "min_freerouting_version": MIN_FREEROUTING_VERSION_TEXT,
        "min_java_major": MIN_JAVA_MAJOR,
        "jvm_safety_args": list(JAVA_SAFETY_ARGS),
        "install_guide": INSTALL_GUIDE,
    }
    try:
        jar = find_freerouting_jar()
        version = jar_version(jar)
        result["jar"] = str(jar)
        result["jar_version"] = version
        result["version_ok"] = _version_tuple(version) >= MIN_FREEROUTING_VERSION
        metadata = install_metadata(jar)
        if metadata:
            result["install"] = metadata
            result["install_source"] = "git"
        elif os.environ.get("FREEROUTING_JAR", "").strip():
            result["install_source"] = "override"
        elif ".kicad-mcp" in str(jar).lower():
            result["install_source"] = "managed"
        else:
            result["install_source"] = "kicad-plugin"
        if not result["version_ok"]:
            result["jar_error"] = (
                f"Freerouting {version or 'unknown'} is older than "
                f"{MIN_FREEROUTING_VERSION_TEXT}"
            )
    except Exception as exc:
        result["jar_error"] = f"{type(exc).__name__}: {exc}"
    try:
        java = find_java()
        major = _java_major(java)
        result["java"] = str(java)
        result["java_major"] = major
        result["java_ok"] = major >= MIN_JAVA_MAJOR
        version_text = _java_version(java)
        result["java_version"] = version_text
        result["java_security_ok"] = (
            _version_tuple(version_text) >= JAVA_SECURITY_MIN
        )
        if not result["java_security_ok"]:
            result["java_security_note"] = JAVA_SECURITY_NOTE
        if not result["java_ok"]:
            result["java_error"] = f"Java {major} is older than {MIN_JAVA_MAJOR}"
    except Exception as exc:
        result["java_error"] = f"{type(exc).__name__}: {exc}"
    result["ok"] = result["version_ok"] and result["java_ok"]
    return result


_OPTIMIZER_PATIENCE = {"balanced", "patient", "exhaustive"}


def _run_freerouting(command: list[str], timeout_seconds: float):
    """Run Freerouting and turn a timeout into a diagnostic error.

    A bare ``subprocess.TimeoutExpired`` only prints the argument list, which
    hides whether the router was slow or the process never started.
    """
    try:
        return subprocess.run(
            command,
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"")
        stderr = (exc.stderr or b"")
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        raise RuntimeError(
            "Freerouting did not finish within %.0fs and was killed. "
            "It produced no routing result, so the board is unchanged. "
            "Try fewer passes, fewer routing layers, or a longer "
            "timeout_seconds (last output: %s)"
            % (float(timeout_seconds), (stderr or stdout or "none")[-400:])
        ) from exc


def apply_layer_roles(dsn: Path, layer_roles: dict[str, str] | None) -> dict:
    """Rewrite DSN layer types so the router keeps plane layers free.

    ``{"In1.Cu": "power"}`` turns ``(layer In1.Cu (type signal))`` into
    ``(type power)``. Freerouting then treats the layer as a plane instead of a
    routing layer, which is the only way to keep a solid reference plane.
    """
    roles = {str(key): str(value) for key, value in (layer_roles or {}).items()}
    if not roles:
        return {"applied": {}, "missing": []}
    try:
        text = dsn.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"applied": {}, "missing": sorted(roles), "error": str(exc)}
    applied: dict[str, str] = {}
    missing: list[str] = []
    for name, role in roles.items():
        pattern = re.compile(
            r"(\(layer\s+" + re.escape(name) + r"\s*\n\s*)\(type\s+\w+\)"
        )
        text, count = pattern.subn(
            lambda match, value=role: match.group(1) + f"(type {value})", text
        )
        if count:
            applied[name] = role
        else:
            missing.append(name)
    if applied:
        dsn.write_text(text, encoding="utf-8", newline="\n")
    return {"applied": applied, "missing": missing}


def _design_input(pcb: Path, dsn: Path, use_project_rules: bool) -> str:
    """Build the ``-de`` value: DSN plus the KiCad project context.

    Freerouting reads zone clearances/min thickness, copper-to-edge and
    hole clearances, minimum track width and custom rules only when the
    ``.kicad_pcb`` / ``.kicad_pro`` / ``.kicad_dru`` files are supplied
    alongside the DSN.  Without them the DSN carries net-class clearances only.
    """
    parts = [str(dsn)]
    if use_project_rules:
        for candidate in (
            pcb,
            pcb.with_suffix(".kicad_pro"),
            pcb.with_suffix(".kicad_dru"),
        ):
            if candidate.is_file():
                parts.append(str(candidate))
    return "+".join(parts)


def _comma_list(values: list[str] | None) -> str:
    return ",".join(str(value).strip() for value in values or [] if str(value).strip())


def _routing_summary(data: dict | None) -> dict | None:
    """Condense Freerouting's result JSON into the fields that matter for review."""
    if not isinstance(data, dict):
        return None
    stats = data.get("board_statistics") or {}
    connections = stats.get("connections") or {}
    violations = stats.get("clearance_violations") or {}
    traces = stats.get("traces") or {}
    vias = stats.get("vias") or {}
    return {
        "final_state": data.get("final_state"),
        "normalized_score": data.get("normalized_score"),
        "optimizer_score": data.get("optimizer_score"),
        "exit_code": data.get("exit_code"),
        "output_written": data.get("output_written"),
        "incomplete_connections": connections.get("incomplete_count"),
        "clearance_violations": violations.get("total_count"),
        "trace_count": traces.get("total_count"),
        "via_count": vias.get("total_count"),
        "trace_length_mm": traces.get("total_length_mm"),
        "layers": (stats.get("layers") or {}).get("total_count"),
        "nets": (stats.get("nets") or {}).get("total_count"),
    }


def autoroute(
    pcb_path: str | Path,
    passes: int = 100,
    timeout_seconds: float = 600.0,
    dsn_path: str | Path | None = None,
    ses_path: str | Path | None = None,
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
    layer_roles: dict[str, str] | None = None,
) -> dict:
    """Route a PCB with Freerouting and import the SES result.

    ``use_project_rules`` passes the DSN plus ``.kicad_pcb`` / ``.kicad_pro`` /
    ``.kicad_dru`` so Freerouting honours zone clearances, copper-to-edge and
    hole clearances, minimum track width and KiCad custom rules.
    ``ignore_net_classes`` skips classes handled by zones (for example GND);
    ``priority_net_classes`` routes critical nets first.  ``refill`` refills
    copper zones after the SES import (recommended before DRC).
    """
    pcb = paths.normalize_path(pcb_path)
    jar = find_freerouting_jar()
    version = jar_version(jar)
    if _version_tuple(version) < MIN_FREEROUTING_VERSION:
        raise RuntimeError(
            f"Freerouting {version or 'unknown'} is installed, but "
            f"{MIN_FREEROUTING_VERSION_TEXT}+ is required. {INSTALL_GUIDE}"
        )
    java = find_java()
    java_major = _java_major(java)
    if java_major and java_major < MIN_JAVA_MAJOR:
        raise RuntimeError(
            f"Java {java_major} is installed, but Java {MIN_JAVA_MAJOR}+ is required. "
            f"Install Temurin {MIN_JAVA_MAJOR} ({JAVA_DOWNLOAD_URL}) or set FREEROUTING_JAVA."
        )
    if int(passes) < 0:
        raise ValueError("passes must be >= 0")
    if optimizer_patience is not None and optimizer_patience not in _OPTIMIZER_PATIENCE:
        raise ValueError(
            "optimizer_patience must be one of "
            + ", ".join(sorted(_OPTIMIZER_PATIENCE))
        )
    for name, value in (
        ("optimizer_max_passes", optimizer_max_passes),
        ("stagnation_pass_limit", stagnation_pass_limit),
        ("max_threads", max_threads),
        ("plane_share_gap_um", plane_share_gap_um),
    ):
        if value is not None and int(value) < 0:
            raise ValueError(f"{name} must be >= 0")

    dsn = paths.normalize_path(dsn_path) if dsn_path else pcb.with_suffix(".dsn")
    ses = paths.normalize_path(ses_path) if ses_path else pcb.with_suffix(".ses")
    result_json = ses.with_suffix(".result.json")

    export = pcb_edit.export_dsn(pcb, dsn)
    roles = apply_layer_roles(dsn, layer_roles)
    design_input = _design_input(pcb, dsn, use_project_rules)
    command = [
        str(java),
        *JAVA_SAFETY_ARGS,
        "-jar",
        str(jar),
        "--gui.enabled=false",
        "-l",
        str(language),
        "-de",
        design_input,
        "-do",
        str(ses),
        f"--router.result_json={result_json}",
        f"--router.autorouter.max_passes={int(passes)}",
    ]
    if optimizer_enabled:
        command.append("--router.optimizer.enabled=true")
        if optimizer_patience:
            command.append(f"--router.optimizer.patience={optimizer_patience}")
        if optimizer_max_passes is not None:
            command.append(
                f"--router.optimizer.max_passes={int(optimizer_max_passes)}"
            )
        if optimizer_improvement_threshold is not None:
            command.append(
                "--router.optimizer.improvement_threshold="
                + str(float(optimizer_improvement_threshold))
            )
        if optimizer_via_nudge:
            command.append("--router.optimizer.via_nudge_enabled=true")
    else:
        command.append("--router.optimizer.enabled=false")
    ignored = _comma_list(ignore_net_classes)
    if ignored:
        command.append(f"--router.autorouter.ignore_net_classes={ignored}")
    priority = _comma_list(priority_net_classes)
    if priority:
        command.append(f"--router.autorouter.priority_net_classes={priority}")
    if via_costs is not None:
        command.append(f"--router.via_costs={int(via_costs)}")
    if plane_via_costs is not None:
        command.append(f"--router.plane_via_costs={int(plane_via_costs)}")
    planes = _comma_list(plane_nets)
    if planes:
        command.append(f"--router.plane_nets={planes}")
    if plane_as_priority:
        command.append("--router.autorouter.plane_as_priority=true")
        if plane_share_gap_um is not None:
            command.append(
                f"--router.autorouter.plane_share_gap_um={int(plane_share_gap_um)}"
            )
    if stagnation_pass_limit is not None:
        command.append(
            f"--router.autorouter.stagnation_pass_limit={int(stagnation_pass_limit)}"
        )
    if max_threads is not None:
        command.append(f"--router.max_threads={int(max_threads)}")
    if seed is not None:
        command.append(f"--router.autorouter.item_order_seed={int(seed)}")
    if disable_analytics:
        command.append("--usage_and_diagnostic_data.disable_analytics=true")

    proc = _run_freerouting(command, timeout_seconds)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Freerouting failed with exit code {proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[-2000:]}"
        )
    if not ses.is_file():
        raise RuntimeError(f"Freerouting did not write the SES file: {ses}")

    imported = pcb_edit.import_ses(pcb, ses, backup=backup)
    refill_result = None
    if refill:
        try:
            refill_result = pcb_edit.refill_zones(pcb, backup=backup)
        except Exception as exc:
            refill_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    routing_result = None
    if result_json.is_file():
        try:
            routing_result = json.loads(
                result_json.read_text(encoding="utf-8-sig")
            )
        except (OSError, json.JSONDecodeError):
            routing_result = None
    routing_summary = _routing_summary(routing_result)
    stdout_tail = (proc.stdout or "").strip().splitlines()[-20:]
    stderr_tail = (proc.stderr or "").strip().splitlines()[-20:]
    metadata = install_metadata(jar)
    return {
        "ok": True,
        "pcb": str(pcb),
        "dsn": str(dsn),
        "ses": str(ses),
        "result_json": str(result_json) if result_json.is_file() else None,
        "routing_result": routing_result,
        "routing_summary": routing_summary,
        "design_inputs": design_input,
        "use_project_rules": bool(use_project_rules),
        "jar": str(jar),
        "jar_version": version,
        "jar_install": metadata,
        "java": str(java),
        "java_major": java_major,
        "java_version": _java_version(java),
        "jvm_safety_args": list(JAVA_SAFETY_ARGS),
        "passes": int(passes),
        "optimizer": {
            "enabled": bool(optimizer_enabled),
            "patience": optimizer_patience,
            "max_passes": optimizer_max_passes,
            "improvement_threshold": optimizer_improvement_threshold,
            "via_nudge": bool(optimizer_via_nudge),
        },
        "ignore_net_classes": list(ignore_net_classes or []),
        "priority_net_classes": list(priority_net_classes or []),
        "via_costs": via_costs,
        "plane_via_costs": plane_via_costs,
        "plane_nets": list(plane_nets or []),
        "plane_as_priority": bool(plane_as_priority),
        "plane_share_gap_um": plane_share_gap_um,
        "refill": refill_result,
        "export": export,
        "import": imported,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "command": command,
    }
