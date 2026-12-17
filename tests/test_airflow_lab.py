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
