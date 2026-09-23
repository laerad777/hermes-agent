"""Generic lifecycle observer contracts on the current upstream gateway."""

from pathlib import Path
import ast
import textwrap
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.lifecycle_observer import (
    DeliveryResult,
    context_notes,
    emit_once,
    from_send_result,
    observe_runner_delivery,
)
from gateway.platforms.base import SendResult


def _runner():
    return SimpleNamespace(
        session_store=SimpleNamespace(
            lookup_by_session_key=lambda _key: SimpleNamespace(
                session_id="current", prev_session_id="prior"
            )
        )
    )


def test_origin_observer_is_deduplicated_and_bounded():
    runner = _runner()
    with patch("hermes_cli.lifecycle.invoke_hook") as invoke:
        emit_once(
            runner,
            "on_agent_turn_origin",
            session_key="s" * 300,
            run_generation=7,
            turn_id="t" * 300,
            event_kind="agent_turn_origin",
            origin="normal",
            prompt="secret prompt must not be supplied by callers",
        )
        emit_once(
            runner,
            "on_agent_turn_origin",
            session_key="s" * 300,
            run_generation=7,
            turn_id="t" * 300,
            event_kind="agent_turn_origin",
            origin="normal",
        )

    invoke.assert_called_once()
    payload = invoke.call_args.kwargs
    assert payload["session_key"] == "s" * 128
    assert payload["turn_id"] == "t" * 128
    assert payload["run_generation"] == 7
    assert "prompt" not in payload


def test_observer_dedup_cache_is_bounded():
    runner = _runner()
    with patch("hermes_cli.lifecycle.invoke_hook") as invoke:
        for index in range(600):
            emit_once(
                runner,
                "on_agent_turn_origin",
                session_key=f"session-{index}",
                run_generation=1,
                turn_id=f"turn-{index}",
                event_kind="agent_turn_origin",
            )
    assert invoke.call_count == 600
    assert len(runner._gateway_observer_events) == 512


def test_lifecycle_route_resolves_wire_none_profile_from_runtime_identity():
    from gateway.lifecycle_observer import route_profile, _route
    from gateway.session_identity import RoutingIdentity
    from pathlib import Path

    source = SimpleNamespace(platform=SimpleNamespace(value="discord"), profile=None,
                             chat_id="dm", chat_type="dm", thread_id=None, parent_chat_id=None)
    runner = SimpleNamespace(_primary_profile_name="default")
    assert route_profile(source, runner) == "default"
    assert _route(source, runner)["profile"] == "default"
    source._identity = RoutingIdentity(
        transport_profile="default", runtime_profile="routed",
        authorization_home=Path("/tmp"), runtime_home=Path("/tmp"),
    )
    assert route_profile(source, runner) == "routed"
    assert _route(source, runner)["route_profile"] == "routed"


def test_delivery_outcomes_are_conservative_and_typed():
    assert from_send_result(SendResult(True)) == DeliveryResult(True, "certain", "")
    assert from_send_result(SendResult(False, error_kind="forbidden")) == DeliveryResult(
        False, "uncertain", "forbidden"
    )
    assert from_send_result(None) == DeliveryResult(False, "uncertain", "unknown")


@pytest.mark.asyncio
async def test_delivery_observer_uses_persisted_lineage_and_stable_id():
    runner = _runner()
    source = SimpleNamespace(
        platform=SimpleNamespace(value="discord"),
        profile="profile",
        chat_id="chat",
        chat_type="dm",
        thread_id="thread",
        parent_chat_id="parent",
    )
    with patch("hermes_cli.lifecycle.invoke_hook") as invoke:
        for _ in range(2):
            await observe_runner_delivery(
                runner,
                DeliveryResult(True, "certain"),
                source=source,
                session_key="session",
                run_generation=7,
                turn_id="turn",
            )

    invoke.assert_called_once()
    payload = invoke.call_args.kwargs
    assert payload["session_id"] == "current"
    assert payload["lineage_parent_session_id"] == "prior"
    assert payload["delivery_id"]
    assert payload["certainty"] == "certain"


@pytest.mark.asyncio
async def test_failed_delivery_then_successful_retry_has_distinct_stable_receipts(tmp_path, monkeypatch):
    plugin_root = Path(__file__).parents[2] / "external" / "hermes-resync-plugin"
    monkeypatch.syspath_prepend(str(plugin_root))
    from hermes_resync.continuity import ContinuityStore
    from gateway.lifecycle_observer import observe_origin

    store = ContinuityStore(tmp_path / "state.json")
    source = SimpleNamespace(platform=SimpleNamespace(value="discord"), profile="default",
                             chat_id="dm", chat_type="dm", thread_id=None, parent_chat_id=None)
    route = dict(platform="discord", profile="default", route_profile="default",
                 chat_id="dm", chat_type="dm", thread_id="", parent_chat_id="")
    store.record_boundary({**route, "old_session_id": "prior", "new_session_id": "current"})
    runner = _runner()

    def dispatch(name, **event):
        if name == "on_agent_turn_origin":
            return [store.apply_origin(event)]
        store.apply_delivery(event)
        return [None]

    with patch("hermes_cli.lifecycle.invoke_hook", side_effect=dispatch) as hook:
        observe_origin(runner, source=source, session_key="session", session_id="current",
                       lineage_parent_session_id="prior", run_generation=7,
                       turn_id="raw-inbound", origin="normal")
        await observe_runner_delivery(runner, DeliveryResult(False, "uncertain"), source=source,
                                      session_key="session", run_generation=7, turn_id="raw-inbound")
        assert next(iter(store.records.values())).state == "recall_required"
        await observe_runner_delivery(runner, DeliveryResult(True, "certain"), source=source,
                                      session_key="session", run_generation=7, turn_id="raw-inbound")
        assert next(iter(store.records.values())).state == "delivered"
        assert len(next(iter(store.records.values())).delivery_ids) == 2
        assert hook.call_count == 3


@pytest.mark.asyncio
async def test_stream_final_observed_only_after_reconciliation():
    """A stale preview must not settle continuity before the final is repaired."""
    from gateway.run_turn import GatewayTurnMixin

    source = SimpleNamespace(platform=SimpleNamespace(value="discord"), profile="default",
                             chat_id="chat", chat_type="dm", thread_id=None, parent_chat_id=None)
    stream = SimpleNamespace(final_content_delivered=True, final_response_sent=True,
                             delivered_final_matches=lambda _text: False,
                             _turn_split_delivery=True, message_id=None,
                             stream_deltas_enabled=True)
    ctx = SimpleNamespace(stream_consumer_holder=[stream], source=source,
                          session_key="session", run_generation=2,
                          inbound_message_id="raw-inbound", event_message_id="reply-anchor")
    runner = _runner()
    runner._run_agent_mark_streamed_delivery = GatewayTurnMixin._run_agent_mark_streamed_delivery.__get__(runner)
    runner._run_agent_stream_confirmed_final_delivery = lambda *_args, **_kwargs: False
    with patch("gateway.lifecycle_observer.observe_runner_delivery") as observe:
        response = {"final_response": "complete answer"}
        await runner._run_agent_mark_streamed_delivery(response, ctx)
        assert not response.get("already_sent")
        observe.assert_not_called()


@pytest.mark.asyncio
async def test_streamed_delivery_waits_for_media_and_footer(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from gateway.run import GatewayRunner
    from gateway.config import Platform
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session import SessionSource

    root = tmp_path / "media-cache"
    root.mkdir()
    photo = root / "chart.png"
    photo.write_bytes(b"photo")
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (root,))
    source = SessionSource(platform=Platform.SLACK, chat_id="chat", chat_type="dm")
    event = MessageEvent(text="hi", message_type=MessageType.TEXT, source=source, message_id="inbound")
    adapter = SimpleNamespace(
        name="slack", extract_media=BasePlatformAdapter.extract_media,
        extract_images=BasePlatformAdapter.extract_images,
        send_multiple_images=AsyncMock(return_value=SendResult(success=False, error="refused")),
        send=AsyncMock(return_value=SendResult(success=True, message_id="footer")),
    )
    runner = _runner()
    runner._delivery_adapter_for = lambda _source: adapter
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._event_thread_metadata = lambda *_args: {}
    runner._deliver_media_from_response = GatewayRunner._deliver_media_from_response.__get__(runner)
    runner._thread_metadata_for_source = lambda *_args: {}
    runner._reply_anchor_for_event = lambda _event: None
    response = f"Done\nMEDIA:{photo}"
    with patch("gateway.run_turn.observe_runner_delivery", new_callable=AsyncMock) as observe:
        returned = await GatewayRunner._hmwa_deliver_turn_response(
            runner, event, source, SimpleNamespace(session_id="current"), "session", 1,
            {"already_sent": True, "final_response": response}, [], response, "footer", False,
        )
    assert returned is None
    adapter.send_multiple_images.assert_awaited_once()
    adapter.send.assert_awaited_once()
    observe.assert_awaited_once()
    call = observe.await_args
    assert call is not None
    result = call.args[1]
    assert result.success is False and result.certainty == "uncertain"
    assert call.kwargs["turn_id"] == "inbound"


@pytest.mark.asyncio
async def test_queued_first_response_with_failed_media_remains_unconfirmed(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from gateway.run import GatewayRunner
    from gateway.config import Platform
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session import SessionSource

    root = tmp_path / "media-cache"
    root.mkdir()
    photo = root / "chart.png"
    photo.write_bytes(b"photo")
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (root,))
    source = SessionSource(platform=Platform.SLACK, chat_id="chat", chat_type="dm")
    adapter = SimpleNamespace(name="slack", extract_media=BasePlatformAdapter.extract_media,
                              extract_images=BasePlatformAdapter.extract_images,
                              send_multiple_images=AsyncMock(return_value=SendResult(success=False, error="refused")),
                              send=AsyncMock(return_value=SendResult(success=True, message_id="footer")))
    runner = _runner()
    runner._deliver_media_from_response = GatewayRunner._deliver_media_from_response.__get__(runner)
    runner._deliver_queued_first_response = GatewayRunner._deliver_queued_first_response.__get__(runner)
    runner._run_agent_stream_confirmed_final_delivery = lambda *_args, **_kwargs: True
    runner._is_intentional_silence = lambda *_args, **_kwargs: False
    runner._pop_post_delivery_callback = lambda *_args, **_kwargs: None
    runner._thread_metadata_for_source = lambda *_args: {}
    runner._reply_anchor_for_event = lambda _event: None
    runner._delivery_adapter_for = lambda _source: adapter
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._event_thread_metadata = lambda *_args: {}
    response = f"Done\nMEDIA:{photo}"
    result = {"final_response": response}
    ctx = SimpleNamespace(mute_notification_reply=False, session_key="session",
                          stream_consumer_holder=[SimpleNamespace(final_response_sent=True)],
                          _status_thread_metadata={}, event_message_id=None,
                          inbound_message_id="opening", source=source, run_generation=1,
                          persist_user_display_kind=None)
    with patch("gateway.run_turn.observe_runner_delivery", new_callable=AsyncMock) as observe:
        await GatewayRunner._run_agent_deliver_first_response(runner, ctx, adapter, result, result, None)
        assert result["already_sent"] is True
        assert result["media_already_delivered"] is True
        assert result["media_delivery_failed"] is True
        assert observe.await_count == 1
        first_call = observe.await_args
        assert first_call is not None and first_call.args[1].success is False
        event = MessageEvent(text="hi", message_type=MessageType.TEXT, source=source, message_id="opening")
        returned = await GatewayRunner._hmwa_deliver_turn_response(
            runner, event, source, SimpleNamespace(session_id="current"), "session", 1,
            result, [], response, "footer", False,
        )
        assert returned is None
        assert observe.await_count == 2
        final_call = observe.await_args
        assert final_call is not None and final_call.args[1].success is False
    adapter.send_multiple_images.assert_awaited_once()


@pytest.mark.asyncio
async def test_queued_first_response_success_waits_for_outer_footer(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from gateway.run import GatewayRunner
    from gateway.config import Platform
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session import SessionSource

    root = tmp_path / "media-cache"
    root.mkdir()
    photo = root / "chart.png"
    photo.write_bytes(b"photo")
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (root,))
    source = SessionSource(platform=Platform.SLACK, chat_id="chat", chat_type="dm")
    adapter = SimpleNamespace(name="slack", extract_media=BasePlatformAdapter.extract_media,
                              extract_images=BasePlatformAdapter.extract_images,
                              send_multiple_images=AsyncMock(return_value=SendResult(success=True, message_id="photo")),
                              send=AsyncMock(return_value=SendResult(success=False, error="footer refused")))
    runner = _runner()
    runner._deliver_media_from_response = GatewayRunner._deliver_media_from_response.__get__(runner)
    runner._deliver_queued_first_response = GatewayRunner._deliver_queued_first_response.__get__(runner)
    runner._run_agent_stream_confirmed_final_delivery = lambda *_args, **_kwargs: True
    runner._is_intentional_silence = lambda *_args, **_kwargs: False
    runner._pop_post_delivery_callback = lambda *_args, **_kwargs: None
    runner._thread_metadata_for_source = lambda *_args: {}
    runner._reply_anchor_for_event = lambda _event: None
    runner._delivery_adapter_for = lambda _source: adapter
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._event_thread_metadata = lambda *_args: {}
    response = f"Done\nMEDIA:{photo}"
    result = {"final_response": response}
    ctx = SimpleNamespace(mute_notification_reply=False, session_key="session",
                          stream_consumer_holder=[SimpleNamespace(final_response_sent=True)],
                          _status_thread_metadata={}, event_message_id=None,
                          inbound_message_id="opening", source=source, run_generation=1,
                          persist_user_display_kind=None)
    with patch("gateway.run_turn.observe_runner_delivery", new_callable=AsyncMock) as observe:
        await GatewayRunner._run_agent_deliver_first_response(runner, ctx, adapter, result, result, None)
        assert result["already_sent"] is True
        assert result["media_delivery_failed"] is False
        observe.assert_not_awaited()
        event = MessageEvent(text="hi", message_type=MessageType.TEXT, source=source, message_id="opening")
        assert await GatewayRunner._hmwa_deliver_turn_response(
            runner, event, source, SimpleNamespace(session_id="current"), "session", 1,
            result, [], response, "footer", False,
        ) is None
        observe.assert_awaited_once()
        call = observe.await_args
        assert call is not None and call.args[1].success is False
    adapter.send_multiple_images.assert_awaited_once()
    adapter.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_raw_inbound_identity_settles_continuity_after_confirmed_delivery(tmp_path, monkeypatch):
    """A reply anchor differing from the inbound ID cannot strand an observed turn."""
    plugin_root = Path(__file__).parents[2] / "external" / "hermes-resync-plugin"
    monkeypatch.syspath_prepend(str(plugin_root))
    from hermes_resync.continuity import ContinuityStore
    from gateway.lifecycle_observer import observe_origin

    store = ContinuityStore(tmp_path / "continuity.json")
    route = dict(profile="default", route_profile="default", platform="discord",
                 chat_id="chat", chat_type="dm", thread_id=None, parent_chat_id=None)
    store.record_boundary({**route, "old_session_id": "prior", "new_session_id": "current"})
    runner = _runner()
    source = SimpleNamespace(platform=SimpleNamespace(value="discord"), profile="default",
                             chat_id="chat", chat_type="dm", thread_id=None, parent_chat_id=None)
    with patch("hermes_cli.lifecycle.invoke_hook") as hook:
        hook.side_effect = lambda name, **event: [store.apply_origin(event)] if name == "on_agent_turn_origin" else [store.apply_delivery(event)]
        observe_origin(runner, source=source, session_key="session", session_id="current",
                       lineage_parent_session_id="prior", run_generation=3,
                       turn_id="raw-inbound", origin="normal")
        await observe_runner_delivery(runner, DeliveryResult(True, "certain"), source=source,
                                      session_key="session", run_generation=3, turn_id="raw-inbound")
    assert any(record.state == "delivered" for record in store.records.values())


@pytest.mark.asyncio
async def test_partial_text_failure_with_media_success_does_not_certify_delivery(tmp_path, monkeypatch):
    """A successful attachment cannot conceal a failed final text send."""
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session import SessionSource, build_session_key
    from tests.gateway.test_media_only_outcome import _MediaOutcomeAdapter, _allowed_image, _hold_typing

    png = _allowed_image(tmp_path, monkeypatch)
    adapter = _MediaOutcomeAdapter(image_ok=True)
    monkeypatch.setattr(adapter, "_keep_typing", _hold_typing)

    async def failed_send(*_args, **_kwargs):
        return SendResult(False, error="text refused")

    monkeypatch.setattr(adapter, "_send_with_retry", failed_send)
    source = SessionSource(platform=Platform.SIGNAL, chat_id="111", chat_type="dm")
    event = MessageEvent(text="request", message_type=MessageType.TEXT, source=source, message_id="m1")
    async def handler(_event):
        return f"important answer\nMEDIA:{png}"
    adapter.set_message_handler(handler)
    runner = SimpleNamespace(session_store=_runner().session_store)
    monkeypatch.setattr(adapter, "gateway_runner", runner)
    with patch("gateway.lifecycle_observer.observe_runner_delivery") as observe:
        await adapter._process_message_background(event, build_session_key(source))
    assert adapter.images_sent == [str(png)]
    observe.assert_awaited_once()
    result = observe.call_args.args[1]
    assert result.success is False
    assert result.certainty == "uncertain"


def test_adapter_observer_requires_a_real_delivery_attempt():
    """Silent turns are not successes; attachment sends count as attempts."""
    from gateway.platforms.base import BasePlatformAdapter

    import inspect

    text = inspect.getsource(BasePlatformAdapter._process_message_background)
    assert "runner is not None and delivery_attempted" in text
    # The new upstream funnels media through helper methods. Check their
    # result accounting rather than the removed inline implementation.
    attachment_text = inspect.getsource(BasePlatformAdapter._deliver_attachments)
    attachment_text += inspect.getsource(BasePlatformAdapter._send_image_batch)
    attachment_text += inspect.getsource(BasePlatformAdapter._deliver_media_attachments)
    assert "record_delivery(result)" in attachment_text
    assert "record_delivery(media_result)" in attachment_text or "record_delivery(await _send_one" in attachment_text


def test_adapter_observer_uses_terminal_queued_inbound_id():
    """The outer event can deliver a queued turn, not its original message."""
    import inspect
    from gateway.platforms.base import BasePlatformAdapter

    source = inspect.getsource(BasePlatformAdapter._process_message_background)
    assert 'getattr(event, "ledger_message_id", None) or getattr(event, "message_id", None)' in source


def test_hot_path_observer_hooks_are_timeout_bounded():
    from hermes_cli.plugins_dispatch import _HOOK_TIMEOUT_BOUNDED_HOOKS

    assert {"on_agent_turn_origin", "on_delivery_result"} <= _HOOK_TIMEOUT_BOUNDED_HOOKS


def test_compression_exhausted_reset_emits_existing_boundary_hook():
    import inspect
    from gateway.run_turn import GatewayTurnMixin

    source = inspect.getsource(GatewayTurnMixin._hmwa_compression_exhaustion_reset)
    start = source.index('elif agent_result.get("compression_exhausted")')
    end = source.index("\n            response =", start)
    block = source[start:end]
    block = "if" + block[len("elif"):]
    tree = ast.parse(textwrap.dedent(block))
    hook_calls = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not call.args:
            continue
        value = call.args[0]
        if isinstance(value, ast.Constant) and value.value == "on_session_reset":
            hook_calls.append(call)
    assert hook_calls
    keywords = {keyword.arg for keyword in hook_calls[0].keywords}
    assert {"old_session_id", "new_session_id", "reason"} <= keywords


def test_async_observer_callback_is_closed_not_leaked():
    async def accidental_async_hook(**_kwargs):
        return {"context": "must not leak"}

    runner = _runner()
    with patch("hermes_cli.lifecycle.invoke_hook") as invoke:
        invoke.return_value = [accidental_async_hook()]
        assert emit_once(
            runner,
            "on_agent_turn_origin",
            session_key="async",
            run_generation=1,
            turn_id="turn",
            event_kind="agent_turn_origin",
        ) == []


def test_transient_origin_hook_failure_is_retryable():
    from gateway.lifecycle_observer import observe_origin
    from hermes_cli.plugins import PluginManager

    manager = PluginManager()
    callback_calls = []

    def callback(**_kwargs):
        callback_calls.append(True)
        if len(callback_calls) == 1:
            raise RuntimeError("temporary")
        return {"context": "recall"}

    manager._hooks["on_agent_turn_origin"] = [callback]
    source = SimpleNamespace(platform=SimpleNamespace(value="discord"), profile="default",
                             chat_id="chat", chat_type="dm", thread_id=None, parent_chat_id=None)
    runner = _runner()
    with patch("hermes_cli.lifecycle._observe"), patch("hermes_cli.lifecycle._plugin_hooks", side_effect=manager.invoke_hook):
        assert observe_origin(runner, source=source, session_key="session", session_id="current",
                              lineage_parent_session_id="prior", run_generation=1,
                              turn_id="inbound", origin="normal") == []
        assert observe_origin(runner, source=source, session_key="session", session_id="current",
                              lineage_parent_session_id="prior", run_generation=1,
                              turn_id="inbound", origin="normal") == ["recall"]
        assert len(callback_calls) == 2


def test_context_contributions_are_bounded():
    assert context_notes([{"context": " x "}, "y", {"context": 3}]) == ["x", "y"]
    notes = context_notes([{"context": "z" * 5000}] * 20)
    assert len(notes) == 8
    assert all(len(note) == 4096 for note in notes)


def test_ordinary_origin_without_lineage_contributes_no_continuity_note(tmp_path, monkeypatch):
    plugin_root = Path(__file__).parents[2] / "external" / "hermes-resync-plugin"
    monkeypatch.syspath_prepend(str(plugin_root))
    from hermes_resync.continuity import ContinuityStore

    store = ContinuityStore(tmp_path / "continuity.json")
    assert store.apply_origin({"origin": "normal", "run_generation": 1}) is None


def test_existing_reset_hook_records_boundary(tmp_path, monkeypatch):
    plugin_root = Path(__file__).parents[2] / "external" / "hermes-resync-plugin"
    monkeypatch.syspath_prepend(str(plugin_root))
    from hermes_resync import lifecycle
    from hermes_resync.continuity import ContinuityStore

    store = ContinuityStore(tmp_path / "continuity.json")
    monkeypatch.setattr(lifecycle, "_STORE", store)
    lifecycle.on_session_reset(
        profile="profile",
        route_profile="profile",
        platform="discord",
        chat_id="chat",
        chat_type="dm",
        thread_id="thread",
        parent_chat_id="parent",
        old_session_id="prior",
        new_session_id="current",
    )
    key = store._key(
        store.route_key(
            dict(
                profile="profile",
                platform="discord",
                chat_id="chat",
                chat_type="dm",
                thread_id="thread",
                parent_chat_id="parent",
            )
        ),
        "prior",
        "current",
    )
    assert store.records[key].state == "prior_recorded"


def test_plugin_registers_existing_reset_hook_not_parallel_boundary_api():
    plugin_root = Path(__file__).parents[2] / "external" / "hermes-resync-plugin"
    import sys

    sys.path.insert(0, str(plugin_root))
    try:
        from hermes_resync import lifecycle

        names = []

        class Context:
            def register_hook(self, name, _callback):
                names.append(name)

            def register_tool(self, **_kwargs):
                pass

        lifecycle.register(Context())
        assert names == ["on_session_reset", "on_agent_turn_origin", "on_delivery_result"]
        assert "on_session_boundary" not in names
    finally:
        sys.path.remove(str(plugin_root))


@pytest.mark.parametrize(
    ("success", "certainty", "expected"),
    [
        (True, "certain", "delivered"),
        (False, "certain", "recall_required"),
        (True, "uncertain", "recall_required"),
        (False, "not_sent", "recall_required"),
    ],
)
def test_delivery_settles_only_on_certain_success(
    tmp_path, monkeypatch, success, certainty, expected
):
    plugin_root = Path(__file__).parents[2] / "external" / "hermes-resync-plugin"
    monkeypatch.syspath_prepend(str(plugin_root))
    from hermes_resync import lifecycle
    from hermes_resync.continuity import ContinuityStore

    store = ContinuityStore(tmp_path / "continuity.json")
    monkeypatch.setattr(lifecycle, "_STORE", store)
    route = dict(
        profile="profile",
        route_profile="profile",
        platform="discord",
        chat_id="chat",
        chat_type="dm",
        thread_id="thread",
        parent_chat_id="parent",
    )
    lifecycle.on_session_reset(old_session_id="prior", new_session_id="current", **route)
    lifecycle.on_agent_turn_origin(
        event_id="origin",
        run_generation=1,
        turn_id="turn",
        session_id="current",
        lineage_parent_session_id="prior",
        **route,
    )
    lifecycle.on_delivery_result(
        event_id="delivery-event",
        delivery_id="delivery",
        run_generation=1,
        turn_id="turn",
        session_id="current",
        lineage_parent_session_id="prior",
        success=success,
        certainty=certainty,
        **route,
    )
    key = store._key(store.route_key(route), "prior", "current")
    assert store.records[key].state == expected
