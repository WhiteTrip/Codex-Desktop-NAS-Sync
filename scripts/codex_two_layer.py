#!/usr/bin/env python3
"""Minimal two-layer Codex conversation sync helpers.

Layer 1: archive JSONL sessions with a manifest.
Layer 2: inspect and optionally repair the Desktop-visible index.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
from dataclasses import dataclass, asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


DEFAULT_SANDBOX = '{"type":"workspace-write","network_access":false,"exclude_tmpdir_env_var":false,"exclude_slash_tmp":false}'

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def dt_to_iso(dt: datetime | None) -> str | None:
    if not dt:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def dt_to_ms(dt: datetime | None) -> int:
    if not dt:
        return int(datetime.now(timezone.utc).timestamp() * 1000)
    return int(dt.timestamp() * 1000)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_title(text: str | None, fallback: str = "Imported Codex conversation") -> str:
    if not text:
        return fallback
    text = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    text = " ".join(text.split()).strip()
    if not text:
        return fallback
    skip_prefixes = (
        "<environment_context>",
        "<permissions instructions>",
        "<collaboration_mode>",
        "The following is the Codex agent history",
    )
    if any(text.lower().startswith(p.lower()) for p in skip_prefixes):
        return fallback
    return text[:80]


def is_fallback_title(text: str | None) -> bool:
    if not text:
        return True
    normalized = " ".join(str(text).split()).strip()
    if not normalized:
        return True
    lowered = normalized.lower()
    return (
        lowered == "imported codex conversation"
        or lowered.startswith("the following is the codex agent history")
        or lowered.startswith("<environment_context>")
        or lowered.startswith("<permissions instructions>")
        or lowered.startswith("<collaboration_mode>")
    )


def transcript_user_messages(text: str) -> list[str]:
    if ">>> TRANSCRIPT START" not in text:
        return []
    body = text.split(">>> TRANSCRIPT START", 1)[1]
    if ">>> TRANSCRIPT END" in body:
        body = body.split(">>> TRANSCRIPT END", 1)[0]
    pattern = re.compile(
        r"(?ms)^\[(\d+)\]\s+user:\s*(.*?)(?=^\[\d+\]\s+(?:user|assistant|tool|developer|system):|\Z)"
    )
    return [match.group(2).strip() for match in pattern.finditer(body) if match.group(2).strip()]


def best_title_from_text(text: str | None) -> str:
    if not text:
        return "Imported Codex conversation"
    for candidate in transcript_user_messages(text):
        title = clean_title(candidate)
        if not is_fallback_title(title):
            return title
    return clean_title(text)


def response_content_text(content: Any) -> str:
    parts: list[str] = []
    if isinstance(content, list):
        items = content
    else:
        items = [content]
    for item in items:
        if isinstance(item, dict):
            text = item.get("text") or item.get("input_text")
            if text:
                parts.append(str(text))
        elif isinstance(item, str):
            parts.append(item)
    return " ".join(parts)


@dataclass
class SessionRecord:
    id: str
    relative_path: str
    archive_state: str
    first_timestamp: str | None
    latest_timestamp: str | None
    line_count: int
    size: int
    sha256: str
    cwd: str
    source: str
    model_provider: str
    cli_version: str
    model: str | None
    reasoning_effort: str | None
    first_user_message: str
    title: str


def iter_jsonl_files(codex_home: Path) -> Iterable[tuple[Path, str]]:
    for root_name, state in (("sessions", "active"), ("archived_sessions", "archived")):
        root = codex_home / root_name
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.jsonl")):
            if path.is_file():
                yield path, state


def read_session_record(path: Path, codex_home: Path, archive_state: str) -> SessionRecord | None:
    session_id = ""
    first_ts: datetime | None = None
    latest_ts: datetime | None = None
    cwd = ""
    source = ""
    model_provider = ""
    cli_version = ""
    model: str | None = None
    reasoning_effort: str | None = None
    first_user_message = ""
    title = ""
    line_count = 0

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            if not raw.strip():
                continue
            line_count += 1
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue

            ts = parse_time(entry.get("timestamp"))
            if ts:
                if not first_ts:
                    first_ts = ts
                if not latest_ts or ts > latest_ts:
                    latest_ts = ts

            payload = entry.get("payload") if isinstance(entry, dict) else None
            if entry.get("type") == "session_meta" and isinstance(payload, dict):
                session_id = str(payload.get("id") or session_id)
                cwd = str(payload.get("cwd") or cwd)
                source = str(payload.get("source") or source)
                model_provider = str(payload.get("model_provider") or model_provider)
                cli_version = str(payload.get("cli_version") or cli_version)
                model = payload.get("model") or model
                reasoning_effort = payload.get("reasoning_effort") or reasoning_effort
                meta_ts = parse_time(payload.get("timestamp"))
                if meta_ts and not first_ts:
                    first_ts = meta_ts

            user_text = ""
            if entry.get("type") == "response_item" and isinstance(payload, dict):
                if payload.get("role") == "user":
                    user_text = response_content_text(payload.get("content")) or str(payload.get("text") or "")

            if entry.get("type") == "event_msg" and isinstance(payload, dict):
                if payload.get("type") == "user_message":
                    user_text = str(payload.get("message") or "")

            if user_text:
                candidate_title = best_title_from_text(user_text)
                if not first_user_message and not is_fallback_title(candidate_title):
                    first_user_message = user_text
                if not title and not is_fallback_title(candidate_title):
                    title = candidate_title

    if not session_id:
        # Last-resort extraction from Codex rollout filenames.
        stem = path.stem
        parts = stem.split("-")
        if len(parts) >= 7:
            session_id = "-".join(parts[-5:])
    if not session_id:
        return None

    try:
        relative_path = str(path.relative_to(codex_home)).replace(os.sep, "/")
    except ValueError:
        relative_path = path.name

    if not title:
        title = best_title_from_text(first_user_message)
    size = path.stat().st_size
    return SessionRecord(
        id=session_id,
        relative_path=relative_path,
        archive_state=archive_state,
        first_timestamp=dt_to_iso(first_ts),
        latest_timestamp=dt_to_iso(latest_ts) or dt_to_iso(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)),
        line_count=line_count,
        size=size,
        sha256=sha256_file(path),
        cwd=cwd,
        source=source or "vscode",
        model_provider=model_provider or "openai",
        cli_version=cli_version,
        model=model,
        reasoning_effort=reasoning_effort,
        first_user_message=first_user_message,
        title=title,
    )


def load_records_from_home(codex_home: Path) -> list[SessionRecord]:
    records: list[SessionRecord] = []
    for path, state in iter_jsonl_files(codex_home):
        record = read_session_record(path, codex_home, state)
        if record:
            records.append(record)
    return records


def load_records_from_home_with_errors(codex_home: Path) -> tuple[list[SessionRecord], list[dict[str, str]]]:
    records: list[SessionRecord] = []
    errors: list[dict[str, str]] = []
    for root_name, state in (("sessions", "active"), ("archived_sessions", "archived")):
        root = codex_home / root_name
        if not root.exists():
            continue
        try:
            paths = sorted(root.rglob("*.jsonl"))
        except OSError as exc:
            errors.append({"path": str(root), "error": str(exc)})
            continue
        for path in paths:
            if not path.is_file():
                continue
            try:
                record = read_session_record(path, codex_home, state)
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                errors.append({"path": str(path), "error": str(exc)})
                continue
            if record:
                records.append(record)
    return records, errors


def load_manifest(archive_root: Path) -> list[SessionRecord]:
    manifest_path = archive_root / "archive-manifest.json"
    if not manifest_path.exists():
        return []
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return [SessionRecord(**item) for item in data.get("sessions", [])]


def write_manifest(archive_root: Path, records: list[SessionRecord], source_home: Path) -> None:
    desktop_titles, title_errors = read_desktop_title_metadata(source_home, records)
    data = {
        "schema": "codex-two-layer-session-archive/v2",
        "captured_at": utc_now_iso(),
        "source_codex_home": str(source_home),
        "session_count": len(records),
        "desktop_title_count": len(desktop_titles),
        "desktop_titles": desktop_titles,
        "desktop_title_errors": title_errors,
        "sessions": [asdict(r) for r in sorted(records, key=lambda x: (x.latest_timestamp or "", x.id))],
    }
    (archive_root / "archive-manifest.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def cmd_archive(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser().resolve()
    archive_root = Path(args.archive_root).resolve()
    archived_home = archive_root / "codex-home"
    conflicts_root = archive_root / "conflicts"
    archive_root.mkdir(parents=True, exist_ok=True)
    archived_home.mkdir(parents=True, exist_ok=True)

    source_records = load_records_from_home(codex_home)
    copied = skipped = conflicted = 0
    final_records: dict[str, SessionRecord] = {}
    existing_by_id = {record.id: record for record in load_manifest(archive_root)}

    for record in source_records:
        source_path = codex_home / Path(record.relative_path)
        dest_path = archived_home / Path(record.relative_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        existing = existing_by_id.get(record.id)

        should_copy = True
        if dest_path.exists():
            dest_hash = sha256_file(dest_path)
            if dest_hash == record.sha256:
                should_copy = False
                skipped += 1
            elif existing:
                old_time = parse_time(existing.latest_timestamp)
                new_time = parse_time(record.latest_timestamp)
                if old_time and new_time and old_time > new_time:
                    conflict_dir = conflicts_root / record.id
                    conflict_dir.mkdir(parents=True, exist_ok=True)
                    conflict_name = f"source-older-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.jsonl"
                    shutil.copy2(source_path, conflict_dir / conflict_name)
                    conflicted += 1
                    should_copy = False
                    final_records[existing.id] = existing
                else:
                    conflict_dir = conflicts_root / record.id
                    conflict_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dest_path, conflict_dir / f"replaced-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.jsonl")

        if should_copy:
            if not args.dry_run:
                shutil.copy2(source_path, dest_path)
            copied += 1
        final_records[record.id] = record

    if not args.dry_run:
        write_manifest(archive_root, list(final_records.values()), codex_home)
    desktop_titles, title_errors = read_desktop_title_metadata(codex_home, list(final_records.values()))

    print(json.dumps({
        "archive_root": str(archive_root),
        "source_sessions": len(source_records),
        "manifest_sessions": len(final_records),
        "desktop_titles": len(desktop_titles),
        "desktop_title_errors": title_errors,
        "copied": copied,
        "skipped": skipped,
        "conflicted": conflicted,
        "dry_run": args.dry_run,
    }, ensure_ascii=False, indent=2))
    return 0


def read_session_index(codex_home: Path) -> dict[str, dict[str, Any]]:
    path = codex_home / "session_index.jsonl"
    rows: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return rows
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if item.get("id"):
            rows[str(item["id"])] = item
    return rows


def read_sqlite_threads(codex_home: Path) -> dict[str, dict[str, Any]]:
    db = codex_home / "state_5.sqlite"
    if not db.exists():
        return {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("select * from threads").fetchall()
        return {str(row["id"]): dict(row) for row in rows}
    finally:
        con.close()


def usable_desktop_title(value: Any) -> str:
    title = clean_title(str(value or ""), fallback="")
    if is_fallback_title(title):
        return ""
    return title


def read_desktop_title_metadata(codex_home: Path, records: list[SessionRecord] | None = None) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    errors: list[dict[str, str]] = []
    try:
        index = read_session_index(codex_home)
    except (OSError, json.JSONDecodeError) as exc:
        index = {}
        errors.append({"path": str(codex_home / "session_index.jsonl"), "error": str(exc)})

    try:
        threads = read_sqlite_threads(codex_home)
    except sqlite3.Error as exc:
        threads = {}
        errors.append({"path": str(codex_home / "state_5.sqlite"), "error": str(exc)})

    ids = set(index) | set(threads)
    if records:
        ids |= {record.id for record in records}

    titles: dict[str, dict[str, Any]] = {}
    for session_id in sorted(ids):
        index_row = index.get(session_id) or {}
        thread_row = threads.get(session_id) or {}
        session_index_name = usable_desktop_title(index_row.get("thread_name"))
        sqlite_title = usable_desktop_title(thread_row.get("title"))
        preferred_title = session_index_name or sqlite_title
        if not preferred_title:
            continue
        titles[session_id] = {
            "title": preferred_title,
            "source": "session_index" if session_index_name else "sqlite",
            "session_index_name": session_index_name,
            "session_index_updated_at": str(index_row.get("updated_at") or ""),
            "sqlite_title": sqlite_title,
            "sqlite_updated_at_ms": thread_row.get("updated_at_ms"),
        }
    return titles, errors


def load_archive_desktop_titles(archive_root: Path) -> dict[str, dict[str, Any]]:
    manifest_path = archive_root / "archive-manifest.json"
    if not manifest_path.exists():
        return {}
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw_titles = data.get("desktop_titles") or {}
    if not isinstance(raw_titles, dict):
        return {}
    titles: dict[str, dict[str, Any]] = {}
    for session_id, item in raw_titles.items():
        if isinstance(item, dict):
            title = usable_desktop_title(item.get("title"))
            if title:
                titles[str(session_id)] = {**item, "title": title}
        else:
            title = usable_desktop_title(item)
            if title:
                titles[str(session_id)] = {"title": title, "source": "legacy"}
    return titles


def apply_archive_desktop_titles(records: list[SessionRecord], desktop_titles: dict[str, dict[str, Any]]) -> list[SessionRecord]:
    titled_records: list[SessionRecord] = []
    for record in records:
        title = usable_desktop_title((desktop_titles.get(record.id) or {}).get("title"))
        if title:
            titled_records.append(replace(record, title=title))
        else:
            titled_records.append(record)
    return titled_records


def inspect_data(codex_home: Path) -> dict[str, Any]:
    records = load_records_from_home(codex_home)
    file_ids = {r.id for r in records}
    index = read_session_index(codex_home)
    threads = read_sqlite_threads(codex_home)
    index_ids = set(index)
    thread_ids = set(threads)
    active_file_ids = {r.id for r in records if r.archive_state == "active"}
    return {
        "codex_home": str(codex_home),
        "jsonl_files": len(records),
        "jsonl_active": sum(1 for r in records if r.archive_state == "active"),
        "jsonl_archived": sum(1 for r in records if r.archive_state == "archived"),
        "sqlite_threads": len(threads),
        "sqlite_archived": sum(1 for row in threads.values() if row.get("archived")),
        "session_index": len(index),
        "jsonl_not_in_sqlite": sorted(file_ids - thread_ids),
        "sqlite_not_in_jsonl": sorted(thread_ids - file_ids),
        "jsonl_not_in_index": sorted(active_file_ids - index_ids),
        "index_not_in_jsonl": sorted(index_ids - file_ids),
        "index_not_in_sqlite": sorted(index_ids - thread_ids),
    }


def cmd_inspect(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser().resolve()
    data = inspect_data(codex_home)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"Codex home: {data['codex_home']}")
        print(f"JSONL sessions: {data['jsonl_files']} active={data['jsonl_active']} archived={data['jsonl_archived']}")
        print(f"SQLite threads: {data['sqlite_threads']} archived={data['sqlite_archived']}")
        print(f"session_index rows: {data['session_index']}")
        for key in ("jsonl_not_in_sqlite", "sqlite_not_in_jsonl", "jsonl_not_in_index", "index_not_in_jsonl", "index_not_in_sqlite"):
            values = data[key]
            preview = ", ".join(values[:5])
            suffix = f" sample=[{preview}]" if values else ""
            print(f"{key}: {len(values)}{suffix}")
    return 0


def file_summary(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"exists": False}
    stat = path.stat()
    return {
        "exists": True,
        "size": stat.st_size,
        "modified_utc": dt_to_iso(datetime.fromtimestamp(stat.st_mtime, timezone.utc)),
        "sha256": sha256_file(path) if path.is_file() else None,
    }


def read_global_state_snapshot(codex_home: Path) -> tuple[dict[str, Any], str | None]:
    path = codex_home / ".codex-global-state.json"
    if not path.exists():
        return {"exists": False}, None
    try:
        state = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"exists": True, "error": str(exc)}, str(exc)

    hints = dict(state.get("thread-workspace-root-hints") or {})
    projectless = list(state.get("projectless-thread-ids") or [])
    saved_roots = list(state.get("electron-saved-workspace-roots") or [])
    project_order = list(state.get("project-order") or [])
    active_roots = list(state.get("active-workspace-roots") or [])
    return {
        "exists": True,
        "electron_saved_workspace_roots": saved_roots,
        "project_order": project_order,
        "active_workspace_roots": active_roots,
        "thread_workspace_root_hints": hints,
        "projectless_thread_ids": projectless,
        "counts": {
            "electron_saved_workspace_roots": len(saved_roots),
            "project_order": len(project_order),
            "active_workspace_roots": len(active_roots),
            "thread_workspace_root_hints": len(hints),
            "projectless_thread_ids": len(projectless),
        },
    }, None


def sqlite_schema_snapshot(codex_home: Path) -> tuple[dict[str, Any], str | None]:
    db = codex_home / "state_5.sqlite"
    if not db.exists():
        return {"exists": False}, None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            tables = [str(row["name"]) for row in con.execute("select name from sqlite_master where type='table' order by name")]
            columns: dict[str, list[str]] = {}
            for table in tables:
                columns[table] = [str(row["name"]) for row in con.execute(f"pragma table_info({table})")]
            return {"exists": True, "tables": tables, "columns": columns}, None
        finally:
            con.close()
    except sqlite3.Error as exc:
        return {"exists": True, "error": str(exc)}, str(exc)


def search_pattern_hits(path: Path, patterns: list[str]) -> list[str]:
    if not patterns or not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return []
    hits: list[str] = []
    for pattern in patterns:
        if pattern.lower() in text:
            hits.append(pattern)
    return hits


def add_project_root(project_roots: dict[str, dict[str, Any]], root: str, source: str) -> None:
    if not root:
        return
    item = project_roots.setdefault(root, {
        "path": root,
        "canonical": canonical_project_path(root),
        "exists": path_exists_for_project_list(root),
        "sources": {},
    })
    item["sources"][source] = int(item["sources"].get(source, 0)) + 1


def build_structure_snapshot(
    codex_home: Path,
    project_root: str | None,
    search_patterns: list[str],
    include_first_user_message: bool,
) -> dict[str, Any]:
    records, record_errors = load_records_from_home_with_errors(codex_home)
    errors: list[dict[str, str]] = list(record_errors)

    try:
        threads = read_sqlite_threads(codex_home)
    except sqlite3.Error as exc:
        threads = {}
        errors.append({"path": str(codex_home / "state_5.sqlite"), "error": str(exc)})

    try:
        index = read_session_index(codex_home)
    except OSError as exc:
        index = {}
        errors.append({"path": str(codex_home / "session_index.jsonl"), "error": str(exc)})

    global_state, global_error = read_global_state_snapshot(codex_home)
    if global_error:
        errors.append({"path": str(codex_home / ".codex-global-state.json"), "error": global_error})
    sqlite_schema, sqlite_schema_error = sqlite_schema_snapshot(codex_home)
    if sqlite_schema_error:
        errors.append({"path": str(codex_home / "state_5.sqlite"), "error": sqlite_schema_error})

    hints = dict(global_state.get("thread_workspace_root_hints") or {})
    projectless = set(global_state.get("projectless_thread_ids") or [])
    file_ids = {record.id for record in records}
    thread_ids = set(threads)
    index_ids = set(index)
    active_file_ids = {record.id for record in records if record.archive_state == "active"}

    project_roots: dict[str, dict[str, Any]] = {}
    for record in records:
        add_project_root(project_roots, record.cwd, "jsonl_session_meta")
    for row in threads.values():
        add_project_root(project_roots, str(row.get("cwd") or ""), "sqlite_threads")
    for root in global_state.get("electron_saved_workspace_roots") or []:
        add_project_root(project_roots, str(root), "global_saved_roots")
    for root in global_state.get("project_order") or []:
        add_project_root(project_roots, str(root), "global_project_order")
    for root in global_state.get("active_workspace_roots") or []:
        add_project_root(project_roots, str(root), "global_active_roots")
    for root in hints.values():
        add_project_root(project_roots, str(root), "global_thread_hints")

    sessions: list[dict[str, Any]] = []
    for record in sorted(records, key=lambda r: (r.latest_timestamp or "", r.id)):
        row = threads.get(record.id) or {}
        index_row = index.get(record.id) or {}
        path = codex_home / Path(record.relative_path)
        item: dict[str, Any] = {
            "id": record.id,
            "archive_state": record.archive_state,
            "relative_path": record.relative_path,
            "size": record.size,
            "sha256": record.sha256,
            "line_count": record.line_count,
            "first_timestamp": record.first_timestamp,
            "latest_timestamp": record.latest_timestamp,
            "jsonl_cwd": record.cwd,
            "jsonl_title": clean_title(record.title),
            "source": record.source,
            "model_provider": record.model_provider,
            "cli_version": record.cli_version,
            "model": record.model,
            "reasoning_effort": record.reasoning_effort,
            "pattern_hits": search_pattern_hits(path, search_patterns),
            "sqlite_exists": record.id in threads,
            "sqlite_cwd": str(row.get("cwd") or "") if row else "",
            "sqlite_title": clean_title(str(row.get("title") or "")) if row else "",
            "sqlite_title_raw_length": len(str(row.get("title") or "")) if row else 0,
            "sqlite_title_is_fallback": is_fallback_title(str(row.get("title") or "")) if row else False,
            "sqlite_archived": int(row.get("archived") or 0) if row else None,
            "sqlite_rollout_path": str(row.get("rollout_path") or "") if row else "",
            "sqlite_updated_at_ms": row.get("updated_at_ms") if row else None,
            "sqlite_thread_source": str(row.get("thread_source") or "") if row else "",
            "session_index_exists": record.id in index,
            "session_index_name": clean_title(str(index_row.get("thread_name") or "")) if index_row else "",
            "session_index_name_raw_length": len(str(index_row.get("thread_name") or "")) if index_row else 0,
            "session_index_name_is_fallback": is_fallback_title(str(index_row.get("thread_name") or "")) if index_row else False,
            "session_index_updated_at": str(index_row.get("updated_at") or "") if index_row else "",
            "global_hint": str(hints.get(record.id) or ""),
            "global_projectless": record.id in projectless,
        }
        if include_first_user_message:
            item["first_user_message"] = record.first_user_message
        sessions.append(item)

    sqlite_only_threads = [
        {
            "id": thread_id,
            "title": clean_title(str(row.get("title") or "")),
            "title_raw_length": len(str(row.get("title") or "")),
            "title_is_fallback": is_fallback_title(str(row.get("title") or "")),
            "cwd": str(row.get("cwd") or ""),
            "archived": int(row.get("archived") or 0),
            "rollout_path": str(row.get("rollout_path") or ""),
            "updated_at_ms": row.get("updated_at_ms"),
        }
        for thread_id, row in sorted(threads.items())
        if thread_id not in file_ids
    ]
    index_only_rows = [
        {
            "id": thread_id,
            "thread_name": clean_title(str(row.get("thread_name") or "")),
            "thread_name_raw_length": len(str(row.get("thread_name") or "")),
            "thread_name_is_fallback": is_fallback_title(str(row.get("thread_name") or "")),
            "updated_at": str(row.get("updated_at") or ""),
        }
        for thread_id, row in sorted(index.items())
        if thread_id not in file_ids
    ]

    snapshot = {
        "schema": "codex-structure-snapshot/v1",
        "captured_at": utc_now_iso(),
        "machine": {
            "computername": os.environ.get("COMPUTERNAME") or platform.node(),
            "username": os.environ.get("USERNAME") or "",
            "userprofile": os.environ.get("USERPROFILE") or str(Path.home()),
            "platform": platform.platform(),
        },
        "codex_home": str(codex_home),
        "codex_home_exists": codex_home.exists(),
        "project_root_hint": project_root,
        "search_patterns": search_patterns,
        "key_files": {
            ".codex-global-state.json": file_summary(codex_home / ".codex-global-state.json"),
            "state_5.sqlite": file_summary(codex_home / "state_5.sqlite"),
            "state_5.sqlite-wal": file_summary(codex_home / "state_5.sqlite-wal"),
            "state_5.sqlite-shm": file_summary(codex_home / "state_5.sqlite-shm"),
            "session_index.jsonl": file_summary(codex_home / "session_index.jsonl"),
        },
        "counts": {
            "jsonl_files": len(records),
            "jsonl_active": sum(1 for r in records if r.archive_state == "active"),
            "jsonl_archived": sum(1 for r in records if r.archive_state == "archived"),
            "sqlite_threads": len(threads),
            "sqlite_archived": sum(1 for row in threads.values() if row.get("archived")),
            "session_index": len(index),
            "global_project_roots": len(project_roots),
            "jsonl_not_in_sqlite": len(file_ids - thread_ids),
            "sqlite_not_in_jsonl": len(thread_ids - file_ids),
            "jsonl_not_in_index": len(active_file_ids - index_ids),
            "index_not_in_jsonl": len(index_ids - file_ids),
        },
        "diff_sets": {
            "jsonl_not_in_sqlite": sorted(file_ids - thread_ids),
            "sqlite_not_in_jsonl": sorted(thread_ids - file_ids),
            "jsonl_not_in_index": sorted(active_file_ids - index_ids),
            "index_not_in_jsonl": sorted(index_ids - file_ids),
            "index_not_in_sqlite": sorted(index_ids - thread_ids),
        },
        "global_state": global_state,
        "sqlite_schema": sqlite_schema,
        "project_roots": sorted(project_roots.values(), key=lambda item: item["path"].lower()),
        "sessions": sessions,
        "sqlite_only_threads": sqlite_only_threads,
        "index_only_rows": index_only_rows,
        "errors": errors,
    }
    return snapshot


def snapshot_output_default() -> Path:
    computer = re.sub(r"[^A-Za-z0-9_.-]+", "-", os.environ.get("COMPUTERNAME") or platform.node() or "unknown")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path("snapshots") / f"codex-structure-{computer}-{stamp}.json"


def cmd_snapshot(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser().resolve()
    patterns = args.search_pattern or []
    snapshot = build_structure_snapshot(codex_home, args.project_root, patterns, args.include_first_user_message)
    output_arg = args.output or str(snapshot_output_default())
    if output_arg == "-":
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0
    output = Path(output_arg).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "output": str(output),
        "codex_home": str(codex_home),
        "jsonl_files": snapshot["counts"]["jsonl_files"],
        "sqlite_threads": snapshot["counts"]["sqlite_threads"],
        "session_index": snapshot["counts"]["session_index"],
        "project_roots": snapshot["counts"]["global_project_roots"],
        "errors": len(snapshot["errors"]),
    }, ensure_ascii=False, indent=2))
    return 0


def load_snapshot_file(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    if data.get("schema") != "codex-structure-snapshot/v1":
        raise ValueError(f"Unsupported snapshot schema in {path}: {data.get('schema')}")
    return data


def snapshot_name(snapshot: dict[str, Any], fallback: str) -> str:
    machine = snapshot.get("machine") or {}
    return str(machine.get("computername") or fallback)


def sessions_by_id(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(item["id"]): item for item in snapshot.get("sessions") or [] if item.get("id")}


def session_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "title": item.get("sqlite_title") or item.get("session_index_name") or item.get("jsonl_title"),
        "jsonl_title": item.get("jsonl_title"),
        "sqlite_title": item.get("sqlite_title"),
        "session_index_name": item.get("session_index_name"),
        "jsonl_cwd": item.get("jsonl_cwd"),
        "sqlite_cwd": item.get("sqlite_cwd"),
        "global_hint": item.get("global_hint"),
        "archive_state": item.get("archive_state"),
        "latest_timestamp": item.get("latest_timestamp"),
        "relative_path": item.get("relative_path"),
        "pattern_hits": item.get("pattern_hits") or [],
        "sha256": item.get("sha256"),
    }


def session_matches_focus(item: dict[str, Any], focus_texts: list[str]) -> bool:
    if not focus_texts:
        return False
    haystack = " ".join(
        str(item.get(key) or "")
        for key in ("id", "jsonl_title", "sqlite_title", "session_index_name", "jsonl_cwd", "sqlite_cwd", "global_hint", "relative_path")
    )
    haystack += " " + " ".join(str(hit) for hit in (item.get("pattern_hits") or []))
    lowered = haystack.lower()
    return any(text.lower() in lowered for text in focus_texts)


def compare_snapshot_data(left: dict[str, Any], right: dict[str, Any], focus_texts: list[str], sample_limit: int) -> dict[str, Any]:
    left_sessions = sessions_by_id(left)
    right_sessions = sessions_by_id(right)
    left_ids = set(left_sessions)
    right_ids = set(right_sessions)
    both_ids = sorted(left_ids & right_ids)

    changed_hashes = []
    title_differences = []
    cwd_differences = []
    index_presence_differences = []
    sqlite_presence_differences = []
    archive_state_differences = []

    for thread_id in both_ids:
        l_item = left_sessions[thread_id]
        r_item = right_sessions[thread_id]
        if l_item.get("sha256") and r_item.get("sha256") and l_item.get("sha256") != r_item.get("sha256"):
            changed_hashes.append({"left": session_summary(l_item), "right": session_summary(r_item)})
        if (l_item.get("sqlite_title") or l_item.get("session_index_name") or l_item.get("jsonl_title")) != (r_item.get("sqlite_title") or r_item.get("session_index_name") or r_item.get("jsonl_title")):
            title_differences.append({"left": session_summary(l_item), "right": session_summary(r_item)})
        if (l_item.get("sqlite_cwd") or l_item.get("jsonl_cwd") or l_item.get("global_hint")) != (r_item.get("sqlite_cwd") or r_item.get("jsonl_cwd") or r_item.get("global_hint")):
            cwd_differences.append({"left": session_summary(l_item), "right": session_summary(r_item)})
        if bool(l_item.get("session_index_exists")) != bool(r_item.get("session_index_exists")):
            index_presence_differences.append({"left": session_summary(l_item), "right": session_summary(r_item)})
        if bool(l_item.get("sqlite_exists")) != bool(r_item.get("sqlite_exists")):
            sqlite_presence_differences.append({"left": session_summary(l_item), "right": session_summary(r_item)})
        if l_item.get("archive_state") != r_item.get("archive_state"):
            archive_state_differences.append({"left": session_summary(l_item), "right": session_summary(r_item)})

    left_roots = {str(item.get("path") or "") for item in left.get("project_roots") or [] if item.get("path")}
    right_roots = {str(item.get("path") or "") for item in right.get("project_roots") or [] if item.get("path")}

    left_focus = [session_summary(item) for item in left_sessions.values() if session_matches_focus(item, focus_texts)]
    right_focus = [session_summary(item) for item in right_sessions.values() if session_matches_focus(item, focus_texts)]

    def sample(items: list[Any]) -> list[Any]:
        return items[:sample_limit]

    return {
        "schema": "codex-structure-snapshot-compare/v1",
        "compared_at": utc_now_iso(),
        "left": {
            "name": snapshot_name(left, "left"),
            "codex_home": left.get("codex_home"),
            "captured_at": left.get("captured_at"),
            "counts": left.get("counts"),
        },
        "right": {
            "name": snapshot_name(right, "right"),
            "codex_home": right.get("codex_home"),
            "captured_at": right.get("captured_at"),
            "counts": right.get("counts"),
        },
        "counts": {
            "sessions_only_in_left": len(left_ids - right_ids),
            "sessions_only_in_right": len(right_ids - left_ids),
            "sessions_in_both": len(both_ids),
            "changed_jsonl_hashes": len(changed_hashes),
            "title_differences": len(title_differences),
            "cwd_differences": len(cwd_differences),
            "index_presence_differences": len(index_presence_differences),
            "sqlite_presence_differences": len(sqlite_presence_differences),
            "archive_state_differences": len(archive_state_differences),
            "project_roots_only_in_left": len(left_roots - right_roots),
            "project_roots_only_in_right": len(right_roots - left_roots),
            "left_focus_matches": len(left_focus),
            "right_focus_matches": len(right_focus),
        },
        "samples": {
            "sessions_only_in_left": sample([session_summary(left_sessions[thread_id]) for thread_id in sorted(left_ids - right_ids)]),
            "sessions_only_in_right": sample([session_summary(right_sessions[thread_id]) for thread_id in sorted(right_ids - left_ids)]),
            "changed_jsonl_hashes": sample(changed_hashes),
            "title_differences": sample(title_differences),
            "cwd_differences": sample(cwd_differences),
            "index_presence_differences": sample(index_presence_differences),
            "sqlite_presence_differences": sample(sqlite_presence_differences),
            "archive_state_differences": sample(archive_state_differences),
            "project_roots_only_in_left": sample(sorted(left_roots - right_roots)),
            "project_roots_only_in_right": sample(sorted(right_roots - left_roots)),
            "left_focus_matches": sample(sorted(left_focus, key=lambda item: str(item.get("latest_timestamp") or ""))),
            "right_focus_matches": sample(sorted(right_focus, key=lambda item: str(item.get("latest_timestamp") or ""))),
        },
    }


def print_compare_text(report: dict[str, Any]) -> None:
    left = report["left"]
    right = report["right"]
    print(f"Left : {left['name']} | {left['codex_home']} | captured {left['captured_at']}")
    print(f"Right: {right['name']} | {right['codex_home']} | captured {right['captured_at']}")
    print("")
    for key, value in report["counts"].items():
        print(f"{key}: {value}")
    print("")
    for section, items in report["samples"].items():
        if not items:
            continue
        print(f"[{section}] sample={len(items)}")
        for item in items:
            print(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
        print("")


def cmd_compare_snapshots(args: argparse.Namespace) -> int:
    left = load_snapshot_file(Path(args.left))
    right = load_snapshot_file(Path(args.right))
    report = compare_snapshot_data(left, right, args.focus_text or [], args.sample_limit)
    if args.output:
        output = Path(args.output).resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_compare_text(report)
        if args.output:
            print(f"Report written: {Path(args.output).resolve()}")
    return 0


def backup_file(path: Path, backup_root: Path) -> None:
    if not path.exists():
        return
    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, backup_root / f"{path.name}.{stamp}.bak")


def strip_win_extended_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def path_exists_for_project_list(path: str) -> bool:
    if not path:
        return False
    return Path(strip_win_extended_prefix(path)).exists()


def canonical_project_path(path: str) -> str:
    if not path:
        return path
    stripped = strip_win_extended_prefix(path)
    if stripped != path and Path(stripped).exists():
        return stripped
    return path


def unique_keep_order(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        text = str(value)
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def rebuild_session_index(codex_home: Path, records: list[SessionRecord], apply: bool, backup_root: Path) -> int:
    active = [r for r in records if r.archive_state == "active" and r.first_user_message]
    path = codex_home / "session_index.jsonl"
    lines = [
        json.dumps({"id": r.id, "thread_name": clean_title(r.title), "updated_at": r.latest_timestamp or r.first_timestamp or utc_now_iso()}, ensure_ascii=False, separators=(",", ":"))
        for r in sorted(active, key=lambda x: x.latest_timestamp or "")
    ]
    if apply:
        backup_file(path, backup_root)
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)


def get_default_thread_values(threads: dict[str, dict[str, Any]]) -> dict[str, Any]:
    for row in threads.values():
        if row.get("thread_source") != "subagent":
            return row
    return next(iter(threads.values()), {})


def repair_sqlite_threads(codex_home: Path, records: list[SessionRecord], apply: bool, backup_root: Path) -> dict[str, int]:
    db = codex_home / "state_5.sqlite"
    if not db.exists():
        return {"inserted": 0, "updated": 0, "missing_db": 1}
    threads = read_sqlite_threads(codex_home)
    defaults = get_default_thread_values(threads)
    missing = [r for r in records if r.id not in threads]
    stale = []
    title_updates = []
    for r in records:
        row = threads.get(r.id)
        if not row:
            continue
        row_ms = row.get("updated_at_ms") or (int(row.get("updated_at") or 0) * 1000)
        rec_ms = dt_to_ms(parse_time(r.latest_timestamp))
        if rec_ms > int(row_ms or 0):
            stale.append(r)
        desired_title = clean_title(r.title)
        current_title = str(row.get("title") or "")
        if not is_fallback_title(desired_title) and is_fallback_title(current_title):
            title_updates.append(r)

    if not apply:
        return {"inserted": len(missing), "updated": len(stale), "title_updated": len(title_updates), "missing_db": 0}

    backup_file(db, backup_root)
    for sidecar in ("state_5.sqlite-wal", "state_5.sqlite-shm"):
        backup_file(codex_home / sidecar, backup_root)

    con = sqlite3.connect(db)
    try:
        for r in missing:
            created_ms = dt_to_ms(parse_time(r.first_timestamp))
            updated_ms = dt_to_ms(parse_time(r.latest_timestamp))
            archived = 1 if r.archive_state == "archived" else 0
            rollout_path = str((codex_home / Path(r.relative_path)).resolve())
            con.execute(
                """
                insert into threads (
                    id, rollout_path, created_at, updated_at, source, model_provider, cwd, title,
                    sandbox_policy, approval_mode, tokens_used, has_user_event, archived, archived_at,
                    git_sha, git_branch, git_origin_url, cli_version, first_user_message,
                    agent_nickname, agent_role, memory_mode, model, reasoning_effort, agent_path,
                    created_at_ms, updated_at_ms, thread_source
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, null, null, null, ?, ?, null, null, ?, ?, ?, null, ?, ?, null)
                """,
                (
                    r.id,
                    rollout_path,
                    created_ms // 1000,
                    updated_ms // 1000,
                    r.source or defaults.get("source") or "vscode",
                    r.model_provider or defaults.get("model_provider") or "openai",
                    r.cwd or defaults.get("cwd") or "",
                    clean_title(r.title),
                    defaults.get("sandbox_policy") or DEFAULT_SANDBOX,
                    defaults.get("approval_mode") or "on-request",
                    1 if r.first_user_message else 0,
                    archived,
                    updated_ms // 1000 if archived else None,
                    r.cli_version or defaults.get("cli_version") or "",
                    r.first_user_message[:4096],
                    defaults.get("memory_mode") or "enabled",
                    r.model or defaults.get("model"),
                    r.reasoning_effort or defaults.get("reasoning_effort"),
                    created_ms,
                    updated_ms,
                ),
            )

        for r in stale:
            updated_ms = dt_to_ms(parse_time(r.latest_timestamp))
            con.execute(
                """
                update threads
                set rollout_path = ?, cwd = ?, title = ?, updated_at = ?, updated_at_ms = ?,
                    first_user_message = case when first_user_message = '' then ? else first_user_message end,
                    has_user_event = case when ? != '' then 1 else has_user_event end
                where id = ?
                """,
                (
                    str((codex_home / Path(r.relative_path)).resolve()),
                    r.cwd or "",
                    clean_title(r.title),
                    updated_ms // 1000,
                    updated_ms,
                    r.first_user_message[:4096],
                    r.first_user_message,
                    r.id,
                ),
            )
        for r in title_updates:
            con.execute(
                """
                update threads
                set title = ?,
                    first_user_message = case when first_user_message = '' or first_user_message like 'The following is the Codex agent history%' then ? else first_user_message end,
                    has_user_event = case when ? != '' then 1 else has_user_event end
                where id = ?
                """,
                (
                    clean_title(r.title),
                    r.first_user_message[:4096],
                    r.first_user_message,
                    r.id,
                ),
            )
        con.commit()
    finally:
        con.close()
    return {"inserted": len(missing), "updated": len(stale), "title_updated": len(title_updates), "missing_db": 0}


def backup_sqlite_once(codex_home: Path, backup_root: Path) -> None:
    db = codex_home / "state_5.sqlite"
    if not list(backup_root.glob(f"{db.name}.*.bak")):
        backup_file(db, backup_root)
    for sidecar in ("state_5.sqlite-wal", "state_5.sqlite-shm"):
        sidecar_path = codex_home / sidecar
        if not list(backup_root.glob(f"{sidecar_path.name}.*.bak")):
            backup_file(sidecar_path, backup_root)


def sync_sqlite_thread_titles(codex_home: Path, records: list[SessionRecord], apply: bool, backup_root: Path) -> dict[str, Any]:
    db = codex_home / "state_5.sqlite"
    if not db.exists():
        return {"updated": 0, "title_updated": 0, "cwd_updated": 0, "missing_db": 1, "sample": []}
    threads = read_sqlite_threads(codex_home)
    changes: list[tuple[SessionRecord, bool, bool]] = []
    sample: list[dict[str, str]] = []
    title_updated = 0
    cwd_updated = 0
    for record in records:
        row = threads.get(record.id)
        if not row:
            continue
        desired_title = usable_desktop_title(record.title)
        current_title = clean_title(str(row.get("title") or ""), fallback="")
        needs_title = bool(desired_title and current_title != desired_title)

        desired_cwd = str(record.cwd or "")
        current_cwd = str(row.get("cwd") or "")
        needs_cwd = bool(desired_cwd and current_cwd != desired_cwd)

        if not needs_title and not needs_cwd:
            continue
        changes.append((record, needs_title, needs_cwd))
        if needs_title:
            title_updated += 1
        if needs_cwd:
            cwd_updated += 1
        if len(sample) < 20:
            sample.append({
                "id": record.id,
                "title_from": current_title,
                "title_to": desired_title or current_title,
                "cwd_from": current_cwd,
                "cwd_to": desired_cwd or current_cwd,
            })

    if apply and changes:
        backup_sqlite_once(codex_home, backup_root)
        con = sqlite3.connect(db)
        try:
            for record, needs_title, needs_cwd in changes:
                con.execute(
                    """
                    update threads
                    set title = case when ? then ? else title end,
                        cwd = case when ? then ? else cwd end
                    where id = ?
                    """,
                    (
                        1 if needs_title else 0,
                        usable_desktop_title(record.title),
                        1 if needs_cwd else 0,
                        str(record.cwd or ""),
                        record.id,
                    ),
                )
            con.commit()
        finally:
            con.close()

    return {
        "updated": len(changes),
        "title_updated": title_updated,
        "cwd_updated": cwd_updated,
        "missing_db": 0,
        "sample": sample,
    }


def remap_cwd_for_target(cwd: str, source_project_root: str | None, target_project_root: str | None, include_missing_roots: bool = False) -> str:
    if not cwd or not source_project_root or not target_project_root:
        return cwd

    clean_cwd = strip_win_extended_prefix(cwd).replace("/", "\\")
    clean_source = strip_win_extended_prefix(source_project_root).replace("/", "\\").rstrip("\\/")
    clean_target = strip_win_extended_prefix(target_project_root).replace("/", "\\").rstrip("\\/")
    cwd_cmp = normalize_compare_path(clean_cwd)
    source_cmp = normalize_compare_path(clean_source)

    if cwd_cmp == source_cmp:
        candidate = clean_target
    elif cwd_cmp.startswith(source_cmp + "\\"):
        tail = clean_cwd[len(clean_source):].lstrip("\\/")
        candidate = str(Path(clean_target).joinpath(*[part for part in tail.split("\\") if part]))
    else:
        return cwd

    if include_missing_roots or Path(candidate).exists():
        return candidate
    return cwd


def remap_record_for_target(
    record: SessionRecord,
    source_project_root: str | None,
    target_project_root: str | None,
    include_missing_roots: bool = False,
) -> SessionRecord:
    new_cwd = remap_cwd_for_target(record.cwd, source_project_root, target_project_root, include_missing_roots)
    if new_cwd == record.cwd:
        return record
    return replace(record, cwd=new_cwd)


def backup_current_for_import(path: Path, codex_home: Path, backup_root: Path) -> None:
    if not path.exists():
        return
    try:
        relative = path.relative_to(codex_home)
    except ValueError:
        relative = Path(path.name)
    dest = backup_root / "current-files" / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, dest)


def copy_session_record_from_archive(
    archive_root: Path,
    codex_home: Path,
    record: SessionRecord,
    apply: bool,
    backup_root: Path,
) -> tuple[bool, str]:
    source = archive_root / "codex-home" / Path(record.relative_path)
    dest = codex_home / Path(record.relative_path)
    if not source.exists():
        return False, "missing_source_file"
    if dest.exists() and sha256_file(dest) != record.sha256:
        try:
            existing_record = read_session_record(dest, codex_home, record.archive_state)
        except OSError:
            existing_record = None
        if existing_record and existing_record.id != record.id:
            return False, "path_collision"
        if apply:
            backup_current_for_import(dest, codex_home, backup_root)
    if apply:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
    return True, "copied"


def merge_session_index(codex_home: Path, records: list[SessionRecord], apply: bool, backup_root: Path) -> dict[str, int]:
    path = codex_home / "session_index.jsonl"
    existing = read_session_index(codex_home)
    inserted = updated = skipped_archived = skipped_no_user_message = 0

    for record in records:
        if record.archive_state != "active":
            skipped_archived += 1
            continue
        if not record.first_user_message:
            skipped_no_user_message += 1
            continue
        row = {
            "id": record.id,
            "thread_name": clean_title(record.title),
            "updated_at": record.latest_timestamp or record.first_timestamp or utc_now_iso(),
        }
        old = existing.get(record.id)
        if old is None:
            existing[record.id] = row
            inserted += 1
            continue
        old_time = parse_time(old.get("updated_at"))
        new_time = parse_time(row["updated_at"])
        old_name = str(old.get("thread_name") or "")
        desired_name = usable_desktop_title(row["thread_name"])
        current_name = clean_title(old_name, fallback="")
        if (
            (new_time and old_time and new_time > old_time)
            or is_fallback_title(old_name)
            or (desired_name and current_name != desired_name)
        ):
            existing[record.id] = row
            updated += 1

    if apply:
        backup_file(path, backup_root)
        ordered = sorted(existing.values(), key=lambda item: str(item.get("updated_at") or ""))
        lines = [json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in ordered]
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    return {
        "inserted": inserted,
        "updated": updated,
        "rows_after": len(existing),
        "skipped_archived": skipped_archived,
        "skipped_no_user_message": skipped_no_user_message,
    }


def merge_global_state_for_import(
    codex_home: Path,
    records: list[SessionRecord],
    apply: bool,
    backup_root: Path,
    include_missing_roots: bool,
) -> dict[str, Any]:
    state_path = codex_home / ".codex-global-state.json"
    if not state_path.exists():
        return {"missing_state": 1}

    state = json.loads(state_path.read_text(encoding="utf-8"))
    saved_roots = unique_keep_order(state.get("electron-saved-workspace-roots") or [])
    project_order = unique_keep_order(state.get("project-order") or [])
    active_roots = unique_keep_order(state.get("active-workspace-roots") or [])
    hints = dict(state.get("thread-workspace-root-hints") or {})
    projectless = set(state.get("projectless-thread-ids") or [])

    hint_changes = 0
    roots_added: list[str] = []
    skipped_missing: list[str] = []
    projectless_removed = 0

    for record in records:
        if record.archive_state != "active" or not record.cwd:
            continue
        root = canonical_project_path(record.cwd)
        if not include_missing_roots and not path_exists_for_project_list(root):
            skipped_missing.append(root)
            continue
        if hints.get(record.id) != root:
            hints[record.id] = root
            hint_changes += 1
        if record.id in projectless:
            projectless.remove(record.id)
            projectless_removed += 1
        if root not in saved_roots:
            saved_roots.append(root)
            roots_added.append(root)
        if root not in project_order:
            project_order.insert(0, root)

    if apply:
        backup_file(state_path, backup_root)
        state["electron-saved-workspace-roots"] = saved_roots
        state["project-order"] = unique_keep_order(project_order)
        state["active-workspace-roots"] = active_roots
        state["thread-workspace-root-hints"] = hints
        state["projectless-thread-ids"] = sorted(projectless)
        state_path.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    return {
        "missing_state": 0,
        "thread_hints_added_or_changed": hint_changes,
        "projectless_removed": projectless_removed,
        "project_roots_added": len(unique_keep_order(roots_added)),
        "project_roots_added_sample": unique_keep_order(roots_added)[:10],
        "skipped_missing_roots": len(unique_keep_order(skipped_missing)),
        "skipped_missing_roots_sample": unique_keep_order(skipped_missing)[:10],
    }


def dedupe_records_by_id(records: list[SessionRecord]) -> list[SessionRecord]:
    result: dict[str, SessionRecord] = {}
    for record in records:
        result[record.id] = record
    return list(result.values())


def import_archive_to_home(
    codex_home: Path,
    archive_root: Path,
    apply: bool,
    backup_root: Path,
    source_project_root: str | None,
    target_project_root: str | None,
    include_missing_roots: bool,
    replace_same_time_different_hash: bool,
) -> dict[str, Any]:
    desktop_titles = load_archive_desktop_titles(archive_root)
    manifest_records = apply_archive_desktop_titles(load_manifest(archive_root), desktop_titles)
    if not manifest_records:
        return {"error": "empty_or_missing_manifest", "archive_root": str(archive_root)}

    target_records = {record.id: record for record in load_records_from_home(codex_home)}
    copied_records: list[SessionRecord] = []
    metadata_records: list[SessionRecord] = []
    index_records: list[SessionRecord] = []
    global_manifest_records: list[SessionRecord] = []
    missing = replaced_newer = replaced_same_time = skipped_same = skipped_target_newer = skipped_same_time_conflict = conflicted = 0
    errors: list[dict[str, str]] = []
    sample: list[dict[str, str]] = []

    if apply:
        backup_root.mkdir(parents=True, exist_ok=True)

    for source_record in manifest_records:
        global_record = remap_record_for_target(source_record, source_project_root, target_project_root, include_missing_roots)
        if global_record.archive_state == "active" and global_record.cwd:
            global_manifest_records.append(global_record)

        target_record = target_records.get(source_record.id)
        action = ""
        should_copy = False

        if not target_record:
            missing += 1
            should_copy = True
            action = "missing_in_target"
        elif target_record.sha256 == source_record.sha256:
            skipped_same += 1
            action = "same_hash"
        else:
            source_time = parse_time(source_record.latest_timestamp)
            target_time = parse_time(target_record.latest_timestamp)
            if source_time and target_time and source_time > target_time:
                replaced_newer += 1
                should_copy = True
                action = "source_newer"
            elif source_time and target_time and source_time == target_time:
                if replace_same_time_different_hash:
                    replaced_same_time += 1
                    should_copy = True
                    action = "same_time_source_wins"
                else:
                    skipped_same_time_conflict += 1
                    action = "same_time_different_hash"
                    if apply:
                        conflict_dir = backup_root / "same-time-conflicts" / source_record.id
                        conflict_dir.mkdir(parents=True, exist_ok=True)
                        source_path = archive_root / "codex-home" / Path(source_record.relative_path)
                        target_path = codex_home / Path(target_record.relative_path)
                        if source_path.exists():
                            shutil.copy2(source_path, conflict_dir / "source.jsonl")
                        if target_path.exists():
                            shutil.copy2(target_path, conflict_dir / "target.jsonl")
            else:
                skipped_target_newer += 1
                action = "target_newer_or_uncomparable"

        if not should_copy and source_record.id in desktop_titles and action in {"same_hash", "same_time_different_hash"}:
            title_record = remap_record_for_target(source_record, source_project_root, target_project_root, include_missing_roots)
            metadata_records.append(title_record)
            index_records.append(title_record)

        if should_copy:
            ok, copy_status = copy_session_record_from_archive(archive_root, codex_home, source_record, apply, backup_root)
            if not ok:
                conflicted += 1
                errors.append({"id": source_record.id, "status": copy_status, "relative_path": source_record.relative_path})
                continue
            copied_record = remap_record_for_target(source_record, source_project_root, target_project_root, include_missing_roots)
            copied_records.append(copied_record)
            if source_record.id in desktop_titles or action in {"missing_in_target", "source_newer"}:
                index_records.append(copied_record)
            if len(sample) < 20:
                sample.append({
                    "id": source_record.id,
                    "action": action,
                    "title": clean_title(source_record.title),
                    "source_cwd": source_record.cwd,
                    "target_cwd": copied_record.cwd,
                    "latest_timestamp": source_record.latest_timestamp or "",
                })

    sqlite_result = {"skipped": True}
    sqlite_title_result = {"skipped": True}
    index_result = {"skipped": True}
    global_result = {"skipped": True}
    index_records = dedupe_records_by_id(index_records)
    global_records = dedupe_records_by_id(global_manifest_records + copied_records + index_records)
    if copied_records:
        sqlite_result = repair_sqlite_threads(codex_home, copied_records, apply, backup_root)
    if index_records:
        title_records = [record for record in index_records if record.id in desktop_titles]
        sqlite_title_result = sync_sqlite_thread_titles(codex_home, title_records, apply, backup_root)
        index_result = merge_session_index(codex_home, index_records, apply, backup_root)
    if global_records:
        global_result = merge_global_state_for_import(codex_home, global_records, apply, backup_root, include_missing_roots)

    return {
        "codex_home": str(codex_home),
        "archive_root": str(archive_root),
        "apply": apply,
        "manifest_sessions": len(manifest_records),
        "target_sessions_before": len(target_records),
        "copied_or_updated": len(copied_records),
        "metadata_title_candidates": len(metadata_records),
        "global_manifest_candidates": len(global_manifest_records),
        "missing_in_target": missing,
        "source_newer_replaced": replaced_newer,
        "same_time_source_wins_replaced": replaced_same_time,
        "skipped_same_hash": skipped_same,
        "skipped_target_newer": skipped_target_newer,
        "skipped_same_time_different_hash": skipped_same_time_conflict,
        "conflicted": conflicted,
        "source_project_root": source_project_root,
        "target_project_root": target_project_root,
        "include_missing_roots": include_missing_roots,
        "replace_same_time_different_hash": replace_same_time_different_hash,
        "archive_desktop_titles": len(desktop_titles),
        "sqlite": sqlite_result,
        "sqlite_title_sync": sqlite_title_result,
        "session_index": index_result,
        "global_state": global_result,
        "backup_root": str(backup_root),
        "sample": sample,
        "errors": errors,
    }


def cmd_import_archive(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser().resolve()
    archive_root = Path(args.archive_root).resolve()
    backup_root = Path(args.backup_root).resolve() / datetime.now().strftime("%Y%m%d-%H%M%S")
    result = import_archive_to_home(
        codex_home=codex_home,
        archive_root=archive_root,
        apply=args.apply,
        backup_root=backup_root,
        source_project_root=args.source_project_root,
        target_project_root=args.target_project_root,
        include_missing_roots=args.include_missing_roots,
        replace_same_time_different_hash=args.replace_same_time_different_hash,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not args.apply:
        print("Dry-run only. Re-run with --apply after Codex Desktop on the target computer is fully closed.")
    return 1 if result.get("error") else 0


def sanitize_cwd_for_target(
    cwd: str,
    source_project_root: str | None,
    target_project_root: str | None,
    source_user_profile: str | None,
    target_user_profile: str | None,
    clear_missing: bool,
) -> tuple[str, str]:
    if not cwd:
        return "", "empty"

    stripped = strip_win_extended_prefix(cwd).replace("/", "\\")

    if clear_missing and (
        is_codex_projectless_documents_cwd(stripped, source_user_profile)
        or is_codex_projectless_documents_cwd(stripped, target_user_profile)
    ):
        return "", "cleared_codex_projectless_documents"

    remapped = remap_cwd_for_target(stripped, source_project_root, target_project_root, include_missing_roots=False)
    if remapped != stripped:
        return remapped, "remapped_project_root"

    if source_project_root and target_project_root:
        clean_source = strip_win_extended_prefix(source_project_root).replace("/", "\\").rstrip("\\/")
        clean_target = strip_win_extended_prefix(target_project_root).replace("/", "\\").rstrip("\\/")
        source_cmp = normalize_compare_path(clean_source)
        stripped_cmp = normalize_compare_path(stripped)
        if stripped_cmp == source_cmp or stripped_cmp.startswith(source_cmp + "\\"):
            tail = stripped[len(clean_source):].lstrip("\\/")
            candidate = str(Path(clean_target).joinpath(*[part for part in tail.split("\\") if part]))
            if clear_missing and not Path(candidate).exists():
                return "", "cleared_missing_project_root"

    if source_user_profile and target_user_profile:
        clean_source_user = strip_win_extended_prefix(source_user_profile).replace("/", "\\").rstrip("\\/")
        clean_target_user = strip_win_extended_prefix(target_user_profile).replace("/", "\\").rstrip("\\/")
        source_user_cmp = normalize_compare_path(clean_source_user)
        stripped_cmp = normalize_compare_path(stripped)
        if stripped_cmp == source_user_cmp:
            if clear_missing:
                return "", "cleared_source_user_root"
        if stripped_cmp.startswith(source_user_cmp + "\\"):
            tail = stripped[len(clean_source_user):].lstrip("\\/")
            candidate = str(Path(clean_target_user).joinpath(*[part for part in tail.split("\\") if part]))
            if clear_missing and is_codex_projectless_documents_cwd(candidate, target_user_profile):
                return "", "cleared_codex_projectless_documents"
            if Path(candidate).exists():
                return candidate, "remapped_user_profile"
            if clear_missing:
                return "", "cleared_missing_user_profile"

    if Path(stripped).exists():
        return stripped, "normalized_existing"

    if clear_missing:
        return "", "cleared_missing"

    return cwd, "kept_missing"


def rewrite_jsonl_session_meta_cwd(
    path: Path,
    codex_home: Path,
    apply: bool,
    backup_root: Path,
    source_project_root: str | None,
    target_project_root: str | None,
    source_user_profile: str | None,
    target_user_profile: str | None,
    clear_missing: bool,
) -> dict[str, Any]:
    changed = 0
    reasons: dict[str, int] = {}
    samples: list[dict[str, str]] = []
    new_lines: list[str] = []

    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return {"changed": 0, "error": str(exc)}

    for raw in raw_lines:
        if not raw.strip():
            new_lines.append(raw)
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            new_lines.append(raw)
            continue
        payload = entry.get("payload") if isinstance(entry, dict) else None
        if entry.get("type") == "session_meta" and isinstance(payload, dict):
            old = str(payload.get("cwd") or "")
            new, reason = sanitize_cwd_for_target(
                old,
                source_project_root,
                target_project_root,
                source_user_profile,
                target_user_profile,
                clear_missing,
            )
            if new != old:
                payload["cwd"] = new
                changed += 1
                reasons[reason] = reasons.get(reason, 0) + 1
                if len(samples) < 20:
                    samples.append({"from": old, "to": new, "reason": reason, "file": str(path.relative_to(codex_home)).replace(os.sep, "/")})
                raw = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        new_lines.append(raw)

    if apply and changed:
        backup_current_for_import(path, codex_home, backup_root)
        path.write_text("\n".join(new_lines) + ("\n" if raw_lines else ""), encoding="utf-8")

    return {"changed": changed, "reasons": reasons, "samples": samples}


def sanitize_project_roots(
    codex_home: Path,
    apply: bool,
    backup_root: Path,
    source_project_root: str | None,
    target_project_root: str | None,
    source_user_profile: str | None,
    target_user_profile: str | None,
    clear_missing: bool,
) -> dict[str, Any]:
    threads = read_sqlite_threads(codex_home)
    sqlite_changes: list[dict[str, str]] = []
    sanitized_thread_cwds: dict[str, str] = {}
    reason_counts: dict[str, int] = {}

    for thread_id, row in threads.items():
        old = str(row.get("cwd") or "")
        new, reason = sanitize_cwd_for_target(
            old,
            source_project_root,
            target_project_root,
            source_user_profile,
            target_user_profile,
            clear_missing,
        )
        sanitized_thread_cwds[thread_id] = new
        if new != old:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
            if len(sqlite_changes) < 30:
                sqlite_changes.append({"id": thread_id, "from": old, "to": new, "reason": reason})

    jsonl_files_changed = 0
    jsonl_meta_changed = 0
    jsonl_reason_counts: dict[str, int] = {}
    jsonl_samples: list[dict[str, str]] = []
    jsonl_errors: list[dict[str, str]] = []
    for path, _state in iter_jsonl_files(codex_home):
        result = rewrite_jsonl_session_meta_cwd(
            path,
            codex_home,
            apply,
            backup_root,
            source_project_root,
            target_project_root,
            source_user_profile,
            target_user_profile,
            clear_missing,
        )
        if result.get("error"):
            jsonl_errors.append({"path": str(path), "error": str(result["error"])})
            continue
        if result["changed"]:
            jsonl_files_changed += 1
            jsonl_meta_changed += int(result["changed"])
            for key, value in (result.get("reasons") or {}).items():
                jsonl_reason_counts[key] = jsonl_reason_counts.get(key, 0) + int(value)
            for item in result.get("samples") or []:
                if len(jsonl_samples) < 30:
                    jsonl_samples.append(item)

    if apply and sqlite_changes:
        db = codex_home / "state_5.sqlite"
        backup_file(db, backup_root)
        for sidecar in ("state_5.sqlite-wal", "state_5.sqlite-shm"):
            backup_file(codex_home / sidecar, backup_root)
        con = sqlite3.connect(db)
        try:
            for item in sqlite_changes:
                con.execute("update threads set cwd = ? where id = ?", (item["to"], item["id"]))
            con.commit()
        finally:
            con.close()

    state_result: dict[str, Any] = {"missing_state": 1}
    state_path = codex_home / ".codex-global-state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        old_saved = list(state.get("electron-saved-workspace-roots") or [])
        old_order = list(state.get("project-order") or [])
        old_hints = dict(state.get("thread-workspace-root-hints") or {})
        projectless = set(state.get("projectless-thread-ids") or [])

        active_roots: list[str] = []
        hints: dict[str, str] = {}
        for thread_id, row in threads.items():
            if row.get("archived"):
                continue
            cwd = sanitized_thread_cwds.get(thread_id, "")
            if cwd and path_exists_for_project_list(cwd):
                hints[thread_id] = cwd
                active_roots.append(cwd)
                projectless.discard(thread_id)
            else:
                projectless.add(thread_id)

        active_roots = unique_keep_order(active_roots)
        saved = unique_keep_order(root for root in old_saved if root in active_roots)
        saved = unique_keep_order([*saved, *active_roots])
        order = unique_keep_order(root for root in old_order if root in active_roots)
        order = unique_keep_order([*active_roots, *order])

        state_result = {
            "missing_state": 0,
            "saved_roots_before": len(old_saved),
            "saved_roots_after": len(saved),
            "project_order_before": len(old_order),
            "project_order_after": len(order),
            "thread_hints_before": len(old_hints),
            "thread_hints_after": len(hints),
            "projectless_after": len(projectless),
            "removed_saved_roots": sorted(set(old_saved) - set(saved))[:20],
            "removed_project_order_roots": sorted(set(old_order) - set(order))[:20],
        }

        if apply:
            backup_file(state_path, backup_root)
            state["electron-saved-workspace-roots"] = saved
            state["project-order"] = order
            state["active-workspace-roots"] = [root for root in (state.get("active-workspace-roots") or []) if root in active_roots]
            state["thread-workspace-root-hints"] = hints
            state["projectless-thread-ids"] = sorted(projectless)
            state_path.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    return {
        "codex_home": str(codex_home),
        "apply": apply,
        "backup_root": str(backup_root),
        "source_project_root": source_project_root,
        "target_project_root": target_project_root,
        "source_user_profile": source_user_profile,
        "target_user_profile": target_user_profile,
        "clear_missing": clear_missing,
        "sqlite_cwd_updates": len(sqlite_changes),
        "sqlite_reason_counts": reason_counts,
        "sqlite_samples": sqlite_changes,
        "jsonl_files_changed": jsonl_files_changed,
        "jsonl_session_meta_updates": jsonl_meta_changed,
        "jsonl_reason_counts": jsonl_reason_counts,
        "jsonl_samples": jsonl_samples,
        "jsonl_errors": jsonl_errors,
        "global_state": state_result,
    }


def cmd_sanitize_project_roots(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser().resolve()
    backup_root = Path(args.backup_root).resolve() / datetime.now().strftime("%Y%m%d-%H%M%S")
    result = sanitize_project_roots(
        codex_home=codex_home,
        apply=args.apply,
        backup_root=backup_root,
        source_project_root=args.source_project_root,
        target_project_root=args.target_project_root,
        source_user_profile=args.source_user_profile,
        target_user_profile=args.target_user_profile,
        clear_missing=not args.keep_missing_roots,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not args.apply:
        print("Dry-run only. Re-run with --apply after Codex Desktop is fully closed to sanitize project roots.")
    return 0


def split_path_parts(path: str) -> list[str]:
    clean = strip_win_extended_prefix(path).replace("/", "\\")
    return [part for part in clean.split("\\") if part]


def normalize_compare_path(path: str) -> str:
    return strip_win_extended_prefix(path).rstrip("\\/").lower()


def is_codex_projectless_documents_cwd(cwd: str, user_profile: str | None) -> bool:
    if not cwd or not user_profile:
        return False
    clean_cwd = strip_win_extended_prefix(cwd).replace("/", "\\").rstrip("\\/")
    clean_profile = strip_win_extended_prefix(user_profile).replace("/", "\\").rstrip("\\/")
    base = clean_profile + "\\Documents\\Codex"
    cwd_cmp = normalize_compare_path(clean_cwd)
    base_cmp = normalize_compare_path(base)
    if cwd_cmp == base_cmp:
        return True
    if not cwd_cmp.startswith(base_cmp + "\\"):
        return False
    tail = clean_cwd[len(base):].lstrip("\\/")
    parts = [part for part in tail.split("\\") if part]
    return bool(parts and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0]))


def infer_project_root_remap(old_path: str, project_root: Path, old_project_root: str | None = None) -> str | None:
    if not old_path:
        return None
    if path_exists_for_project_list(old_path):
        return None

    root = project_root.resolve()
    clean_old = strip_win_extended_prefix(old_path).replace("/", "\\")

    if old_project_root:
        clean_old_root = strip_win_extended_prefix(old_project_root).replace("/", "\\").rstrip("\\/")
        old_cmp = normalize_compare_path(clean_old)
        root_cmp = normalize_compare_path(clean_old_root)
        if old_cmp == root_cmp:
            if root.exists():
                return str(root)
        elif old_cmp.startswith(root_cmp + "\\"):
            tail_text = clean_old[len(clean_old_root):].lstrip("\\/")
            tail = [part for part in tail_text.split("\\") if part]
            candidate = root.joinpath(*tail)
            if candidate.exists():
                return str(candidate)

    parts = split_path_parts(old_path)
    lower_parts = [part.lower() for part in parts]

    if parts:
        candidate = root / parts[-1]
        if candidate.exists():
            return str(candidate)

    return None


def repair_project_cwds(codex_home: Path, apply: bool, backup_root: Path, project_root: str | None, old_project_root: str | None, remap_missing: bool, normalize_paths: bool) -> dict[str, Any]:
    if (not remap_missing or not project_root) and not normalize_paths:
        return {"enabled": False}

    db = codex_home / "state_5.sqlite"
    if not db.exists():
        return {"enabled": True, "missing_db": 1}

    root = Path(project_root) if project_root else None
    threads = read_sqlite_threads(codex_home)
    remaps: dict[str, str] = {}
    for row in threads.values():
        old = str(row.get("cwd") or "")
        if not old or old in remaps:
            continue

        new = None
        if normalize_paths:
            canonical = canonical_project_path(old)
            if canonical != old:
                new = canonical

        if not new and remap_missing and root:
            new = infer_project_root_remap(old, root, old_project_root)

        if new and new != old:
            remaps[old] = new

    affected = sum(1 for row in threads.values() if str(row.get("cwd") or "") in remaps)
    sample = [{"from": old, "to": new} for old, new in list(remaps.items())[:20]]

    if apply and remaps:
        backup_file(db, backup_root)
        for sidecar in ("state_5.sqlite-wal", "state_5.sqlite-shm"):
            backup_file(codex_home / sidecar, backup_root)
        con = sqlite3.connect(db)
        try:
            for old, new in remaps.items():
                con.execute("update threads set cwd = ? where cwd = ?", (new, old))
            con.commit()
        finally:
            con.close()

    return {
        "enabled": True,
        "project_root": str(root) if root else None,
        "old_project_root": old_project_root,
        "normalize_paths": normalize_paths,
        "distinct_cwd_remaps": len(remaps),
        "affected_threads": affected,
        "sample": sample,
    }


def text_contains_patterns(path: Path, patterns: list[str]) -> bool:
    if not patterns or not path.exists():
        return False
    text = path.read_text(encoding="utf-8", errors="replace").lower()
    return any(pattern.lower() in text for pattern in patterns)


def reassign_threads_by_text(
    codex_home: Path,
    records: list[SessionRecord],
    apply: bool,
    backup_root: Path,
    patterns: list[str],
    to_cwd: str | None,
    from_cwd_contains: list[str],
) -> dict[str, Any]:
    if not patterns or not to_cwd:
        return {"enabled": False}

    db = codex_home / "state_5.sqlite"
    if not db.exists():
        return {"enabled": True, "missing_db": 1}

    threads = read_sqlite_threads(codex_home)
    target = str(Path(to_cwd).resolve()) if Path(to_cwd).exists() else to_cwd
    matched: list[dict[str, str]] = []

    for record in records:
        if record.archive_state != "active":
            continue
        row = threads.get(record.id)
        if not row:
            continue
        current_cwd = canonical_project_path(str(row.get("cwd") or ""))
        if current_cwd == target:
            continue
        if from_cwd_contains:
            current_lower = current_cwd.lower()
            if not any(fragment.lower() in current_lower for fragment in from_cwd_contains):
                continue
        session_path = codex_home / Path(record.relative_path)
        if text_contains_patterns(session_path, patterns):
            matched.append({"id": record.id, "from": current_cwd, "to": target, "title": record.title})

    if apply and matched:
        backup_file(db, backup_root)
        for sidecar in ("state_5.sqlite-wal", "state_5.sqlite-shm"):
            backup_file(codex_home / sidecar, backup_root)
        con = sqlite3.connect(db)
        try:
            for item in matched:
                con.execute("update threads set cwd = ? where id = ?", (target, item["id"]))
            con.commit()
        finally:
            con.close()

    return {
        "enabled": True,
        "patterns": patterns,
        "to_cwd": target,
        "from_cwd_contains": from_cwd_contains,
        "matched_threads": len(matched),
        "sample": matched[:20],
    }


def repair_global_state(codex_home: Path, apply: bool, backup_root: Path, include_missing_roots: bool, prune_empty_project_roots: bool) -> dict[str, Any]:
    state_path = codex_home / ".codex-global-state.json"
    if not state_path.exists():
        return {"missing_state": 1}

    state = json.loads(state_path.read_text(encoding="utf-8"))
    threads = read_sqlite_threads(codex_home)
    active_project_threads = {
        thread_id: row
        for thread_id, row in threads.items()
        if not row.get("archived") and str(row.get("cwd") or "")
    }
    active_project_roots = unique_keep_order(canonical_project_path(row["cwd"]) for row in active_project_threads.values())
    active_root_set = set(active_project_roots)

    original_saved_roots = list(state.get("electron-saved-workspace-roots") or [])
    original_project_order = list(state.get("project-order") or [])
    saved_roots = unique_keep_order(canonical_project_path(root) for root in original_saved_roots)
    project_order = unique_keep_order(canonical_project_path(root) for root in original_project_order)
    active_roots = unique_keep_order(canonical_project_path(root) for root in (state.get("active-workspace-roots") or []))
    hints = dict(state.get("thread-workspace-root-hints") or {})
    projectless = set(state.get("projectless-thread-ids") or [])

    roots_for_project_list: list[str] = []
    skipped_missing: list[str] = []
    for root in active_project_roots:
        if include_missing_roots or path_exists_for_project_list(root):
            roots_for_project_list.append(root)
        else:
            skipped_missing.append(root)

    hint_changes = 0
    for thread_id, row in active_project_threads.items():
        cwd = canonical_project_path(str(row.get("cwd") or ""))
        if hints.get(thread_id) != cwd:
            hints[thread_id] = cwd
            hint_changes += 1

    removed_projectless = 0
    for thread_id in list(projectless):
        if thread_id in active_project_threads:
            projectless.remove(thread_id)
            removed_projectless += 1

    saved_before = set(saved_roots)
    order_before = set(project_order)
    saved_roots = unique_keep_order([*saved_roots, *roots_for_project_list])
    project_order = unique_keep_order([*roots_for_project_list, *project_order])
    active_roots = unique_keep_order([*active_roots])

    pruned_saved = 0
    pruned_order = 0
    if prune_empty_project_roots:
        protected = set(active_roots)
        before_saved_count = len(saved_roots)
        before_order_count = len(project_order)
        saved_roots = [root for root in saved_roots if root in active_root_set or root in protected]
        project_order = [root for root in project_order if root in active_root_set or root in protected]
        pruned_saved = before_saved_count - len(saved_roots)
        pruned_order = before_order_count - len(project_order)

    saved_added = [root for root in saved_roots if root not in saved_before]
    order_added = [root for root in project_order if root not in order_before]
    normalized_saved_roots = sum(1 for old, new in zip(original_saved_roots, [canonical_project_path(root) for root in original_saved_roots]) if old != new)
    normalized_project_order = sum(1 for old, new in zip(original_project_order, [canonical_project_path(root) for root in original_project_order]) if old != new)

    if apply:
        backup_file(state_path, backup_root)
        state["electron-saved-workspace-roots"] = saved_roots
        state["project-order"] = project_order
        state["active-workspace-roots"] = active_roots
        state["thread-workspace-root-hints"] = hints
        state["projectless-thread-ids"] = sorted(projectless)
        state_path.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    return {
        "missing_state": 0,
        "active_project_threads": len(active_project_threads),
        "distinct_project_roots": len(active_project_roots),
        "thread_hints_added_or_changed": hint_changes,
        "projectless_removed": removed_projectless,
        "normalized_saved_roots": normalized_saved_roots,
        "normalized_project_order": normalized_project_order,
        "saved_roots_added": len(saved_added),
        "project_order_added": len(order_added),
        "pruned_saved_roots": pruned_saved,
        "pruned_project_order": pruned_order,
        "skipped_missing_roots": len(skipped_missing),
        "skipped_missing_roots_sample": skipped_missing[:10],
    }


def cmd_repair_index(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser().resolve()
    records = load_records_from_home(codex_home)
    backup_root = Path(args.backup_root).resolve()
    sqlite_result = repair_sqlite_threads(codex_home, records, args.apply, backup_root)
    cwd_result = repair_project_cwds(codex_home, args.apply, backup_root, args.project_root, args.old_project_root, args.remap_missing_cwds, args.normalize_project_paths)
    reassign_result = reassign_threads_by_text(
        codex_home,
        records,
        args.apply,
        backup_root,
        args.reassign_text_pattern or [],
        args.reassign_to_cwd,
        args.reassign_from_cwd_contains or [],
    )
    index_rows = rebuild_session_index(codex_home, records, args.apply, backup_root)
    global_result = repair_global_state(codex_home, args.apply, backup_root, args.include_missing_roots, args.prune_empty_project_roots)
    print(json.dumps({
        "codex_home": str(codex_home),
        "apply": args.apply,
        "sqlite": sqlite_result,
        "project_cwd_remap": cwd_result,
        "text_reassign": reassign_result,
        "session_index_rows": index_rows,
        "global_state": global_result,
        "backup_root": str(backup_root),
    }, ensure_ascii=False, indent=2))
    if not args.apply:
        print("Dry-run only. Re-run with --apply after Codex Desktop is fully closed to write changes.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Minimal two-layer Codex sync helper")
    sub = parser.add_subparsers(dest="command", required=True)

    archive = sub.add_parser("archive", help="Archive JSONL sessions and write archive-manifest.json")
    archive.add_argument("--codex-home", default=str(Path.home() / ".codex"))
    archive.add_argument("--archive-root", default="payload/session-archive")
    archive.add_argument("--dry-run", action="store_true")
    archive.set_defaults(func=cmd_archive)

    import_archive = sub.add_parser("import-archive", help="Import one source archive into this Codex home incrementally")
    import_archive.add_argument("--codex-home", default=str(Path.home() / ".codex"))
    import_archive.add_argument("--archive-root", default="payload/remote-session-archive")
    import_archive.add_argument("--backup-root", default="backups/remote-import")
    import_archive.add_argument("--apply", action="store_true")
    import_archive.add_argument("--source-project-root", help="Project root used on the source computer, for example D:\\Projects")
    import_archive.add_argument("--target-project-root", help="Project root used on the target computer, for example E:\\Projects")
    import_archive.add_argument("--include-missing-roots", action="store_true", help="Allow imported project roots even when they do not exist on the target computer")
    import_archive.add_argument("--replace-same-time-different-hash", action="store_true", help="When source and target have the same latest timestamp but different file hashes, replace the target with the source")
    import_archive.set_defaults(func=cmd_import_archive)

    sanitize = sub.add_parser("sanitize-project-roots", help="Rewrite imported JSONL/SQLite project roots for the current computer and prune empty projects")
    sanitize.add_argument("--codex-home", default=str(Path.home() / ".codex"))
    sanitize.add_argument("--backup-root", default="backups/sanitize-project-roots")
    sanitize.add_argument("--apply", action="store_true")
    sanitize.add_argument("--source-project-root", help="Project root used on the source computer, for example D:\\Projects")
    sanitize.add_argument("--target-project-root", help="Project root used on the target computer, for example E:\\Projects")
    sanitize.add_argument("--source-user-profile", help="User profile path used on the source computer, for example C:\\Users\\SourceUser")
    sanitize.add_argument("--target-user-profile", default=str(Path.home()), help="User profile path used on the target computer")
    sanitize.add_argument("--keep-missing-roots", action="store_true", help="Keep missing project roots instead of clearing them to projectless")
    sanitize.set_defaults(func=cmd_sanitize_project_roots)

    inspect = sub.add_parser("inspect", help="Compare JSONL, state_5.sqlite, and session_index.jsonl")
    inspect.add_argument("--codex-home", default=str(Path.home() / ".codex"))
    inspect.add_argument("--json", action="store_true")
    inspect.set_defaults(func=cmd_inspect)

    snapshot = sub.add_parser("snapshot", help="Export a read-only structure snapshot for cross-machine comparison")
    snapshot.add_argument("--codex-home", default=str(Path.home() / ".codex"))
    snapshot.add_argument("--project-root", help="Optional local project root hint, for example E:\\Projects")
    snapshot.add_argument("--output", help="Output JSON path. Use '-' to print to stdout")
    snapshot.add_argument("--search-pattern", action="append", help="Mark sessions whose JSONL contains this text without exporting message bodies")
    snapshot.add_argument("--include-first-user-message", action="store_true", help="Include first user message text in the snapshot")
    snapshot.set_defaults(func=cmd_snapshot)

    compare = sub.add_parser("compare-snapshots", help="Compare two structure snapshot JSON files")
    compare.add_argument("--left", required=True)
    compare.add_argument("--right", required=True)
    compare.add_argument("--output", help="Optional JSON report path")
    compare.add_argument("--json", action="store_true")
    compare.add_argument("--focus-text", action="append", help="Show matching sessions in each snapshot, for example Quant or 第一章")
    compare.add_argument("--sample-limit", type=int, default=20)
    compare.set_defaults(func=cmd_compare_snapshots)

    repair = sub.add_parser("repair-index", help="Rebuild Desktop-visible indexes from JSONL")
    repair.add_argument("--codex-home", default=str(Path.home() / ".codex"))
    repair.add_argument("--backup-root", default="backups/two-layer-index-repair")
    repair.add_argument("--apply", action="store_true")
    repair.add_argument("--include-missing-roots", action="store_true", help="Add project roots even when the path does not exist on this computer")
    repair.add_argument("--project-root", help="Local root used to infer missing project paths, for example E:\\Projects")
    repair.add_argument("--old-project-root", help="Old computer project root to rewrite from, for example D:\\Projects")
    repair.add_argument("--remap-missing-cwds", action="store_true", help="Rewrite missing thread cwd paths when a matching path exists under --project-root")
    repair.add_argument("--normalize-project-paths", action="store_true", help="Rewrite existing \\\\?\\ project paths to normal Windows paths when the target exists")
    repair.add_argument("--prune-empty-project-roots", action="store_true", help="Remove saved project roots that have no active thread after normalization/remapping")
    repair.add_argument("--reassign-text-pattern", action="append", help="Move active threads whose JSONL contains this text pattern")
    repair.add_argument("--reassign-to-cwd", help="Target project cwd for --reassign-text-pattern")
    repair.add_argument("--reassign-from-cwd-contains", action="append", help="Only reassign when current cwd contains this fragment")
    repair.set_defaults(func=cmd_repair_index)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
