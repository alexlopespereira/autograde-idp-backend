"""Read private, per-class quiz bulletins for the authenticated student."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime
from typing import Literal

import google.auth
from fastapi import APIRouter, HTTPException, Request, Response
from googleapiclient.discovery import build
from pydantic import BaseModel, Field

router = APIRouter()
logger = logging.getLogger(__name__)
DISCIPLINAS = ("td", "ia")
VERSAO = "autograde-quiz-grades-v1"
TURMA_RE = re.compile(r"(TD|IA)-[A-Z0-9-]+")


class Quiz(BaseModel):
    titulo: str
    pontos: float | None = Field(ge=0)
    maximo: float = Field(gt=0)
    estado: Literal["corrigido", "sem_resposta", "em_apuracao"]


class Boletim(BaseModel):
    quizzes: list[Quiz]
    bonus: float = Field(ge=0, le=1)
    bonus_provisorio: bool


class TurmaQuizzes(BaseModel):
    disciplina: str
    turma: str
    estado: Literal["publicado", "sem_boletim", "indisponivel"]
    atualizado_em: datetime | None = None
    boletim: Boletim | None = None


def _read_boletim(selection: TurmaQuizzes, rows: list, email: str) -> TurmaQuizzes:
    if not rows:
        return selection
    version, disciplina, turma, atualizado = rows[0]
    if (version, disciplina, turma) != (VERSAO, selection.disciplina, selection.turma):
        raise ValueError("quiz bulletin header mismatch")
    matches = [row for row in rows[1:] if row and row[0] == email]
    if not matches:
        return selection
    if len(matches) != 1 or len(matches[0]) != 2:
        raise ValueError("quiz bulletin has an invalid student row")
    return TurmaQuizzes(
        disciplina=disciplina,
        turma=turma,
        estado="publicado",
        atualizado_em=atualizado,
        boletim=Boletim.model_validate_json(matches[0][1]),
    )


def read_quiz_grades(turmas: list[TurmaQuizzes], email: str) -> list[TurmaQuizzes]:
    sheet_id = os.getenv("QUIZ_GRADES_SHEET_ID", "").strip()
    if not sheet_id or not turmas:
        return turmas

    results = []
    try:
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"],
        )
        sheets = build("sheets", "v4", credentials=creds, cache_discovery=False).spreadsheets()
        metadata = sheets.get(
            spreadsheetId=sheet_id,
            fields="sheets(properties(title))",
        ).execute()
        tabs = {sheet["properties"]["title"] for sheet in metadata.get("sheets", [])}
    except Exception as exc:
        logger.warning("quiz_grades_sheet_unavailable", extra={"error_type": type(exc).__name__})
        return [turma.model_copy(update={"estado": "indisponivel"}) for turma in turmas]

    for turma in turmas:
        if turma.turma not in tabs:
            results.append(turma)
            continue
        try:
            values = sheets.values().get(
                spreadsheetId=sheet_id,
                range=f"'{turma.turma}'!A:D",
                valueRenderOption="UNFORMATTED_VALUE",
            ).execute()
            results.append(_read_boletim(turma, values.get("values", []), email))
        except Exception as exc:
            logger.warning(
                "quiz_grades_class_unavailable",
                extra={"turma": turma.turma, "error_type": type(exc).__name__},
            )
            results.append(turma.model_copy(update={"estado": "indisponivel"}))
    return results


@router.get("/me/quiz-grades")
async def me_quiz_grades(
    request: Request, response: Response, disciplina: str | None = None,
) -> dict[str, list[TurmaQuizzes]]:
    response.headers["Cache-Control"] = "no-store"
    if disciplina is not None:
        disciplina = disciplina.strip().lower()
        if disciplina not in DISCIPLINAS:
            raise HTTPException(status_code=400, detail="Disciplinas aceitas: td, ia.")

    user = request.state.user
    turmas = []
    for turma in user.turmas:
        match = TURMA_RE.fullmatch(turma)
        if not match:
            continue
        curso = match[1].lower()
        if disciplina is None or curso == disciplina:
            turmas.append(TurmaQuizzes(disciplina=curso, turma=turma, estado="sem_boletim"))
    turmas.sort(key=lambda turma: (turma.disciplina, turma.turma))
    results = await asyncio.to_thread(read_quiz_grades, turmas, user.email)
    return {"turmas": results}
