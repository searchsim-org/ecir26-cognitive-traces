import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.api.endpoints.annotations import annotation_service
from app.auth.deps import get_current_user
from app.db.models import User
from app.db.repositories import runs as runs_repo
from app.db.session import get_db
from app.schemas.run import RunListOut, RunOut

router = APIRouter()


def _shown(run) -> RunOut:
    """
    The row, with the end of its job if it missed that: the service restarted, or the job ended
    when its owner pressed stop.
    """
    out = RunOut.model_validate(run)
    if out.status in ("running", "paused"):
        try:
            job = asyncio.run(annotation_service.get_job_status(out.job_id))
        except ValueError:
            return out
        if job["status"] in ("completed", "stopped", "failed"):
            out.status = runs_repo.normalize_status(job["status"])
            out.completed_sessions = max(out.completed_sessions, job["completed_sessions"])
            out.flagged_count = max(out.flagged_count, len(job["flagged_sessions"]))
    return out


@router.get("", response_model=RunListOut)
def list_runs(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    items = runs_repo.list_for_user(db, user.id, limit=limit, offset=offset)
    total = runs_repo.count_for_user(db, user.id)
    return RunListOut(items=[_shown(r) for r in items], total=total)


@router.get("/{run_id}", response_model=RunOut)
def get_run(run_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from sqlalchemy import select
    from app.db.models import AnnotationRun
    run = db.scalar(select(AnnotationRun).where(AnnotationRun.id == run_id, AnnotationRun.user_id == user.id))
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return _shown(run)


@router.delete("/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_run(run_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ok = runs_repo.delete(db, run_id, user.id)
    db.commit()
    if not ok:
        raise HTTPException(status_code=404, detail="Run not found")
    return Response(status_code=204)
