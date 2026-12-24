"""Checks on values that come from visitors: file names, addresses, how much runs at once."""

import ipaddress
import os
import re
import shutil
import socket
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from app.core.config import settings

# Held while a results file changes: a job adds sessions in its own thread while a visitor corrects others.
# One lock serves all jobs. Use one per job if corrections ever have to wait too long.
results_lock = threading.Lock()


def one_change_at_a_time():
    """For the routes that change results: Depends(one_change_at_a_time)."""
    with results_lock:
        yield


MAX_RUNNING_JOBS = 5  # annotation jobs at the same time, for all visitors together
MAX_KEPT_JOBS = 30  # finished jobs kept in memory; older ones are read from disk
MAX_KEPT_DATASETS = 2  # the same for uploaded datasets: one of 25 MB takes about 60 MB of memory


def inside(folder: Path, *parts: str) -> Path:
    """The path folder/parts, or ValueError when a part (a job id, a session id, a dataset name) leads out of the
    folder before it."""
    path = folder.resolve()
    for part in parts:
        parent, path = path, path.joinpath(part).resolve()
        if path == parent or not path.is_relative_to(parent):
            raise ValueError("Invalid name")
    return path


class BodyLimit:
    """Reads at most the largest upload and the form around it from one request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        left = settings.MAX_UPLOAD_SIZE + 3 * 1024**2

        async def limited():
            nonlocal left
            message = await receive()
            left -= len(message.get("body", b""))
            if left < 0:
                raise HTTPException(413, f"The request is larger than {settings.MAX_UPLOAD_SIZE // 1024**2} MB")
            return message

        await self.app(scope, limited if scope["type"] == "http" else receive, send)


class BoundedStream(httpx.AsyncByteStream):
    """Reads at most 10 MB. Callers put a time limit around the whole request: asyncio.timeout."""

    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        left = 10 * 1024**2
        async for chunk in self.stream:
            left -= len(chunk)
            if left < 0:
                raise httpx.ReadError("The answer of the endpoint is too large")
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


async def bound(response: httpx.Response) -> None:
    if response.headers.get("content-encoding", "identity") != "identity":  # its size would only show after unpacking
        raise httpx.DecodingError("The endpoint sent a compressed answer")
    response.stream = BoundedStream(response.stream)


def bounded_async_client(**options) -> httpx.AsyncClient:
    """For every address that a visitor chose: the answer is read with a limit."""
    return httpx.AsyncClient(headers={"Accept-Encoding": "identity"}, event_hooks={"response": [bound]}, **options)


def plain_error(error: Exception) -> str:
    """The text of an error without addresses and keys, for the log and for the visitor."""
    return re.sub(r"https?://\S+|\b(sk|key|AIza)[\w*-]{6,}", "...", f"{type(error).__name__}: {error}")[:300]


def public_url(url: str) -> str:
    """Returns url when it is an address on the internet, else raises ValueError.

    Local development may also use this machine and private networks (ALLOW_LOCAL_MODELS, on by default). Turn that off
    on a public server.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("The address must start with http:// or https://")
    if settings.ALLOW_LOCAL_MODELS:
        return url
    try:
        found = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("The address was not found")
    if not all(ipaddress.ip_address(entry[4][0].split("%")[0]).is_global for entry in found):
        raise ValueError("The address must be reachable on the internet")
    return url


def write_file(path: Path, text: str) -> None:
    """Replaces the file at once: when the disk is full or the service stops, the old one stays whole."""
    new = path.with_name(path.name + ".new")
    try:
        new.write_text(text, encoding="utf-8", newline="")
        os.replace(new, path)
    finally:
        new.unlink(missing_ok=True)


def free_mb(data: Path) -> int:
    return shutil.disk_usage(data).free // 1024**2


def make_space(data: Path, busy=()) -> None:
    """Raises when the disk is nearly full. With DATA_BUDGET_MB, first deletes the oldest uploads and results of visitors.
    busy: ids of the jobs that run, and of the job and the upload this is for."""
    if settings.DATA_BUDGET_MB:
        budget = settings.DATA_BUDGET_MB * 1024**2
        keep = datetime.fromisoformat(settings.DATA_KEEP_BEFORE).timestamp() if settings.DATA_KEEP_BEFORE else 0
        found = []  # uploads, checkpoints, and the folder of each job, which has a checkpoint or an id for its name
        for path in [*(data / "uploaded_datasets").glob("*.json"), *(data / "checkpoints").glob("*.json"),
                     *(p for p in data.iterdir() if p.is_dir() and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", p.name))]:
            files = [path] if path.is_file() else [f for f in path.rglob("*") if f.is_file()]
            found.append((max((f.stat().st_mtime for f in files), default=path.stat().st_mtime), path, sum(f.stat().st_size for f in files)))
        for changed, path, size in sorted(found, reverse=True):
            budget -= size
            if budget < 0 and changed >= keep and not any(path.name.startswith(job) for job in busy):
                shutil.rmtree(path) if path.is_dir() else path.unlink()
    if free_mb(data) < 300:
        raise ValueError("The storage of this server is full. Please tell its owner.")


def in_use(jobs: dict) -> list:
    """The ids of all running jobs and of their uploads."""
    return [name for key in running(jobs) for name in (key, getattr(jobs[key], "dataset_id", None)) if name]


def running(jobs: dict) -> list:
    return [key for key, job in jobs.items() if job.progress["status"] not in ("completed", "stopped", "failed")]


def make_room(jobs: dict) -> None:
    """Refuses a new job while MAX_RUNNING_JOBS run, and forgets the oldest finished ones."""
    busy = running(jobs)
    done = [key for key in jobs if key not in busy]
    if len(busy) >= MAX_RUNNING_JOBS:
        raise RuntimeError("Other annotation jobs are running. Try again in a few minutes.")
    for key in done[: max(0, len(jobs) - MAX_KEPT_JOBS + 1)]:
        del jobs[key]
