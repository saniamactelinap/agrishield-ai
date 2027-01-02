from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.api.errors import register_exception_handlers
from app.core.config import settings
from app.core.http_pool import app_lifespan
from app.core.request_context import RequestIdMiddleware
from app.api.routes import (
    crop_water,
    diagnostics,
    health,
    irrigation,
    soil,
    soil_water,
    water_balance,
    water_supply,
    weather,
)

app = FastAPI(
    title=settings.PROJECT_NAME,
    description=settings.DESCRIPTION,
    version=settings.VERSION,
    docs_url=f"{settings.API_V1_STR}/docs",
    redoc_url=f"{settings.API_V1_STR}/redoc",
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    lifespan=app_lifespan,
)

# Configure CORS for frontend access
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestIdMiddleware)

# Register centralized API exception handlers
register_exception_handlers(app)

# Register API routers
app.include_router(health.router, prefix=settings.API_V1_STR, tags=["Health"])
app.include_router(diagnostics.router, prefix=settings.API_V1_STR)
app.include_router(weather.router, prefix=settings.API_V1_STR)
app.include_router(soil.router, prefix=settings.API_V1_STR)
app.include_router(water_balance.router, prefix=settings.API_V1_STR)
app.include_router(crop_water.router, prefix=settings.API_V1_STR)
app.include_router(soil_water.router, prefix=settings.API_V1_STR)
app.include_router(irrigation.router, prefix=settings.API_V1_STR)
app.include_router(water_supply.router, prefix=settings.API_V1_STR)


@app.get("/", tags=["Root"])
async def root():
    return {
        "name": settings.PROJECT_NAME,
        "description": settings.DESCRIPTION,
        "version": settings.VERSION,
        "docs": f"{settings.API_V1_STR}/docs",
    }
