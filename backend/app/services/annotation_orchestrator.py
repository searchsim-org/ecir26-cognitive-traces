"""
Annotation orchestrator with progress tracking, checkpoints, and incremental writing
"""

import asyncio
import csv
import io
import json
import os
from datetime import datetime
from typing import List, Dict, Any, Optional
from pathlib import Path

from app.services import similarity
from app.core.guards import free_mb, inside, plain_error, results_lock, write_file
from app.services.config_sanitizer import strip_secrets
from app.services.llm_agents import AnalystAgent, CriticAgent, JudgeAgent, LLMConfig, SessionHandlingStrategy


def drop_unfinished(output_file: Path, completed_sessions) -> None:
    """Takes sessions out of the results that the checkpoint does not know: the service stopped between the two files."""
    done = {str(session_id) for session_id in completed_sessions}
    with results_lock, open(output_file, newline='', encoding='utf-8') as f:
        rows = list(csv.reader(f))
        kept = rows[:1] + [row for row in rows[1:] if row and row[0] in done]
        if len(kept) < len(rows):
            text = io.StringIO(newline='')
            csv.writer(text).writerows(kept)
            write_file(output_file, text.getvalue())


class AnnotationOrchestrator:
    """Orchestrates the multi-agent annotation process with progress tracking"""
    
    def __init__(
        self,
        config: LLMConfig,
        output_dir: str = "data",
        checkpoint_dir: str = "data/checkpoints"
    ):
        self.config = config
        
        # Get project root (one level up from backend directory)
        backend_dir = Path(__file__).resolve().parent.parent.parent  # Goes up to backend/
        project_root = backend_dir.parent  # Goes up to project root
        
        # Use absolute paths from project root
        self.output_dir = (project_root / output_dir).resolve()
        self.checkpoint_dir = (project_root / checkpoint_dir).resolve()
        
        # Create directories
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoint_dir.mkdir(parents=True, exist_ok=True)
        
        print(f"[INFO] Project root: {project_root}")
        print(f"[INFO] Data output directory: {self.output_dir}")
        
        # Initialize agents
        self.analyst = AnalystAgent(config)
        self.critic = CriticAgent(config)
        self.judge = JudgeAgent(config)
        
        # For semantic similarity comparison
        self.similarity_model_loaded: bool = False
        self.similarity_model_error: Optional[str] = None
        
        # Progress tracking
        self.progress = {
            'total_sessions': 0,
            'completed_sessions': 0,
            'current_session': None,
            'status': 'idle',
            'errors': [],
            'stop_requested': False,
            'flagged_sessions': []
        }
        
        # Set by the service, for the checkpoint
        self.dataset_id: Optional[str] = None
        self.dataset_digest: Optional[str] = None
        self.session_ids: List[str] = []
        # Session event counts (session_id -> number of events)
        self.session_event_counts = {}
    
    async def annotate_dataset(
        self,
        sessions: List[Dict[str, Any]],
        job_id: str,
        dataset_name: str = "dataset"
    ) -> Dict[str, Any]:
        """
        Annotate entire dataset with progress tracking and checkpointing
        
        Args:
            sessions: List of sessions to annotate
            job_id: Unique job identifier
            dataset_name: Name for output files
            
        Returns:
            Job completion status and output file path
        """
        self.progress['total_sessions'] = len(sessions)
        self.progress['status'] = 'processing'
        self.dataset_name = dataset_name
        
        # Check for existing checkpoint
        checkpoint_path = inside(self.checkpoint_dir, f"{job_id}_checkpoint.json")
        completed_session_ids = set()
        
        if checkpoint_path.exists():
            checkpoint = self._load_checkpoint(checkpoint_path)
            completed_session_ids = set(checkpoint.get('completed_sessions', []))
            self.progress['completed_sessions'] = len(completed_session_ids)
            self.progress['flagged_sessions'] = [s for s in checkpoint.get('progress', {}).get('flagged_sessions', []) if s in completed_session_ids]
        
        # Create job-specific directory
        job_dir = inside(self.output_dir, job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        
        # Create logs directory for this job
        logs_dir = job_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        
        # Output file for incremental writing
        output_file = inside(job_dir, f"{dataset_name}_cognitive_traces.csv")
        
        # Write CSV header if file doesn't exist
        if not output_file.exists():
            self._write_csv_header(output_file)
        elif checkpoint_path.exists():
            drop_unfinished(output_file, completed_session_ids)
        
        print(f"[INFO] Output directory: {job_dir}")
        print(f"[INFO] Output file: {output_file}")
        print(f"[INFO] Logs directory: {logs_dir}")
        
        def save():
            # The last session and the end of the job are saved together. A completed job needs no keys any more
            done = completed_session_ids >= {s['session_id'] for s in sessions}
            if done:
                self.progress.update(status='completed', current_session=None)
            self._save_checkpoint(checkpoint_path, completed_session_ids, self.progress, keep_keys=not done)
        
        # From the start on, so that a job can be resumed that stops during its first session
        save()
        
        # Process each session
        flagged_sessions = self.progress['flagged_sessions'].copy()
        
        for session in sessions:
            # A nearly full disk stops the job like a visitor does: what is done is saved and it can be resumed
            if free_mb(self.output_dir) < 100:
                self.progress['errors'].append("Stopped: the storage of this server is full. Please tell its owner.")
                self.progress['stop_requested'] = True
            
            # Check if stop was requested
            if self.progress['stop_requested']:
                print(f"[INFO] Stop requested. Stopping annotation job {job_id}")
                self.progress['status'] = 'stopped'
                self.progress['current_session'] = None
                break
            
            session_id = session['session_id']
            
            # Skip if already completed
            if session_id in completed_session_ids:
                continue
            
            try:
                self.progress['current_session'] = session_id
                self.progress['status'] = f'processing {session_id}'
                
                # Record event count for UI
                try:
                    self.session_event_counts[session_id] = len(session.get('events', []))
                except Exception:
                    self.session_event_counts[session_id] = 0

                # Annotate session
                result = await self._annotate_session(session, job_id, logs_dir)
                
                # Write results incrementally
                self._append_to_csv(output_file, result)
                
                # Check for disagreements
                if result.get('flagged_for_review'):
                    flagged_sessions.append(session_id)
                    if session_id not in self.progress['flagged_sessions']:
                        self.progress['flagged_sessions'].append(session_id)
                
                # Update progress
                self.progress['completed_sessions'] += 1
                completed_session_ids.add(session_id)
                
                save()
                
            except Exception as e:
                error_msg = f"Error processing session {session_id}: {plain_error(e)}"
                self.progress['errors'].append(error_msg)
                print(f"[ERROR] {error_msg}")
                continue
        
        # A job with a failed session is not completed: it can be resumed and does that session again
        self.progress.update(status='stopped', current_session=None)
        save()  # makes it completed when every session is done
        
        # Create summary file
        summary = {
            'job_id': job_id,
            'dataset_name': dataset_name,
            'total_sessions': self.progress['total_sessions'],
            'completed_sessions': self.progress['completed_sessions'],
            'remaining_sessions': self.progress['total_sessions'] - self.progress['completed_sessions'],
            'flagged_sessions': flagged_sessions,
            'errors': self.progress['errors'],
            'output_file': str(output_file),
            'status': self.progress['status'],
            'stopped': self.progress['status'] == 'stopped',
            'checkpoint_file': str(checkpoint_path) if checkpoint_path.exists() else None,
            'completed_at': datetime.now().isoformat()
        }
        
        summary_file = inside(job_dir, f"{dataset_name}_summary.json")
        write_file(summary_file, json.dumps(summary, indent=2))
        
        print(f"[INFO] Summary saved to: {summary_file}")
        
        return summary
    
    async def _annotate_session(
        self,
        session: Dict[str, Any],
        job_id: str,
        logs_dir: Path
    ) -> Dict[str, Any]:
        """Annotate a single session using multi-agent framework"""
        
        session_id = session['session_id']
        events = session['events']
        
        # Log warning for large sessions
        num_events = len(events)
        if num_events > 50:
            print(f"[WARN] Session {session_id} has {num_events} events - processing may take longer")
        
        # Initialize session log
        log = {
            'session_id': session_id,
            'job_id': job_id,
            'timestamp': datetime.now().isoformat(),
            'events': [],
            'agent_interactions': [],
            'num_events': num_events
        }
        
        try:
            # For sliding window: process ALL events but pass full session for context
            # Agents will handle windowing internally
            # Step 1: Analyst analyzes
            log['agent_interactions'].append({
                'step': 1,
                'agent': 'analyst',
                'status': 'started'
            })
            
            analyst_result = await self.analyst.analyze(events)
            
            log['agent_interactions'][-1].update({
                'status': 'completed',
                'elapsed_time': analyst_result['elapsed_time'],
                'decisions': analyst_result['decisions']
            })
            
            # Step 2: Critic reviews
            log['agent_interactions'].append({
                'step': 2,
                'agent': 'critic',
                'status': 'started'
            })
            
            critic_result = await self.critic.review(events, analyst_result['decisions'])
            
            log['agent_interactions'][-1].update({
                'status': 'completed',
                'elapsed_time': critic_result['elapsed_time'],
                'decisions': critic_result['decisions']
            })
            
            # Calculate disagreement scores
            disagreement_scores = self._calculate_disagreement(
                analyst_result['decisions'],
                critic_result['decisions']
            )
            
            # Step 3: Judge decides
            log['agent_interactions'].append({
                'step': 3,
                'agent': 'judge',
                'status': 'started'
            })
            
            try:
                judge_result = await self.judge.decide(
                    events,
                    analyst_result['decisions'],
                    critic_result['decisions']
                )
                
                log['agent_interactions'][-1].update({
                    'status': 'completed',
                    'elapsed_time': judge_result['elapsed_time'],
                    'decisions': judge_result['decisions']
                })
            except Exception as judge_error:
                # Log judge error but continue with critic decisions
                print(f"[WARN] Session {session_id}: Judge failed with {num_events} events. Error: {str(judge_error)}")
                log['agent_interactions'][-1].update({
                    'status': 'fallback_to_critic',
                    'error': str(judge_error)
                })
                # Use critic decisions as fallback
                judge_result = {
                    'decisions': [
                        {
                            'event_id': d['event_id'],
                            'final_label': d['label'],
                            'justification': f'Judge failed, using critic decision',
                            'confidence': d.get('confidence', 0.5) * 0.8,
                            'flag_for_review': True,
                            'disagreement_score': 0.5
                        }
                        for d in critic_result['decisions']
                    ],
                    'elapsed_time': 0
                }
            
            # Determine if session should be flagged for review
            max_disagreement = max(disagreement_scores) if disagreement_scores else 0
            flagged_for_review = max_disagreement > 0.75  # Top 25% - adjust threshold as needed
            
            # Build annotated events (guard against length mismatches)
            annotated_events = []
            analyst_decisions = analyst_result.get('decisions', [])
            critic_decisions = critic_result.get('decisions', [])
            judge_decisions = judge_result.get('decisions', [])

            for i, event in enumerate(events):
                has_analyst = i < len(analyst_decisions)
                has_critic = i < len(critic_decisions)
                has_judge = i < len(judge_decisions)
                annotated_event = {
                    'session_id': session_id,
                    'event_id': event['event_id'],
                    'timestamp': event['timestamp'],
                    'action_type': event['action_type'],
                    'content': event['content'],
                    'cognitive_label': judge_decisions[i]['final_label'] if has_judge else (critic_decisions[i]['label'] if has_critic else (analyst_decisions[i]['label'] if has_analyst else 'Unknown')),
                    'analyst_label': analyst_decisions[i]['label'] if has_analyst else 'Unknown',
                    'analyst_justification': analyst_decisions[i].get('justification', '') if has_analyst else '',
                    'critic_label': critic_decisions[i]['label'] if has_critic else 'Unknown',
                    'critic_agreement': critic_decisions[i].get('agreement', 0) if has_critic else 0,
                    'critic_justification': critic_decisions[i].get('justification', '') if has_critic else '',
                    'judge_justification': judge_decisions[i].get('justification', '') if has_judge else '',
                    'confidence_score': judge_decisions[i].get('confidence', 0.0) if has_judge else 0.0,
                    'disagreement_score': disagreement_scores[i] if i < len(disagreement_scores) else 0,
                    'flagged_for_review': (disagreement_scores[i] > 0.75) if i < len(disagreement_scores) else False,
                    # Versioning fields for non-destructive overrides
                    'user_override': False,
                    'override_version': 1,
                    'override_timestamp': datetime.now().isoformat()
                }
                annotated_events.append(annotated_event)
            
            log['events'] = annotated_events
            log['flagged_for_review'] = flagged_for_review
            log['max_disagreement'] = max_disagreement
            
            # Save log
            log_file = inside(logs_dir, f"{session_id}_log.json")
            write_file(log_file, json.dumps(log, indent=2))
            
            print(f"[INFO] Saved log to: {log_file}")
            
            return {
                'session_id': session_id,
                'annotated_events': annotated_events,
                'flagged_for_review': flagged_for_review,
                'log': log
            }
            
        except Exception as e:
            log['error'] = str(e)
            log['status'] = 'failed'
            raise
    
    def _calculate_disagreement(
        self,
        analyst_decisions: List[Dict[str, Any]],
        critic_decisions: List[Dict[str, Any]]
    ) -> List[float]:
        """
        Calculate semantic disagreement between Analyst and Critic
        
        Uses sentence embedding similarity between justifications
        Returns disagreement score (0-1, higher = more disagreement)
        """
        try:
            # Lazy load similarity model
            try:
                similarity.load()
                self.similarity_model_loaded = True
                self.similarity_model_error = None
            except Exception as load_err:
                self.similarity_model_loaded = False
                self.similarity_model_error = str(load_err)
                print(f"[DISAGREEMENT][ERROR] Failed to load the sentence model: {load_err}")
                # Early return zeros so pipeline continues without flags
                return [0.0] * len(analyst_decisions)

            disagreement_scores = []

            for analyst, critic in zip(analyst_decisions, critic_decisions):
                # Label disagreement
                label_disagree = 1.0 if analyst['label'] != critic['label'] else 0.0

                # Semantic disagreement in justifications
                analyst_text = analyst['justification']
                critic_text = critic['justification']

                semantic_disagree = 1.0 - similarity.similarity(analyst_text, critic_text)  # Convert similarity to disagreement
                
                # Combined score (weighted)
                total_disagreement = 0.6 * label_disagree + 0.4 * semantic_disagree
                disagreement_scores.append(float(total_disagreement))
            
            return disagreement_scores
            
        except Exception as e:
            print(f"[DISAGREEMENT][ERROR] Error calculating disagreement: {e}")
            return [0.0] * len(analyst_decisions)
    
    def _write_csv_header(self, output_file: Path):
        """Write CSV header"""
        header = [
            'session_id', 'event_id', 'event_timestamp', 'action_type', 'content',
            'cognitive_label', 'analyst_label', 'analyst_justification',
            'critic_label', 'critic_agreement', 'critic_justification',
            'judge_justification', 'confidence_score', 'disagreement_score',
            'flagged_for_review',
            # New versioning/audit columns
            'user_override', 'override_version', 'override_timestamp'
        ]
        
        with open(output_file, 'w') as f:
            f.write(','.join(header) + '\n')
    
    def _append_to_csv(self, output_file: Path, result: Dict[str, Any]):
        """Append annotated events to CSV file"""
        import csv
        
        rows = io.StringIO(newline='')
        writer = csv.writer(rows, quoting=csv.QUOTE_ALL)
        for event in result['annotated_events']:
            row = [
                event['session_id'],
                event['event_id'],
                event['timestamp'],
                event['action_type'],
                event['content'][:500],  # Truncate long content
                event['cognitive_label'],
                event['analyst_label'],
                event['analyst_justification'][:500],
                event['critic_label'],
                event['critic_agreement'],
                event['critic_justification'][:500],
                event['judge_justification'][:500],
                event['confidence_score'],
                event['disagreement_score'],
                event.get('flagged_for_review', False),
                # New versioning/audit columns (with safe defaults)
                event.get('user_override', False),
                event.get('override_version', 1),
                event.get('override_timestamp', datetime.now().isoformat())
            ]
            writer.writerow(row)
        
        with results_lock:
            size = output_file.stat().st_size
            try:
                with open(output_file, 'a', newline='', encoding='utf-8') as f:
                    f.write(rows.getvalue())
            except OSError:
                os.truncate(output_file, size)  # no half session in the results: it is done again after a resume
                raise
    
    def _save_checkpoint(
        self,
        checkpoint_path: Path,
        completed_sessions: set,
        progress: Dict[str, Any],
        keep_keys: bool = True
    ):
        """Save checkpoint for recovery"""
        # All settings, for make_config after a restart
        config_dict = {name: value for name, value in vars(self.config).items() if name != 'custom_endpoint_map'}
        config_dict['session_strategy'] = SessionHandlingStrategy(self.config.session_strategy).value
        
        checkpoint = {
            'dataset_id': self.dataset_id,
            'dataset_digest': self.dataset_digest,
            'dataset_name': self.dataset_name,
            'session_ids': self.session_ids,
            'completed_sessions': list(completed_sessions),
            'progress': progress,
            'config': config_dict if keep_keys else strip_secrets(config_dict),
            'timestamp': datetime.now().isoformat()
        }
        
        write_file(checkpoint_path, json.dumps(checkpoint, indent=2))
    
    def _load_checkpoint(self, checkpoint_path: Path) -> Dict[str, Any]:
        """Load checkpoint"""
        with open(checkpoint_path, 'r') as f:
            return json.load(f)
    
    def get_progress(self) -> Dict[str, Any]:
        """Get current progress"""
        return self.progress.copy()
    
    def get_session_log(self, session_id: str, job_id: str) -> Optional[Dict[str, Any]]:
        """Get log for specific session"""
        # New structure: data/{job_id}/logs/{session_id}_log.json
        log_file = inside(self.output_dir, job_id, "logs", f"{session_id}_log.json")
        if log_file.exists():
            try:
                with open(log_file, 'r') as f:
                    return json.load(f)
            except Exception as e:
                print(f"Error loading log file {log_file}: {e}")
                return None
        
        print(f"[WARN] Log file not found: {log_file}")
        return None
    
    def request_stop(self):
        """Request the annotation job to stop gracefully"""
        self.progress['stop_requested'] = True
        print(f"[INFO] Stop requested for annotation job")
    
    def is_stopped(self) -> bool:
        """Check if the job was stopped"""
        return self.progress['status'] == 'stopped'
    
    def reset_stop_flag(self):
        """Reset the stop flag when resuming a job"""
        self.progress['stop_requested'] = False
        if self.progress['status'] == 'stopped':
            self.progress['status'] = 'processing'
        print(f"[INFO] Stop flag reset, job ready to resume")

