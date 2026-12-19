from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.airflow_lab import engine, runtime


def test_public_dag_resolves_private_table_by_label():
    from app.airflow_lab import grammar

    raw = engine.HELLO.replace("ALUNO-TESTE", "JULIA-D-AVILA-DOS-SANTOS")
    engine.validate("7.1", raw, "Julia", full_name="Júlia D’Ávila dos Santos")
    _, code = engine.render("7.1", "a" + "0" * 16, "9" * 32, raw)
    assert "JULIA-D-AVILA-DOS-SANTOS" not in code
    assert "JULIA_D_AVILA_DOS_SANTOS" not in code
    with pytest.raises(ValueError):
        grammar.parse_submission(raw, "7.1", "exercicio-7.1-OUTRA")
    dag = engine.PREFIX["7.2"] + "_a" + "0" * 16
    name = engine.table_id("7.2", "  Júlia D’Ávila  dos Santos ")
    assert name == "exercicio-7_2_JULIA_D_AVILA_DOS_SANTOS"
    assert engine.display_name(name) == "exercicio-7.2-JULIA-D-AVILA-DOS-SANTOS"
    assert name not in dag
    client = Mock()
    target = SimpleNamespace(table_id=name, labels={"aula07_dag": dag})
    other = SimpleNamespace(table_id="exercicio-7_2_OUTRA", labels={"aula07_dag": "btc_other"})
    client.list_tables.return_value = [other, target]
    assert runtime.destination(client, dag, "coingecko") == "idp-airflow-lab-2026.aula07." + name
    for invalid in [
        [other],
        [target, target],
        [SimpleNamespace(table_id="exercicio-7_3_X", labels=target.labels)],
    ]:
        client.list_tables.return_value = invalid
        with pytest.raises(ValueError):
            runtime.destination(client, dag, "coingecko")


def test_log_only_has_no_table_and_empty_names_are_rejected():
    assert engine.table_id("7.3", "Ana Sá") == "exercicio-7_3_ANA_SA"
    with pytest.raises(ValueError):
        engine.table_id("7.1", "Aluno Teste")
    with pytest.raises(ValueError):
        engine.table_id("7.2", "  ")


def test_shared_load_error_hides_the_private_table():
    import traceback

    name = engine.table_id("7.3", "Nome Privado")
    client = Mock()
    client.list_tables.return_value = [
        SimpleNamespace(table_id=name, labels={"aula07_dag": "fda_demo"})
    ]
    client.load_table_from_json.return_value.result.side_effect = RuntimeError(name)
    with pytest.raises(RuntimeError, match="aula07_example") as info:
        runtime.load_rows(client, [], "fda_demo", "openfda", "aula07_example", {})
    assert name not in "".join(traceback.format_exception(info.value))
    client.load_table_from_json.assert_called_once()


@pytest.mark.parametrize(
    "exercise,metric,prefix", [("7.2", "preco_usd", "7_2"), ("7.3", "quantidade", "7_3")]
)
def test_private_receipt_prepares_only_the_verified_student_query(exercise, metric, prefix):
    from urllib.parse import parse_qs, urlsplit

    from app.airflow_lab.worker import success_message

    message = success_message(
        {
            "exercise": exercise,
            "full_name": "Júlia D’Ávila",
            "email": "private@example.invalid",
            "name": "Spoofed",
        }
    )
    links = dict(line.split(": ", 1) for line in message.splitlines() if ": " in line)
    table = f"exercicio-{prefix}_JULIA_D_AVILA"
    assert links["Nome da tabela"] == f"exercicio-{exercise}-JULIA-D-AVILA"
    assert links["Tabela"] == f"idp-airflow-lab-2026.aula07.{table}"

    def destination(label):
        chooser = urlsplit(links[label])
        assert (chooser.scheme, chooser.netloc, chooser.path) == (
            "https",
            "accounts.google.com",
            "/AccountChooser",
        )
        assert not chooser.fragment
        params = parse_qs(chooser.query, strict_parsing=True)
        assert set(params) == {"continue"}
        (target,) = params["continue"]
        return urlsplit(target)

    bq = destination("BigQuery")
    assert (bq.scheme, bq.netloc, bq.path) == ("https", "console.cloud.google.com", "/bigquery")
    assert parse_qs(bq.query) == {
        "project": ["idp-airflow-lab-2026"],
        "p": ["idp-airflow-lab-2026"],
        "d": ["aula07"],
        "t": [table],
        "page": ["table"],
    }
    report = destination("Data Studio")
    assert (report.scheme, report.netloc, report.path) == (
        "https",
        "datastudio.google.com",
        "/reporting/create",
    )
    assert not report.fragment and "%60" in report.query and "%20" in report.query
    assert parse_qs(report.query) == {
        "c.mode": ["edit"],
        "ds.connector": ["bigQuery"],
        "ds.type": ["CUSTOM_QUERY"],
        "ds.billingProjectId": ["idp-airflow-lab-2026"],
        "ds.sql": [f"SELECT dia, {metric} FROM `idp-airflow-lab-2026.aula07.{table}` ORDER BY dia"],
    }
    assert "janela privativa" in message and "Gmail" in message
    assert "private" not in message and "Spoofed" not in message


def test_log_only_receipt_has_no_report():
    from app.airflow_lab.worker import success_message

    assert success_message({"exercise": "7.1"}) == "Execução e resultado verificados."


def test_only_validated_api_requests_reach_the_runner():
    import ast

    from app.airflow_lab import grammar

    endpoint = runtime.api_url("openfda")
    call = ast.parse(f"requests.get({endpoint!r}, timeout=3)", mode="eval").body
    assert grammar.request_plan(call, {}, "openfda") == (endpoint, 3)
    for invalid in [
        endpoint + "&count=receivedate",
        endpoint.replace("api.fda.gov", "example.invalid"),
        endpoint.replace("20250112", "20250113"),
    ]:
        call.args[0] = ast.Constant(value=invalid)
        with pytest.raises(ValueError):
            grammar.request_plan(call, {}, "openfda")


def test_imports_are_discarded_but_imported_calls_are_rejected():
    raw = "from other_module import something\n" + engine.HELLO
    raw = raw.replace("        print", "        import no_such_package\n        print")
    engine.validate("7.1", raw, "Ana", full_name="Aluno Teste")
    with pytest.raises(ValueError):
        engine.validate("7.1", raw + "something()\n", "Ana", full_name="Aluno Teste")


@pytest.mark.parametrize("exercise", ["7.1", "7.2", "7.3"])
@pytest.mark.parametrize(
    "state", ["aguardando", "publicada", "importando", "executando", "sucesso"]
)
def test_navigation_in_private_receipts(monkeypatch, exercise, state):
    from urllib.parse import parse_qs, urlsplit

    from app.airflow_lab import service, worker

    base = "https://example.composer.googleusercontent.com"
    monkeypatch.setenv("LAB_AIRFLOW", base + "/")
    job = {
        "exercise": exercise,
        "full_name": "Ana Sá",
        "dag": "internal",
        "state": state,
        "email": "private@example.invalid",
        "message": "Aguardando importação da versão publicada.",
    }
    if state == "sucesso":
        job["message"] = worker.success_message(job)
        job.update(run_url=base + "/runs/abc", logs_url=base + "/runs/abc/logs")
    elif state == "aguardando":
        del job["message"]
    before = job.copy()
    data = service.status_payload(job, {"abc": {"slots": 1}})
    msg = data["message"]
    assert job == before and data["used"] == 1
    assert msg.startswith(before.get("message", "Entrega recebida."))
    assert msg.count("Airflow (Composer): " + base + "/dags") == 1
    assert "private@example.invalid" not in str(data)
    if state == "importando":
        assert "run_url" not in data and "logs_url" not in data
    if state == "sucesso":
        assert data["run_url"] == job["run_url"] and data["logs_url"] == job["logs_url"]
    if exercise == "7.1":
        assert "bigquery" not in msg.lower() and "Data Studio" not in msg
    else:
        assert msg.count("BigQuery: ") == 1
        assert ("Data Studio:" in msg) == (state == "sucesso")
        link = next(
            line.split(": ", 1)[1] for line in msg.splitlines() if line.startswith("BigQuery: ")
        )
        target = urlsplit(parse_qs(urlsplit(link).query)["continue"][0])
        assert target.hostname == "console.cloud.google.com"
        assert parse_qs(target.query)["t"] == [f"exercicio-7_{exercise[-1]}_ANA_SA"]


def test_abbreviated_roster_names_and_grading_status():
    from app.airflow_lab import service

    full = "Júlia Maria dos Santos"
    for suffix in ["Júlia_Santos", "julia-m-santos", "JULIA", "J Santos"]:
        engine.validate("7.1", engine.HELLO.replace("ALUNO-TESTE", suffix), full_name=full)
    for suffix in ["Maria-Julia", "J-M", "MEU-NOME", "Outra", "Julia@example.org"]:
        with pytest.raises(ValueError):
            engine.validate("7.1", engine.HELLO.replace("ALUNO-TESTE", suffix), full_name=full)

    job = {"exercise": "7.1", "state": "executando", "dag": "private", "full_name": full}
    pending = service.status_payload(job, {})
    assert pending["dag"] == "exercicio-7.1-JULIA-MARIA-DOS-SANTOS"
    assert "autograde status 7.1" in pending["message"] and "score" not in pending
    job.update(state="sucesso", score=100)
    done = service.status_payload(job, {})
    assert "autograde notas" in done["message"] and done["score"] == 100
