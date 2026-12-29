from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

import msgspec

from chatreview.providers.base import (
    ProviderAdapter,
    add_fragment,
    extract_common_artifacts,
    json_text,
    normalize_adapter_roots,
    stable_hash,
)
from chatreview.types import Artifact, ParsedRecord, SourceSpec, TextFragment, TokenUsage

_WORKSPACE_ROOT_RE = re.compile(
    r"/(?:home|Users)/[^/\s\"']+(?:/(?:Documents|Projects|work|code|repos|src|workspace|workspaces))/[^/\s\"'/,;:]+"
)


class GeminiAdapter(ProviderAdapter):
    """Read Gemini CLI JSON documents without treating them as Claude JSONL."""

    name = "gemini"
    parser_version = 1

    def __init__(self, root: Path | Iterable[Path]) -> None:
        self.roots = normalize_adapter_roots(root)
        self.root = self.roots[0] if self.roots else None
        self._project_paths = {
            configured_root: self._load_project_paths(configured_root)
            for configured_root in self.roots
        }

    def discover(self) -> list[SourceSpec]:
        found: list[SourceSpec] = []
        seen: set[tuple[Path, str]] = set()
        for root in self.roots:
            temporary_projects = root / "tmp"
            if temporary_projects.is_dir():
                for directory_name in sorted(os.listdir(temporary_projects)):
                    directory = temporary_projects / directory_name
                    if not directory.is_dir() or directory.is_symlink():
                        continue
                    chats = directory / "chats"
                    provenance = self._project_provenance(
                        directory,
                        project_paths=self._project_paths[root],
                    )
                    if chats.is_dir():
                        for path in sorted(chats.glob("session-*.json")):
                            resolved = path.resolve(strict=False)
                            key = (resolved, "session")
                            if path.is_file() and not path.is_symlink() and key not in seen:
                                seen.add(key)
                                found.append(SourceSpec(self.name, resolved, "session", provenance))
                    history = directory / "logs.json"
                    resolved_history = history.resolve(strict=False)
                    key = (resolved_history, "history")
                    if history.is_file() and not history.is_symlink() and key not in seen:
                        seen.add(key)
                        found.append(SourceSpec(self.name, resolved_history, "history", provenance))
            antigravity_brain = root / "antigravity" / "brain"
            if antigravity_brain.is_dir() and not antigravity_brain.is_symlink():
                for conv_id in sorted(os.listdir(antigravity_brain)):
                    conv_dir = antigravity_brain / conv_id
                    if not conv_dir.is_dir() or conv_dir.is_symlink():
                        continue
                    transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                    if transcript.is_file() and not transcript.is_symlink():
                        resolved = transcript.resolve(strict=False)
                        key = (resolved, "session")
                        if key not in seen:
                            seen.add(key)
                            found.append(
                                SourceSpec(
                                    self.name,
                                    resolved,
                                    "session",
                                    {
                                        "format": "antigravity-transcript",
                                        "conversation_id": conv_id,
                                        "source_root": str(root),
                                    },
                                )
                            )
        return sorted(found, key=lambda item: str(item.path))

    def record_format(self, source: SourceSpec) -> Literal["jsonl", "json-document"]:
        if _is_antigravity_source(source):
            return "jsonl"
        return "json-document"

    def parse(self, data: dict[str, Any], source: SourceSpec) -> ParsedRecord:
        if _is_antigravity_source(source):
            return self._parse_antigravity_record(data, source)
        records = self.parse_many(data, source)
        if len(records) != 1:
            raise ValueError("Gemini JSON documents project to multiple records; use parse_many")
        return records[0]

    def parse_many(self, data: Any, source: SourceSpec) -> list[ParsedRecord]:
        if _is_antigravity_source(source):
            if not isinstance(data, dict):
                raise ValueError("Antigravity transcript record is not an object")
            return [self._parse_antigravity_record(data, source)]
        if source.source_kind == "history":
            return self._parse_history_document(data, source)
        return self._parse_session_document(data, source)

    def _parse_antigravity_record(self, data: dict[str, Any], source: SourceSpec) -> ParsedRecord:
        session_id = _string(source.provenance.get("conversation_id")) or (
            source.path.parents[2].name if len(source.path.parents) >= 3 else None
        )
        record_type = _string(data.get("type")) or "UNKNOWN"
        record_source = _string(data.get("source"))
        timestamp = _string(data.get("created_at"))
        step_index = data.get("step_index")
        provider_event_id = f"step-{step_index}" if step_index is not None else None
        exit_code = data.get("exit_code")
        model = _string(data.get("model"))

        fragments: list[TextFragment] = []
        artifacts: list[Artifact] = []
        workspace_root: str | None = None

        if record_type == "USER_INPUT":
            event_type = "message"
            role = "user"
            content = data.get("content")
            add_fragment(fragments, artifacts, kind="user-message", value=content)
            workspace_root = _extract_workspace_root(content)
        elif record_type == "PLANNER_RESPONSE":
            event_type = "message"
            role = "assistant"
            thinking = data.get("thinking")
            if thinking:
                add_fragment(fragments, artifacts, kind="reasoning", value=thinking)
            content = data.get("content")
            if content:
                add_fragment(fragments, artifacts, kind="assistant-message", value=content)
            tool_calls = data.get("tool_calls")
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if not isinstance(tool_call, dict):
                        continue
                    tool_name = _string(tool_call.get("name"))
                    args = tool_call.get("args")
                    add_fragment(
                        fragments,
                        artifacts,
                        kind="tool-input",
                        value=_safe_evidence(args),
                        label=tool_name,
                    )
                    if tool_name:
                        artifacts.append(Artifact("tool", tool_name))
                    if workspace_root is None and isinstance(args, dict):
                        for key in ("Path", "Cwd", "CommandLine"):
                            workspace_root = _extract_workspace_root(args.get(key))
                            if workspace_root is not None:
                                break
        elif record_type == "GENERIC":
            event_type = "tool_result"
            role = "tool"
            error_value = data.get("error")
            is_error = bool(error_value) or (isinstance(exit_code, int) and exit_code != 0)
            add_fragment(
                fragments,
                artifacts,
                kind="tool-output",
                value=data.get("content"),
                is_error=is_error,
            )
            if error_value:
                add_fragment(fragments, artifacts, kind="error", value=error_value, is_error=True)
        elif record_type == "SYSTEM_MESSAGE":
            event_type = "system_message"
            role = "system"
            add_fragment(fragments, artifacts, kind="system-message", value=data.get("content"))
        elif record_type == "CHECKPOINT":
            event_type = "compacted"
            role = "system"
            add_fragment(fragments, artifacts, kind="compaction-summary", value=data.get("content"))
        else:
            event_type = record_type.lower()
            role = (
                "user"
                if record_source == "USER_EXPLICIT"
                else "assistant"
                if record_source == "MODEL"
                else "system"
            )
            add_fragment(fragments, artifacts, kind="event-message", value=data.get("content"))

        input_tokens = _int_or_none(data.get("input_tokens"))
        output_tokens = _int_or_none(data.get("output_tokens"))
        cache_read_tokens = _int_or_none(data.get("cache_read_tokens"))
        usage: dict[str, int] = {}
        if input_tokens is not None:
            usage["input_tokens"] = input_tokens
        if output_tokens is not None:
            usage["output_tokens"] = output_tokens
        if cache_read_tokens is not None:
            usage["cache_read_tokens"] = cache_read_tokens

        token_usage = None
        if model and usage:
            token_usage = TokenUsage(
                model=model,
                service_tier=None,
                input_tokens=input_tokens or 0,
                output_tokens=output_tokens or 0,
                cache_write_5m_tokens=0,
                cache_write_1h_tokens=0,
                cache_read_tokens=cache_read_tokens or 0,
                message_id=provider_event_id,
            )

        metadata = _compact_metadata(
            {
                "antigravity": True,
                "source": record_source,
                "status": _string(data.get("status")),
                "step_index": step_index,
                "exit_code": exit_code,
                "model": model,
                "usage": usage,
            }
        )
        artifacts = extract_common_artifacts(fragments, artifacts)
        return ParsedRecord(
            provider=self.name,
            session_external_id=session_id,
            event_type=event_type,
            subtype=record_type,
            role=role,
            timestamp=timestamp,
            provider_event_id=provider_event_id,
            cwd=workspace_root,
            project=workspace_root,
            metadata=metadata,
            fragments=fragments,
            artifacts=artifacts,
            token_usage=token_usage,
        )

    def normalize_project(self, value: str | None) -> str | None:
        return value

    def _parse_session_document(self, data: Any, source: SourceSpec) -> list[ParsedRecord]:
        if not isinstance(data, dict):
            raise ValueError("Gemini session document is not an object")
        session_id = _string(data.get("sessionId"))
        if not session_id:
            raise ValueError("Gemini session document has no sessionId")
        project_hash = _string(data.get("projectHash"))
        cwd, project = self._resolve_project(source, project_hash)
        records = [
            self._session_metadata_record(
                data,
                session_id=session_id,
                project_hash=project_hash,
                cwd=cwd,
                project=project,
            )
        ]
        messages = data.get("messages")
        if not isinstance(messages, list):
            raise ValueError("Gemini session document has no messages array")
        for message in messages:
            if not isinstance(message, dict):
                raise ValueError("Gemini session message is not an object")
            records.append(
                self._message_record(
                    message,
                    session_id=session_id,
                    project_hash=project_hash,
                    cwd=cwd,
                    project=project,
                )
            )
        return records

    def _session_metadata_record(
        self,
        data: dict[str, Any],
        *,
        session_id: str,
        project_hash: str | None,
        cwd: str | None,
        project: str | None,
    ) -> ParsedRecord:
        fragments: list[TextFragment] = []
        artifacts: list[Artifact] = []
        add_fragment(
            fragments,
            artifacts,
            kind="session-summary",
            value=data.get("summary"),
        )
        metadata = _compact_metadata(
            {
                "project_hash": project_hash,
                "last_updated": data.get("lastUpdated"),
                "kind": data.get("kind"),
            }
        )
        return ParsedRecord(
            provider=self.name,
            session_external_id=session_id,
            event_type="session_meta",
            timestamp=_string(data.get("startTime")),
            cwd=cwd,
            project=project,
            metadata=metadata,
            fragments=fragments,
            artifacts=extract_common_artifacts(fragments, artifacts),
        )

    def _message_record(
        self,
        message: dict[str, Any],
        *,
        session_id: str,
        project_hash: str | None,
        cwd: str | None,
        project: str | None,
    ) -> ParsedRecord:
        raw_type = _string(message.get("type")) or "unknown"
        role = (
            "user"
            if raw_type == "user"
            else "assistant"
            if raw_type == "gemini"
            else "system"
            if raw_type == "system"
            else None
        )
        event_type = "message" if role else raw_type
        fragments: list[TextFragment] = []
        artifacts: list[Artifact] = []
        content_kind = f"{role}-message" if role else f"{raw_type}-message"
        _add_content(
            fragments,
            artifacts,
            kind=content_kind,
            value=message.get("content"),
            is_error=raw_type == "error",
        )
        _add_content(
            fragments,
            artifacts,
            kind="display-content",
            value=message.get("displayContent"),
            is_error=raw_type == "error",
        )
        for thought in _dict_items(message.get("thoughts")):
            # Gemini CLI labels these persisted fields as thought descriptions.
            # Preserve only that explicit summary; no hidden reasoning is inferred.
            add_fragment(
                fragments,
                artifacts,
                kind="reasoning-summary",
                value=thought.get("description"),
                label=_string(thought.get("subject")),
            )
        tool_statuses: list[dict[str, str]] = []
        for tool_call in _dict_items(message.get("toolCalls")):
            tool_name = _string(tool_call.get("name")) or _string(tool_call.get("displayName"))
            label = tool_name or "tool"
            add_fragment(
                fragments,
                artifacts,
                kind="tool-input",
                value=_safe_evidence(tool_call.get("args")),
                label=label,
            )
            status = _string(tool_call.get("status"))
            add_fragment(
                fragments,
                artifacts,
                kind="tool-output",
                value=_safe_evidence(tool_call.get("result")),
                label=label,
                is_error=status == "error",
            )
            add_fragment(
                fragments,
                artifacts,
                kind="tool-output-display",
                value=_safe_evidence(tool_call.get("resultDisplay")),
                label=label,
                is_error=status == "error",
            )
            if tool_name:
                artifacts.append(Artifact("tool", tool_name))
            if tool_call.get("args") is not None:
                artifacts.append(Artifact("tool-input", json_text(_safe_evidence(tool_call["args"])), label))
            if status:
                tool_statuses.append({"name": label, "status": status})
        metadata = _compact_metadata(
            {
                "project_hash": project_hash,
                "model": message.get("model"),
                "tokens": message.get("tokens"),
                "tool_statuses": tool_statuses,
            }
        )
        return ParsedRecord(
            provider=self.name,
            session_external_id=session_id,
            event_type=event_type,
            subtype=raw_type,
            role=role,
            timestamp=_string(message.get("timestamp")),
            provider_event_id=_string(message.get("id")),
            cwd=cwd,
            project=project,
            metadata=metadata,
            fragments=fragments,
            artifacts=extract_common_artifacts(fragments, artifacts),
        )

    def _parse_history_document(self, data: Any, source: SourceSpec) -> list[ParsedRecord]:
        if not isinstance(data, list):
            raise ValueError("Gemini history document is not an array")
        cwd, project = self._resolve_project(source, None)
        records: list[ParsedRecord] = []
        for entry in data:
            if not isinstance(entry, dict):
                raise ValueError("Gemini history entry is not an object")
            fragments: list[TextFragment] = []
            artifacts: list[Artifact] = []
            add_fragment(
                fragments,
                artifacts,
                kind="user-message",
                value=entry.get("message"),
            )
            raw_type = _string(entry.get("type"))
            records.append(
                ParsedRecord(
                    provider=self.name,
                    session_external_id=_string(entry.get("sessionId")),
                    event_type="history",
                    subtype=raw_type,
                    role="user" if raw_type == "user" else None,
                    timestamp=_string(entry.get("timestamp")),
                    provider_event_id=(
                        f"history:{entry['sessionId']}:{entry['messageId']}"
                        if entry.get("sessionId") is not None and entry.get("messageId") is not None
                        else None
                    ),
                    cwd=cwd,
                    project=project,
                    fragments=fragments,
                    artifacts=extract_common_artifacts(fragments, artifacts),
                )
            )
        if records:
            return records
        return [
            ParsedRecord(
                provider=self.name,
                session_external_id=None,
                event_type="history-container",
                cwd=cwd,
                project=project,
                metadata={"record_count": 0},
            )
        ]

    @staticmethod
    def _load_project_paths(root: Path) -> dict[str, tuple[str, str]]:
        projects_file = root / "projects.json"
        if not projects_file.is_file():
            return {}
        try:
            payload = projects_file.read_bytes()
            data = msgspec.json.decode(payload)
        except (OSError, msgspec.DecodeError):
            return {}
        projects = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(projects, dict):
            return {}
        payload_hash = stable_hash(payload)
        return {
            storage_name: (project_path, payload_hash)
            for project_path, storage_name in projects.items()
            if isinstance(project_path, str) and isinstance(storage_name, str)
        }

    def _project_provenance(
        self,
        project_directory: Path,
        *,
        project_paths: dict[str, tuple[str, str]],
    ) -> dict[str, Any]:
        provenance: dict[str, Any] = {"project_storage": project_directory.name}
        marker = project_directory / ".project_root"
        if marker.is_file():
            try:
                payload = marker.read_bytes()
                value = payload.decode("utf-8").strip()
            except (OSError, UnicodeDecodeError):
                value = ""
            if value:
                provenance.update(
                    {
                        "project_root": value,
                        "evidence_kind": "project-root-marker",
                        "evidence_sha256": stable_hash(payload),
                    }
                )
                return provenance
        mapped = project_paths.get(project_directory.name)
        if mapped:
            project_root, payload_hash = mapped
            provenance.update(
                {
                    "project_root": project_root,
                    "evidence_kind": "projects-json-mapping",
                    "evidence_sha256": payload_hash,
                }
            )
        return provenance

    def _resolve_project(
        self, source: SourceSpec, project_hash: str | None
    ) -> tuple[str | None, str | None]:
        resolved = _string(source.provenance.get("project_root"))
        if resolved:
            return resolved, resolved
        # A 64-character project hash is a real persisted identifier, but it is
        # not a filesystem path. Preserve it as project identity and leave cwd null.
        return None, project_hash


def _dict_items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _add_content(
    fragments: list[TextFragment],
    artifacts: list[Artifact],
    *,
    kind: str,
    value: Any,
    is_error: bool,
) -> None:
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and "text" in item:
                add_fragment(
                    fragments,
                    artifacts,
                    kind=kind,
                    value=item.get("text"),
                    is_error=is_error,
                )
            elif isinstance(item, dict) and "functionResponse" in item:
                response = item.get("functionResponse")
                label = _string(response.get("name")) if isinstance(response, dict) else None
                add_fragment(
                    fragments,
                    artifacts,
                    kind="tool-output",
                    value=_safe_evidence(response),
                    label=label,
                    is_error=is_error,
                )
            elif isinstance(item, dict):
                descriptor = _attachment_descriptor(item)
                add_fragment(fragments, artifacts, kind="attachment", value=descriptor)
                artifacts.append(Artifact("attachment", descriptor))
            else:
                add_fragment(
                    fragments,
                    artifacts,
                    kind=kind,
                    value=item,
                    is_error=is_error,
                )
        return
    add_fragment(fragments, artifacts, kind=kind, value=value, is_error=is_error)


def _attachment_descriptor(value: dict[str, Any]) -> str:
    inline = value.get("inlineData")
    if isinstance(inline, dict):
        mime_type = _string(inline.get("mimeType")) or "binary"
        encoded = inline.get("data")
        size = len(encoded) if isinstance(encoded, str) else 0
        return f"[{mime_type} attachment, {size} encoded characters]"
    file_data = value.get("fileData")
    if isinstance(file_data, dict):
        mime_type = _string(file_data.get("mimeType")) or "file"
        uri = _string(file_data.get("fileUri"))
        return f"[{mime_type} attachment{f': {uri}' if uri else ''}]"
    return f"[Gemini attachment fields: {', '.join(sorted(value))}]"


def _safe_evidence(value: Any) -> Any:
    if isinstance(value, list):
        return [_safe_evidence(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "inlineData" in value or "fileData" in value:
        return _attachment_descriptor(value)
    result: dict[str, Any] = {}
    for key, item in value.items():
        if key == "data" and isinstance(item, str) and len(item) >= 1024:
            result[key] = f"[opaque encoded payload: {len(item)} characters]"
        else:
            result[key] = _safe_evidence(item)
    return result


def _compact_metadata(values: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in values.items()
        if value not in (None, "", [], {}) and len(json_text(value)) <= 8192
    }


def _is_antigravity_source(source: SourceSpec) -> bool:
    return (
        source.provenance.get("format") == "antigravity-transcript"
        or source.path.name == "transcript.jsonl"
    )


def _extract_workspace_root(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1]
    for match in _WORKSPACE_ROOT_RE.finditer(text):
        candidate = match.group(0)
        if "/.gemini" in candidate or candidate.startswith("/tmp/"):
            continue
        return candidate
    return None


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
