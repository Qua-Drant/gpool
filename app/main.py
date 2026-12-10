"""Single-process loopback FastAPI factory."""

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import __version__
from .errors import UpstreamError
from .gemini_service import GeminiService
from .openai_api import router


def create_app(
    *,
    token: str,
    fixture_port: int | None = None,
    read_target: str | None = None,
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
    app.state.read_target = read_target

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
        error = exc.detail if isinstance(exc.detail, dict) else {"message": exc.detail}
        return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=exc.headers)

    @app.exception_handler(UpstreamError)
    async def upstream_error(_request: Request, exc: UpstreamError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.payload()},
            headers={"Cache-Control": "no-store", "x-should-retry": "false"},
        )

    app.include_router(router)
    return app
