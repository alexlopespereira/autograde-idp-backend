from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.airflow_lab import service


@pytest.mark.parametrize("enabled,code", [("0", 403), ("1", 503)])
def test_lab_without_secret_never_opens_storage(monkeypatch, enabled, code):
    monkeypatch.delenv("LAB_ID_SECRET", raising=False)
    monkeypatch.setenv("LAB_ENABLED", enabled)
    student = SimpleNamespace(turmas=[service.COURSE], email="pilot@example.invalid")
    request = SimpleNamespace(state=SimpleNamespace(user=student))
    body = SimpleNamespace(exercicio="7.1")
    with (
        patch.object(service, "datetime", wraps=datetime) as clock,
        patch.object(service, "db") as db,
    ):
        clock.now.return_value = service.START
        for operation in (
            lambda: service.submit(student, body, True),
            lambda: service.submit(student, body, False),
            lambda: service.status("7.1", request),
        ):
            with pytest.raises(HTTPException) as error:
                operation()
            assert error.value.status_code == code
        db.assert_not_called()


def test_log_availability_after_completion():
    import hashlib
    import os
    from datetime import timezone

    from app.airflow_lab import engine, worker

    job = {
        "id": "3" * 32,
        "exercise": "7.1",
        "student": "a" + "2" * 16,
        "name": "Ana",
        "full_name": "Ana Sá",
        "dag": "hello_a" + "2" * 16,
    }

    job["approved_code"] = engine.render("7.1", job["student"], job["id"])[1]
    job["code_sha256"] = hashlib.sha256(job["approved_code"].encode()).hexdigest()

    def save(**fields):
        job.update(fields)

    with (
        patch.object(worker, "END", datetime.max.replace(tzinfo=timezone.utc)),
        patch.dict(os.environ, {"LAB_AIRFLOW": "https://example.invalid"}),
        patch.object(worker, "github", return_value="fake") as publish,
        patch.object(worker, "upload") as upload,
        patch.object(worker, "airflow") as api,
    ):
        api.side_effect = [None, {"tags": [{"name": "rev:old"}]}]
        assert worker.advance(job, 0, save)[0] == "importando"
        publish.assert_called_once_with(
            job["dag"], job["approved_code"], exercise="7.1", full_name="Ana Sá"
        )
        upload.assert_called_once_with(
            job["dag"],
            engine.private_greeting(job["approved_code"], "Ana"),
            "exercicio-7.1-ANA-SA",
        )
        api.side_effect = [
            None,
            {
                "tags": [{"name": "rev:" + job["id"]}],
                "dag_display_name": "exercicio-7.1-ANA-SA",
                "has_import_errors": False,
            },
            {"state": "queued"},
        ]
        assert worker.advance(job, 0, save)[0] == "executando"
        assert api.call_args.args[1]["conf"] == {}
        with patch.object(worker, "grade") as grade:
            for missing in (None, {"content": []}, {"content": [{"event": "Outro"}]}):
                api.side_effect = [{"state": "success"}, missing]
                assert worker.advance(job, 0, save)[0] == "executando"
            grade.assert_not_called()
            api.side_effect = [
                {"state": "success"},
                {"content": [{"event": "Olá! Meu nome é Ana."}]},
            ]
            assert worker.advance(job, 0, save)[0] == "sucesso"
            grade.assert_called_once()
            assert job["score"] == 100
            for n in range(6):
                api.side_effect = [{"state": "success"}, {"content": []}]
                status = worker.advance(job, 1, save)[0]
                assert status == ("executando" if n < 5 else "falha")
            grade.assert_called_once()
            assert job["log_checks"] == {"0": 3, "1": 5}


def test_greeting_uses_the_checked_literal_without_configuration():
    from app.airflow_lab import engine

    source = engine.HELLO.replace("é Aluno.", "é Alex.")
    assert engine.validate_submission("7.1", source, full_name="Aluno Teste") == (
        [],
        "Alex",
    )
    public = engine.render("7.1", "a" + "1" * 16, "0" * 32, source)[1]
    private = engine.private_greeting(public, "Alex")
    assert "Alex" not in public and 'print("Olá! Meu nome é Alex.")' in private
    assert "dag_run.conf" not in private and "def apresentar():" in private
    with pytest.raises(ValueError):
        engine.validate("7.1", source.replace("Alex.", "Ana Silva."))
    with pytest.raises(ValueError):
        engine.private_greeting(public, "invalid!")


@pytest.mark.parametrize(
    "exercise,prefix", [("7.1", "hello"), ("7.2", "btc"), ("7.3", "fda")]
)
def test_github_uses_roster_filename_for_both_publishers(exercise, prefix, monkeypatch):
    import base64
    from datetime import timezone
    from unittest.mock import Mock

    from app.airflow_lab import worker

    dag = prefix + "_a" + "e" * 16
    code = f"DAG_ID = {dag!r}\n"
    name = "  Ana  Sá-Lima  "
    path = f"dags/exercicio-{exercise}_ANA_SA_LIMA.py"
    monkeypatch.setattr(worker, "END", datetime.max.replace(tzinfo=timezone.utc))
    monkeypatch.setenv("LAB_PUBLISHER", "deploy-key")
    with patch.object(worker, "_publish_with_deploy_key") as publish:
        worker.github(dag, code, exercise=exercise, full_name=name)
        publish.assert_called_once_with(dag, code, path)

    monkeypatch.setenv("LAB_PUBLISHER", "app")
    for var in ("LAB_APP_ID", "LAB_APP_KEY", "LAB_INSTALLATION"):
        monkeypatch.setenv(var, "1")
    api = Mock()
    api.post.return_value.json.return_value = {"token": "test"}
    api.put.return_value.json.return_value = {"commit": {"sha": "snapshot"}}
    saved = Mock(status_code=200)
    saved.json.return_value = {
        "sha": "file",
        "content": base64.b64encode(code.encode()),
    }
    api.get.side_effect = [Mock(status_code=404), saved, saved]
    with (
        patch.object(worker, "requests", api),
        patch.object(worker.jwt, "encode", return_value="test"),
    ):
        url = worker.github(dag, code, exercise=exercise, full_name=name)
        assert url == f"https://github.com/{worker.REPO}/blob/snapshot/{path}"
        assert api.put.call_args.args[0].endswith("/contents/" + path)
        with pytest.raises(worker.PublicationConflict):
            worker.github(
                prefix + "_a" + "f" * 16,
                code,
                exercise=exercise,
                full_name="Ana Sa Lima",
            )
        api.put.assert_called_once()
