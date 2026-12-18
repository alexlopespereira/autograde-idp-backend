"""Private Cloud Run worker. Only the task queue's OIDC identity may invoke it."""

import asyncio
import base64
import hashlib
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import quote, urlencode

import google.auth
import jwt
import requests
from fastapi import FastAPI, HTTPException
from google.api_core.exceptions import BadRequest, Forbidden, NotFound
from google.auth.transport.requests import AuthorizedSession
from google.cloud import bigquery, firestore, storage

from .engine import END, PREFIX, dag_name, private_greeting, table_id
from .service import COURSE, DATASET, PROJECT, REGION, bigquery_link, choose_account, db

app = FastAPI()
REPO = "alexlopespereira/airflow-lab-idp"
API = "https://api.github.com"
METRICS = {"7.2": "preco_usd", "7.3": "quantidade"}
FINAL = {"sucesso", "falha", "expirada"}


HOST_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


class PublicationConflict(ValueError):
    """Another enrollment already owns the normalized public filename."""


def publication_path(dag, exercise, full_name):
    """Use only the validated roster name, never the submitted filename or alias."""
    display = dag_name(exercise, full_name)
    if not re.fullmatch(PREFIX[exercise] + r"_a[a-f0-9]{16}", dag):
        raise ValueError("Invalid lab DAG ID")
    stem = display.removeprefix("exercicio-").replace("-", "_")
    return f"dags/exercicio-{stem}.py"


def _check_owner(previous, dag):
    # The trusted renderer emits this literal in the module header.
    if f"DAG_ID = {dag!r}".encode() not in previous.splitlines():
        raise PublicationConflict("Public filename already in use")


def _publish_with_deploy_key(dag, code, path):
    import subprocess
    import tempfile
    from pathlib import Path

    # Use an object database without a working tree. Never execute repository files.
    with tempfile.TemporaryDirectory(prefix="lab-publish-") as directory:
        root = Path(directory)
        key = root / "identity"
        key.write_bytes(Path("/secrets/github/id_ed25519").read_bytes())
        key.chmod(0o600)
        (root / "hosts").write_text("[ssh.github.com]:443 " + HOST_KEY + "\n")
        identity = "airflow-lab-idp@users.noreply.github.com"
        env = {
            "HOME": directory,
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "ssh",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Airflow Lab",
            "GIT_COMMITTER_NAME": "Airflow Lab",
            "GIT_AUTHOR_EMAIL": identity,
            "GIT_COMMITTER_EMAIL": identity,
            "GIT_SSH_COMMAND": (
                "ssh -F /dev/null -o IdentitiesOnly=yes -o BatchMode=yes "
                "-o ConnectTimeout=10 -o StrictHostKeyChecking=yes "
                f"-o UserKnownHostsFile={root}/hosts -i {key}"
            ),
        }

        def git(*args, data=None):
            return subprocess.run(
                ["git", *args],
                input=data,
                env=env,
                cwd=root,
                timeout=35,
                capture_output=True,
                check=True,
            ).stdout

        remote = f"ssh://git@ssh.github.com:443/{REPO}.git"
        git("init", "--quiet", "--bare", "--initial-branch=main")
        git("fetch", "--depth=1", "--no-tags", remote, "refs/heads/main")
        head = git("rev-parse", "FETCH_HEAD").decode().strip()
        if git("ls-tree", head, "--", path):
            _check_owner(git("show", head + ":" + path), dag)
        git("read-tree", head)
        blob = git("hash-object", "-w", "--stdin", data=code.encode()).decode().strip()
        git("update-index", "--add", "--cacheinfo", "100644", blob, path)
        tree = git("write-tree").decode().strip()
        if tree != git("rev-parse", head + "^{tree}").decode().strip():
            head = (
                git("commit-tree", tree, "-p", head, "-m", "Publish " + dag)
                .decode()
                .strip()
            )
            git("push", remote, head + ":refs/heads/main")
        if git("show", head + ":" + path) != code.encode():
            raise ValueError("Published bytes mismatch")
        return f"https://github.com/{REPO}/blob/{head}/{path}"


def github(dag, code, *, exercise, full_name):
    path = publication_path(dag, exercise, full_name)
    if datetime.now(UTC) >= END:
        raise ValueError("Publication window closed")
    if os.environ.get("LAB_PUBLISHER") == "deploy-key":
        return _publish_with_deploy_key(dag, code, path)
    now = int(time.time())
    token = jwt.encode(
        {"iat": now - 60, "exp": now + 480, "iss": os.environ["LAB_APP_ID"]},
        os.environ["LAB_APP_KEY"],
        algorithm="RS256",
    )
    auth = requests.post(
        API
        + "/app/installations/"
        + str(int(os.environ["LAB_INSTALLATION"]))
        + "/access_tokens",
        headers={"Authorization": "Bearer " + token},
        json={
            "repositories": ["airflow-lab-idp"],
            "permissions": {"contents": "write"},
        },
        timeout=10,
    )
    auth.raise_for_status()
    headers = {"Authorization": "Bearer " + auth.json()["token"]}
    url = API + "/repos/" + REPO + "/contents/" + path
    existing = requests.get(url, headers=headers, params={"ref": "main"}, timeout=10)
    payload = {
        "branch": "main",
        "message": "Publish " + dag,
        "content": base64.b64encode(code.encode()).decode(),
    }
    if existing.status_code != 404:
        existing.raise_for_status()
        payload["sha"] = existing.json()["sha"]
        previous = base64.b64decode(existing.json()["content"])
        _check_owner(previous, dag)
        if previous == code.encode():
            head = requests.get(
                API + "/repos/" + REPO + "/commits/main", headers=headers, timeout=10
            )
            head.raise_for_status()
            commit = head.json()["sha"]
        else:
            commit = None
    else:
        commit = None
    if not commit:
        saved = requests.put(url, headers=headers, json=payload, timeout=15)
        saved.raise_for_status()
        commit = saved.json()["commit"]["sha"]
    check = requests.get(url, headers=headers, params={"ref": commit}, timeout=10)
    check.raise_for_status()
    if base64.b64decode(check.json()["content"]) != code.encode():
        raise RuntimeError("Commit mismatch")
    return "https://github.com/" + REPO + "/blob/" + commit + "/" + path


def upload(dag, code, display):
    bucket = storage.Client(project=PROJECT).bucket(os.environ["LAB_BUCKET"])
    # Only the Python file goes to GitHub. Publish the private name before the DAG.
    for suffix, data, kind in (
        (".txt", display, "text/plain"),
        (".py", code, "text/x-python"),
    ):
        blob = bucket.blob("dags/" + dag + suffix)
        current = bucket.get_blob(blob.name)
        if current and current.download_as_bytes() == data.encode():
            continue
        blob.upload_from_string(
            data,
            content_type=kind,
            if_generation_match=current.generation if current else 0,
        )


def airflow(path, data=None, missing=False):
    session = AuthorizedSession(
        google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])[
            0
        ]
    )
    result = session.request(
        "GET" if data is None else "POST",
        os.environ["LAB_AIRFLOW"].rstrip("/") + "/api/v2/" + path,
        json=data,
        timeout=15,
        allow_redirects=False,
    )
    if result.status_code == 404 and missing:
        return None
    if result.status_code == 409 and data:
        return None
    result.raise_for_status()
    return result.json()


class LogPending(ValueError):
    """The task has finished but Cloud Logging may still be ingesting its output."""


def evaluate(job, path, info):
    if info["state"] != "success":
        raise ValueError("Execução sem sucesso.")
    if job["exercise"] == "7.1":
        logs = airflow(path + "/taskInstances/apresentar/logs/1", missing=True) or {}
        expected = "Olá! Meu nome é " + job["name"] + "."
        if not any(
            item.get("event", "").strip() == expected
            for item in logs.get("content", [])
        ):
            raise LogPending("Mensagem esperada ausente no log.")
        return [20, 20, 30, 30]
    client = bigquery.Client(project=PROJECT, location=REGION)
    table = PROJECT + "." + DATASET + "." + table_id(job["exercise"], job["full_name"])
    btc = job["exercise"] == "7.2"
    metric = METRICS[job["exercise"]]
    target = client.get_table(table)
    if (target.labels or {}).get("aula07_dag") != job["dag"]:
        raise ValueError("Identificação da tabela inválida.")
    schema = target.schema
    if [(x.name, x.field_type) for x in schema] != [
        ("dia", "DATE"),
        (metric, "NUMERIC" if btc else "INTEGER"),
    ]:
        raise ValueError("Esquema inesperado.")
    # Compare to the original extraction, not a second call to the external API.
    raw = airflow(
        path + "/taskInstances/extrair/xcomEntries/return_value?deserialize=true"
    )["value"]
    if isinstance(raw, str):
        raw = json.loads(raw)
    end = (
        datetime.fromisoformat(info["start_date"]).astimezone(UTC).date()
        if btc
        else datetime(2025, 1, 13).date()
    )
    expected = {}
    if btc:
        for stamp, price in sorted(raw["prices"]):
            day = datetime.fromtimestamp(stamp / 1000, UTC).date()
            if 1 <= (end - day).days <= 7:
                expected[day] = Decimal(str(price)).quantize(
                    Decimal("0.000001"), rounding=ROUND_HALF_UP
                )
    else:
        expected = {
            datetime.strptime(r["time"], "%Y%m%d").date(): r["count"]
            for r in raw["results"]
        }
    rows = list(client.list_rows(table, max_results=8))
    actual = {r["dia"]: r[metric] for r in rows}
    if (
        len(rows) != 7
        or set(actual) != {end - timedelta(days=i) for i in range(1, 8)}
        or actual != expected
    ):
        raise ValueError("A tabela não corresponde aos sete dias extraídos.")
    job_id = (
        "aula07_"
        + hashlib.sha256((job["dag"] + info["dag_run_id"]).encode()).hexdigest()
    )
    load = client.get_job(job_id, location=REGION)
    if (
        load.write_disposition != "WRITE_TRUNCATE"
        or str(load.destination) != table
        or load.output_rows != 7
    ):
        raise ValueError("Carga não confirmada.")
    return [20, 25, 25, 20, 10]


def grade(job, points):
    from app.endpoints import get_sheets_writer
    from app.sheets_writer import SubmissionRow

    labels = (
        ["estrutura", "tarefa", "execucao", "mensagem"]
        if job["exercise"] == "7.1"
        else ["estrutura", "coleta", "validacao", "carga", "idempotencia"]
    )
    row = SubmissionRow(
        timestamp_utc=job["created"],
        submission_id=job["id"],
        email=job["email"],
        nome=job["full_name"],
        turma=COURSE,
        exercicio=job["exercise"],
        nota=sum(points),
        nota_max=100,
        criterios_json=json.dumps(
            [{"id": k, "pontos": v, "ok": True} for k, v in zip(labels, points)]
        ),
        repo_url=job["code_url"],
        github_user_verificado=False,
        late=False,
        dias_apos_recomendado=0,
        client_version="aula07",
        client_platform="airflow",
        spec_sha=job["digest"],
    )
    result = asyncio.run(get_sheets_writer().append_submission(row))
    if result.written and result.row_count_after != result.row_count_before + 1:
        raise RuntimeError("Sheet not confirmed")


def success_message(job):
    """The existing CLI displays this private receipt verbatim after validation."""
    result = "Execução e resultado verificados."
    exercise = job["exercise"]
    if exercise == "7.1":
        return result

    identifier = table_id(exercise, job["full_name"])
    table = f"{PROJECT}.{DATASET}.{identifier}"
    metric = METRICS[exercise]
    params = urlencode(
        {
            "c.mode": "edit",
            "ds.connector": "bigQuery",
            "ds.type": "CUSTOM_QUERY",
            "ds.billingProjectId": PROJECT,
            "ds.sql": f"SELECT dia, {metric} FROM `{table}` ORDER BY dia",
        },
        quote_via=quote,
    )
    report_url = f"https://datastudio.google.com/reporting/create?{params}"
    return (
        f"{result}\nNome da tabela: {dag_name(exercise, job['full_name'])}\nTabela: {table}"
        "\nEscolha o Gmail da turma. Se necessário, copie o link para uma janela privativa."
        f"\nBigQuery: {bigquery_link(identifier)}"
        f"\nData Studio: {choose_account(report_url)}"
        f"\nUse dia como dimensão e {metric} como métrica no lugar de Record Count."
    )


def ensure_destination(job):
    """Create only the roster-bound destination of a confirmed, ready ETL run."""
    exercise = job["exercise"]
    if exercise == "7.1":
        return
    identifier = table_id(exercise, job["full_name"])
    dag = PREFIX[exercise] + "_" + job["student"]
    if dag != job["dag"] or not re.fullmatch(r"a[0-9a-f]{16}", job["student"]):
        raise ValueError("Identificação da DAG inválida.")
    fields = [
        bigquery.SchemaField("dia", "DATE", mode="REQUIRED"),
        bigquery.SchemaField(
            METRICS[exercise], "NUMERIC" if exercise == "7.2" else "INTEGER", mode="REQUIRED"
        ),
    ]
    target = bigquery.Table(f"{PROJECT}.{DATASET}.{identifier}", schema=fields)
    target.labels = {"aula07_dag": dag, "lab": "td202603"}
    target.friendly_name = dag_name(exercise, job["full_name"])
    client = bigquery.Client(project=PROJECT, location=REGION)
    # A retry or a later run may find an existing table. Never relabel or truncate it here.
    actual = client.create_table(target, exists_ok=True, timeout=12)
    if (
        actual.reference != target.reference
        or actual.table_type != "TABLE"
        or (actual.labels or {}).get("aula07_dag") != dag
        or actual.friendly_name != target.friendly_name
        or list(actual.schema) != fields
    ):
        raise ValueError("A tabela existente não corresponde à entrega. Avise o professor.")


def advance(job, index, save):
    key = job["id"]
    dag = PREFIX[job["exercise"]] + "_" + job["student"]
    code = job["approved_code"]
    if (
        dag != job["dag"]
        or hashlib.sha256(code.encode()).hexdigest() != job["code_sha256"]
    ):
        return "falha", "Versão aprovada inválida."
    base = os.environ["LAB_AIRFLOW"].rstrip("/")
    rid = "lab_" + key + "_" + str(index)
    path = f"dags/{dag}/dagRuns/{rid}"
    ui = f"{base}/dags/{dag}/runs/{rid}"
    task = "apresentar" if job["exercise"] == "7.1" else "publicar"
    if datetime.now(UTC) >= END and not job.get("code_url"):
        return "expirada", "Janela encerrada."
    if not job.get("code_url"):
        try:
            url = github(
                dag, code, exercise=job["exercise"], full_name=job["full_name"]
            )
        except PublicationConflict:
            return (
                "falha",
                "Já existe um arquivo com esse nome para outra matrícula. Avise o professor.",
            )
        save(code_url=url, state="publicada")
    info = airflow(path, missing=True)
    if info is None:
        if datetime.now(UTC) >= END:
            return "expirada", "Janela encerrada."
        display = dag_name(job["exercise"], job["full_name"])
        meta = airflow("dags/" + dag, missing=True)
        if (
            not meta
            or "rev:" + key not in [t["name"] for t in meta["tags"]]
            or meta.get("dag_display_name") != display
            or meta["has_import_errors"]
        ):
            private_code = (
                private_greeting(code, job["name"])
                if job["exercise"] == "7.1"
                else code
            )
            upload(dag, private_code, display)
            if job.get("observed_run") == rid:
                save(observed_run=None)
            return "importando", "Aguardando importação da versão publicada."
        # Composer syncs the scheduler and workers separately. Defer via
        # Cloud Tasks instead of tying up the only worker while waiting.
        grace = int(os.getenv("LAB_SYNC_GRACE_SECONDS", "0"))
        if grace > 0:
            if job.get("observed_run") != rid:
                save(observed_run=rid, ready_at=time.time() + grace)
                return "importando", "Aguardando sincronização dos executores."
            if time.time() < job["ready_at"]:
                return "importando", "Aguardando sincronização dos executores."
        try:
            ensure_destination(job)
        except ValueError as error:
            return "falha", str(error)
        except (BadRequest, Forbidden, NotFound):
            return "falha", "Não foi possível preparar a tabela no BigQuery. Avise o professor."
        info = airflow(
            "dags/" + dag + "/dagRuns",
            {
                "dag_run_id": rid,
                "logical_date": None,
                "conf": {},
            },
        )
        if info is None:
            return "aguardando", "Conferindo disparo anterior."
    save(run_url=ui, logs_url=ui + "/tasks/" + task + "/logs")
    if info["state"] in {"running", "queued"}:
        return "executando", "Execução em andamento."
    if info["state"] != "success":
        return "falha", "Confira o log da tarefa."
    try:
        points = evaluate(job, path, info)
    except LogPending as error:
        # Re-read the same successful task. Never trigger a second run for a delayed log.
        checks = job.get("log_checks", {})
        count = checks.get(str(index), 0)
        if count >= 5:
            return "falha", str(error)
        save(log_checks={**checks, str(index): count + 1})
        return "executando", "Execução concluída. Aguardando o log do Airflow."
    except ValueError as error:
        return "falha", str(error)
    # Only the instructor's private rehearsal creates a pilot record. Student
    # submissions are reconstructed server-side and cannot supply this field.
    if job.get("pilot") is True:
        save(pilot_score=sum(points))
        return "sucesso", success_message(job)
    if not job.get("score"):
        grade(job, points)
        save(score=sum(points))
    return "sucesso", success_message(job)


@app.post("/run")
def run(payload: dict):
    # Deploy this service with IAM invoker protection, never as a public route.
    store = db()
    index = int(payload["index"])
    key = uuid_key(payload["id"])
    ref = store.collection("lab_jobs").document(key)
    job = ref.get().to_dict()
    if not job or not 0 <= index < len(job["dates"]):
        raise HTTPException(404)
    if job["runs"].get(str(index), {}).get("state") in FINAL:
        return {"ok": True}
    now = datetime.now(UTC)
    if now < datetime.fromisoformat(job["dates"][index]):
        raise HTTPException(503)
    lock = store.collection("lab_locks").document(job["dag"])
    owner = key + "_" + str(index)

    @firestore.transactional
    def claim(tx):
        lease = lock.get(transaction=tx).to_dict() or {}
        if lease.get("owner") != owner and lease.get("until", now) > now:
            raise HTTPException(503)
        tx.set(lock, {"owner": owner, "until": now + timedelta(minutes=15)})

    claim(store.transaction())

    def save(**changes):
        ref.update(changes)
        job.update(changes)

    # Do not show links from an earlier run while waiting for a scheduled revision.
    previous = job["runs"].get(str(index), {})
    for field in ("run_url", "logs_url"):
        job[field] = previous.get(field)
    state, message = advance(job, index, save)
    save(
        state=state,
        message=message,
        run_url=job["run_url"],
        logs_url=job["logs_url"],
        runs={
            **job["runs"],
            str(index): {
                "state": state,
                "run_url": job.get("run_url"),
                "logs_url": job.get("logs_url"),
                "message": message,
            },
        },
    )
    if state not in FINAL:
        raise HTTPException(503, "Aguardando o Airflow.")
    lock.delete()
    return {"ok": True}


def uuid_key(key):
    import uuid

    return uuid.UUID(key).hex
