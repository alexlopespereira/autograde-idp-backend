from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from airflow.sdk import task

    from .transform import apply_plan

    REQUEST = ("", 5)
    TRANSFORM = ()
    SOURCE = str()
    DAG_ID = str()

# Only the publisher fills in the DAG header. No student expressions run here.
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlencode

ENDPOINTS = {
    "coingecko": (
        "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart",
        {"vs_currency": "usd", "days": "8", "precision": "6"},
    ),
    "openfda": (
        "https://api.fda.gov/drug/event.json",
        {"search": "receivedate:[20250106 TO 20250112]", "count": "receivedate"},
    ),
}


def api_url(source):
    if source not in ENDPOINTS:
        raise ValueError("Fonte desconhecida")
    endpoint, params = ENDPOINTS[source]
    return endpoint + "?" + urlencode(params, safe=":")


def collect(source, get, request_url=None):
    url = api_url(source)
    if request_url is not None and request_url != url:
        raise ValueError("Requisição fora do contrato da atividade.")
    import time

    attempts = 3 if source == "coingecko" else 7
    for attempt in range(attempts):
        try:
            response = get(request_url or url)
            if response.status_code == 200:
                return response.json()
            if response.status_code not in {408, 429, 500, 502, 503, 504}:
                raise ValueError(f"HTTP {response.status_code}")
        except (OSError, TimeoutError):
            pass
        if attempt + 1 < attempts:
            time.sleep(12 if source == "coingecko" else 2)
    raise RuntimeError("Limite de tentativas atingido")


def normalize(source, payload, end):
    rows = {}
    if source == "coingecko":
        for stamp, price in payload["prices"]:
            day = datetime.fromtimestamp(stamp / 1000, timezone.utc).date()
            if not end - timedelta(days=7) <= day < end:
                continue
            amount = Decimal(str(price))
            if not amount.is_finite() or amount <= 0:
                raise ValueError("Preço inválido")
            if day not in rows or rows[day][0] < stamp:
                rows[day] = (
                    stamp,
                    str(amount.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
                )
        field = "preco_usd"
    else:
        end = date(2025, 1, 13)
        for item in payload["results"]:
            day = datetime.strptime(item["time"], "%Y%m%d").date()
            if day in rows or type(item["count"]) is not int or item["count"] < 0:
                raise ValueError("Contagem inválida")
            rows[day] = 0, item["count"]
        field = "quantidade"
    if set(rows) != {end - timedelta(days=i) for i in range(1, 8)}:
        raise ValueError("Série incompleta")
    return [{"dia": day.isoformat(), field: rows[day][1]} for day in sorted(rows)]


def destination(client, dag_id, source):
    """Resolve a private preprovisioned table by its opaque DAG label."""
    import re

    prefixes = {"coingecko": "exercicio-7_2_", "openfda": "exercicio-7_3_"}
    dataset = "idp-airflow-lab-2026.aula07"
    matches = [
        item.table_id
        for item in client.list_tables(dataset, timeout=12)
        if (item.labels or {}).get("aula07_dag") == dag_id
    ]
    if len(matches) != 1 or not re.fullmatch(
        prefixes[source] + r"[A-Z0-9_]+", matches[0]
    ):
        raise ValueError("Tabela da atividade ausente ou ambígua. Avise o professor.")
    return dataset + "." + matches[0]


def load_rows(client, rows, dag_id, source, job_id, config):
    """Keep errors containing private table names out of shared task logs."""
    table = destination(client, dag_id, source)
    try:
        job = client.load_table_from_json(rows, table, job_id=job_id, job_config=config)
        job.result(timeout=45)
        count = job.output_rows
    except Exception:  # noqa: BLE001 - redact all BigQuery error messages
        # The teacher can inspect the original error privately using this opaque job ID.
        raise RuntimeError(
            f"Falha no BigQuery. Informe o job {job_id} ao professor."
        ) from None
    if count != 7:
        raise ValueError("Carga incompleta")


# DAG_FACTORY
def pipeline():
    from airflow.sdk import get_current_context

    options = dict(retries=0, execution_timeout=timedelta(seconds=60), pool="turma")

    @task(**{**options, "pool": "cotacoes" if SOURCE == "coingecko" else "turma"})
    def extrair():
        import requests
        from requests.adapters import HTTPAdapter

        with requests.Session() as session:
            session.trust_env = False
            session.mount("https://", HTTPAdapter(max_retries=0))

            def get(url):
                return session.get(url, allow_redirects=False, timeout=REQUEST[1])

            if SOURCE != "coingecko":
                return collect(SOURCE, get, REQUEST[0])
            from google.api_core.exceptions import NotFound, PreconditionFailed
            from google.cloud import storage

            day = (
                get_current_context()["dag_run"]
                .start_date.astimezone(timezone.utc)
                .date()
            )
            # This pool has a single slot. Reuse the validated UTC window across students.
            import os

            bucket = storage.Client(project="idp-airflow-lab-2026").bucket(
                os.environ["LAB_BUCKET"]
            )
            blob = bucket.blob(f"data/aula07/btc-{day}.json")
            try:
                return json.loads(blob.download_as_bytes(timeout=8))
            except NotFound:
                payload = collect(SOURCE, get, REQUEST[0])
                normalize(SOURCE, payload, day)
                try:
                    blob.upload_from_string(
                        json.dumps(payload), if_generation_match=0, timeout=8
                    )
                except PreconditionFailed:
                    return json.loads(blob.download_as_bytes(timeout=8))
                return payload

    @task(**options)
    def transformar(payload):
        end = (
            get_current_context()["dag_run"].start_date.astimezone(timezone.utc).date()
        )
        expected = normalize(SOURCE, payload, end)
        return apply_plan(TRANSFORM, SOURCE, payload, end, expected)

    @task(**options)
    def publicar(rows):
        from google.cloud import bigquery

        client = bigquery.Client(project="idp-airflow-lab-2026", location="us-central1")
        name, kind = (
            ("preco_usd", "NUMERIC")
            if SOURCE == "coingecko"
            else ("quantidade", "INTEGER")
        )
        config = bigquery.LoadJobConfig(
            schema=[
                bigquery.SchemaField("dia", "DATE", mode="REQUIRED"),
                bigquery.SchemaField(name, kind, mode="REQUIRED"),
            ],
            create_disposition="CREATE_NEVER",
            write_disposition="WRITE_TRUNCATE",
        )
        run_id = get_current_context()["dag_run"].run_id
        job_id = "aula07_" + hashlib.sha256((DAG_ID + run_id).encode()).hexdigest()
        load_rows(client, rows, DAG_ID, SOURCE, job_id, config)
        print("Carga concluída com sete dias")

    publicar(transformar(extrair()))


if "DAG_ID" in globals():
    pipeline()
