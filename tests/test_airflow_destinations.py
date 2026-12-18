import hashlib
import os
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from google.cloud import bigquery

from app.airflow_lab import worker


class OnDemandTables(unittest.TestCase):
    def make_job(self, exercise):
        student = "a" + "1" * 16
        return {
            "id": "2" * 32,
            "exercise": exercise,
            "student": student,
            "dag": worker.PREFIX[exercise] + "_" + student,
            "full_name": "Ana Sá",
            "code_url": "already-published",
            "approved_code": "verified",
            "code_sha256": hashlib.sha256(b"verified").hexdigest(),
        }

    def test_only_after_import_and_before_trigger(self):
        for ex, field, kind in (("7.2", "preco_usd", "NUMERIC"), ("7.3", "quantidade", "INTEGER")):
            with self.subTest(exercise=ex):
                self.check_destination(ex, field, kind)

    def check_destination(self, ex, field, kind):
        job = self.make_job(ex)
        meta = {
            "tags": [{"name": "rev:" + job["id"]}],
            "dag_display_name": worker.dag_name(ex, job["full_name"]),
            "has_import_errors": False,
        }
        events = []
        stored = {}

        def create(table, *, exists_ok, timeout):
            self.assertTrue(exists_ok)
            self.assertEqual(table.project, worker.PROJECT)
            self.assertEqual(table.dataset_id, "aula07")
            self.assertEqual(table.table_id, worker.table_id(ex, "Ana Sá"))
            self.assertEqual(table.labels["aula07_dag"], job["dag"])
            self.assertEqual(table.friendly_name, meta["dag_display_name"])
            self.assertEqual(
                [(f.name, f.field_type, f.mode) for f in table.schema],
                [("dia", "DATE", "REQUIRED"), (field, kind, "REQUIRED")],
            )
            events.append("table")
            return stored.setdefault(
                table.table_id,
                bigquery.Table.from_api_repr({**table.to_api_repr(), "type": "TABLE"}),
            )

        def air(path, data=None, **kw):
            if data is not None:
                events.append("trigger")
                return {"state": "queued"}
            return None if "/dagRuns/" in path else meta

        with (
            patch.dict(
                os.environ, LAB_AIRFLOW="https://example.invalid", LAB_SYNC_GRACE_SECONDS="0"
            ),
            patch.object(worker, "END", datetime.max.replace(tzinfo=UTC)),
            patch.object(worker, "airflow", side_effect=air),
            patch.object(worker, "upload"),
            patch.object(worker.bigquery, "Client") as client,
        ):
            client.return_value.create_table.side_effect = create
            meta["has_import_errors"] = True
            self.assertEqual(worker.advance(job, 0, job.update)[0], "importando")
            client.assert_not_called()
            meta["has_import_errors"] = False
            for index in (0, 1):
                self.assertEqual(worker.advance(job, index, job.update)[0], "executando")
            self.assertEqual(events, ["table", "trigger", "table", "trigger"])
            self.assertEqual(len(stored), 1)
            target = next(iter(stored.values()))
            target.labels = {"aula07_dag": "another", "lab": "td202603"}
            self.assertEqual(worker.advance(job, 2, job.update)[0], "falha")
            target.labels = {"aula07_dag": job["dag"], "lab": "td202603"}
            target.schema = [bigquery.SchemaField("dia", "DATE")]
            self.assertEqual(worker.advance(job, 3, job.update)[0], "falha")
            self.assertEqual(events.count("trigger"), 2)

    def test_no_table_for_greeting(self):
        with patch.object(worker.bigquery, "Client") as client:
            worker.ensure_destination(self.make_job("7.1"))
            client.assert_not_called()
