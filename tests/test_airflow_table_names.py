from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.airflow_lab import engine, runtime


def test_public_dag_resolves_private_table_by_label():
    dag, code = engine.render("7.2", "a" + "0" * 16, "9" * 32)
    name = engine.table_id("7.2", "  Júlia D’Ávila  dos Santos ")
    assert name == "exercicio-7_2_JULIA_D_AVILA_DOS_SANTOS"
    assert engine.display_name(name) == "exercicio-7.2_JULIA_D_AVILA_DOS_SANTOS"
    assert name not in code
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
