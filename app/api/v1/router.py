from fastapi import APIRouter

from app.api.v1 import health, tasks, users

router = APIRouter()
router.include_router(health.router)
router.include_router(users.router)
router.include_router(tasks.router)
