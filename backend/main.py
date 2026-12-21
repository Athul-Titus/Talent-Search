import os
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv, find_dotenv

load_dotenv(find_dotenv())

from database import engine, Base
from routers import jobs, resumes, ranking, candidates, query

# Create all tables on startup
Base.metadata.create_all(bind=engine)

# ── SQLite migration: add credibility columns if they don't exist ──────────
from sqlalchemy import text
_MIGRATION_COLUMNS = [
    ("credibility_score",  "REAL"),
    ("flag_level",         "VARCHAR(50)"),
    ("stuffed_keywords",   "JSON"),
    ("flag_reason",        "TEXT"),
    # Recruiter workflow
    ("workflow_status",    "VARCHAR(50) DEFAULT 'pending'"),
    ("status_updated_at",  "DATETIME"),
    ("status_note",        "TEXT"),
    # RAG vector store
    ("embedding",          "JSON"),
    ("embedding_text",     "TEXT"),
]
with engine.connect() as _conn:
    for _col, _type in _MIGRATION_COLUMNS:
        try:
            _conn.execute(text(f"ALTER TABLE candidates ADD COLUMN {_col} {_type}"))
            _conn.commit()
        except Exception as _mig_err:
            if "duplicate column" not in str(_mig_err).lower():
                print(f"[main] Migration warning for column '{_col}': {_mig_err}")


app = FastAPI(
    title="Smart Talent Selection Engine",
    description="AI-powered HR Tech — semantic resume ranking",
    version="1.0.0",
)

# CORS — allow everything securely in production
origins = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def api_path_normalizer(request: Request, call_next):
    """
    Ensure all requests without the /api prefix (e.g. /jobs/, /ranking/1)
    are seamlessly routed to their respective /api/ routes.
    """
    path = request.scope.get("path", "")
    prefixes = ("/jobs", "/resumes", "/ranking", "/candidates", "/query")
    if any(path == p or path.startswith(p + "/") for p in prefixes):
        request.scope["path"] = "/api" + path
    return await call_next(request)

# ── Global Exception Handler ──────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    import traceback
    error_msg = str(exc)
    stack_trace = traceback.format_exc()
    
    # Log to server console
    print(f"ERROR: {request.method} {request.url}")
    print(stack_trace)
    
    return JSONResponse(
        status_code=500,
        content={
            "detail": "An internal server error occurred.",
            "error_type": type(exc).__name__,
            "message": error_msg,
            # In production, we might hide the stack trace, but for this project we'll show it for better UX feedback
            "debug_trace": stack_trace if os.getenv("DEBUG") else None
        }
    )


app.include_router(jobs.router)
app.include_router(resumes.router)
app.include_router(ranking.router)
app.include_router(candidates.router)
app.include_router(query.router)


@app.api_route("/", methods=["GET", "HEAD"])
def root():
    return {"status": "ok", "app": "Smart Talent Selection Engine"}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/health/ai")
def health_ai():
    """Safe diagnostic endpoint to verify NVIDIA NIM configuration and connectivity."""
    from services import ai_engine
    api_key = ai_engine._API_KEY or ""
    result = {
        "key_configured": bool(api_key),
        "key_starts_with_nvapi": api_key.startswith("nvapi-"),
        "model": ai_engine.MODEL,
        "fast_model": ai_engine.FAST_MODEL,
        "fallbacks": ai_engine.MODEL_FALLBACKS,
    }
    try:
        reply = ai_engine._call_with_retry(
            model=ai_engine.FAST_MODEL,
            messages=[{"role": "user", "content": "Reply with exactly: OK"}],
            temperature=0.0,
            max_tokens=32,
            max_retries=1,
        )
        result["status"] = "ok"
        result["reply"] = reply.strip()[:40]
    except Exception as e:
        import re
        def _redact(text: str) -> str:
            return re.sub(r"nvapi-[A-Za-z0-9_-]+", "nvapi-<REDACTED>", text)
        result["status"] = "error"
        result["error_type"] = type(e).__name__
        result["error"] = _redact(str(e))[:300]
        if e.__cause__:
            result["cause"] = f"{type(e.__cause__).__name__}: {_redact(str(e.__cause__))[:200]}"
    return result
