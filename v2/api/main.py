"""FastAPI application of v2.

Binds to loopback like the v1 admin: estimates and dialogs carry personal data
(03-architecture.md, 7). Publishing it outwards is a reverse-proxy decision, not a
default of this app.
"""

from __future__ import annotations

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from v2.api.auth import INIT_DATA_HEADER, SERVICE_HEADER, require_user
from v2.api.deps import get_settings
from v2.api.routers import (
    briefs,
    catalog,
    chat,
    documents,
    estimates,
    planning,
    presets,
    rules,
    speech,
)

app = FastAPI(title="AI Catering v2", version="0.2.0")

settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    # The Vite dev server is a different origin; nothing else is allowed in.
    allow_origins=[settings.web_origin],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", INIT_DATA_HEADER, SERVICE_HEADER],
)

# Everything but /api/health: the Mini App signature or the bot's service token.
for module in (catalog, rules, planning, estimates, presets, chat, speech, briefs, documents):
    app.include_router(module.router, dependencies=[Depends(require_user)])


@app.exception_handler(StarletteHTTPException)
async def http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """One error shape for the whole API (06-api.md, «Ошибки»)."""
    detail = exc.detail
    if isinstance(detail, dict):
        body = {"code": detail.get("code", "ERROR"), "message": detail.get("message", ""), **detail}
    else:
        body = {"code": "ERROR", "message": str(detail)}
    return JSONResponse(status_code=exc.status_code, content={"error": body})


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's own 422 reshaped into the one error envelope the client understands.

    Without this a bad path parameter comes back as `{"detail": [...]}` while everything
    else comes back as `{"error": {...}}`, and the browser has to guess which it got.
    """
    fields = [
        {"field": ".".join(str(part) for part in error["loc"]), "message": error["msg"]}
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "REQUEST_INVALID",
                "message": "; ".join(f"{item['field']}: {item['message']}" for item in fields),
                "fields": fields,
            }
        },
    )


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": app.version}
