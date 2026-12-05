import json
from unittest.mock import Mock

from fastapi.testclient import TestClient

from app import auth, quiz_grades
from app.main import app
from app.roster import RosterEntry


def test_quiz_grades_authentication_selection_and_partial_failure(monkeypatch):
    student = RosterEntry("student@example.org;alias@example.org", "", "TD-2026-03;IA-2026-01", "")
    monkeypatch.setattr(auth, "get_roster", lambda: {"alias@example.org": student})
    monkeypatch.setattr(
        auth, "verify_google_id_token", lambda _: auth.GoogleUser("alias@example.org", "", ""),
    )
    monkeypatch.setenv("QUIZ_GRADES_SHEET_ID", "private-sheet")
    monkeypatch.setattr(quiz_grades.google.auth, "default", lambda **_: (None, None))
    sheets = Mock()
    sheets.get.return_value.execute.return_value = {
        "sheets": [{"properties": {"title": turma}} for turma in student.turmas],
    }
    results = {
        "quizzes": [{"titulo": "Aula 1", "pontos": 0, "maximo": 5, "estado": "corrigido"}],
        "bonus": 0, "bonus_provisorio": False,
    }

    def fake_values(**kwargs):
        if kwargs["range"] == "'TD-2026-03'!A:D":
            raise OSError("Sheets service interrupted")
        return Mock(execute=lambda: {"values": [
            [quiz_grades.VERSAO, "ia", "IA-2026-01", "2026-12-05T10:00:00Z"],
            ["other@example.org", json.dumps({**results, "bonus": 0.5})],
            ["student@example.org", json.dumps(results)],
        ]})

    sheets.values.return_value.get.side_effect = fake_values
    monkeypatch.setattr(quiz_grades, "build", lambda *_, **__: Mock(spreadsheets=lambda: sheets))
    client = TestClient(app)
    route = "/me/quiz-grades"
    headers = {"Authorization": "Bearer synthetic-token"}

    assert client.get(route).status_code == 401
    response = client.get(route, headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    ia, td = response.json()["turmas"]
    assert (ia["disciplina"], ia["estado"], ia["boletim"]) == ("ia", "publicado", results)
    assert (td["disciplina"], td["estado"], td["boletim"]) == ("td", "indisponivel", None)
    assert "other@example.org" not in response.text
    assert client.get(route + "?disciplina=IA", headers=headers).json() == {"turmas": [ia]}
    assert client.get(route + "?disciplina=xx", headers=headers).status_code == 400

    monkeypatch.setattr(auth, "get_roster", lambda: {
        "alias@example.org": RosterEntry("alias@example.org", "", "IA-2026-01", ""),
    })
    assert client.get(route + "?disciplina=td", headers=headers).json() == {"turmas": []}
    assert client.get(route, headers=headers).json()["turmas"][0]["estado"] == "sem_boletim"
