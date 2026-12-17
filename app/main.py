from __future__ import annotations

import logging.config
from importlib import metadata

from fastapi import FastAPI

from app.airflow_lab.service import router as lab_router
from app.auth import AuthMiddleware
from app.endpoints import router as endpoints_router
from app.logging_config import LOG_CONFIG
from app.oauth_proxy import router as oauth_proxy_router
from app.quiz_grades import router as quiz_grades_router

logging.config.dictConfig(LOG_CONFIG)


def _get_version() -> str:
    try:
        return metadata.version("autograde-backend")
    except metadata.PackageNotFoundError:
        return "0.0.0"


VERSION = _get_version()

app = FastAPI(title="autograde-backend", version=VERSION)
app.add_middleware(AuthMiddleware)
app.include_router(endpoints_router)
app.include_router(lab_router)
app.include_router(oauth_proxy_router)
app.include_router(quiz_grades_router)


@app.get("/health")
@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "version": VERSION}
