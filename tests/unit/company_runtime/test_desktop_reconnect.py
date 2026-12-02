"""A lost desktop connection must not repeat provider calls or local tool effects."""

import json

import httpx
import pytest
from langchain_core.messages import AIMessageChunk

from .test_resilience import run_turn, runtime_for
from .test_runtime import ToolModel, install_agent


class DroppedAfterFirstLine(httpx.AsyncByteStream):
    def __init__(self, line):
        self.line = line

    async def __aiter__(self):
        yield self.line + b"\n"
        raise httpx.ReadError("simulated Wi-Fi handover")


@pytest.mark.asyncio
async def test_resume_same_model_response_and_run_tool_once(company, tmp_path, monkeypatch):
    server, client, _, _ = company
    install_agent(server)
    provider_calls = []

    class SplitModel(ToolModel):
        async def astream(self, messages):
            provider_calls.append(1)
            yield AIMessageChunk(content="Working. ", id="part")
            async for chunk in super().astream(messages):
                yield chunk

    server.app_runtime.agent_registry.get_agent("expert").model_factory.get_chat_model = (
        lambda ref: SplitModel()
    )
    runtime, events = runtime_for(client, tmp_path)
    client.resumable_models = True
    requests = []
    send = client.http.send

    async def interrupt(request, *args, **kwargs):
        response = await send(request, *args, **kwargs)
        if request.url.path.endswith("/model"):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                line = (await response.aread()).splitlines()[0]
                await response.aclose()
                return httpx.Response(200, stream=DroppedAfterFirstLine(line), request=request)
        return response

    monkeypatch.setattr(client.http, "send", interrupt)
    try:
        await run_turn(runtime)
        assert events[-1]["status"] == "completed", events[-1]
        assert len(provider_calls) == 2  # tool selection, then its result
        assert len(requests) == 3
        assert requests[0]["stream_id"] == requests[1]["stream_id"]
        assert requests[1]["after"] == 1
        assert requests[2]["stream_id"] != requests[0]["stream_id"]
        assert (runtime.workspace / "thread1/report.txt").read_text() == "local report 42"
        assert len(list((runtime.state / "threads/thread1/operations").glob("*.json"))) == 1
    finally:
        await runtime.close()


async def test_detach_before_generation_finishes_and_reattach_on_another_worker(company):
    import asyncio

    from octop.infra.company_runtime.model_streams import ModelStreams

    from .test_runtime import acquire

    server, client, _, _ = company
    install_agent(server)
    await acquire(client)
    first, other = ModelStreams(), ModelStreams()
    repo = server.services.company_runtime_repo
    release = asyncio.Event()
    calls = []

    async def generate():
        calls.append(1)
        yield '{"part":1}\n'
        await release.wait()
        yield '{"part":2}\n'

    key = ("task1", "a" * 32)
    try:
        reader = first.read(repo, *key, 0, "original", generate)
        assert json.loads(await anext(reader))["seq"] == 1
        await reader.aclose()
        mismatch = first.read(repo, *key, 0, "different", generate)
        assert json.loads(await anext(mismatch))["chunk"]["error"] == "operation_identity_conflict"
        await mismatch.aclose()
        resumed = other.read(repo, *key, 1, "original", generate)
        next_frame = asyncio.create_task(anext(resumed))
        await asyncio.sleep(0)
        release.set()
        assert json.loads(await asyncio.wait_for(next_frame, 5)) == {"seq": 2, "chunk": {"part": 2}}
        assert json.loads(await anext(resumed)) == {"seq": 3, "done": True}
        await resumed.aclose()
        assert calls == [1]
        await client.request("tasks/task1/status", {"status": "completed"})
        assert repo.operation(key[0], "model-stream:" + key[1]) is None
    finally:
        release.set()
        await first.cancel()
        await other.cancel()
        await client.close()


@pytest.mark.parametrize("company", ["sqlite", "postgresql"], indirect=True)
async def test_resuming_checks_device_model_grant_and_cursor(company):
    from .test_runtime import acquire

    server, client, credentials, owner = company
    install_agent(server)
    await acquire(client)
    path = "tasks/task1/model"
    body = {"model": "test/model", "messages": [], "stream_id": "f" * 32}
    try:
        response = await client.http.post(path, json={**body, "stream_id": None, "after": 1})
        assert response.status_code == 422
        response = await client.http.post(path, json=body)
        assert json.loads(response.text.splitlines()[-1])["done"]
        response = await client.http.post(path, json={**body, "after": 999})
        assert response.json()["chunk"]["error"] == "company_model_invalid_cursor"
        response = await client.http.post(
            path, json={**body, "after": 1}, headers={"X-Octop-Device-Credential": credentials[1]}
        )
        assert response.status_code == 403
        server.services.user_policy_repo.set(owner, "model_access", '{"model_refs":[]}')
        response = await client.http.post(path, json={**body, "after": 1})
        assert response.status_code == 403
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("stage", "gateway_error"),
    [
        ("checkpoint/get", False),
        ("memory/recall", False),
        ("tasks/task1", False),
        ("tasks/task1", True),
    ],
)
async def test_connection_loss_before_a_read_only_step_keeps_tool_execution_once(
    company, tmp_path, monkeypatch, stage, gateway_error
):
    server, client, _, _ = company
    install_agent(server)
    runtime, events = runtime_for(client, tmp_path)
    client.resumable_models = True
    send = client.http.send
    dropped = False

    async def interrupt(request, *args, **kwargs):
        nonlocal dropped
        if request.url.path.endswith("/" + stage) and not dropped:
            dropped = True
            if gateway_error:
                return httpx.Response(502, text="Bad gateway", request=request)
            raise httpx.ConnectError("test connection interrupted", request=request)
        return await send(request, *args, **kwargs)

    monkeypatch.setattr(client.http, "send", interrupt)
    try:
        await run_turn(runtime)
        assert dropped
        assert events[-1]["status"] == "completed", events[-1]
        assert len(list((runtime.state / "threads/thread1/operations").glob("*.json"))) == 1
    finally:
        await runtime.close()


@pytest.mark.parametrize("company", ["sqlite", "postgresql"], indirect=True)
async def test_long_answer_can_resume_inside_an_older_page(company):
    from octop.infra.company_runtime.model_streams import PAGE_FRAMES, ModelStreams

    from .test_runtime import acquire

    server, client, _, _ = company
    install_agent(server)
    await acquire(client)
    repo = server.services.company_runtime_repo
    streams = ModelStreams()
    model_calls = []
    total = PAGE_FRAMES * 3 + 2

    async def generate():
        model_calls.append(1)
        for n in range(total):
            yield json.dumps(n) + "\n"

    async def read(cursor):
        return [
            json.loads(frame)
            async for frame in streams.read(repo, "task1", "a" * 32, cursor, "same-input", generate)
        ]

    try:
        full = await read(0)
        assert [frame["chunk"] for frame in full[:-1]] == list(range(total))
        assert full[-1] == {"done": True, "seq": total + 1}
        assert await read(PAGE_FRAMES - 1) == full[PAGE_FRAMES - 1 :]
        assert model_calls == [1]
        await client.request("tasks/task1/status", {"status": "completed"})
        assert repo.operation("task1", "model-stream:" + "a" * 32 + ":page:1") is None
    finally:
        await streams.cancel()
        await client.close()


async def test_second_worker_can_read_a_committed_page_while_provider_is_still_running(company):
    import asyncio

    from octop.infra.company_runtime.model_streams import PAGE_FRAMES, ModelStreams

    from .test_runtime import acquire

    server, client, _, _ = company
    install_agent(server)
    await acquire(client)
    repo = server.services.company_runtime_repo
    original, other = ModelStreams(), ModelStreams()
    key = ("task1", "a" * 32)
    outstanding = asyncio.Event()
    ended = asyncio.Event()

    async def generate():
        try:
            for n in range(PAGE_FRAMES):
                yield json.dumps(n) + "\n"
            outstanding.set()
            await asyncio.Event().wait()
        finally:
            ended.set()

    try:
        first = original.read(repo, *key, 0, "request", generate)
        assert json.loads(await anext(first))["seq"] == 1
        await first.aclose()
        await asyncio.wait_for(outstanding.wait(), 3)
        resumed = other.read(repo, *key, PAGE_FRAMES - 1, "request", generate)
        assert json.loads(await asyncio.wait_for(anext(resumed), 3))["chunk"] == PAGE_FRAMES - 1
        assert not ended.is_set()
        await resumed.aclose()
        await original.cancel("task1")
        assert ended.is_set()
    finally:
        await original.cancel()
        await other.cancel()
        await client.close()


async def test_cancelling_before_provider_starts_wakes_waiting_desktop(company):
    import asyncio

    from octop.infra.company_runtime.model_streams import ModelStreams

    server, client, _, _ = company
    streams = ModelStreams()

    async def unused():
        pytest.fail("An interrupted provider must not start")
        yield ""

    reader = streams.read(server.services.company_runtime_repo, "task1", "b" * 32, 0, "req", unused)
    frame = asyncio.create_task(anext(reader))
    try:
        await asyncio.sleep(0)
        await streams.cancel("task1")
        result = json.loads(await asyncio.wait_for(frame, 1))
        assert result["chunk"]["error"] == "company_model_stream_interrupted"
        assert not streams.producers and not streams.live
    finally:
        await reader.aclose()
        await client.close()
