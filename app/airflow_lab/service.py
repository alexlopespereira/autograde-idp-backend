"""HTTP and transactional admission for the three classroom exercises."""

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from google.api_core.exceptions import AlreadyExists
from google.cloud import firestore, tasks_v2
from google.protobuf.timestamp_pb2 import Timestamp

from .engine import (
    END,
    PREFIX,
    SOURCES,
    START,
    dag_name,
    render,
    student_id,
    table_id,
    validate_submission,
)

router = APIRouter()
PROJECT = "idp-airflow-lab-2026"
REGION = "us-central1"
COURSE = "TD-2026-03"
DATASET = "aula07"
PUBLIC = {
    "id",
    "exercise",
    "dag",
    "state",
    "message",
    "code_url",
    "code_sha256",
    "run_url",
    "logs_url",
    "score",
    "runs",
}


def db():
    return firestore.Client(project=PROJECT)


def who(user):
    if COURSE not in user.turmas:
        raise HTTPException(403, "Exercício exclusivo da turma TD-2026-03.")
    if os.getenv("LAB_ENABLED") != "1":
        raise HTTPException(403, "Laboratório ainda não liberado.")
    secret = os.getenv("LAB_ID_SECRET")
    if not secret:
        raise HTTPException(503, "Laboratório indisponível. Avise o professor.")
    return student_id(user.email, secret)


def reserve(ledger, key, digest, slots):
    # Called in a Firestore transaction. A retry must not debit the student twice.
    if key in ledger:
        if ledger[key]["digest"] != digest:
            raise HTTPException(409, "Protocolo já usado para outro conteúdo.")
        return False
    if sum(v["slots"] for v in ledger.values()) + slots > 20:
        raise HTTPException(429, "A entrega excede o saldo de 20 execuções.")
    ledger[key] = {"digest": digest, "slots": slots}
    return True


def enqueue(key, index, when):
    client = tasks_v2.CloudTasksClient()
    parent = client.queue_path(PROJECT, REGION, "aula07")
    url = os.environ["LAB_WORKER_URL"].rstrip("/")
    timestamp = Timestamp()
    timestamp.FromDatetime(when)
    task = {
        "name": parent + "/tasks/r" + key + "-" + str(index),
        "schedule_time": timestamp,
        "http_request": {
            "http_method": tasks_v2.HttpMethod.POST,
            "url": url + "/run",
            "body": json.dumps({"id": key, "index": index}).encode(),
            "headers": {"Content-Type": "application/json"},
            "oidc_token": {
                "service_account_email": os.environ["LAB_INVOKER"],
                "audience": url,
            },
        },
    }
    try:
        client.create_task(parent=parent, task=task)
    except AlreadyExists:
        pass


def choose_account(destination):
    """Let the student select their Google account without exposing their email."""
    return "https://accounts.google.com/AccountChooser?continue=" + quote(
        destination, safe=""
    )


def bigquery_link(identifier):
    return choose_account(
        f"https://console.cloud.google.com/bigquery?project={PROJECT}"
        f"&p={PROJECT}&d={DATASET}&t={identifier}&page=table"
    )


def _status_message(job):
    """Add navigation at read time, including for existing receipts and older CLIs."""
    lines = [job.get("message") or "Entrega recebida."]
    if job["exercise"] == "7.1":
        if job.get("score") is not None:
            lines.append("Nota registrada. Consulte o boletim com autograde notas.")
        elif job["state"] in {"aguardando", "publicada", "importando", "executando"}:
            lines.append(
                "Nota pendente. A correção leva alguns minutos e depende do sucesso "
                "da execução e da verificação da mensagem no log. "
                "Acompanhe com autograde status 7.1 sem reenviar o arquivo."
            )
    airflow = os.getenv("LAB_AIRFLOW", "").rstrip("/")
    if airflow:
        lines.append(f"Airflow (Composer): {airflow}/dags")
        if job["state"] in {"aguardando", "publicada", "importando"}:
            lines.append(
                "Entre com a conta Google da turma. A DAG pode levar alguns minutos "
                "para aparecer na lista."
            )
    if job["exercise"] in {"7.2", "7.3"} and job["state"] in {
        "aguardando",
        "publicada",
        "importando",
        "executando",
    }:
        identifier = table_id(job["exercise"], job["full_name"])
        lines.append(f"BigQuery: {bigquery_link(identifier)}")
        lines.append(
            "Aguarde a confirmação da carga antes de conferir os dados desta entrega."
        )
    return "\n".join(lines)


def status_payload(job, ledger):
    data = {k: job[k] for k in PUBLIC if k in job}
    if "dag" in job:
        data["dag"] = dag_name(job["exercise"], job["full_name"])
        data["message"] = _status_message(job)
    data["used"] = sum(v["slots"] for v in ledger.values())
    data["limit"] = 20
    return data


def submit(user, body, preview):
    ex = body.exercicio
    now = datetime.now(timezone.utc)
    if not START <= now < END:
        raise HTTPException(403, "Laboratório fora da janela de entregas.")
    student = who(user)
    if ex not in SOURCES or not body.dag_source:
        raise HTTPException(
            422, "Use o CLI atualizado e o arquivo Python da atividade."
        )
    args = (ex, body.dag_source, body.lab_name, body.run_at)
    digest = hashlib.sha256(json.dumps(args).encode()).hexdigest()
    key = hashlib.sha256(
        f"{student}:{ex}:{getattr(body, 'submission_uuid', '')}".encode()
    ).hexdigest()[:32]
    dag = PREFIX[ex] + "_" + student
    store = db()
    quota = store.collection("lab_quotas").document(dag)
    ref = store.collection("lab_jobs").document(key)
    if not preview:
        try:
            uuid.UUID(body.submission_uuid)
        except (TypeError, ValueError):
            raise HTTPException(422, "Protocolo inválido.") from None

    @firestore.transactional
    def accept(tx):
        record = quota.get(transaction=tx).to_dict() or {}
        ledger = record.get("ledger", {})
        if key in ledger and not preview:
            reserve(ledger, key, digest, 0)
            return ref.get(transaction=tx).to_dict(), ledger
        try:
            dag_name(ex, user.roster.nome)
            dates, alias = validate_submission(
                *args, now=now, full_name=user.roster.nome
            )
            _, code = render(
                ex, student, key, body.dag_source, full_name=user.roster.nome
            )
        except (ValueError, TypeError, RecursionError) as exc:
            raise HTTPException(422, str(exc)) from None
        reserve(ledger, key, digest, 1 + len(dates))
        job = {
            "id": key,
            "dag": dag,
            "student": student,
            "email": user.email,
            "name": alias,
            "full_name": user.roster.nome,
            "exercise": ex,
            "state": "aguardando",
            "created": now.isoformat(),
            "dates": [now.isoformat(), *dates],
            "runs": {},
            "digest": digest,
            "approved_code": code,
            "code_sha256": hashlib.sha256(code.encode()).hexdigest(),
        }
        if not preview:
            tx.set(quota, {"ledger": ledger, "latest": key})
            tx.create(ref, job)
        return job, ledger

    job, ledger = accept(store.transaction())
    if preview:
        return {
            "valid": True,
            "dag": dag_name(ex, job["full_name"]),
            "reserved_if_confirmed": len(job["dates"]),
            "remaining_after": 20 - sum(v["slots"] for v in ledger.values()),
        }
    for index, when in enumerate(job["dates"]):
        enqueue(key, index, datetime.fromisoformat(when))
    return status_payload(job, ledger)


@router.get("/submissions/{identifier}")
def status(identifier: str, request: Request):
    student = who(request.state.user)
    store = db()
    if identifier in SOURCES:
        dag = PREFIX[identifier] + "_" + student
        identifier = (
            store.collection("lab_quotas").document(dag).get().to_dict() or {}
        ).get("latest", "")
    if len(identifier) != 32 or not identifier.isalnum():
        raise HTTPException(404, "Entrega não encontrada.")
    job = store.collection("lab_jobs").document(identifier).get().to_dict()
    if not job or job["student"] != student:
        raise HTTPException(404, "Entrega não encontrada.")
    ledger = (
        store.collection("lab_quotas").document(job["dag"]).get().to_dict()["ledger"]
    )
    return status_payload(job, ledger)
