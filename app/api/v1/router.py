from fastapi import APIRouter

from app.api.v1 import auth, chat, health, integrations, jobs, tasks, users

router = APIRouter()
router.include_router(health.router)
router.include_router(auth.router)
router.include_router(users.router)
router.include_router(tasks.router)
router.include_router(jobs.router)
router.include_router(integrations.router)
router.include_router(chat.router)
