from uuid import UUID

from fastapi import APIRouter

from app.api.deps import CurrentUser, DbSession
from app.core.exceptions import NotFoundError
from app.core.rbac import is_admin
from app.models import Job
from app.schemas.job import JobRead

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("/{job_id}", response_model=JobRead, summary="Get job status")
async def get_job(job_id: UUID, db: DbSession, current_user: CurrentUser) -> Job:
    job = await db.get(Job, job_id)
    if job is None:
        raise NotFoundError("Job not found")
    if not is_admin(current_user.role) and job.owner_id != current_user.id:
        raise NotFoundError("Job not found")
    return job
