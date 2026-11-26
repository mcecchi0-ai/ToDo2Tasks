import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httplib2
from googleapiclient.errors import HttpError

from migrate_todo import (
    SourceData,
    api_call,
    append_metadata,
    google_due,
    list_title,
    migrate,
    step_resource,
    task_resource,
)


def row(values: dict):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    columns = ", ".join(f'"{key}"' for key in values)
    placeholders = ", ".join("?" for _ in values)
    connection.execute(f"CREATE TABLE data ({columns})")
    connection.execute(f"INSERT INTO data VALUES ({placeholders})", tuple(values.values()))
    return connection.execute("SELECT * FROM data").fetchone()


class FakeRequest:
    def __init__(self, result):
        self.result = result

    def execute(self):
        return self.result


class FakeTasksService:
    def __init__(self):
        self.inserted = []

    def tasklists(self):
        return self

    def tasks(self):
        return self

    def insert(self, **kwargs):
        self.inserted.append(kwargs)
        resource = kwargs["body"]
        return FakeRequest(
            {"id": f"google-{len(self.inserted)}", "title": resource.get("title")}
        )


class MigrationMappingTests(unittest.TestCase):
    def test_due_date_is_converted_to_rfc3339(self):
        self.assertEqual(google_due("2026-11-26"), "2026-11-26T00:00:00.000Z")
        self.assertEqual(google_due("2026-11-26T22:15:00Z"), "2026-11-26T00:00:00.000Z")

    def test_task_preserves_state_deadline_and_unsupported_fields(self):
        task = row(
            {
                "subject": "Pagamento",
                "status": "Completed",
                "due_date": "2026-11-26",
                "completed_datetime": "2026-11-20",
                "body_content": "Nota",
                "local_id": "task-1",
                "importance": 1,
                "is_reminder_on": 1,
                "reminder_datetime": "2026-11-25T09:00:00Z",
                "recurrence_type": "Yearly",
                "recurrence_interval": 1,
                "recurrence_interval_type": "Year",
                "recurrence_days_of_week": "",
            }
        )

        result = task_resource(task, [])

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["due"], "2026-11-26T00:00:00.000Z")
        self.assertEqual(result["completed"], "2026-11-20T00:00:00.000Z")
        self.assertIn("Original importance: high", result["notes"])
        self.assertIn("Original reminder: 2026-11-25T09:00:00Z", result["notes"])
        self.assertIn('"type": "Yearly"', result["notes"])

    def test_step_is_a_google_child_task(self):
        step = row(
            {
                "subject": "Documento",
                "completed": 1,
                "local_id": "step-1",
            }
        )
        result = step_resource(step)
        self.assertEqual(result["status"], "completed")
        self.assertIn("Source step ID: step-1", result["notes"])

    def test_list_title_preserves_group_name(self):
        folder = row(
            {"name": "Ricette", "group_local_id": "group-1"}
        )
        group = row({"local_id": "group-1", "name": "Alimentazione"})
        self.assertEqual(
            list_title(folder, {"group-1": group}),
            "[Alimentazione] Ricette",
        )

    def test_empty_metadata_is_not_added(self):
        self.assertEqual(append_metadata("testo", []), "testo")

    def test_migration_creates_list_parent_task_and_child_step(self):
        folder = row(
            {"local_id": "list-1", "name": "Lavoro", "group_local_id": None}
        )
        task = row(
            {
                "local_id": "task-1",
                "task_folder_local_id": "list-1",
                "subject": "Consegna",
                "status": "NotStarted",
                "due_date": None,
                "completed_datetime": None,
                "body_content": None,
                "importance": 0,
                "is_reminder_on": 0,
                "reminder_datetime": None,
                "recurrence_type": None,
                "recurrence_interval": 1,
                "recurrence_interval_type": None,
                "recurrence_days_of_week": None,
            }
        )
        step = row(
            {
                "local_id": "step-1",
                "task_local_id": "task-1",
                "subject": "Preparare file",
                "completed": 0,
            }
        )
        source = SourceData([folder], {}, [task], [step], [])
        service = FakeTasksService()
        state = {"schema_version": 1, "lists": {}, "tasks": {}, "steps": {}}

        with tempfile.TemporaryDirectory() as directory:
            counts = migrate(
                source, service, Path(directory) / "state.json", state
            )

        self.assertEqual(counts, {"lists": 1, "tasks": 1, "steps": 1, "skipped": 0})
        self.assertEqual(service.inserted[2]["parent"], "google-2")
        self.assertEqual(service.inserted[2]["tasklist"], "google-1")

    def test_quota_exceeded_403_is_retried_after_wait(self):
        response = httplib2.Response({"status": "403"})
        quota_error = HttpError(
            response,
            b'{"error":{"errors":[{"reason":"quotaExceeded"}],'
            b'"message":"Quota Exceeded"}}',
        )
        attempts = 0

        def operation():
            nonlocal attempts
            attempts += 1
            request = FakeRequest({"id": "ok"})
            if attempts == 1:
                request.execute = lambda: (_ for _ in ()).throw(quota_error)
            return request

        with patch("migrate_todo.time.sleep") as sleep:
            self.assertEqual(api_call(operation), {"id": "ok"})

        self.assertEqual(attempts, 2)
        self.assertGreaterEqual(sleep.call_args.args[0], 60)


if __name__ == "__main__":
    unittest.main()
