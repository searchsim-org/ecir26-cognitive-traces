"""A whole annotation job up to its files, with answers made here instead of a model's."""
import asyncio
import csv
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.endpoints.annotations import annotation_service
from app.main import app
from app.services import annotation_orchestrator, similarity
from app.services.annotation_orchestrator import AnnotationOrchestrator
from app.services.annotation_service import AnnotationService, digest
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


@pytest.fixture
def report(tmp_path, monkeypatch):
    monkeypatch.setattr(annotation_service, "output_dir", tmp_path)
    monkeypatch.setattr(annotation_service, "checkpoint_dir", tmp_path / "checkpoints")
    monkeypatch.setattr("app.api.endpoints.export.DATA_DIR", tmp_path)
    return lambda: TestClient(app).get("/api/v1/export/json?job_id=job1")


@pytest.mark.parametrize("stopped_before", [True, False])
def test_report_is_there_without_the_summary_file(tmp_path, monkeypatch, report, stopped_before):
    if stopped_before:
        _run(tmp_path, stop=True)
        assert (report().json()["status"], report().json()["remaining_sessions"]) == ("stopped", 1)
    write = annotation_orchestrator.write_file

    def full(path, text):
        if path.name.endswith("_summary.json"):
            raise OSError("No space left on device")
        write(path, text)

    monkeypatch.setattr(annotation_orchestrator, "write_file", full)
    with pytest.raises(OSError):  # the job fails, so its owner sees that something is wrong
        _run(tmp_path)
    now = report().json()
    assert now["status"] == "completed" and now["completed_sessions"] == 2
    assert now["remaining_sessions"] == 0 and now["dataset_name"] == "set"
    assert now["flagged_sessions"] == ["s1", "s2"]


def test_report_from_the_checkpoint_says_what_the_summary_file_says(tmp_path, monkeypatch, report):
    summary, _, _ = _run(tmp_path)
    from_checkpoint = report().json()
    assert set(summary) - set(from_checkpoint) == {"output_file", "checkpoint_file"}
    assert all(summary[k] == v for k, v in from_checkpoint.items() if k != "completed_at")
    # a running job and a checkpoint of an earlier version: the file, as it is
    file = tmp_path / "job1" / "set_summary.json"
    file.write_text(json.dumps({"errors": ["only in the file"]}))
    job = SimpleNamespace(progress={"status": "processing s1"})
    monkeypatch.setitem(annotation_service.active_jobs, "job1", job)
    assert report().json() == {"errors": ["only in the file"]}
    annotation_service.active_jobs.pop("job1")
    assert report().json()["errors"] == []
    checkpoint = tmp_path / "checkpoints" / "job1_checkpoint.json"
    fields = json.loads(checkpoint.read_text())
    del fields["dataset_name"]
    checkpoint.write_text(json.dumps(fields))
    assert report().json() == {"errors": ["only in the file"]}
    file.unlink()
    assert report().status_code == 404


def test_two_different_sessions_with_one_id_do_not_start(tmp_path, monkeypatch):
    # nothing here may tidy up the real data folder
    monkeypatch.setattr("app.services.annotation_service.make_space", lambda *_: None)
    service = AnnotationService()
    service.output_dir = service.checkpoint_dir = service.datasets_dir = tmp_path
    monkeypatch.setattr(service, "_run", lambda *_: None)

    def start(sessions):
        service.uploaded_datasets["set"] = {"parsed_data": {"sessions": sessions}}
        return asyncio.run(service.start_annotation_job("set", {}))

    with pytest.raises(ValueError, match="Two different sessions .* have the session_id s1"):
        start(SESSIONS + [{**SESSIONS[0], "events": []}])
    assert start(SESSIONS + SESSIONS[:1])["status"] == "started"  # the same one twice does no harm


def test_digest_tells_datasets_apart():
    changed = json.loads(json.dumps(SESSIONS))
    assert digest(changed) == digest(SESSIONS)
    changed[0]["events"][0]["content"] = "something else"
    assert digest(changed) != digest(SESSIONS)
