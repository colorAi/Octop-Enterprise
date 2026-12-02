"""A desktop connection may detach without cancelling its provider request."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from functools import partial

from octop.infra.company_runtime import (
    MODEL_RESUME_WINDOW_SECONDS,
    MODEL_STREAM_READ_TIMEOUT_SECONDS,
)
from octop.infra.db.repos.company_runtime import CompanyRuntimeRepo, RuntimeConflict
from octop.infra.utils.asyncio import offload

# Keep only the current page in worker memory. Long replies use the task receipt store.
PAGE_FRAMES = 128


@dataclass
class _Stream:
    digest: str
    lines: list[str] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    finished: bool = False
    error: str = ""
    pages: int = 0

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()


class ModelStreams:
    """Share a live producer on this worker and its final receipt across workers."""

    def __init__(self) -> None:
        self.live: dict[tuple[str, str], _Stream] = {}
        self.producers: dict[tuple[str, str], asyncio.Task[None]] = {}

    @staticmethod
    def failure_frame(seq: int, reason: str) -> str:
        return json.dumps({"seq": seq, "chunk": {"error": reason, "retryable": False}}) + "\n"

    async def read(
        self,
        repo: CompanyRuntimeRepo,
        task: str,
        stream_id: str,
        after: int,
        request: str,
        source: Callable[[], AsyncGenerator[str, None]],
    ) -> AsyncGenerator[str, None]:
        key = (task, "model-stream:" + stream_id)
        digest = hashlib.sha256(request.encode()).hexdigest()
        current = self.live.get(key)
        if current is None:
            current = self.live[key] = _Stream(digest)
            producer = self.producers[key] = asyncio.create_task(
                self.produce(repo, key, current, source, resume=after > 0)
            )
            producer.add_done_callback(partial(self._finish, key))
        elif current.digest != digest:
            yield self.failure_frame(after + 1, "operation_identity_conflict")
            return
        while True:
            page, offset = divmod(after, PAGE_FRAMES)
            if page < current.pages:
                saved = await offload(repo.operation, task, f"{key[1]}:page:{page}")
                if not saved:
                    yield self.failure_frame(after + 1, "company_model_stream_interrupted")
                    return
                lines = json.loads(saved["result_json"])
            else:
                lines = current.lines if page == current.pages else []
            if offset < len(lines):
                for line in lines[offset:]:
                    after += 1
                    yield f'{{"seq":{after},"chunk":{line}}}\n'
                continue
            if current.finished:
                if current.error or after != current.pages * PAGE_FRAMES + len(current.lines):
                    reason = current.error or "company_model_invalid_cursor"
                    yield self.failure_frame(after + 1, reason)
                else:
                    yield json.dumps({"seq": after + 1, "done": True}) + "\n"
                return
            await current.changed.wait()

    async def produce(
        self,
        repo: CompanyRuntimeRepo,
        key: tuple[str, str],
        current: _Stream,
        source: Callable[[], AsyncGenerator[str, None]],
        *,
        resume: bool,
    ) -> None:
        claimed = False
        try:
            if resume:
                row = await offload(repo.operation, *key)
                if not row or row["request_hash"] != current.digest:
                    raise RuntimeConflict("company_model_stream_not_found")
            else:
                row = await offload(repo.begin_operation, *key, current.digest, require_active=True)
            claimed = row is None
            if row is not None:
                # The producer may live on another worker. Follow its committed pages.
                async with asyncio.timeout(MODEL_RESUME_WINDOW_SECONDS) as wait:
                    while row and row["status"] == "running":
                        if row["result_json"]:
                            pages = json.loads(row["result_json"])["pages"]
                            if pages > current.pages:
                                current.pages = pages
                                current.notify()
                                wait.reschedule(
                                    asyncio.get_running_loop().time() + MODEL_RESUME_WINDOW_SECONDS
                                )
                        await asyncio.sleep(1)
                        row = await offload(repo.operation, *key)
                if not row or row["status"] != "completed":
                    raise RuntimeConflict("company_model_stream_interrupted")
                receipt = json.loads(row["result_json"])
                current.pages = receipt["pages"]
                current.lines = receipt["tail"]
            else:
                async with aclosing(source()) as chunks:
                    while True:
                        async with asyncio.timeout(MODEL_STREAM_READ_TIMEOUT_SECONDS):
                            line = await anext(chunks, None)
                        if line is None:
                            break
                        current.lines.append(line.rstrip("\n"))
                        current.notify()
                        if len(current.lines) == PAGE_FRAMES:
                            await offload(repo.store_model_page, *key, current.pages, current.lines)
                            current.pages += 1
                            current.lines = []
                            current.notify()
                await offload(
                    repo.finish_operation, *key, {"pages": current.pages, "tail": current.lines}
                )
        except (Exception, asyncio.CancelledError) as exc:
            current.error = (
                str(exc) if isinstance(exc, RuntimeConflict) else "company_model_stream_interrupted"
            )
            if claimed:
                with suppress(Exception):
                    await offload(repo.fail_operation, *key, current.error)

    def _finish(self, key: tuple[str, str], producer: asyncio.Task[None]) -> None:
        # Also wake readers if cancellation happened before produce() started.
        current = self.live.pop(key)
        del self.producers[key]
        if producer.cancelled():
            current.error = "company_model_stream_interrupted"
        current.finished = True
        current.notify()

    async def cancel(self, task_id: str | None = None) -> None:
        tasks = [
            producer
            for (task, _), producer in self.producers.items()
            if task_id is None or task == task_id
        ]
        for producer in tasks:
            producer.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
