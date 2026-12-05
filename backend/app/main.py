"""FastAPI application entry point: `uvicorn app.main:app --reload` from backend/."""

from fastapi import FastAPI

from app.api.datasets import router as datasets_router
from app.api.health import router as health_router
from app.api.questions import router as questions_router
from app.api.semantic import router as semantic_router

app = FastAPI(title="Querious AI")
app.include_router(health_router)
app.include_router(datasets_router)
app.include_router(semantic_router)
app.include_router(questions_router)
