"""Native status callback → real VK send/edit, with only VK HTTP replaced."""
import asyncio
import gc
import itertools
from unittest.mock import AsyncMock

import pytest

from test_vk_adapter import VKAdapter, PlatformConfig, clear_vk_env  # noqa: F401
import gateway.run as native_gateway
import plugins.platforms.vk.adapter as vk


_native_status_callback = getattr(native_gateway, "_send_or_update_status_coro", None)


@pytest.fixture
def status_adapter(monkeypatch):
    obj = VKAdapter(PlatformConfig(token="test-token", extra={}))
    monkeypatch.setattr(obj, "_should_attach_project_keyboard", lambda _: False)
    calls = []
    ids = itertools.count(77)

    async def api(method, params):
        calls.append((method, dict(params)))
        return {"response": [{"conversation_message_id": next(ids)}]} if method == "messages.send" else {"response": 1}

    monkeypatch.setattr(obj, "_vk_method", api)
    return obj, calls


async def notice(adapter, content, *, chat="123456", key="session:run:generation:compression", metadata=None):
    if _native_status_callback is not None:
        return await _native_status_callback(adapter, chat, key, content, metadata)
    # Older supported hosts have no gateway coalescing callback. Still exercise
    # the adapter contract there; only the native-entrypoint regression is skipped.
    return await adapter.send_or_update_status(chat, key, content, metadata=metadata)


@pytest.mark.skipif(_native_status_callback is None, reason="Host predates native status callbacks")
def test_native_gateway_repeated_compression_callbacks_edit_one_message(status_adapter):
    adapter, calls = status_adapter

    async def scenario():
        for content in ("Compressing", "Compressing 10s", "Compressing 20s", "Compression complete"):
            assert (await notice(adapter, content)).success

    asyncio.run(scenario())
    assert [name for name, _ in calls] == ["messages.send", "messages.edit", "messages.edit", "messages.edit"]
    assert all(params["conversation_message_id"] == "77" for name, params in calls if name == "messages.edit")


def test_same_content_dedupes_without_intercepting_final_ordinary_send(status_adapter):
    adapter, calls = status_adapter

    async def scenario():
        for _ in range(4):
            assert (await notice(adapter, "Compression complete")).success
        # No string filtering: identical ordinary replies still deliver separately.
        for _ in range(2):
            assert (await adapter.send("123456", "Compression complete")).success

    asyncio.run(scenario())
    assert [name for name, _ in calls] == ["messages.send"] * 3


def test_chat_lane_turn_and_adapter_isolation(status_adapter, monkeypatch):
    adapter, calls = status_adapter
    other = VKAdapter(PlatformConfig(token="test-token", extra={}))
    monkeypatch.setattr(other, "_should_attach_project_keyboard", lambda _: False)
    monkeypatch.setattr(other, "_vk_method", adapter._vk_method)

    async def scenario():
        for obj, chat, key, lane in (
            (adapter, "123456", "turn1", "lane:a"),
            (adapter, "654321", "turn1", "lane:a"),
            (adapter, "123456", "turn1", "lane:b"),
            (adapter, "123456", "turn2", "lane:a"),
            (other, "123456", "turn1", "lane:a"),
        ):
            # Keep the actual first-send metadata path, but no disk persistence.
            obj._remember_message_lane = AsyncMock()
            for text in ("start", "done"):
                assert (await notice(obj, text, chat=chat, key=key, metadata={"thread_id": lane})).success
            obj._remember_message_lane.assert_awaited_once()

    asyncio.run(scenario())
    assert [name for name, _ in calls] == ["messages.send", "messages.edit"] * 5
    assert [params["conversation_message_id"] for name, params in calls if name == "messages.edit"] == [str(i) for i in range(77, 82)]


def test_metadata_and_project_reply_anchor_are_preserved(status_adapter, monkeypatch):
    adapter, calls = status_adapter
    metadata = {"thread_id": "lane:alpha", "routing_hint": "keep"}
    remember = AsyncMock()
    monkeypatch.setattr(adapter, "_remember_message_lane", remember)
    send = AsyncMock(wraps=adapter.send)
    edit = AsyncMock(wraps=adapter.edit_message)
    monkeypatch.setattr(adapter, "send", send)
    monkeypatch.setattr(adapter, "edit_message", edit)

    async def scenario():
        await notice(adapter, "start", metadata=metadata)
        await notice(adapter, "done", metadata=metadata)

    asyncio.run(scenario())
    assert send.call_args.kwargs["metadata"] is metadata
    assert edit.call_args.kwargs["metadata"] is metadata
    remember.assert_awaited_once_with("123456", "cmid:77", "lane:alpha")
    assert metadata == {"thread_id": "lane:alpha", "routing_hint": "keep"}


def test_status_message_remains_a_project_reply_anchor(status_adapter, monkeypatch):
    adapter, _ = status_adapter
    adapter.project_lanes = vk._normalize_project_lanes({
        "123456": {"lanes": [{"id": "alpha", "name": "Alpha"}]}})
    persist = AsyncMock()
    monkeypatch.setattr(adapter, "_persist_lane_state", persist)

    async def scenario():
        for content in ("start", "step", "done"):
            await notice(adapter, content, metadata={"thread_id": "lane:alpha"})

    asyncio.run(scenario())
    persist.assert_awaited_once()
    assert adapter._lane_state["message_lanes"]["123456:77"] == "alpha"
    lane = adapter._reply_lane("123456", {"reply_message": {"conversation_message_id": 77}})
    assert lane["id"] == "alpha"


@pytest.mark.parametrize("response, field, expected", [
    (77, "message_id", "77"),
    ([{"message_id": 78}], "message_id", "78"),
    ([{"conversation_message_id": 79}], "conversation_message_id", "79"),
])
def test_plain_and_conversation_message_ids(status_adapter, monkeypatch, response, field, expected):
    adapter, calls = status_adapter

    async def api(method, params):
        calls.append((method, dict(params)))
        return {"response": response if method == "messages.send" else 1}

    monkeypatch.setattr(adapter, "_vk_method", api)

    async def scenario():
        await notice(adapter, "start")
        await notice(adapter, "done")

    asyncio.run(scenario())
    assert calls[1][0] == "messages.edit"
    assert calls[1][1][field] == expected


def test_concurrent_first_send_is_singleflight(status_adapter, monkeypatch):
    adapter, calls = status_adapter
    original = adapter._vk_method

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def api(method, params):
            if method == "messages.send":
                entered.set()
                await release.wait()
            return await original(method, params)

        monkeypatch.setattr(adapter, "_vk_method", api)
        first = asyncio.create_task(notice(adapter, "start"))
        await entered.wait()
        others = [asyncio.create_task(notice(adapter, f"step {i}")) for i in range(3)]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, *others)
        assert all(result.success for result in results)

    asyncio.run(scenario())
    assert [name for name, _ in calls] == ["messages.send", "messages.edit", "messages.edit", "messages.edit"]


@pytest.mark.parametrize("error", [TimeoutError("timeout"), RuntimeError("message no longer editable")])
def test_edit_failure_never_appends_replacement(status_adapter, monkeypatch, error):
    adapter, calls = status_adapter
    original = adapter._vk_method

    async def api(method, params):
        if method == "messages.edit":
            calls.append((method, dict(params)))
            raise error
        return await original(method, params)

    monkeypatch.setattr(adapter, "_vk_method", api)

    async def scenario():
        await notice(adapter, "start")
        for text in ("step 1", "step 2", "done"):
            assert not (await notice(adapter, text)).success
        assert (await notice(adapter, "next turn", key="new-run")).success

    asyncio.run(scenario())
    assert [name for name, _ in calls] == ["messages.send", "messages.edit", "messages.send"]
    state = next(iter(adapter._status_cache.values()))
    assert state.message_id == "cmid:77"


@pytest.mark.parametrize("response", [0, None, "0", ""])
def test_accepted_send_without_editable_id_does_not_repeat(status_adapter, monkeypatch, response):
    adapter, calls = status_adapter

    async def api(method, params):
        calls.append((method, dict(params)))
        return {"response": response}

    monkeypatch.setattr(adapter, "_vk_method", api)

    async def scenario():
        for text in ("start", "step 1", "step 2", "done"):
            assert (await notice(adapter, text)).success

    asyncio.run(scenario())
    assert [name for name, _ in calls] == ["messages.send"]


def test_ambiguous_first_send_only_uses_existing_bounded_stable_id_retry(status_adapter, monkeypatch):
    adapter, calls = status_adapter
    monkeypatch.setattr(vk, "VK_TRANSIENT_RETRY_DELAY_SECONDS", 0)

    async def api(method, params):
        calls.append((method, dict(params)))
        raise TimeoutError("timeout")

    monkeypatch.setattr(adapter, "_vk_method", api)

    async def scenario():
        for text in ("start", "step 1", "step 2", "done"):
            assert not (await notice(adapter, text)).success

    asyncio.run(scenario())
    assert [name for name, _ in calls] == ["messages.send"] * 2
    assert calls[0][1] == calls[1][1]  # same VK random_id, never a new heartbeat send


def test_failed_first_send_is_suppressed_until_new_key(status_adapter, monkeypatch):
    adapter, calls = status_adapter
    original = adapter._vk_method

    async def api(method, params):
        if params.get("message") == "start":
            calls.append((method, dict(params)))
            raise RuntimeError("delivery rejected")
        return await original(method, params)

    monkeypatch.setattr(adapter, "_vk_method", api)

    async def scenario():
        assert not (await notice(adapter, "start")).success
        assert not (await notice(adapter, "done")).success
        assert (await notice(adapter, "next", key="new-run")).success
        assert (await adapter.send("123456", "final reply")).success

    asyncio.run(scenario())
    assert [name for name, _ in calls] == ["messages.send"] * 3


@pytest.mark.parametrize("blocked_operation", ["messages.send", "messages.edit"])
def test_eviction_does_not_replace_active_owner_or_resurrect_stale_entry(status_adapter, monkeypatch, blocked_operation):
    adapter, calls = status_adapter
    adapter._STATUS_CACHE_MAX = 2
    original = adapter._vk_method

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def api(method, params):
            if method == blocked_operation and params.get("message") == "blocked":
                entered.set()
                await release.wait()
            return await original(method, params)

        monkeypatch.setattr(adapter, "_vk_method", api)
        if blocked_operation == "messages.edit":
            await notice(adapter, "start", key="old")
        first = asyncio.create_task(notice(adapter, "blocked", key="old"))
        await entered.wait()
        second = asyncio.create_task(notice(adapter, "latest", key="old"))
        await asyncio.sleep(0)
        await notice(adapter, "new", key="new1")
        await notice(adapter, "new", key="new2")
        assert len(adapter._status_cache) == 2
        assert all(key[2] != "old" for key in adapter._status_cache)
        # Arrival AFTER eviction must still share the active owner's lock.
        third = asyncio.create_task(notice(adapter, "latest", key="old"))
        await asyncio.sleep(0)
        release.set()
        assert all(result.success for result in await asyncio.gather(first, second, third))
        assert len(adapter._status_cache) == 2
        assert all(key[2] != "old" for key in adapter._status_cache)
        del first, second, third
        await asyncio.sleep(0)

    asyncio.run(scenario())
    gc.collect()
    assert len(adapter._status_owners) == 2
    assert [name for name, _ in calls].count("messages.send") == 3


@pytest.mark.parametrize("failed", [True, False])
def test_failed_and_noneditable_receipts_are_bounded(status_adapter, monkeypatch, failed):
    adapter, _ = status_adapter
    adapter._STATUS_CACHE_MAX = 2

    async def api(method, params):
        if failed:
            raise RuntimeError("delivery rejected")
        return {"response": 0}

    monkeypatch.setattr(adapter, "_vk_method", api)

    async def scenario():
        for index in range(10):
            await notice(adapter, "start", key=f"run-{index}")
            assert len(adapter._status_cache) <= 2

    asyncio.run(scenario())
    gc.collect()
    assert len(adapter._status_cache) == len(adapter._status_owners) == 2


@pytest.mark.parametrize("cancel_first", [True, False])
def test_cancellation_releases_waiters_without_duplicate_send(status_adapter, monkeypatch, cancel_first):
    adapter, calls = status_adapter
    original = adapter._vk_method

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def api(method, params):
            calls.append((method, dict(params)))
            entered.set()
            await release.wait()
            return {"response": [{"conversation_message_id": 77}]}

        monkeypatch.setattr(adapter, "_vk_method", api)
        first = asyncio.create_task(notice(adapter, "start"))
        await entered.wait()
        waiter = asyncio.create_task(notice(adapter, "done"))
        await asyncio.sleep(0)
        cancelled = first if cancel_first else waiter
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        release.set()
        if cancel_first:
            assert not (await waiter).success
        else:
            assert (await first).success
        monkeypatch.setattr(adapter, "_vk_method", original)
        await notice(adapter, "heartbeat")

    asyncio.run(scenario())
    assert [name for name, _ in calls].count("messages.send") == 1


def test_shutdown_does_not_repopulate_cache_or_send_waiting_status(status_adapter, monkeypatch):
    adapter, calls = status_adapter
    original = adapter._vk_method

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def api(method, params):
            entered.set()
            await release.wait()
            return await original(method, params)

        monkeypatch.setattr(adapter, "_vk_method", api)
        first = asyncio.create_task(notice(adapter, "start"))
        await entered.wait()
        waiter = asyncio.create_task(notice(adapter, "done"))
        await asyncio.sleep(0)
        await adapter.disconnect()
        release.set()
        await first
        assert not (await waiter).success
        assert not (await notice(adapter, "late", key="other")).success
        assert not adapter._status_cache
        del first, waiter
        await asyncio.sleep(0)

    asyncio.run(scenario())
    gc.collect()
    assert not adapter._status_owners
    assert [name for name, _ in calls] == ["messages.send"]
