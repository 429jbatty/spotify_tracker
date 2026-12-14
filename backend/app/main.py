"""Create the API application and manage its startup and shutdown."""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from backend.app.authorization import ProfileAuthorityChanged

from backend.app.logging_config import configure_logging
from backend.app.request_logging import RequestLoggingMiddleware
from backend.app.config import get_settings
from backend.app.database.engine import get_engine, session_factory_for
from backend.app.database.schema import initialize_database
from backend.app.artwork_static_files import ArtworkStaticFiles
from backend.app.routers import (
    auth,
    credit_intelligence,
    health,
    imports,
    listenbrainz,
    product,
    public,
    spotify,
)
from backend.app.routers import users
from backend.app.services.auth.entrypoints import AuthRejected


_AUTH_FAILURE_STATUS = {
    "authentication_required": status.HTTP_401_UNAUTHORIZED,
    "invalid_session": status.HTTP_401_UNAUTHORIZED,
    "profile_not_found": status.HTTP_404_NOT_FOUND,
    "not_owner": status.HTTP_403_FORBIDDEN,
    "duplicate_owner": status.HTTP_409_CONFLICT,
    "duplicate_slug": status.HTTP_409_CONFLICT,
    "unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
}


def create_app() -> FastAPI:
    configure_logging()
    settings = get_settings()
    engine = get_engine(settings.database_url)
    try:
        initialize_database(engine)
    except Exception:
        engine.dispose()
        raise
    session_factory = session_factory_for(engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            if settings.import_recovery_enabled:
                imports.resume_interrupted_imports(session_factory)
            yield
        finally:
            engine.dispose()

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.state.session_factory = session_factory
    app.add_middleware(RequestLoggingMiddleware)

    @app.exception_handler(ProfileAuthorityChanged)
    async def profile_authority_changed(_request: Request, exc: ProfileAuthorityChanged) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})

    @app.exception_handler(AuthRejected)
    async def auth_rejected(_request: Request, exc: AuthRejected) -> JSONResponse:
        return JSONResponse(status_code=_AUTH_FAILURE_STATUS[exc.reason], content={"detail": str(exc)})

    app.include_router(health.router, prefix=settings.api_prefix)
    app.include_router(auth.router, prefix=settings.api_prefix)
    app.include_router(credit_intelligence.router, prefix=settings.api_prefix)
    app.include_router(imports.router, prefix=settings.api_prefix)
    app.include_router(product.router, prefix=settings.api_prefix)
    app.include_router(public.router, prefix=settings.api_prefix)
    app.include_router(users.router, prefix=settings.api_prefix)
    app.include_router(spotify.router, prefix=settings.api_prefix)
    app.include_router(listenbrainz.router, prefix=settings.api_prefix)

    artwork_dir = Path(settings.media_dir) / "artwork"
    artwork_dir.mkdir(parents=True, exist_ok=True)
    app.mount(
        "/media/artwork",
        ArtworkStaticFiles(directory=str(artwork_dir)),
        name="artwork",
    )

    return app


app = create_app()
