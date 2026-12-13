"""FastAPI application entry point: `uvicorn app.main:app --reload` from backend/."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.datasets import router as datasets_router
from app.api.health import router as health_router
from app.api.history import router as history_router
from app.api.questions import router as questions_router
from app.api.semantic import router as semantic_router
from app.pipeline.checks import load_config, load_high_config, load_medium_config


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # The result check configuration must be valid before anything is served (owner decision on
    # #28, option C): a missing or malformed base_checks.yaml raises ChecksConfigError, naming
    # the file and the problem, and the backend does not start. The same holds for
    # medium_checks.yaml (owner decision 6A on #32) and high_checks.yaml (owner decision 5A on #33).
    load_config()
    load_medium_config()
    load_high_config()
    yield


app = FastAPI(title="Querious AI", lifespan=lifespan)
app.include_router(health_router)
app.include_router(datasets_router)
app.include_router(semantic_router)
app.include_router(questions_router)
app.include_router(history_router)
