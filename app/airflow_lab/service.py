"""HTTP and transactional admission for the three classroom exercises."""

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone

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
    validate_submission,
)

router = APIRouter()
PROJECT = "idp-airflow-lab-2026"
REGION = "us-central1"
COURSE = "TD-2026-03"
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


def status_payload(job, ledger):
    return {
        **{k: job[k] for k in PUBLIC if k in job},
        **(
            {"dag": dag_name(job["exercise"], job["full_name"])} if "dag" in job else {}
        ),
        "used": sum(v["slots"] for v in ledger.values()),
        "limit": 20,
    }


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
