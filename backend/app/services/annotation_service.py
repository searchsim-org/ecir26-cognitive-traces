"""
Service for handling annotation operations
"""

import hashlib
import uuid
import asyncio
import threading
import json
from pathlib import Path
from typing import Dict, Any, List, Optional, Callable
from fastapi import UploadFile

from app.core.config import settings
from app.core.guards import (
    MAX_KEPT_DATASETS, in_use, inside, make_room, make_space, plain_error, running
)
from app.schemas.annotation import AnnotationRequest, BatchAnnotationRequest
from app.services.file_parser import FileParser
from app.services.llm_agents import LLMConfig, make_config
from app.services.annotation_orchestrator import AnnotationOrchestrator


def digest(sessions: List[Dict[str, Any]]) -> str:
    """The same for the same content, whether it was just uploaded or read from its file."""
    return hashlib.sha256(json.dumps(sessions, sort_keys=True, default=str).encode()).hexdigest()


class Datasets(dict):
    """Uploaded datasets by id: the last MAX_KEPT_DATASETS in memory, the others read from their file when asked for."""

    def __init__(self, folder: Path):
        super().__init__()
        self.folder = folder

    def __contains__(self, key):
        return super().__contains__(key) or inside(self.folder, f"{key}.json").is_file()

    def __missing__(self, key):
        try:
            with open(inside(self.folder, f"{key}.json")) as f:
                self[key] = json.load(f)
        except (OSError, ValueError):
            raise KeyError(key)
        return self[key]

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        while len(self) > MAX_KEPT_DATASETS:
            del self[next(iter(self))]


class AnnotationService:
    """Service for cognitive trace annotation"""
    
    def __init__(self):
        self.file_parser = FileParser()
        self.active_jobs = {}  # job_id -> orchestrator
        
        # Setup paths (same as orchestrator)
        backend_dir = Path(__file__).resolve().parent.parent.parent
        project_root = backend_dir.parent
        self.checkpoint_dir = (project_root / "data" / "checkpoints").resolve()
        self.output_dir = (project_root / "data").resolve()
        self.datasets_dir = (project_root / "data" / "uploaded_datasets").resolve()
        self.datasets_dir.mkdir(parents=True, exist_ok=True)
        self.uploaded_datasets = Datasets(self.datasets_dir)
    
    def _persist_dataset(self, dataset_id: str):
        """Persist dataset to disk"""
        try:
            dataset_file = self.datasets_dir / f"{dataset_id}.json"
            with open(dataset_file, 'w') as f:
                json.dump(self.uploaded_datasets[dataset_id], f, indent=2, default=str)
        except Exception as e:
            print(f"Warning: Failed to persist dataset {dataset_id}: {e}")
            raise ValueError("The file could not be saved. Please try again later.")
    
    async def upload_dataset(self, file: UploadFile, dataset_type: str = "custom") -> Dict[str, Any]:
        """Upload and parse dataset file"""
        try:
            make_space(self.output_dir, in_use(self.active_jobs))
            
            # Read file content
            content = await file.read(settings.MAX_UPLOAD_SIZE + 1)
            if len(content) > settings.MAX_UPLOAD_SIZE:
                raise ValueError(f"The file is larger than {settings.MAX_UPLOAD_SIZE // 1024 ** 2} MB")
            
            # Parse file
            parsed_data = await self.file_parser.parse_file(content, file.filename)
            
            # Generate dataset ID
            dataset_id = str(uuid.uuid4())
            
            # Store parsed data temporarily
            self.uploaded_datasets[dataset_id] = {
                'filename': file.filename,
                'dataset_type': dataset_type,
                'parsed_data': parsed_data,
                'uploaded_at': None
            }
            
            # Persist to disk
            self._persist_dataset(dataset_id)
            
            return {
                'dataset_id': dataset_id,
                'filename': file.filename,
                'total_sessions': parsed_data['total_sessions'],
                'total_events': parsed_data['total_events'],
                'dataset_info': parsed_data.get('dataset_info', {})
            }
            
        except Exception as e:
            raise Exception(f"Failed to upload dataset: {str(e)}")
    
    async def start_annotation_job(
        self,
        dataset_id: str,
        llm_config: Dict[str, Any],
        dataset_name: str = "dataset",
        resume_job_id: Optional[str] = None,
        *,
        on_terminal: Optional[Callable[..., None]] = None,
    ) -> Dict[str, Any]:
        """Start annotation job for uploaded dataset"""
        
        if dataset_id not in self.uploaded_datasets:
            raise ValueError(f"Dataset {dataset_id} not found")
        
        if resume_job_id:
            job = await self.resume_job(str(uuid.UUID(resume_job_id)), dataset_id, llm_config, on_terminal=on_terminal)
            return {**job, 'dataset_name': dataset_name}
        
        # Debug: Log received config
        print(f"[DEBUG] Received llm_config keys: {list(llm_config.keys())}")
        print(f"[DEBUG] custom_endpoints in config: {len(llm_config.get('custom_endpoints') or [])}")
        print(f"[DEBUG] Received llm_config keys: {list(llm_config.keys())}")
        print(f"[DEBUG] analyst_model: {llm_config.get('analyst_model', 'NOT SET')}")
        print(f"[DEBUG] critic_model: {llm_config.get('critic_model', 'NOT SET')}")
        print(f"[DEBUG] judge_model: {llm_config.get('judge_model', 'NOT SET')}")
        print(f"[DEBUG] has_anthropic_api_key: {bool(llm_config.get('anthropic_api_key'))}")
        print(f"[DEBUG] has_openai_api_key: {bool(llm_config.get('openai_api_key'))}")
        print(f"[DEBUG] has_google_api_key: {bool(llm_config.get('google_api_key'))}")
        print(f"[DEBUG] has_mistral_api_key: {bool(llm_config.get('mistral_api_key'))}")
        
        config = make_config(llm_config)
        
        # Create orchestrator
        job_id = str(uuid.uuid4())
        inside(self.output_dir, job_id, f"{dataset_name}_cognitive_traces.csv")
        
        # Get sessions
        dataset = self.uploaded_datasets[dataset_id]
        sessions = dataset['parsed_data']['sessions']
        session_ids = [s['session_id'] for s in sessions]
        
        # A job does each id once, so it would leave out the second of two different sessions
        first = {}
        for s in sessions:
            if first.setdefault(s['session_id'], s) != s:
                raise ValueError(
                    "Two different sessions in this file have the session_id "
                    f"{str(s['session_id'])[:100]}. Please give each session its own."
                )

        orchestrator = AnnotationOrchestrator(config)
        orchestrator.session_ids = session_ids  # Store in orchestrator for status retrieval
        orchestrator.dataset_id = dataset_id
        orchestrator.dataset_digest = digest(sessions)
        make_room(self.active_jobs)
        make_space(self.output_dir, [*in_use(self.active_jobs), job_id, dataset_id])
        self.active_jobs[job_id] = orchestrator  # last, so that a job that cannot start takes no place
        
        self._run(orchestrator, sessions, job_id, dataset_name, on_terminal)

        return {
            'job_id': job_id,
            'status': 'started',
            'total_sessions': len(sessions),
            'dataset_name': dataset_name,
            'session_ids': session_ids
        }
    
    def _run(self, orchestrator, sessions, job_id, dataset_name, on_terminal):
        orchestrator.progress['status'] = 'processing'  # before the thread starts, so that a second request finds the job running
        # Start annotation in a background thread to avoid blocking the event loop.
        # After the run ends (success or failure), invoke the optional on_terminal
        # callback so the API layer can mirror the final state into the DB.
        def _run_annotation():
            try:
                summary = asyncio.run(orchestrator.annotate_dataset(sessions, job_id, dataset_name))
                if on_terminal is not None:
                    try:
                        on_terminal(
                            job_id=job_id,
                            status=summary.get('status', 'completed'),
                            completed_sessions=summary.get('completed_sessions', 0),
                            flagged_count=len(summary.get('flagged_sessions', [])),
                            error_message=None,
                        )
                    except Exception as hook_err:
                        print(f"[WARN] on_terminal hook failed (non-fatal): {hook_err}")
            except Exception as run_err:
                print(f"[ERROR] Annotation job {job_id} crashed: {plain_error(run_err)}")
                orchestrator.progress['status'] = 'failed'
                if on_terminal is not None:
                    try:
                        on_terminal(
                            job_id=job_id,
                            status='failed',
                            completed_sessions=0,
                            flagged_count=0,
                            error_message=plain_error(run_err),
                        )
                    except Exception:
                        pass

        thread = threading.Thread(target=_run_annotation, daemon=True)
        thread.start()

    async def get_dataset_info(self, dataset_id: str, page: int = 1, limit: int = 10) -> Dict[str, Any]:
        """Get dataset information with paginated session preview"""
        if dataset_id not in self.uploaded_datasets:
            raise ValueError(f"Dataset {dataset_id} not found")
        
        dataset = self.uploaded_datasets[dataset_id]
        parsed_data = dataset['parsed_data']
        sessions = parsed_data['sessions']
        
        # Calculate pagination
        total_sessions = len(sessions)
        start_idx = (page - 1) * limit
        end_idx = min(start_idx + limit, total_sessions)
        
        # Get paginated sessions (with limited events per session for preview)
        preview_sessions = []
        for session in sessions[start_idx:end_idx]:
            preview_session = {
                'session_id': session['session_id'],
                'num_events': session.get('num_events', len(session.get('events', []))),
                'start_time': session.get('start_time', ''),
                'end_time': session.get('end_time', ''),
                # Include only first 3 events for preview
                'events_preview': session.get('events', [])[:3]
            }
            preview_sessions.append(preview_session)
        
        return {
            'dataset_id': dataset_id,
            'filename': dataset['filename'],
            'total_sessions': total_sessions,
            'total_events': parsed_data.get('total_events', 0),
            'dataset_info': parsed_data.get('dataset_info', {}),
            'page': page,
            'limit': limit,
            'total_pages': (total_sessions + limit - 1) // limit,
            'sessions': preview_sessions
        }

    async def annotate_session(self, request: AnnotationRequest) -> Dict[str, Any]:
        """Annotate a single session"""
        # Create temporary config and orchestrator
        config = LLMConfig()
        orchestrator = AnnotationOrchestrator(config)
        
        session = {
            'session_id': request.session_id,
            'events': [event.dict() for event in request.events]
        }
        
        result = await orchestrator._annotate_session(session, "single_session")
        
        return {
            "session_id": request.session_id,
            "annotated_events": result['annotated_events'],
            "processing_time": 0.0,
            "flagged_for_review": result['flagged_for_review']
        }
    
    async def batch_annotate(self, request: BatchAnnotationRequest) -> str:
        """Submit batch annotation job"""
        # TODO: Implement batch annotation
        return "job_123"
    
    async def get_job_status(self, job_id: str) -> Dict[str, Any]:
        """Get batch job status (from active jobs or checkpoint)"""
        
        # Check active jobs first
        if job_id in self.active_jobs:
            orchestrator = self.active_jobs[job_id]
            progress = orchestrator.get_progress()
            
            # Get completed session IDs from checkpoint if available
            checkpoint_path = inside(self.checkpoint_dir, f"{job_id}_checkpoint.json")
            completed_session_ids = []
            if checkpoint_path.exists():
                try:
                    with open(checkpoint_path, 'r') as f:
                        checkpoint = json.load(f)
                        completed_session_ids = checkpoint.get('completed_sessions', [])
                except Exception:
                    pass
            
            # Check if checkpoint has saved config
            has_saved_config = False
            if checkpoint_path.exists():
                try:
                    with open(checkpoint_path, 'r') as f:
                        checkpoint_data = json.load(f)
                        has_saved_config = bool(checkpoint_data.get('config'))  # only whether there is one
                except Exception:
                    pass
            
            status_response = {
                "job_id": job_id,
                "status": progress['status'],
                "total_sessions": progress['total_sessions'],
                "completed_sessions": progress['completed_sessions'],
                "current_session": progress['current_session'],
                "progress_percentage": (
                    progress['completed_sessions'] / progress['total_sessions'] * 100
                    if progress['total_sessions'] > 0 else 0
                ),
                "errors": progress['errors'],
                "stop_requested": progress.get('stop_requested', False),
                "session_ids": getattr(orchestrator, 'session_ids', []),
                "completed_session_ids": completed_session_ids,  # List of completed session IDs
                "flagged_sessions": progress.get('flagged_sessions', []),
                "session_event_counts": getattr(orchestrator, 'session_event_counts', {}),
                "has_saved_config": has_saved_config,  # Whether checkpoint has LLM config
                # Diagnostics for disagreement model
                "disagreement_model": {
                    "loaded": getattr(orchestrator, 'similarity_model_loaded', False),
                    "error": getattr(orchestrator, 'similarity_model_error', None)
                }
            }
            
            return status_response
        
        # Check checkpoint file for completed/stopped jobs
        checkpoint_path = inside(self.checkpoint_dir, f"{job_id}_checkpoint.json")
        if checkpoint_path.exists():
            try:
                with open(checkpoint_path, 'r') as f:
                    checkpoint = json.load(f)
                
                progress = checkpoint.get('progress', {})
                completed_sessions = checkpoint.get('completed_sessions', [])
                
                # Check if there's a summary file (job completed)
                job_dir = inside(self.output_dir, job_id)
                summary_files = list(job_dir.glob('*_summary.json')) if job_dir.exists() else []
                
                # Older checkpoints do not have the full list
                all_session_ids = checkpoint.get('session_ids') or completed_sessions
                
                # Determine status based on whether all sessions are done
                if summary_files:
                    # Check summary for actual completion status
                    with open(summary_files[0], 'r') as f:
                        summary = json.load(f)
                    total_sessions = summary.get('total_sessions', len(all_session_ids))
                    flagged_sessions = progress.get('flagged_sessions', summary.get('flagged_sessions', []))  # a resumed job writes its summary only at its end
                    
                    # Check if truly completed (all sessions done)
                    if len(completed_sessions) >= total_sessions:
                        status = 'completed'
                    else:
                        status = 'stopped'  # Paused with remaining sessions
                else:
                    # Job was stopped or is incomplete
                    status = progress.get('status', 'stopped')
                    if status.startswith('processing'):
                        status = 'stopped'  # the service restarted, so nothing works on the job
                    total_sessions = progress.get('total_sessions', len(all_session_ids))
                    flagged_sessions = progress.get('flagged_sessions', [])
                
                # Check if checkpoint has saved config
                has_saved_config = bool(checkpoint.get('config'))
                
                status_response = {
                    "job_id": job_id,
                    "status": status,
                    "total_sessions": total_sessions,
                    "completed_sessions": len(completed_sessions),
                    "current_session": None,
                    "progress_percentage": (
                        len(completed_sessions) / total_sessions * 100
                        if total_sessions > 0 else 0
                    ),
                    "errors": progress.get('errors', []),
                    "stop_requested": False,
                    "session_ids": all_session_ids,  # Full list of all sessions
                    "completed_session_ids": completed_sessions,  # List of completed session IDs
                    "flagged_sessions": flagged_sessions,
                    "session_event_counts": {},
                    "has_saved_config": has_saved_config,  # Whether checkpoint has LLM config
                    "disagreement_model": {
                        "loaded": False,
                        "error": None
                    }
                }
                
                return status_response
            except Exception as e:
                print(f"[ERROR] Failed to load checkpoint for job {job_id}: {e}")
        
        raise ValueError(f"Job {job_id} not found")
    
    def get_report(self, job_id: str) -> Optional[Dict[str, Any]]:
        """
        The summary of a job from its checkpoint, which is saved together with the last session.

        The summary file comes after it, so it is missing or old when the service ends in between.
        None for a running job and for checkpoints of earlier versions, which say less.
        """
        if job_id in running(self.active_jobs):
            return None
        try:
            path = inside(self.checkpoint_dir, f"{job_id}_checkpoint.json")
            checkpoint = json.loads(path.read_text())
            progress, done = checkpoint['progress'], len(checkpoint['completed_sessions'])
            completed = progress['status'] == 'completed'
            return {
                'job_id': job_id,
                'dataset_name': checkpoint['dataset_name'],
                'total_sessions': progress['total_sessions'],
                'completed_sessions': done,
                'remaining_sessions': progress['total_sessions'] - done,
                'flagged_sessions': progress['flagged_sessions'],
                'errors': progress['errors'],
                'status': 'completed' if completed else 'stopped',
                'stopped': not completed,
                'completed_at': checkpoint['timestamp']
            }
        except (OSError, ValueError, KeyError):
            return None

    async def get_session_log(self, job_id: str, session_id: str) -> Optional[Dict[str, Any]]:
        """Get detailed log for a specific session (from active job or saved logs)"""
        
        # Check active jobs first
        if job_id in self.active_jobs:
            orchestrator = self.active_jobs[job_id]
            return orchestrator.get_session_log(session_id, job_id)
        
        # Check saved log files for completed jobs
        log_file = inside(self.output_dir, job_id, "logs", f"{session_id}_log.json")
        
        if log_file.exists():
            try:
                with open(log_file, 'r') as f:
                    return json.load(f)
            except Exception as e:
                print(f"[ERROR] Failed to load log for session {session_id}: {e}")
        
        raise ValueError(f"Log for session {session_id} in job {job_id} not found")
    
    async def stop_job(self, job_id: str) -> Dict[str, Any]:
        """Request a job to stop gracefully"""
        if job_id not in self.active_jobs:
            raise ValueError(f"Job {job_id} not found")
        
        orchestrator = self.active_jobs[job_id]
        orchestrator.request_stop()
        
        return {
            "job_id": job_id,
            "status": "stop_requested",
            "message": "Stop request sent. The job will complete the current session and then stop."
        }
    
    async def resume_job(
        self,
        job_id: str,
        dataset_id: Optional[str] = None,
        llm_config_dict: Optional[Dict[str, Any]] = None,
        *,
        on_terminal: Optional[Callable[..., None]] = None,
    ) -> Dict[str, Any]:
        """Resume a paused or stopped job from checkpoint"""
        
        # Check if job is already running
        if job_id in self.active_jobs:
            orchestrator = self.active_jobs[job_id]
            progress = orchestrator.get_progress()
            if progress['status'] not in ['stopped', 'idle']:
                raise ValueError(f"Job {job_id} is already running")
        
        # Check for checkpoint
        checkpoint_path = inside(self.checkpoint_dir, f"{job_id}_checkpoint.json")
        if not checkpoint_path.exists():
            raise ValueError(f"No checkpoint found for job {job_id}")
        
        # Load checkpoint to get job details
        with open(checkpoint_path, 'r') as f:
            checkpoint = json.load(f)
        
        # Jobs from before the checkpoint had the name of the dataset have it in their summary
        dataset_name = checkpoint.get('dataset_name')
        if not dataset_name:
            summary_files = list(inside(self.output_dir, job_id).glob('*_summary.json'))
            if not summary_files:
                raise ValueError(f"Cannot resume job {job_id}: missing job metadata")
            with open(summary_files[0], 'r') as f:
                dataset_name = json.load(f).get('dataset_name', 'dataset')
        
        # The dataset that the job was started with, or the same file uploaded again.
        dataset_id = dataset_id or checkpoint.get('dataset_id')
        
        if not dataset_id or dataset_id not in self.uploaded_datasets:
            raise ValueError(
                f"Cannot resume job {job_id}: original dataset not found. "
                "Please re-upload the dataset and provide dataset_id when resuming."
            )
        
        found = [s['session_id'] for s in self.uploaded_datasets[dataset_id]['parsed_data']['sessions']]
        if checkpoint.get('session_ids', found) != found or not set(checkpoint.get('completed_sessions', [])) <= set(found):
            raise ValueError("This is not the dataset that the job was started with.")
        if checkpoint.get('dataset_digest') not in (None, digest(self.uploaded_datasets[dataset_id]['parsed_data']['sessions'])):
            raise ValueError("The content of this dataset has changed since the job was started.")
        
        # The settings of the visitor, else those of the job
        config = make_config(llm_config_dict or checkpoint.get('config', {}))
        
        # Create new orchestrator
        orchestrator = AnnotationOrchestrator(config)
        
        # Reset stop flag using the proper method
        orchestrator.reset_stop_flag()
        
        # Get sessions from dataset
        dataset = self.uploaded_datasets[dataset_id]
        sessions = dataset['parsed_data']['sessions']
        session_ids = [s['session_id'] for s in sessions]
        
        # Store session list
        orchestrator.session_ids = session_ids
        orchestrator.dataset_id = dataset_id
        orchestrator.dataset_digest = digest(sessions)
        make_room(self.active_jobs)
        make_space(self.output_dir, [*in_use(self.active_jobs), job_id, dataset_id])
        self.active_jobs[job_id] = orchestrator  # last, so that a job that cannot start takes no place
        
        self._run(orchestrator, sessions, job_id, dataset_name, on_terminal)
        
        return {
            'job_id': job_id,
            'status': 'resumed',
            'message': 'Job resumed from checkpoint',
            'total_sessions': len(sessions),
            'completed_sessions': len(checkpoint.get('completed_sessions', [])),
            'session_ids': session_ids
        }