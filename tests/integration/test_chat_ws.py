"""tests/integration/test_chat_ws.py — dashboard WebSocket chat + thread CRUD."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from langchain_core.messages import HumanMessage
from starlette.websockets import WebSocketDisconnect

from octop.infra.errors import ErrorCode, OctopError
from octop.infra.history.projection import message_inputs
from tests.support.app import octop_client, write_octop_config
from tests.support.auth import (
    auth_header,
    bootstrap_admin,
    create_agent,
    ensure_users,
    seed_openai_provider,
)
from tests.support.fakes import FakeHarnessAgent
from tests.support.http import chat_ws_path, ws_connect


def _chat_ws(c: httpx.AsyncClient, aid: str, auth: dict[str, str]) -> Any:
    return ws_connect(c._octop_app, chat_ws_path(aid, auth))  # type: ignore[attr-defined]


@pytest.fixture
async def env(tmp_octop_home: Path) -> AsyncIterator[Any]:
    write_octop_config(tmp_octop_home, enable_api_docs=True)
    fake = FakeHarnessAgent(
        chunks=[
            {"type": "token", "node": "agent", "content": "Hello "},
            {"type": "token", "node": "agent", "content": "Bob."},
        ]
    )
    async with octop_client(tmp_octop_home, fake_agent=fake) as (c, srv):
        await bootstrap_admin(c, tmp_octop_home)
        admin_auth = await auth_header(c)
        await seed_openai_provider(c, admin_auth)
        users = await ensure_users(c, admin_auth, "alice", "bob")
        for username in users:
            user_id = srv.services.user_repo.get_by_username(username).id
            assigned = await c.put(
                f"/api/users/{user_id}/models",
                headers=admin_auth,
                json={"model_refs": ["openai/gpt-4o"], "expected_revision": "0"},
            )
            assigned.raise_for_status()
        aid = await create_agent(c, users["alice"])
        yield c, srv, fake, users["alice"], users["bob"], aid


async def _turn_then_rebind(
    c: httpx.AsyncClient,
    aid: str,
    auth: dict[str, str],
    thread_id: str,
    gate_release: asyncio.Event,
) -> list[dict[str, Any]]:
    """Start a turn on conn A, drop it after the first token, re-subscribe on B.

    The fake stream is gated between first and second token so B can subscribe
    while the turn is still active, then receive the remaining chunks.
    """
    async with _chat_ws(c, aid, auth) as ws_a:
        await ws_a.send_json(
            {
                "type": "user_turn",
                "text": "slow please",
                "thread_id": thread_id,
            }
        )
        first = await ws_a.receive_json()
        while first.get("type") != "token":
            # Skip steer protocol frames (turn.started, …) — harness chunks only.
            first = await ws_a.receive_json()
        assert first.get("content") == "first"
    # A is closed; turn is blocked on gate_release (still active, not cancelled).

    frames: list[dict[str, Any]] = []
    async with _chat_ws(c, aid, auth) as ws_b:
        await ws_b.send_json({"type": "subscribe", "thread_id": thread_id})
        frames.append(await ws_b.receive_json())
        # Release the slow stream only after B is subscribed.
        gate_release.set()
        frames.extend(await ws_b.drain_turn())
    return frames


async def test_ws_rebind_after_disconnect_receives_later_chunks(env: Any) -> None:
    """After disconnect, a new subscriber must see subsequent tokens + done."""
    c, srv, _fake, alice_auth, _bob_auth, aid = env
    create = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    tid = create.json()["thread_id"]
    agent = srv.app_runtime.agent_registry.get_agent(aid)

    gate = asyncio.Event()

    async def slow_stream(request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "token", "node": "agent", "content": "first"}
        await gate.wait()
        yield {"type": "token", "node": "agent", "content": "second"}

    agent.stream = slow_stream
    cancel_spy = MagicMock(wraps=srv.app_runtime.agent_registry.cancel_stream)
    srv.app_runtime.agent_registry.cancel_stream = cancel_spy

    frames = await _turn_then_rebind(c, aid, alice_auth, tid, gate)

    cancel_spy.assert_not_called()
    assert frames[0] == {"type": "turn_status", "thread_id": tid, "active": True}
    contents = [f.get("content") for f in frames if f.get("type") == "token"]
    assert "second" in contents
    assert frames[-1].get("type") == "done"


async def test_execution_replay_resumes_inside_a_committed_batch(env: Any) -> None:
    from octop.infra.execution.service import ExecutionService

    c, srv, _, auth, _, aid = env
    tid = (await c.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
    user = srv.services.thread_repo.get(tid).user_id
    repo = srv.services.execution_repo
    repo.register("worker", "boot", "worker")
    repo.submit(user=user, agent=aid, thread=tid, operation="chat", key="resume", request={})
    run = repo.claim("worker", "boot")
    fence = (run["run_id"], run["node_id"], run["incarnation"], run["token"])
    seq = repo.append(
        *fence,
        key="tokens",
        payload={
            "frames": [
                {"type": "token", "content": "first"},
                {"type": "token", "content": "second"},
            ]
        },
    )
    repo.transition(*fence, "completed", final_frames=[{"type": "done"}])
    service = ExecutionService(repo, node="worker", incarnation="boot", role="worker")
    srv.execution = service
    async with _chat_ws(c, aid, auth) as socket:
        await socket.send_json(
            {
                "type": "subscribe",
                "thread_id": tid,
                "execution_id": run["run_id"],
                "event_seq": seq,
                "event_index": 0,
            }
        )
        assert (await socket.receive_json())["type"] == "turn_status"
        frames = await socket.drain_turn()
    assert [f["content"] for f in frames if f["type"] == "token"] == ["second"]
    assert frames[0]["event_seq"] == seq and frames[0]["event_index"] == 1
    assert frames[-1]["type"] == "done"


async def test_ws_admits_before_channel_queue_and_replays_same_task(env: Any, monkeypatch) -> None:
    from octop.infra.execution.gateway import GatewayExecution
    from octop.infra.execution.service import ExecutionService

    c, srv, _, auth, _, aid = env
    tid = (await c.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
    repo = srv.services.execution_repo
    gateway = srv.app_runtime.gateway
    service = ExecutionService(repo, node="worker", incarnation="boot", role="worker")
    adapter = GatewayExecution(srv, service)
    srv.execution = service
    gateway.processor.execution = adapter
    srv.app_runtime.agent_registry.execution = adapter
    queued = []
    enqueue = gateway.channel_manager.enqueue
    monkeypatch.setattr(gateway.channel_manager, "enqueue", lambda *args: queued.append(args))
    async with _chat_ws(c, aid, auth) as socket:
        await socket.send_json({"type": "user_turn", "text": "hello", "thread_id": tid})
        accepted = await socket.receive_json()
        assert accepted["state"] == "queued"
        run = repo.get(accepted["execution_id"])
        assert run["thread_id"] == tid
        # The saved request is already recoverable while the channel queue is stalled.
        await socket.send_json({"type": "ping"})
        assert (await socket.receive_json())["type"] == "pong"
        assert len(queued) == 1
        key = queued[0][1].metadata["client_request_id"]
        await service.start()
        enqueue(*queued.pop())
        frames = await socket.drain_turn()
        assert [frame["content"] for frame in frames if frame["type"] == "token"] == [
            "Hello ",
            "Bob.",
        ]
        assert not [frame for frame in frames if frame["type"] == "error"]
        assert repo.get(run["run_id"])["state"] == "completed"
        assert repo.get(run["run_id"])["request_key"] == key
        assert len(repo.list_runs(state="completed")) == 1


@pytest.mark.parametrize("reply", ["/approve", "use postgres"])
async def test_im_approval_resumes_original_execution(env: Any, monkeypatch, reply: str) -> None:
    from octop_gateway.models import ChannelSubject, InboundMessage, TextContent

    from octop.infra.execution.gateway import GatewayExecution
    from octop.infra.execution.service import ExecutionService, current_execution

    _, srv, _, _, _, aid = env
    registry = srv.app_runtime.agent_registry
    repo = srv.services.execution_repo
    gateway = srv.app_runtime.gateway
    service = ExecutionService(repo, node="worker", incarnation="boot", role="worker")
    adapter = GatewayExecution(srv, service)
    srv.execution = service
    registry.execution = gateway.processor.execution = adapter
    action = {"name": "write_file", "args": {"path": "result.txt"}}
    if not reply.startswith("/"):
        action = {"name": "ask_user_question", "args": {"questions": [{"question": "Which DB?"}]}}
    registry.get_agent(aid).chunks = [
        {"type": "hitl_required", "request": {"action_requests": [action]}}
    ]
    resumed = []

    async def resume(agent, thread, decisions):
        active = current_execution.get()
        assert active is not None and active.run["thread_id"] == thread
        resumed.append((active.run["run_id"], decisions))
        yield {"type": "token", "node": "agent", "content": "approved result"}
        if reply == "/approve" and len(resumed) == 1:
            yield {"type": "hitl_required", "request": {"action_requests": [action]}}

    monkeypatch.setattr(registry, "resume_hitl", resume)
    inbound = InboundMessage(
        channel_id="im-test",
        channel_type="telegram",
        tenant_id=aid,
        channel_subject=ChannelSubject(subject_id="external-user"),
        content=[TextContent(text="begin")],
        metadata={"message_id": "first"},
    )
    await service.start()
    first = [event async for event in gateway.processor(inbound)]
    run = repo.list_runs(state="awaiting_approval")[0]
    paused = repo.get(run["run_id"])
    assert paused["state"] == "awaiting_approval"
    assert paused["approval_id"]
    assert any(
        event.metadata.get("execution_approval_id") == paused["approval_id"] for event in first
    )
    # Redelivering the original message while it is paused cannot become an answer.
    duplicate = [event async for event in gateway.processor(inbound.model_copy(deep=True))]
    assert duplicate == first and not resumed
    command = inbound.model_copy(deep=True)
    command.content = [TextContent(text=reply)]
    command.metadata = {"message_id": "approval-message"}
    events = [event async for event in gateway.processor(command)]
    assert not [event for event in events if event.error]
    assert any(part.text == "approved result" for event in events for part in event.content)
    assert resumed[0][0] == run["run_id"] and len(resumed) == 1
    if reply == "/approve":
        again = repo.get(run["run_id"])
        assert again["state"] == "awaiting_approval"
        assert again["approval_id"] != paused["approval_id"]
        command.metadata = {"message_id": "second-approval"}
        more = [event async for event in gateway.processor(command)]
        assert not [event for event in more if event.error]
        assert len(resumed) == 2 and resumed[1][0] == run["run_id"]
    assert repo.get(run["run_id"])["state"] == "completed"
    assert len(repo.list_runs(state="completed")) == 1


async def _turn_with_second_subscriber(
    c: httpx.AsyncClient,
    aid: str,
    auth: dict[str, str],
    thread_id: str,
    gate_release: asyncio.Event,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep conn A open, subscribe conn B mid-turn; both receive remaining chunks."""
    a_frames: list[dict[str, Any]] = []
    b_frames: list[dict[str, Any]] = []
    async with _chat_ws(c, aid, auth) as ws_a:
        await ws_a.send_json(
            {
                "type": "user_turn",
                "text": "slow please",
                "thread_id": thread_id,
            }
        )
        first = await ws_a.receive_json()
        while first.get("type") != "token":
            # Skip steer protocol frames (turn.started, …) — harness chunks only.
            first = await ws_a.receive_json()
        a_frames.append(first)
        async with _chat_ws(c, aid, auth) as ws_b:
            await ws_b.send_json({"type": "subscribe", "thread_id": thread_id})
            b_frames.append(await ws_b.receive_json())
            gate_release.set()
            rest_a, rest_b = await asyncio.gather(ws_a.drain_turn(), ws_b.drain_turn())
            a_frames.extend(rest_a)
            b_frames.extend(rest_b)
    return a_frames, b_frames


async def _two_threads_turn(
    c: httpx.AsyncClient,
    aid: str,
    auth: dict[str, str],
    tid_a: str,
    tid_b: str,
    *,
    text_a: str = "one",
    text_b: str = "two",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run two live turns on different threads over two concurrent sockets."""
    body_a: dict[str, Any] = {
        "type": "user_turn",
        "text": text_a,
        "messages": [{"role": "user", "content": text_a}],
        "thread_id": tid_a,
    }
    body_b: dict[str, Any] = {
        "type": "user_turn",
        "text": text_b,
        "messages": [{"role": "user", "content": text_b}],
        "thread_id": tid_b,
    }
    async with _chat_ws(c, aid, auth) as ws_a, _chat_ws(c, aid, auth) as ws_b:
        await ws_a.send_json(body_a)
        await ws_b.send_json(body_b)
        return await asyncio.gather(ws_a.drain_turn(), ws_b.drain_turn())  # type: ignore[return-value]


async def test_ws_concurrent_subscribers_both_receive_later_chunks(env: Any) -> None:
    """Two dashboard sockets on the same thread both get live tokens."""
    c, srv, _fake, alice_auth, _bob_auth, aid = env
    create = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    tid = create.json()["thread_id"]
    agent = srv.app_runtime.agent_registry.get_agent(aid)

    gate = asyncio.Event()

    async def slow_stream(request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "token", "node": "agent", "content": "first"}
        await gate.wait()
        yield {"type": "token", "node": "agent", "content": "second"}

    agent.stream = slow_stream

    a_frames, b_frames = await _turn_with_second_subscriber(c, aid, alice_auth, tid, gate)

    assert a_frames[0].get("content") == "first"
    assert [f.get("content") for f in a_frames if f.get("type") == "token"] == ["first", "second"]
    assert a_frames[-1].get("type") == "done"
    assert b_frames[0] == {"type": "turn_status", "thread_id": tid, "active": True}
    assert [f.get("content") for f in b_frames if f.get("type") == "token"] == ["second"]
    assert b_frames[-1].get("type") == "done"


async def test_ws_two_threads_do_not_cross_stream(env: Any) -> None:
    """Two live turns on different threads must not mix tokens across sockets."""
    c, srv, _fake, alice_auth, _bob_auth, aid = env
    create_a = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    create_b = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    tid_a = create_a.json()["thread_id"]
    tid_b = create_b.json()["thread_id"]
    agent = srv.app_runtime.agent_registry.get_agent(aid)

    async def tagged_stream(request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        tid = str(request.get("thread_id") or "")
        yield {"type": "token", "node": "agent", "content": f"from-{tid}"}

    agent.stream = tagged_stream

    a_frames, b_frames = await _two_threads_turn(c, aid, alice_auth, tid_a, tid_b)

    a_tokens = [f.get("content") for f in a_frames if f.get("type") == "token"]
    b_tokens = [f.get("content") for f in b_frames if f.get("type") == "token"]
    assert a_tokens == [f"from-{tid_a}"]
    assert b_tokens == [f"from-{tid_b}"]
    assert all(f.get("thread_id") == tid_a for f in a_frames if f.get("type") in ("token", "done"))
    assert all(f.get("thread_id") == tid_b for f in b_frames if f.get("type") in ("token", "done"))


async def _consume_ws_turn(
    c: httpx.AsyncClient,
    aid: str,
    auth: dict[str, str],
    *,
    text: str = "Hello",
    thread_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    body: dict[str, Any] = {
        "type": "user_turn",
        "text": text,
        "messages": [{"role": "user", "content": text}],
    }
    if thread_id:
        body["thread_id"] = thread_id
    if extra:
        body.update(extra)

    async with _chat_ws(c, aid, auth) as ws:
        await ws.send_json(body)
        return await ws.drain_turn()


async def test_ws_emits_chunks_then_done(env: Any) -> None:
    c, _srv, _fake, alice_auth, _bob_auth, aid = env
    chunks = await _consume_ws_turn(c, aid, alice_auth)
    await asyncio.sleep(0.05)
    types = [ch.get("type") for ch in chunks]
    assert "token" in types
    assert chunks[-1]["type"] == "done"


async def test_ws_disconnect_does_not_cancel_active_turn(env: Any) -> None:
    c, srv, _fake, alice_auth, _bob_auth, aid = env
    agent = srv.app_runtime.agent_registry.get_agent(aid)

    async def slow_stream(request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "token", "node": "agent", "content": "started"}
        await asyncio.sleep(1)

    agent.stream = slow_stream
    original_cancel = srv.app_runtime.agent_registry.cancel_stream
    cancel_spy = MagicMock(wraps=original_cancel)
    srv.app_runtime.agent_registry.cancel_stream = cancel_spy

    async with _chat_ws(c, aid, alice_auth) as ws:
        await ws.send_json({"type": "user_turn", "text": "cancel me"})
        await ws.receive_json()

    await asyncio.sleep(0.05)
    cancel_spy.assert_not_called()


async def _subscribe_ws(
    c: httpx.AsyncClient,
    aid: str,
    auth: dict[str, str],
    thread_id: str,
) -> dict[str, Any]:
    async with _chat_ws(c, aid, auth) as ws:
        await ws.send_json({"type": "subscribe", "thread_id": thread_id})
        return await ws.receive_json()


async def test_ws_subscribe_turn_status_idle(env: Any) -> None:
    c, _srv, _fake, alice_auth, _bob_auth, aid = env
    create = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    assert create.status_code == 201
    tid = create.json()["thread_id"]

    frame = await _subscribe_ws(c, aid, alice_auth, tid)
    assert frame == {"type": "turn_status", "thread_id": tid, "active": False}


async def test_ws_subscribe_rejects_another_users_thread(env: Any) -> None:
    c, _srv, _fake, alice_auth, bob_auth, aid = env
    response = await c.patch(
        f"/api/agents/{aid}",
        headers=alice_auth,
        json={"is_shared": True},
    )
    assert response.status_code == 200, response.text

    response = await c.post(f"/api/agents/{aid}/threads", headers=bob_auth)
    assert response.status_code == 201, response.text
    tid = response.json()["thread_id"]

    frame = await _subscribe_ws(c, aid, alice_auth, tid)
    assert frame == {"type": "error", "message": f"thread {tid!r} not found"}


async def test_ws_cancel_frame_cancels_active_turn(env: Any) -> None:
    c, srv, _fake, alice_auth, _bob_auth, aid = env
    agent = srv.app_runtime.agent_registry.get_agent(aid)
    create = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    tid = create.json()["thread_id"]

    async def slow_stream(request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "token", "node": "agent", "content": "started"}
        await asyncio.sleep(1)

    agent.stream = slow_stream
    original_cancel = srv.app_runtime.agent_registry.cancel_stream
    cancel_spy = MagicMock(wraps=original_cancel)
    srv.app_runtime.agent_registry.cancel_stream = cancel_spy

    async with _chat_ws(c, aid, alice_auth) as ws:
        await ws.send_json({"type": "user_turn", "text": "cancel me", "thread_id": tid})
        await ws.receive_json()  # first token
        await ws.send_json({"type": "cancel", "thread_id": tid})

    for _ in range(40):
        if cancel_spy.called:
            break
        await asyncio.sleep(0.01)
    cancel_spy.assert_called()
    assert cancel_spy.call_args.args[0] == aid
    assert cancel_spy.call_args.args[1] == tid


@pytest.mark.parametrize("active", [False, True])
async def test_http_cancel_ack_and_ownership(
    env: Any, monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    c, srv, _fake, alice_auth, bob_auth, aid = env
    tid = (await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)).json()["thread_id"]
    other_aid = await create_agent(c, alice_auth, name="Other agent")
    registry = srv.app_runtime.agent_registry
    cancel = MagicMock()
    monkeypatch.setattr(registry, "cancel_stream", cancel)
    monkeypatch.setattr(srv.app_runtime.gateway.ws_hub, "is_turn_active", lambda _: active)
    url = f"/api/agents/{aid}/threads/{tid}/cancel"
    # Sharing the agent does not share ownership of its private conversations.
    await c.patch(f"/api/agents/{aid}", headers=alice_auth, json={"is_shared": True})
    assert (await c.post(url, headers=bob_auth)).status_code == 403
    assert (
        await c.post(f"/api/agents/{other_aid}/threads/{tid}/cancel", headers=alice_auth)
    ).status_code == 404
    assert (await c.post(url)).status_code == 401
    cancel.assert_not_called()

    response = await c.post(url, headers=alice_auth)
    assert response.status_code == 200, response.text
    assert response.json() == {"thread_id": tid, "requested": active}
    if active:
        cancel.assert_called_once_with(aid, tid)
        cancel.reset_mock()
        monkeypatch.setattr(
            registry,
            "get_agent",
            MagicMock(side_effect=OctopError.localized(ErrorCode.AGENT_NOT_RUNNING)),
        )
        assert (await c.post(url, headers=alice_auth)).status_code != 200
        cancel.assert_not_called()
    else:
        cancel.assert_not_called()

    schema = (await c.get("/api/openapi.json", headers=alice_auth)).json()
    operation = schema["paths"]["/api/agents/{agent_id}/threads/{thread_id}/cancel"]["post"]
    assert operation["summary"] and operation["description"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/CancelThreadResponse"
    )
    assert (await c.get("/api/docs", headers=alice_auth)).status_code == 200


async def test_http_cancel_after_disconnect_keeps_turn_until_done(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, srv, _fake, auth, _bob_auth, aid = env
    tid = (await c.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
    gate = asyncio.Event()

    async def slow_stream(request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "token", "node": "agent", "content": "started"}
        await gate.wait()

    registry = srv.app_runtime.agent_registry
    registry.get_agent(aid).stream = slow_stream
    cancel = MagicMock(wraps=registry.cancel_stream)
    monkeypatch.setattr(registry, "cancel_stream", cancel)
    async with _chat_ws(c, aid, auth) as ws:
        await ws.send_json({"type": "user_turn", "text": "slow task", "thread_id": tid})
        assert (await ws.receive_json())["type"] == "turn.started"
        assert (await ws.receive_json())["type"] == "token"
        steer = srv.app_runtime.gateway.steer
        accepted = steer.admit(
            tid,
            text="Do not execute after Stop",
            client_pending_id="cancel-pending",
            expected_turn_id=steer.get_state(tid).turn_id,
            delivery="steer",
        )
        assert accepted.status == "queued"
    cancel.assert_not_called()
    try:
        response = await c.post(f"/api/agents/{aid}/threads/{tid}/cancel", headers=auth)
        assert response.json() == {"thread_id": tid, "requested": True}
        cancel.assert_called_once_with(aid, tid)
        assert not steer.has_pending(tid)
        # The fake harness deliberately delays completion beyond the HTTP ack.
        async with _chat_ws(c, aid, auth) as ws:
            await ws.send_json({"type": "subscribe", "thread_id": tid})
            assert (await ws.receive_json())["active"] is True
            gate.set()
            assert (await ws.drain_turn())[-1]["type"] == "done"
        assert (await _subscribe_ws(c, aid, auth, tid))["active"] is False
    finally:
        gate.set()


async def test_ws_emits_error_frame_on_exception(env: Any) -> None:
    c, srv, _fake, alice_auth, _bob_auth, aid = env
    agent = srv.app_runtime.agent_registry.get_agent(aid)
    agent.raise_on_stream = RuntimeError("upstream blew up")

    chunks = await _consume_ws_turn(c, aid, alice_auth, text="err")
    assert chunks[-1]["type"] == "error"


async def test_enterprise_web_and_external_im_leave_personal_execution_to_the_desktop(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop_gateway.models import InboundMessage, TextContent

    c, srv, _, alice_auth, _, aid = env
    monkeypatch.setenv("OCTOP_AGENT_ISOLATION", "containerless")
    with pytest.raises(WebSocketDisconnect) as refused:
        async with _chat_ws(c, aid, alice_auth):
            pass
    assert refused.value.code == 4003
    assert refused.value.reason == "PERSONAL_EXPERT_DESKTOP_ONLY"
    message = InboundMessage(
        channel_id="offline-adapter",
        channel_type="feishu",
        tenant_id=aid,
        content=[TextContent(text="local fixture")],
    )
    with pytest.raises(OctopError) as blocked:
        _ = [event async for event in srv.app_runtime.gateway.processor(message)]
    assert blocked.value.code is ErrorCode.PERSONAL_EXPERT_DESKTOP_ONLY
    assert (await c.get(f"/api/agents/{aid}/threads", headers=alice_auth)).json() == []
    thread = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    assert thread.status_code == 201
    assert thread.json()["thread_id"]


async def test_ws_bad_agent_rejected(env: Any) -> None:
    c, _srv, _fake, alice_auth, _bob_auth, _aid = env
    with pytest.raises(WebSocketDisconnect):
        async with _chat_ws(c, "01HMISSING0000000000000000", alice_auth):
            pass


async def test_ws_cross_user_rejected(env: Any) -> None:
    c, _srv, _fake, _admin_auth, bob_auth, aid = env
    with pytest.raises(WebSocketDisconnect):
        async with _chat_ws(c, aid, bob_auth):
            pass


async def test_ws_accepts_skills_and_model(env: Any) -> None:
    c, _srv, _fake, auth, _bob_auth, aid = env
    chunks = await _consume_ws_turn(
        c,
        aid,
        auth,
        extra={"skills": [], "model": "openai/gpt-4o"},
    )
    assert chunks[-1]["type"] == "done"


async def test_polish_rejects_empty_text(env: Any) -> None:
    c, _srv, _fake, alice_auth, _bob_auth, aid = env
    r = await c.post(
        f"/api/agents/{aid}/chat/polish",
        headers=alice_auth,
        json={"text": "   "},
    )
    assert r.status_code == 400


async def test_threads_list_after_stream(env: Any) -> None:
    c, _srv, _fake, alice_auth, _bob_auth, aid = env
    await _consume_ws_turn(c, aid, alice_auth, text="What's up?")
    await asyncio.sleep(0.05)

    r = await c.get(f"/api/agents/{aid}/threads", headers=alice_auth)
    assert r.status_code == 200
    threads = r.json()
    assert len(threads) >= 1
    assert any(t.get("has_messages") for t in threads)


async def test_thread_history_after_stream(env: Any) -> None:
    c, _srv, _fake, alice_auth, _bob_auth, aid = env
    await _consume_ws_turn(c, aid, alice_auth, text="History test")
    await asyncio.sleep(0.05)

    r = await c.get(f"/api/agents/{aid}/threads", headers=alice_auth)
    tid = r.json()[0]["thread_id"]
    hist = await c.get(f"/api/agents/{aid}/threads/{tid}/history", headers=alice_auth)
    assert hist.status_code == 200
    assert "messages" in hist.json()


async def test_synced_desktop_history_is_available_to_the_same_account_on_a_new_login(
    env: Any,
) -> None:
    client, server, _, alice, bob, agent_id = env
    owner = server.services.user_repo.get_by_username("alice").id
    projects = server.services.company_project_repo
    project, thread = "original-project", "desktop-thread"
    projects.register(project, owner, "original-installation", "Original project")
    projects.create_thread(
        project,
        owner,
        "original-installation",
        thread_id=thread,
        agent_id=agent_id,
        device_id="original-device",
        title="Synced conversation",
    )
    message = HumanMessage(content="Synced from the original computer", id="synced-message")
    server.services.thread_message_repo.replace_all(thread, message_inputs([message]))
    server.services.thread_repo.touch_last_active(thread)
    assert [entry["project_id"] for entry in projects.list_projects(owner, 10, 0)] == [project]

    threads_path = f"/api/agents/{agent_id}/threads"
    history_path = f"{threads_path}/{thread}/history"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client._octop_app), base_url="http://testserver"
    ) as new_client:
        alice_new = await auth_header(new_client, username="alice")
        listed = await new_client.get(threads_path, headers=alice_new)
        assert listed.status_code == 200
        row = listed.json()[0]
        assert (row["thread_id"], row["execution_location"], row["has_messages"]) == (
            thread,
            "desktop",
            True,
        )
        history = await new_client.get(history_path, headers=alice_new)
        assert history.status_code == 200
        assert history.json()["messages"][0]["content"] == [
            {"type": "text", "text": message.content}
        ]
        assert (await new_client.get(history_path, headers=bob)).status_code == 403

    original_history = await client.get(history_path, headers=alice)
    assert original_history.json()["messages"] == history.json()["messages"]


async def test_thread_history_reports_active_turn(env: Any) -> None:
    """History must expose whether a turn is still running, so a reloaded
    dashboard can re-subscribe instead of guessing from the message list."""
    c, srv, _fake, alice_auth, _bob_auth, aid = env
    create = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    tid = create.json()["thread_id"]

    idle = await c.get(f"/api/agents/{aid}/threads/{tid}/history", headers=alice_auth)
    assert idle.json()["turn_active"] is False

    srv.app_runtime.gateway.ws_hub.mark_turn_active(tid)
    active = await c.get(f"/api/agents/{aid}/threads/{tid}/history", headers=alice_auth)
    assert active.json()["turn_active"] is True


async def test_create_thread(env: Any) -> None:
    c, _srv, _fake, alice_auth, _bob_auth, aid = env
    r = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    assert r.status_code == 201
    body = r.json()
    assert "thread_id" in body
    assert "session_key" in body


async def test_fork_thread_from_assistant_message(env: Any) -> None:
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    c, srv, _fake, alice_auth, bob_auth, aid = env
    created = await c.post(f"/api/agents/{aid}/threads", headers=alice_auth)
    source_id = created.json()["thread_id"]
    agent = srv.app_runtime.agent_registry.get_agent(aid)
    agent.seed_thread_messages(
        source_id,
        [
            HumanMessage(content="first question", id="h1"),
            AIMessage(content="first answer", id="a1"),
            ToolMessage(content="tool-out", id="t1", tool_call_id="c1"),
            HumanMessage(content="second question", id="h2"),
            AIMessage(content="second answer", id="a2"),
        ],
    )

    forked = await c.post(
        f"/api/agents/{aid}/threads/{source_id}/fork",
        headers=alice_auth,
        json={
            "message_id": "a1",
            "content": "first answer",
            "assistant_turns_from_end": 2,
        },
    )
    assert forked.status_code == 201, forked.text
    body = forked.json()
    dest_id = body["thread_id"]
    assert dest_id != source_id
    assert body["source_thread_id"] == source_id
    assert body["copied_messages"] == 2

    history = await c.get(
        f"/api/agents/{aid}/threads/{dest_id}/history",
        headers=alice_auth,
    )
    assert history.status_code == 200
    roles = [m["role"] for m in history.json()["messages"]]
    texts = []
    for msg in history.json()["messages"]:
        content = msg.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    texts.append(str(block.get("text") or ""))
                elif isinstance(block, dict) and block.get("type") == "tool_result":
                    texts.append(str(block.get("output") or ""))
    assert "user" in roles
    assert "assistant" in roles
    assert "first question" in texts
    assert "first answer" in texts
    assert "second question" not in texts
    assert "second answer" not in texts

    source_history = await c.get(
        f"/api/agents/{aid}/threads/{source_id}/history",
        headers=alice_auth,
    )
    source_texts: list[str] = []
    for msg in source_history.json()["messages"]:
        content = msg.get("content")
        if isinstance(content, str):
            source_texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    source_texts.append(str(block.get("text") or ""))
    assert "first question" in source_texts
    assert "second question" in source_texts

    denied = await c.post(
        f"/api/agents/{aid}/threads/{source_id}/fork",
        headers=bob_auth,
        json={"message_id": "a1", "assistant_turns_from_end": 2},
    )
    assert denied.status_code in {403, 404}
