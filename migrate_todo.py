#!/usr/bin/env python3
"""Migrate Microsoft To Do's local SQLite database to Google Tasks."""

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCOPES = ["https://www.googleapis.com/auth/tasks"]
METADATA_HEADING = "Microsoft To Do metadata"


class MigrationError(RuntimeError):
    """A migration cannot proceed safely."""


@dataclass(frozen=True)
class SourceData:
    folders: list[sqlite3.Row]
    groups: dict[str, sqlite3.Row]
    tasks: list[sqlite3.Row]
    steps: list[sqlite3.Row]
    linked_entities: list[sqlite3.Row]


def connect_database(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise MigrationError(f"Database non trovato: {path}")

    connection = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    required_tables = {"task_folders", "tasks", "steps", "groups", "linked_entities"}
    existing = {
        row["name"]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    missing = required_tables - existing
    if missing:
        connection.close()
        raise MigrationError(
            "Il database non sembra essere di Microsoft To Do; tabelle mancanti: "
            + ", ".join(sorted(missing))
        )
    return connection


def read_source(path: Path) -> SourceData:
    with connect_database(path) as connection:
        groups = {
            row["local_id"]: row
            for row in connection.execute(
                "SELECT local_id, name FROM groups "
                "WHERE COALESCE(deleted, 0) = 0 "
                "AND COALESCE(delete_after_sync, 0) = 0"
            )
        }
        folders = list(
            connection.execute(
                "SELECT * FROM task_folders "
                "WHERE COALESCE(deleted, 0) = 0 "
                "AND COALESCE(delete_after_sync, 0) = 0 "
                "ORDER BY COALESCE(position, ''), _id"
            )
        )
        folder_ids = {folder["local_id"] for folder in folders}
        tasks = [
            row
            for row in connection.execute(
                "SELECT * FROM tasks "
                "WHERE COALESCE(deleted, 0) = 0 "
                "AND COALESCE(delete_after_sync, 0) = 0 "
                "ORDER BY task_folder_local_id, COALESCE(position, ''), _id"
            )
            if row["task_folder_local_id"] in folder_ids
        ]
        task_ids = {task["local_id"] for task in tasks}
        steps = [
            row
            for row in connection.execute(
                "SELECT * FROM steps "
                "WHERE COALESCE(deleted, 0) = 0 "
                "AND COALESCE(delete_after_sync, 0) = 0 "
                "ORDER BY task_local_id, COALESCE(position, ''), _id"
            )
            if row["task_local_id"] in task_ids
        ]
        linked_entities = list(
            connection.execute(
                "SELECT task_local_id, entity_type, entity_subtype, "
                "display_name, web_link, application_name, preview "
                "FROM linked_entities "
                "WHERE COALESCE(deleted, 0) = 0 "
                "AND COALESCE(delete_after_sync, 0) = 0"
            )
        )
    return SourceData(folders, groups, tasks, steps, linked_entities)


def google_due(value: str | None) -> str | None:
    if not value:
        return None
    date = value.strip().split("T", 1)[0]
    if len(date) != 10:
        raise MigrationError(f"Scadenza non riconosciuta: {value!r}")
    return f"{date}T00:00:00.000Z"


def google_completed(value: str | None) -> str | None:
    if not value:
        return None
    date = value.strip().split("T", 1)[0]
    if len(date) != 10:
        return None
    return f"{date}T00:00:00.000Z"


def metadata_lines(values: Sequence[tuple[str, Any]]) -> list[str]:
    lines: list[str] = []
    for label, value in values:
        if value is None or value == "" or value == 0:
            continue
        if isinstance(value, (dict, list)):
            rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
        else:
            rendered = str(value)
        lines.append(f"{label}: {rendered}")
    return lines


def append_metadata(original: str | None, values: Sequence[tuple[str, Any]]) -> str:
    lines = metadata_lines(values)
    if not lines:
        return (original or "").strip()
    metadata = f"[{METADATA_HEADING}]\n" + "\n".join(lines)
    return f"{original.strip()}\n\n{metadata}".strip() if original else metadata


def task_resource(
    task: sqlite3.Row, entities: Sequence[sqlite3.Row]
) -> dict[str, Any]:
    entity_details = []
    for entity in entities:
        details = {
            key: entity[key]
            for key in (
                "display_name",
                "entity_type",
                "entity_subtype",
                "application_name",
                "web_link",
            )
            if entity[key]
        }
        if details:
            entity_details.append(details)

    recurrence = None
    if task["recurrence_type"]:
        recurrence = {
            "type": task["recurrence_type"],
            "interval": task["recurrence_interval"],
            "interval_type": task["recurrence_interval_type"],
            "days_of_week": task["recurrence_days_of_week"],
        }

    resource: dict[str, Any] = {
        "title": task["subject"] or "(senza titolo)",
        "status": "completed" if task["status"] == "Completed" else "needsAction",
    }
    due = google_due(task["due_date"])
    if due:
        resource["due"] = due
    if resource["status"] == "completed":
        completed = google_completed(task["completed_datetime"])
        if completed:
            resource["completed"] = completed

    notes = append_metadata(
        task["body_content"],
        [
            ("Source ID", task["local_id"]),
            ("Original importance", "high" if task["importance"] else None),
            ("Original reminder", task["reminder_datetime"] if task["is_reminder_on"] else None),
            ("Original recurrence", recurrence),
            ("Original attachments/links", entity_details),
        ],
    )
    if notes:
        resource["notes"] = notes
    return resource


def step_resource(step: sqlite3.Row) -> dict[str, Any]:
    resource = {
        "title": step["subject"] or "(senza titolo)",
        "status": "completed" if step["completed"] else "needsAction",
        "notes": append_metadata(
            None,
            [("Source step ID", step["local_id"])],
        ),
    }
    return resource


def list_title(folder: sqlite3.Row, groups: Mapping[str, sqlite3.Row]) -> str:
    name = folder["name"] or "(senza nome)"
    group_id = folder["group_local_id"]
    group = groups.get(group_id) if group_id else None
    return f"[{group['name']}] {name}" if group and group["name"] else name


def empty_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "lists": {},
        "tasks": {},
        "steps": {},
    }


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return empty_state()
    with path.open("r", encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise MigrationError(f"File di stato non compatibile: {path}")
    for key in ("lists", "tasks", "steps"):
        if not isinstance(state.get(key), dict):
            raise MigrationError(f"File di stato non valido: manca {key}")
    return state


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def api_error_reason(error: Any) -> str | None:
    try:
        payload = json.loads(error.content.decode("utf-8"))
        errors = payload.get("error", {}).get("errors", [])
        if errors and isinstance(errors[0], dict):
            return errors[0].get("reason")
    except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return None


def api_call(operation: Callable[[], Any], request_delay: float = 0.0) -> Any:
    try:
        from googleapiclient.errors import HttpError
    except ImportError as exc:
        raise MigrationError(
            "Dipendenze Google mancanti. Esegui: python -m pip install -r requirements.txt"
        ) from exc

    for attempt in range(10):
        try:
            result = operation().execute()
            if request_delay:
                time.sleep(request_delay)
            return result
        except HttpError as exc:
            status = int(exc.resp.status)
            reason = api_error_reason(exc)
            quota_limited = status == 403 and reason in {
                "quotaExceeded",
                "rateLimitExceeded",
                "userRateLimitExceeded",
            }
            retryable = status in (429, 500, 502, 503, 504) or quota_limited
            if not retryable or attempt == 9:
                detail = f": {reason}" if reason else ""
                raise MigrationError(
                    f"Google Tasks ha risposto HTTP {status}{detail}: {exc}"
                ) from exc

            retry_after = exc.resp.get("retry-after") if exc.resp else None
            try:
                delay = float(retry_after) if retry_after else 0.0
            except ValueError:
                delay = 0.0
            if delay <= 0:
                delay = 61.0 if quota_limited else min(
                    30.0, (2**attempt) + random.random()
                )
            print(
                f"Google Tasks ha risposto HTTP {status}"
                f"{f' ({reason})' if reason else ''}; "
                f"riprovo tra {delay:.1f}s...",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)
    raise AssertionError("loop di retry terminato in modo inatteso")


def google_service(credentials_path: Path, token_path: Path) -> Any:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise MigrationError(
            "Dipendenze Google non disponibili nell'interprete "
            f"{sys.executable!s} ({exc}). "
            "Installa con: "
            f'"{sys.executable}" -m pip install -r requirements.txt'
        ) from exc

    credentials = None
    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(
            str(token_path), SCOPES
        )
    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
        else:
            if not credentials_path.is_file():
                raise MigrationError(
                    f"File OAuth client non trovato: {credentials_path}. "
                    "Scaricalo come credentials.json da Google Cloud Console."
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(credentials_path), SCOPES
            )
            credentials = flow.run_local_server(
                host="localhost", port=0, authorization_prompt_message=""
            )
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(credentials.to_json(), encoding="utf-8")
    return build("tasks", "v1", credentials=credentials, cache_discovery=False)


def migrate(
    source: SourceData,
    service: Any,
    state_path: Path,
    state: dict[str, Any],
    request_delay: float = 0.0,
) -> dict[str, int]:
    counts = {"lists": 0, "tasks": 0, "steps": 0, "skipped": 0}
    total_tasks = len(source.tasks)
    total_steps = len(source.steps)
    entities_by_task: dict[str, list[sqlite3.Row]] = {}
    for entity in source.linked_entities:
        entities_by_task.setdefault(entity["task_local_id"], []).append(entity)

    existing_lists = sum(folder["local_id"] in state["lists"] for folder in source.folders)
    existing_tasks = sum(task["local_id"] in state["tasks"] for task in source.tasks)
    existing_steps = sum(step["local_id"] in state["steps"] for step in source.steps)
    print(
        f"Ripresa: {existing_lists}/{len(source.folders)} liste, "
        f"{existing_tasks}/{total_tasks} task e "
        f"{existing_steps}/{total_steps} passi già presenti nello stato.",
        flush=True,
    )

    print(f"[1/3] Liste da elaborare: {len(source.folders)}", flush=True)
    for index, folder in enumerate(source.folders, start=1):
        source_id = folder["local_id"]
        title = list_title(folder, source.groups)
        if source_id not in state["lists"]:
            print(
                f"[liste {index}/{len(source.folders)}] Creazione: {title!r}",
                flush=True,
            )
            created = api_call(
                lambda: service.tasklists().insert(body={"title": title}),
                request_delay,
            )
            state["lists"][source_id] = created["id"]
            save_state(state_path, state)
            counts["lists"] += 1
            print(f"[liste {index}/{len(source.folders)}] Creata.", flush=True)
        else:
            counts["skipped"] += 1
            print(
                f"[liste {index}/{len(source.folders)}] Già migrata: {title!r}",
                flush=True,
            )

    print(f"[2/3] Task da elaborare: {total_tasks}", flush=True)
    for index, task in enumerate(source.tasks, start=1):
        source_id = task["local_id"]
        title = task["subject"] or "(senza titolo)"
        if source_id in state["tasks"]:
            counts["skipped"] += 1
            if index == 1 or index % 25 == 0 or index == total_tasks:
                print(
                    f"[task {index}/{total_tasks}] Già migrato: {title!r}",
                    flush=True,
                )
            continue
        tasklist_id = state["lists"].get(task["task_folder_local_id"])
        if not tasklist_id:
            raise MigrationError(
                f"Task {source_id} fa riferimento a una lista non migrata"
            )
        print(
            f"[task {index}/{total_tasks}] Creazione: {title!r} "
            f"({task['status']})",
            flush=True,
        )
        created = api_call(
            lambda: service.tasks().insert(
                tasklist=tasklist_id,
                body=task_resource(task, entities_by_task.get(source_id, [])),
            ),
            request_delay,
        )
        state["tasks"][source_id] = {
            "id": created["id"],
            "tasklist_id": tasklist_id,
        }
        save_state(state_path, state)
        counts["tasks"] += 1
        print(f"[task {index}/{total_tasks}] Creato.", flush=True)

    print(f"[3/3] Passi/checklist da elaborare: {total_steps}", flush=True)
    for index, step in enumerate(source.steps, start=1):
        source_id = step["local_id"]
        title = step["subject"] or "(senza titolo)"
        if source_id in state["steps"]:
            counts["skipped"] += 1
            if index == 1 or index % 25 == 0 or index == total_steps:
                print(
                    f"[passi {index}/{total_steps}] Già migrato: {title!r}",
                    flush=True,
                )
            continue
        parent = state["tasks"].get(step["task_local_id"])
        if not parent:
            raise MigrationError(
                f"Passo {source_id} fa riferimento a un task non migrato"
            )
        print(
            f"[passi {index}/{total_steps}] Creazione: {title!r}",
            flush=True,
        )
        created = api_call(
            lambda: service.tasks().insert(
                tasklist=parent["tasklist_id"],
                parent=parent["id"],
                body=step_resource(step),
            ),
            request_delay,
        )
        state["steps"][source_id] = created["id"]
        save_state(state_path, state)
        counts["steps"] += 1
        print(f"[passi {index}/{total_steps}] Creato.", flush=True)
    return counts


def dry_run_summary(source: SourceData) -> dict[str, int]:
    return {
        "lists": len(source.folders),
        "tasks": len(source.tasks),
        "steps": len(source.steps),
        "completed_tasks": sum(task["status"] == "Completed" for task in source.tasks),
        "tasks_with_due_date": sum(bool(task["due_date"]) for task in source.tasks),
        "completed_steps": sum(bool(step["completed"]) for step in source.steps),
        "linked_entities": len(source.linked_entities),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Importa Microsoft To Do (todosqlite.db) in Google Tasks."
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=Path("todosqlite.db"),
        help="Percorso del database Microsoft To Do (default: todosqlite.db).",
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=Path("credentials.json"),
        help="JSON OAuth 2.0 client di tipo Desktop app.",
    )
    parser.add_argument(
        "--token",
        type=Path,
        default=Path("token.json"),
        help="Dove salvare il token utente.",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path("import-state.json"),
        help="Stato locale dell'importazione, usato per riprendere senza duplicare.",
    )
    parser.add_argument(
        "--request-delay",
        type=float,
        default=1.25,
        help="Pausa in secondi tra scritture Google (default: 1.25).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Esegue la scrittura su Google Tasks. Senza questo flag mostra solo il dry-run.",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Mostra il riepilogo senza scrivere (modalità predefinita).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        source = read_source(args.database)
        summary = dry_run_summary(source)
        print("Dati leggibili dal database:")
        for label, value in summary.items():
            print(f"  {label}: {value}")
        if not args.apply:
            print("\nDry-run completato: nessun dato è stato scritto.")
            print("Aggiungi --apply per eseguire l'importazione.")
            return 0

        state = load_state(args.state)
        service = google_service(args.credentials, args.token)
        if args.request_delay < 0:
            raise MigrationError("--request-delay non può essere negativo")
        counts = migrate(
            source,
            service,
            args.state,
            state,
            request_delay=args.request_delay,
        )
        print("\nImportazione completata:")
        for label, value in counts.items():
            print(f"  {label}: {value}")
        return 0
    except (MigrationError, sqlite3.DatabaseError, json.JSONDecodeError, OSError) as exc:
        print(f"Errore: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
