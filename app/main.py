import logging
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.routes import router
from app.core.config import Settings, get_settings
from app.core.middleware import RequestIdMiddleware
from app.services.heat_prediction import resolve_parameters

logger = logging.getLogger("ember")
SettingsDep = Annotated[Settings, Depends(get_settings)]


def create_app() -> FastAPI:
    settings = get_settings()
    resolve_parameters(settings)  # fail fast on a missing or corrupt calibration file
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    application = FastAPI(
        title="Ember",
        description=(
            "Heat-aware intelligence for food delivery. Predicts cold-meal risk using Newton's "
            "law of cooling (with optional probe-data calibration) and triages cold ratings."
        ),
        version="0.1.0",
    )
    application.add_middleware(RequestIdMiddleware)
    application.include_router(router, prefix="/api/v1")

    @application.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        logger.exception("unhandled error request_id=%s", request_id)
        # Never leak exception details to clients; the request ID links to the server log.
        response = JSONResponse(
            status_code=500,
            content={"detail": "Internal server error", "request_id": request_id},
        )
        if request_id:
            response.headers["X-Request-ID"] = request_id
        return response

    @application.get("/", tags=["system"], summary="Service overview and API links")
    def root(active_settings: SettingsDep) -> dict[str, object]:
        return {
            "service": "ember",
            "version": "0.1.0",
            "description": "Heat-aware intelligence for food delivery.",
            "calibration_mode": (
                "calibrated" if active_settings.calibration_path is not None else "assumed_defaults"
            ),
            "docs_url": "/docs",
            "health_url": "/health",
            "endpoints": {
                "predict_heat_risk": "POST /api/v1/predictions/heat-risk",
                "evaluate_rating": "POST /api/v1/ratings",
            },
        }

    @application.get("/health", tags=["system"], summary="Liveness check")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "ember"}

    return application


app = create_app()
