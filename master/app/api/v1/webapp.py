from fastapi import APIRouter

from master.app.api.v1.auth_routes import router as auth_router
from master.app.api.v1.page_routes import router as page_router
from master.app.api.v1.scheduler_routes import router as scheduler_router
from master.app.api.v1.webapp_api import router as webapp_api_router

router = APIRouter(prefix="/api/v1")

router.include_router(auth_router)
router.include_router(page_router)
router.include_router(scheduler_router)
router.include_router(webapp_api_router)
