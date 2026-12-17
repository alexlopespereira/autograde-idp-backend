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
