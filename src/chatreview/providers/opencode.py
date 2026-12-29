"""Read OpenCode SQLite evidence through deterministic, private session exports.

The source database is opened read-only, including its live WAL. A single read
transaction supplies each export cycle. Exact SQLite row values (including the
original JSON strings) are retained; byte offsets refer to the generated export,
not to SQLite pages. Credentials, diagnostics and snapshot repositories are excluded.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal

import msgspec

from chatreview.providers.base import (
    ProviderAdapter,
    add_fragment,
    extract_common_artifacts,
    normalize_adapter_roots,
    stable_hash,
)
from chatreview.types import Artifact, ParsedRecord, SourceSpec, TextFragment


class OpenCodeAdapter(ProviderAdapter):
    """Archive current OpenCode session/message/part tables without source writes."""

    name = "opencode"
    parser_version = 1

    def __init__(
        self,
        root: Path | Iterable[Path],
        archive_root: Path,
        *,
        exclude_dir_prefixes: Iterable[str] = (),
        exclude_title_prefixes: Iterable[str] = (),
    ) -> None:
        self.roots = normalize_adapter_roots(root)
        self.archive_root = archive_root.expanduser().resolve()
        self.exclude_dir_prefixes = tuple(prefix for prefix in exclude_dir_prefixes if prefix)
        self.exclude_title_prefixes = tuple(prefix for prefix in exclude_title_prefixes if prefix)

    def _is_excluded(self, session: dict[str, Any]) -> bool:
        directory = str(session.get("directory") or "")
        title = str(session.get("title") or "")
        if self.exclude_dir_prefixes and any(
            directory.startswith(prefix) for prefix in self.exclude_dir_prefixes
        ):
            return True
        if self.exclude_title_prefixes and any(
            title.startswith(prefix) for prefix in self.exclude_title_prefixes
        ):
            return True
        return False

    def prepare(self) -> list[SourceSpec]:
        """Incrementally refresh exports; unchanged sessions retain their mtime and skip queries."""
        self.archive_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        catalog_path = self.archive_root / "catalog.json"
        with (self.archive_root / ".export.lock").open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            cached_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            if catalog_path.is_file():
                try:
                    existing = msgspec.json.decode(catalog_path.read_bytes())
                except msgspec.DecodeError:
                    existing = []
                if isinstance(existing, list):
                    for item in existing:
                        if isinstance(item, dict) and isinstance(item.get("provenance"), dict):
                            prov = item["provenance"]
                            db_val = prov.get("database")
                            sid_val = prov.get("session_id")
                            if db_val and sid_val:
                                cached_by_key[(str(db_val), str(sid_val))] = item
            sources = []
            now_ms = int(time.time() * 1000)
            for root in self.roots:
                database = root / "opencode.db"
                if not database.is_file() or database.is_symlink():
                    continue
                db_str = str(database)
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("PRAGMA query_only=ON")
                    connection.execute("BEGIN")
                    for session in connection.execute("SELECT * FROM session ORDER BY id"):
                        session = dict(session)
                        if self._is_excluded(session):
                            continue
                        sid = session["id"]
                        time_updated = session.get("time_updated")
                        path = self.archive_root / f"{stable_hash(db_str + ':' + sid)}.json"
                        cached = cached_by_key.get((db_str, sid))
                        if (
                            cached is not None
                            and time_updated is not None
                            and cached.get("time_updated") == time_updated
                            and cached.get("export_schema") == "chatreview.opencode.v1"
                            and path.is_file()
                            and (now_ms - int(time_updated)) > 60_000
                        ):
                            sources.append(cached)
                            continue
                        payload = {
                            "schema": "chatreview.opencode.v1",
                            "database": db_str,
                            "session": session,
                            "messages": [
                                dict(row)
                                for row in connection.execute(
                                    "SELECT * FROM message WHERE session_id=? ORDER BY time_created,id",
                                    (sid,),
                                )
                            ],
                            "parts": [
                                dict(row)
                                for row in connection.execute(
                                    "SELECT * FROM part WHERE session_id=? ORDER BY time_created,id", (sid,)
                                )
                            ],
                        }
                        _write_if_changed(path, msgspec.json.encode(payload, order="sorted"))
                        sources.append(
                            {
                                "path": str(path),
                                "time_updated": time_updated,
                                "export_schema": "chatreview.opencode.v1",
                                "provenance": {
                                    "database": db_str,
                                    "session_id": sid,
                                    "format": "sqlite-row-export",
                                    "source_root": str(root),
                                },
                            }
                        )
            _write_if_changed(catalog_path, msgspec.json.encode(sources))
        return self.discover()

    def discover(self) -> list[SourceSpec]:
        """Read the prepared catalog without opening or exporting the live database."""
        catalog = self.archive_root / "catalog.json"
        if not catalog.is_file():
            return []
        roots = {str(root / "opencode.db") for root in self.roots}
        return [
            SourceSpec(self.name, Path(item["path"]), "session", item["provenance"])
            for item in msgspec.json.decode(catalog.read_bytes())
            if item["provenance"]["database"] in roots and Path(item["path"]).is_file()
        ]

    def record_format(self, source: SourceSpec) -> Literal["json-document"]:
        return "json-document"

    def parse(self, data: dict[str, Any], source: SourceSpec) -> ParsedRecord:
        raise ValueError("OpenCode session exports contain multiple events; use parse_many")

    def parse_many(self, data: Any, source: SourceSpec) -> list[ParsedRecord]:
        """Project persisted messages and parts, preserving tool status and parent IDs."""
        if not isinstance(data, dict) or data.get("schema") != "chatreview.opencode.v1":
            raise ValueError("unsupported OpenCode export")
        session = data["session"]
        common = dict(
            provider=self.name,
            session_external_id=session["id"],
            parent_session_external_id=session.get("parent_id"),
            cwd=session.get("directory"),
            project=session.get("directory"),
        )
        records = [
            ParsedRecord(
                **common,
                event_type="session_meta",
                timestamp=str(session["time_created"]),
                metadata={
                    "title": session.get("title"),
                    "project_id": session.get("project_id"),
                    "database": data["database"],
                },
            )
        ]
        parts: dict[str, list[dict]] = {}
        for row in data["parts"]:
            parts.setdefault(row["message_id"], []).append(row)
        for message in data["messages"]:
            info = msgspec.json.decode(message["data"])
            role = info.get("role")
            fragments: list[TextFragment] = []
            artifacts: list[Artifact] = []
            part_types = []
            for row in parts.get(message["id"], []):
                part = msgspec.json.decode(row["data"])
                kind = part.get("type")
                part_types.append(kind)
                if kind in {"text", "reasoning"}:
                    add_fragment(
                        fragments,
                        artifacts,
                        kind="reasoning" if kind == "reasoning" else f"{role}-message",
                        value=part.get("text"),
                    )
                elif kind == "tool":
                    state = part.get("state", {})
                    label = part.get("tool")
                    add_fragment(
                        fragments, artifacts, kind="tool-input", value=state.get("input"), label=label
                    )
                    add_fragment(
                        fragments,
                        artifacts,
                        kind="tool-output",
                        value=state.get("error") if state.get("status") == "error" else state.get("output"),
                        label=label,
                        is_error=state.get("status") == "error",
                    )
                    if label:
                        artifacts.append(Artifact("tool", label))
                elif kind == "file":
                    add_fragment(
                        fragments,
                        artifacts,
                        kind="attachment",
                        value=part.get("filename"),
                        label=part.get("mime"),
                    )
            records.append(
                ParsedRecord(
                    **common,
                    event_type="message",
                    role=role,
                    timestamp=str(info.get("time", {}).get("created", message["time_created"])),
                    provider_event_id=message["id"],
                    parent_event_id=info.get("parentID"),
                    metadata={
                        "model": info.get("modelID") or info.get("model"),
                        "agent": info.get("agent"),
                        "part_types": part_types,
                    },
                    fragments=fragments,
                    artifacts=extract_common_artifacts(fragments, artifacts),
                )
            )
        return records


def opencode_exclude_prefixes_from_env() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Parse optional JSON array exclusion prefixes for OpenCode exports."""

    return (
        _parse_json_prefix_list("CHATREVIEW_OPENCODE_EXCLUDE_PREFIXES"),
        _parse_json_prefix_list("CHATREVIEW_OPENCODE_EXCLUDE_TITLE_PREFIXES"),
    )


def _parse_json_prefix_list(env_name: str) -> tuple[str, ...]:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{env_name} must be a JSON array of strings") from exc
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError(f"{env_name} must be a JSON array of strings")
    return tuple(item for item in parsed if item)


def _write_if_changed(path: Path, payload: bytes) -> None:
    """Replace a complete private export and preserve unchanged file identity."""
    if path.is_file() and path.read_bytes() == payload:
        return
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
