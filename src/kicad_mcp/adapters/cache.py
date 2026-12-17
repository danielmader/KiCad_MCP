"""Revision-keyed JSON cache for expensive read-only results."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any, Callable

from . import metrics


class RevisionCache:
    """Persist results keyed by kind, file revision and parameters.

    The cache is intentionally simple: one JSON file per key under
    ``%TEMP%/kicad-mcp/cache`` (or a caller-provided root).  A revision change
    produces a different key, so stale results are never returned.
    """

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = (
            Path(root)
            if root
            else Path(tempfile.gettempdir()) / "kicad-mcp" / "cache"
        )
        self.root.mkdir(parents=True, exist_ok=True)

    def _key(self, kind: str, revision: str, params: Any) -> str:
        payload = json.dumps(
            {"kind": kind, "revision": revision, "params": params},
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get(
        self,
        kind: str,
        revision: str,
        params: Any,
        compute: Callable[[], Any],
        cache_if: Callable[[Any], bool] | None = None,
    ) -> dict:
        key = self._key(kind, revision, params)
        path = self.root / f"{key}.json"
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                cached_data = payload["data"]
                if cache_if is not None and not cache_if(cached_data):
                    # Drop a previously stored transient failure.
                    try:
                        path.unlink()
                    except OSError:
                        pass
                else:
                    metrics.record("cache", kind=kind, hit=True, key=key)
                    return {"data": cached_data, "cached": True, "key": key}
            except (OSError, json.JSONDecodeError, KeyError):
                pass
        data = compute()
        if cache_if is not None and not cache_if(data):
            # A transient failure must not become a cached clean result.
            metrics.record("cache", kind=kind, hit=False, key=key, stored=False)
            return {"data": data, "cached": False, "key": key}
        try:
            payload = json.dumps(
                {
                    "kind": kind,
                    "revision": revision,
                    "params": params,
                    "data": data,
                },
                ensure_ascii=False,
            )
            path.write_text(payload, encoding="utf-8")
        except (OSError, TypeError):
            pass
        metrics.record("cache", kind=kind, hit=False, key=key)
        return {"data": data, "cached": False, "key": key}

    def stats(self) -> dict:
        files = list(self.root.glob("*.json"))
        size = sum(path.stat().st_size for path in files if path.is_file())
        return {
            "root": str(self.root),
            "entries": len(files),
            "bytes": size,
        }

    def clear(self) -> int:
        removed = 0
        for path in self.root.glob("*.json"):
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed


DEFAULT_CACHE = RevisionCache()

