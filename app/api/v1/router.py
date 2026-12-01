from fastapi import APIRouter

from app.api.v1 import health, jobs, tasks, users

router = APIRouter()
router.include_router(health.router)
router.include_router(users.router)
router.include_router(tasks.router)
router.include_router(jobs.router)
