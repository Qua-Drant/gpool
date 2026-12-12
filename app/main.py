"""Single-process loopback FastAPI factory."""

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import __version__
from .coalesce import BatchCoalescer
from .errors import UpstreamError, retryable_503_enabled
from .gemini_service import GeminiService
from .openai_api import router


def create_app(
    *,
    token: str,
    fixture_port: int | None = None,
    service=None,
) -> FastAPI:
    app = FastAPI(
        title="Gemini Web loopback gateway",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.token = token
    app.state.gemini = service if service is not None else GeminiService(fixture_port)
    app.state.coalescer = BatchCoalescer()

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
        error = exc.detail if isinstance(exc.detail, dict) else {"message": exc.detail}
        return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=exc.headers)

    @app.exception_handler(UpstreamError)
    async def upstream_error(_request: Request, exc: UpstreamError) -> JSONResponse:
        should_retry = exc.should_retry
        if exc.status_code == 503 and not should_retry:
            should_retry = retryable_503_enabled()
        headers = {
            "Cache-Control": "no-store",
            "x-should-retry": "true" if should_retry else "false",
        }
        if exc.retry_after is not None and exc.retry_after > 0:
            headers["Retry-After"] = str(int(exc.retry_after))
        elif exc.status_code == 503:
            headers["Retry-After"] = "1"
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.payload()},
            headers=headers,
        )

    app.include_router(router)
    return app
