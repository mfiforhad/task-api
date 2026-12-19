from fastapi import APIRouter

from app.api.v1 import (
    attachments,
    auth,
    chat,
    health,
    imports,
    integrations,
    jobs,
    mfa,
    oauth,
    search,
    tasks,
    users,
    webhooks,
)

router = APIRouter()
router.include_router(health.router)
router.include_router(auth.router)
router.include_router(mfa.router)
router.include_router(oauth.router)
router.include_router(users.router)
router.include_router(tasks.router)
router.include_router(attachments.router)
router.include_router(imports.router)
router.include_router(search.router)
router.include_router(webhooks.router)
router.include_router(jobs.router)
router.include_router(integrations.router)
router.include_router(chat.router)
