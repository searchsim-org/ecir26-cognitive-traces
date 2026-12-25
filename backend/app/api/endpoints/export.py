"""
Export endpoints for annotated data
"""

import csv
import io
import json
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from app.api.endpoints.annotations import annotation_service
from app.core.guards import inside

router = APIRouter()

DATA_DIR = Path(__file__).resolve().parents[4] / "data"


def _job_file(job_id: str, ending: str) -> str:
    """The text of the job's result file."""
    try:
        files = sorted(inside(DATA_DIR, job_id).glob(f"*{ending}"))
    except ValueError:
        files = []
    if not files:
        raise HTTPException(status_code=404, detail="No results found for this job")
    return files[0].read_text(encoding="utf-8")


@router.get("/csv")
async def export_csv(
    job_id: str,
    session_ids: Optional[str] = Query(None, description="Comma-separated session IDs")
):
    """
    Export the annotations of a job as a CSV file.
    """
    content = _job_file(job_id, "_cognitive_traces.csv")
    if session_ids:
        wanted = {sid.strip() for sid in session_ids.split(',')}
        header, *rows = csv.reader(io.StringIO(content, newline=''))
        text = io.StringIO(newline='')
        csv.writer(text).writerows([header] + [row for row in rows if row and row[0] in wanted])
        content = text.getvalue()
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=cognitive_traces.csv"}
    )


@router.get("/json")
async def export_json(
    job_id: str,
    session_ids: Optional[str] = Query(None, description="Comma-separated session IDs")
):
    """
    Export the summary report of a job (metadata and statistics) as a JSON file.
    """
    summary = annotation_service.get_report(job_id)
    if summary is None:
        summary = json.loads(_job_file(job_id, "_summary.json"))
    if session_ids and 'flagged_sessions' in summary:
        wanted = [sid.strip() for sid in session_ids.split(',')]
        summary['flagged_sessions'] = [sid for sid in summary['flagged_sessions'] if sid in wanted]
    return Response(
        content=json.dumps(summary, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": "attachment; filename=summary.json"}
    )
