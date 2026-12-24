"""A whole annotation job up to its files, with answers made here instead of a model's."""
import asyncio
import csv
import json

import pytest

from app.services import similarity
from app.services.annotation_orchestrator import AnnotationOrchestrator
from app.services.annotation_service import digest
from app.services.llm_agents import LLMConfig

SESSIONS = [
    {"session_id": s, "events": [{"event_id": f"{s}-{n}", "timestamp": "2025-01-01T00:00:00", "action_type": "QUERY",
                                  "content": f"query {n}, with a comma\nand a line"} for n in range(2)]}
    for s in ("s1", "s2")
]


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.setattr(similarity, "load", lambda: None)
    monkeypatch.setattr(similarity, "similarity", lambda a, b: 0.0)


class Agent:
    def __init__(self, label, reason, orchestrator=None):
        self.label, self.reason, self.orchestrator = label, reason, orchestrator

    async def _answer(self, events, *_):
        if self.reason == "broken" and events[0]["event_id"].startswith("s1"):
            raise RuntimeError("the model does not answer")
        if self.orchestrator:  # a visitor presses stop while the session is annotated
            self.orchestrator.progress["stop_requested"] = True
        return {"elapsed_time": 0, "decisions": [
            {"event_id": e["event_id"], "label": self.label, "final_label": self.label, "agreement": 0,
             "justification": self.reason, "confidence": 0.9} for e in events]}

    analyze = review = decide = _answer


def _run(folder, sessions=SESSIONS, stop=False, broken=False):
    job = AnnotationOrchestrator(LLMConfig(openai_api_key="key-of-this-job"), str(folder), str(folder / "checkpoints"))
    job.analyst, job.critic = Agent("Following", "The query repeats words of the last result"), Agent("Leaving", "broken" if broken else "Bread needs an hour in the oven")
    job.judge = Agent("Following", "The analyst is right", job if stop else None)
    summary = asyncio.run(job.annotate_dataset(sessions, "job1", "set"))
    with open(folder / "job1" / "set_cognitive_traces.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return summary, rows, (folder / "checkpoints" / "job1_checkpoint.json").read_text()


def test_finished_job_has_all_results(tmp_path):
    summary, rows, checkpoint = _run(tmp_path)
    assert summary["status"] == "completed" and summary["completed_sessions"] == 2 and summary["errors"] == []
    assert [r["event_id"] for r in rows] == ["s1-0", "s1-1", "s2-0", "s2-1"]
    assert {r["cognitive_label"] for r in rows} == {"Following"}
    assert len(json.loads((tmp_path / "job1" / "logs" / "s2_log.json").read_text())["events"]) == 2
    assert "key-of-this-job" not in checkpoint


def test_stopped_job_goes_on(tmp_path):
    first, rows, checkpoint = _run(tmp_path, stop=True)
    assert first["status"] == "stopped" and first["completed_sessions"] == 1 and len(rows) == 2
    assert "key-of-this-job" in checkpoint
    second, rows, _ = _run(tmp_path)
    assert second["status"] == "completed" and second["completed_sessions"] == 2 and second["errors"] == []
    assert [r["session_id"] for r in rows] == ["s1", "s1", "s2", "s2"]
    assert first["flagged_sessions"] == ["s1"] and second["flagged_sessions"] == ["s1", "s2"]


def test_job_with_a_failed_session_can_go_on(tmp_path):
    first, rows, checkpoint = _run(tmp_path, broken=True)
    assert first["status"] == "stopped" and first["completed_sessions"] == 1 and len(first["errors"]) == 1
    assert {r["session_id"] for r in rows} == {"s2"} and "key-of-this-job" in checkpoint
    second, rows, checkpoint = _run(tmp_path)
    assert second["status"] == "completed" and {r["session_id"] for r in rows} == {"s1", "s2"}
    assert "key-of-this-job" not in checkpoint


def test_end_is_saved_with_the_last_session(tmp_path, monkeypatch):
    saved, save = [], AnnotationOrchestrator._save_checkpoint

    def note(self, path, done, progress, keep_keys=True):
        saved.append((len(done), progress["status"].split()[0], keep_keys))
        save(self, path, done, progress, keep_keys)

    monkeypatch.setattr(AnnotationOrchestrator, "_save_checkpoint", note)
    _run(tmp_path, SESSIONS + SESSIONS[:1])  # one session is in the file twice
    assert saved == [(0, "processing", True), (1, "processing", True), (2, "completed", False), (2, "completed", False)]


def test_digest_tells_datasets_apart():
    changed = json.loads(json.dumps(SESSIONS))
    assert digest(changed) == digest(SESSIONS)
    changed[0]["events"][0]["content"] = "something else"
    assert digest(changed) != digest(SESSIONS)
