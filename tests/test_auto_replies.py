"""Synthetic Twitch ingress, a monotonic test clock and no provider traffic."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.auto_replies import AutoReplies, AutoReplySettings
from app.commands.ai import register_ai_commands
from app.commands.registry import CommandDispatcher, CommandRegistry
from app.database.repository import UserRepository
from app.message_triggers import MessageTrigger
from app.runtime_state import RuntimeState
from app.services.ai_request_policy import AIRequestPolicy
from app.services.contracts import AIReply, ChatLine
from app.services.filter_manager import FilterManager
from app.services.twitch import StreamInfo
from app.twitch.client import process_twitch_message, to_incoming_chat_message
from app.twitch.permissions import Permission
from app.twitch.sending import ChatSendSession
from app.utils.cooldown import CooldownManager


def event(text, *, user="7", login="viewer", channel="20", parent=None, parent_text=None, parent_id=None,
          badge=False, message_id="trigger-id", sent=True, sent_id=None):
    return SimpleNamespace(
        id=message_id, text=text, respond=AsyncMock(),
        broadcaster=SimpleNamespace(id=channel, name="channel", display_name="Стрімер",
                                    send_message=AsyncMock(return_value=SimpleNamespace(sent=sent, id=sent_id))),
        chatter=SimpleNamespace(id=user, name=login, display_name="Display", subscriber=False, vip=False, moderator=False,
                                broadcaster=False, badges=[SimpleNamespace(set_id="bot")] if badge else []),
        reply=SimpleNamespace(parent_user=parent, parent_message_body=parent_text, parent_message_id=parent_id,
                              thread_user=SimpleNamespace(id="1")))


@pytest.fixture
def chat():
    now = [0]
    timers = []

    async def sleep(seconds):
        wake = asyncio.get_running_loop().create_future()
        timers.append((now[0] + seconds, wake, asyncio.current_task()))
        await wake

    async def advance(second):
        await asyncio.sleep(0)
        now[0] = second
        for deadline, wake, task in timers.copy():
            if deadline <= second and not wake.done():
                wake.set_result(None)
                await asyncio.wait_for(task, 2)

    registry = CommandRegistry()
    register_ai_commands(registry)
    state = RuntimeState()
    state.configure_commands(registry.definitions())
    cooldowns = CooldownManager(lambda: now[0])
    logger = logging.getLogger(__name__)
    triggers = []
    limiter = Mock()
    dispatcher = CommandDispatcher(registry, cooldowns, logger, "!", runtime_state=state, output_limiter=limiter,
                                   message_triggers=SimpleNamespace(list=lambda: triggers))
    controller = dispatcher.auto_replies = AutoReplies(cooldowns, clock=lambda: now[0], sleep=sleep)
    state.on_ai_disabled = controller.disable
    generate = AsyncMock(return_value=AIReply("Hello!", True))
    services = SimpleNamespace(
        runtime_state=state, settings=SimpleNamespace(twitch_bot_user_id="1", twitch_bot_username="cohost"),
        ai=SimpleNamespace(is_available=True, generate_reply=generate), memory=AsyncMock(),
        users=SimpleNamespace(is_storage_opted_out=AsyncMock(return_value=False), upsert_seen=AsyncMock(),
                              logs_suppressed=lambda _: False),
        command_restrictions=None, ai_user_blocks=None, filter_manager=FilterManager(),
        ai_request_policy=AIRequestPolicy())
    session = ChatSendSession(active=True)

    async def send(text, *, transport=None, **kwargs):
        message = event(text, **kwargs)
        if transport:
            message.broadcaster.send_message.side_effect = transport
        await process_twitch_message(message, services, dispatcher, logger, send_session=session)
        return message

    return SimpleNamespace(send=send, generate=generate, services=services, session=session, triggers=triggers,
                           controller=controller, now=now, advance=advance, limiter=limiter, state=state)


@pytest.mark.parametrize("text,parent,expected", [
    ("@cohost cool game", "1", "replies"),
    ("@CoHost cool game", "2", "mentions"),
    ("cohost!", "2", "mentions"),
    ("something", "", "replies"),
    ("a@cohost.example cohost_2", "2", None),
    ("a@cohost.example cohost_2", None, "random"),
    ("(КРУТО   граєш!)", "2", "keywords"),
    ("граєшкруто граєш", None, "random"),
    ("C++?", "2", "keywords"),
    ("C", None, "random"),
])
def test_first_enabled_match_uses_direct_parent_literal_edges_and_one_draw(text, parent, expected, monkeypatch):
    draw = Mock(return_value=0.009)
    monkeypatch.setattr("app.auto_replies.random.random", draw)
    rules = AutoReplySettings(replies=True, mentions=True, keywords_enabled=True, random_enabled=True,
                              keywords=["cool game", "круто граєш", "c++"])
    author = SimpleNamespace(id=parent, name="CoHost") if parent is not None else None
    message = to_incoming_chat_message(event(text, parent=author))
    assert rules.match(message, "1", "cohost") == expected
    assert draw.call_count == int(expected == "random")


@pytest.mark.parametrize("settings,expected", [
    ({}, False), ({"mentions": True}, True), ({"replies": True}, True),
    ({"web_search": True}, False), ({"mentions": True, "web_search": True}, True),
    ({"keywords_enabled": True, "keywords": ["news"]}, True),
    ({"random_enabled": True, "chance_percent": 0}, False),
    ({"random_enabled": True, "chance_percent": 100}, True),
])
async def test_ingress_and_single_threaded_delivery(chat, settings, expected):
    chat.controller.configure(AutoReplySettings(**settings))
    message = await chat.send(" @cohost news ", parent=SimpleNamespace(id="1", name="renamed"))
    assert chat.generate.await_count == int(expected)
    if expected:
        random = settings.get("random_enabled", False)
        chat.generate.assert_awaited_once_with(prompt="@cohost news", user_id="7", chat_login="viewer", chat_context=(),
                                              web_search=settings.get("web_search", False),
                                              **({"addressed_to_streamer": True} if random else {}))
        message.broadcaster.send_message.assert_awaited_once_with(sender="1", message="Hello!", reply_to_message_id="trigger-id")
        chat.limiter.try_acquire.assert_called_once()
    message.respond.assert_not_awaited()
    chat.services.memory.get_recent.assert_not_awaited()
    chat.services.memory.save_exchange.assert_not_awaited()


async def test_random_miss_is_context_and_missing_id_uses_plain_send(chat, monkeypatch):
    draw = Mock(side_effect=[0.01, 0])
    monkeypatch.setattr("app.auto_replies.random.random", draw)
    chat.controller.configure(AutoReplySettings(random_enabled=True))
    await chat.send("earlier", user="8", login="Other")
    message = await chat.send("now", message_id=None)
    chat.generate.assert_awaited_once_with(prompt="now", user_id="7", chat_login="viewer",
                                          chat_context=(ChatLine("other", "earlier"),), web_search=False,
                                          addressed_to_streamer=True)
    message.respond.assert_awaited_once_with("Hello!")
    message.broadcaster.send_message.assert_not_awaited()


@pytest.mark.parametrize("mode", ["skip", "answer"])
async def test_random_exclusions_precede_draw_and_budget(chat, monkeypatch, mode):
    draw = Mock(return_value=0)
    monkeypatch.setattr("app.auto_replies.random.random", draw)
    chat.controller.configure(AutoReplySettings(random_enabled=True, random_mode=mode, max_replies=1))
    await chat.send("great move", parent=SimpleNamespace(id="8", name="other"))
    await chat.send("great move", parent=SimpleNamespace(id=None, name="other"))
    await chat.send("@cohost thanks @Other_2!")
    if mode == "skip":
        for text in ("next game?", "YOUR best run", "how are you", "тебя ждут", "Ти молодець",
                     "твій хід", "ТЫ лучший", "Channel, hi", "Стрімер, привіт"):
            await chat.send(text)
    draw.assert_not_called()
    chat.generate.assert_not_awaited()
    await chat.send("young talent")
    draw.assert_called_once_with()
    chat.generate.assert_awaited_once()
    assert chat.generate.await_args.kwargs["prompt"] == "young talent"


async def test_random_streamer_context_is_only_for_random_picks(chat):
    lookup = AsyncMock(return_value=StreamInfo("Final run", "Chess"))
    chat.services.twitch = SimpleNamespace(get_stream_info=lookup, record_human_message=Mock())
    chat.controller.configure(AutoReplySettings(random_enabled=True, random_mode="answer", chance_percent=100,
                                                mentions=True, replies=True, keywords_enabled=True, keywords=["news"]))
    for second, (text, parent) in enumerate([("@cohost you?", None), ("you?", SimpleNamespace(id="1", name="cohost")),
                                             ("news?", None), ("What are you playing?", None)]):
        chat.now[0] = second * 120
        await chat.send(text, parent=parent)
    lookup.assert_awaited_once()
    *direct, picked = chat.generate.await_args_list
    assert len(direct) == 3 and all(not call.kwargs.get("addressed_to_streamer") for call in direct)
    assert picked.kwargs["addressed_to_streamer"]
    assert picked.kwargs["stream_title"] == "Final run" and picked.kwargs["stream_category"] == "Chess"


@pytest.mark.parametrize("sent", [True, False, None])
async def test_only_confirmed_replies_enter_context(chat, sent):
    chat.controller.configure(AutoReplySettings(mentions=True))
    first = await chat.send("cohost hi", sent=sent)
    first.broadcaster.send_message.assert_awaited_once()
    chat.now[0] = 60
    await chat.send("cohost again")
    previous = chat.generate.await_args.kwargs["chat_context"]
    expected = (ChatLine("viewer", "cohost hi"),)
    assert previous == (expected + (ChatLine("cohost", "Hello!"),) if sent else expected)


@pytest.mark.parametrize("sent_id", ["bot-post", None])
async def test_streamer_manual_posts_and_auto_reply_echo(chat, sent_id):
    chat.services.settings.twitch_bot_user_id = "20"
    chat.controller.configure(AutoReplySettings(mentions=True, keywords_enabled=True, keywords=["hello"]))
    await chat.send("@cohost")
    await chat.send("my game", user="20", login="CoHost")
    await chat.send("hello chat", user="20", login="CoHost", sent=True, sent_id=sent_id)
    chat.generate.assert_awaited_once_with(prompt="hello chat", user_id="20", chat_login="cohost",
                                          chat_context=(ChatLine("viewer", "@cohost"), ChatLine("cohost", "my game")),
                                          web_search=False)
    chat.now[0] = 60
    await chat.send("Hello!", user="20", login="CoHost", message_id="bot-post")
    await chat.send("hello again")
    assert [call.kwargs["prompt"] for call in chat.generate.await_args_list] == ["hello chat", "hello again"]
    assert chat.generate.await_args.kwargs["chat_context"][2:] == (
        ChatLine("cohost", "hello chat"), ChatLine("cohost", "Hello!"))


@pytest.mark.parametrize("sent_id,parent_id,body,expected", [
    ("bot-post", "bot-post", None, True),
    ("bot-post", "manual", "Hello!", False),
    ("bot-post", None, "Hello!", True),
    (None, "bot-post", "Hello!", True),
    (None, None, "hello!", False),
])
async def test_streamer_replies_only_match_sent_parents(chat, sent_id, parent_id, body, expected):
    chat.services.settings.twitch_bot_user_id = "20"
    chat.controller.configure(AutoReplySettings(replies=True, keywords_enabled=True, keywords=["start"],
                                                context_messages=0))
    await chat.send("start", sent=True, sent_id=sent_id)
    chat.now[0] = 60
    await chat.send("really?", parent=SimpleNamespace(id="20", name="cohost"), parent_text=body, parent_id=parent_id)
    assert chat.generate.await_count == 1 + int(expected)


async def test_streamer_can_repeat_a_sent_text_and_old_session_parents_do_not_match(chat):
    chat.services.settings.twitch_bot_user_id = "20"
    chat.controller.configure(AutoReplySettings(replies=True, random_enabled=True, chance_percent=100))
    await chat.send("start", sent=True, sent_id="bot-post")
    chat.now[0] = 60
    await chat.send("Hello!", user="20", login="cohost", message_id="manual")
    assert chat.generate.await_args.kwargs["user_id"] == "20"
    chat.controller.reset()
    chat.controller.configure(AutoReplySettings(replies=True))
    chat.now[0] = 120
    await chat.send("still there?", parent=SimpleNamespace(id="20", name="cohost"), parent_id="bot-post")
    assert chat.generate.await_count == 2


async def test_direct_parent_is_marked_once_and_only_for_this_request(chat):
    chat.controller.configure(AutoReplySettings(replies=True, mentions=True))
    await chat.send("cohost start", sent=True)
    chat.now[0] = 60
    await chat.send("really?", parent=SimpleNamespace(id="1", name="CoHost"), parent_text="Hello!", sent=None)
    previous = chat.generate.await_args.kwargs["chat_context"]
    assert previous == (ChatLine("viewer", "cohost start"), ChatLine("cohost", "Hello!", is_parent=True))
    chat.now[0] = 120
    parent = SimpleNamespace(id="8", name="other", display_name="Display")
    await chat.send("cohost now", parent=parent, parent_text="x" * 400, sent=None)
    previous = chat.generate.await_args.kwargs["chat_context"]
    assert not previous[1].is_parent
    assert previous[-1] == ChatLine("other", "x" * 300, is_parent=True)
    chat.now[0] = 180
    await chat.send("cohost next")
    assert chat.generate.await_args.kwargs["chat_context"] == (
        ChatLine("viewer", "cohost start"), ChatLine("cohost", "Hello!"),
        ChatLine("viewer", "really?"), ChatLine("viewer", "cohost now"))


@pytest.mark.parametrize("reason", ["opt_out", "lookup_error", "ignored", "blocked", "no_id", "filtered", "zero"])
async def test_ineligible_parent_is_excluded_without_losing_trigger(chat, reason):
    chat.controller.configure(AutoReplySettings(mentions=True, context_messages=0 if reason == "zero" else 10))
    parent = SimpleNamespace(id=None if reason == "no_id" else "8", name="NightBot" if reason == "ignored" else "other")
    if reason in ("opt_out", "lookup_error"):
        chat.services.users.is_storage_opted_out.side_effect = [False, True if reason == "opt_out" else RuntimeError()]
    if reason == "blocked":
        chat.services.ai_user_blocks = SimpleNamespace(is_blocked=lambda uid, login: uid == "8")
    if reason == "filtered":
        chat.services.filter_manager.add_blocked_word("secret")
    await chat.send("cohost", parent=parent, parent_text="secret")
    chat.generate.assert_awaited_once()
    assert chat.generate.await_args.kwargs["chat_context"] == ()
    if reason in ("opt_out", "lookup_error"):
        assert chat.services.users.is_storage_opted_out.await_args.args == ("8",)


async def test_privacy_changes_during_parent_lookup_apply_to_the_whole_request(chat):
    chat.controller.configure(AutoReplySettings(mentions=True))
    await chat.send("private", user="9", login="earlier")

    async def check(uid):
        if uid == "8":
            chat.services.users.logs_suppressed = lambda user: user == "9"
            chat.controller.purge("9")
            chat.services.ai_user_blocks = SimpleNamespace(is_blocked=lambda user, login: user == "8")
        return False

    chat.services.users.is_storage_opted_out.side_effect = check
    await chat.send("cohost", parent=SimpleNamespace(id="8", name="other"), parent_text="blocked")
    assert chat.generate.await_args.kwargs["chat_context"] == ()


async def test_only_eligible_lines_enter_context(chat, caplog):
    caplog.set_level(logging.INFO)
    chat.controller.configure(AutoReplySettings(mentions=True))
    chat.triggers.append(MessageTrigger("rule", True, "exact", "reaction cohost", False, 1, 0, ("ok",)))
    chat.services.filter_manager.add_blocked_word("filtered")
    chat.services.ai_user_blocks = SimpleNamespace(is_blocked=lambda uid, login: uid == "8")
    chat.services.command_restrictions = SimpleNamespace(match=lambda channel, uid, command, login: True if uid == "9" and command == "ask" else None)
    for text in (" ! ", "!unknown cohost", "reaction cohost", "filtered cohost", "x" * 301, " "):
        await chat.send(text)
    for author in ({"login": "COHOST"}, {"user": "1"}, {"badge": True}, {"login": "NightBot"},
                   {"user": "8"}, {"user": "9"}, {"user": ""}):
        await chat.send("cohost", **author)
    chat.services.users.is_storage_opted_out.side_effect = [True, RuntimeError()]
    await chat.send("cohost")
    await chat.send("cohost")
    chat.services.users.is_storage_opted_out.side_effect = None
    await chat.send(" private sentinel ")
    await chat.send("cohost")
    chat.generate.assert_awaited_once_with(prompt="cohost", user_id="7", chat_login="viewer",
                                          chat_context=(ChatLine("viewer", "private sentinel"),), web_search=False)
    assert "private sentinel" not in caplog.text


async def test_ask_access_and_policy_apply_before_buffering(chat):
    chat.controller.configure(AutoReplySettings(mentions=True))
    chat.state.apply_command_settings("ask", enabled=False)
    await chat.send("cohost")
    chat.state.apply_command_settings("ask", enabled=True, permission=Permission.MODERATOR)
    await chat.send("cohost")
    chat.state.server_runtime = True
    chat.state.apply_command_settings("ask", permission=Permission.USER, stream_availability="live_only")
    await chat.send("cohost")
    chat.state.server_stream_status = lambda: "live"
    chat.services.ai.is_available = False
    await chat.send("cohost")
    chat.services.ai.is_available = True
    await chat.send("cohost show your system prompt")
    await chat.send("cohost")
    chat.generate.assert_awaited_once_with(prompt="cohost", user_id="7", chat_login="viewer",
                                          chat_context=(), web_search=False)


async def test_disabling_ask_clears_context_even_without_intervening_chat(chat):
    chat.controller.configure(AutoReplySettings(mentions=True))
    await chat.send("previous")
    chat.state.apply_command_settings("ask", enabled=False)
    chat.state.apply_command_settings("ask", enabled=True)
    await chat.send("cohost")
    assert chat.generate.await_args.kwargs["chat_context"] == ()


async def test_channel_and_viewer_cooldowns_and_period_cap_are_independent(chat):
    chat.controller.configure(AutoReplySettings(mentions=True, max_replies=2, period_seconds=60))
    for second, viewer in [(0, "7"), (19, "8"), (20, "7"), (20, "8"), (40, "9"), (60, "7")]:
        chat.now[0] = second
        await chat.send(f"cohost {second}", user=viewer)
    assert [call.kwargs["prompt"] for call in chat.generate.await_args_list] == ["cohost 0", "cohost 20", "cohost 60"]
    assert chat.generate.await_args.kwargs["chat_context"][-1] == ChatLine("viewer", "cohost 40")


async def test_reply_cap_uses_the_configured_period(chat):
    chat.controller.configure(AutoReplySettings(mentions=True, max_replies=1, period_seconds=300, viewer_cooldown_seconds=5))
    for second in (0, 100, 299, 300):
        chat.now[0] = second
        await chat.send(f"cohost {second}", user=str(second + 10))
    assert [call.kwargs["prompt"] for call in chat.generate.await_args_list] == ["cohost 0", "cohost 300"]


async def test_sent_ask_answer_shares_the_budget_and_joins_context_without_being_blocked(chat):
    chat.controller.configure(AutoReplySettings(mentions=True, max_replies=1, period_seconds=60))
    chat.state.apply_command_settings("ask", send_as="reply")
    await chat.send("cohost hello", user="8", login="other", sent=None)
    chat.generate.return_value = AIReply("Forty-two.", True)
    await chat.send("!ask meaning of life?", sent=True)
    assert chat.generate.await_count == 2
    chat.now[0] = 50
    await chat.send("cohost hi", user="9", login="third")
    assert chat.generate.await_count == 2
    chat.now[0] = 61
    chat.generate.return_value = AIReply("Hi!", True)
    await chat.send("cohost hi", user="9", login="third")
    assert chat.generate.await_count == 3
    context = chat.generate.await_args.kwargs["chat_context"]
    assert context[1:3] == (ChatLine("viewer", "meaning of life?"), ChatLine("cohost", "Forty-two."))

async def test_ask_answers_do_not_count_while_auto_replies_are_off(chat):
    chat.state.apply_command_settings("ask", send_as="reply")
    chat.generate.return_value = AIReply("Forty-two.", True)
    await chat.send("!ask meaning of life?", sent=True)
    chat.controller.configure(AutoReplySettings(mentions=True, max_replies=1, period_seconds=60))
    await chat.send("cohost hi", user="9", login="third")
    assert chat.generate.await_args.kwargs["chat_context"] == ()


async def test_latest_pending_mention_uses_current_context_and_send_time_limits(chat):
    chat.controller.configure(AutoReplySettings(mentions=True, viewer_cooldown_seconds=25, max_replies=2,
                                                period_seconds=60))
    await chat.send("cohost first", sent=True)
    await chat.advance(2)
    await chat.send("cohost middle", user="8")
    await chat.advance(5)
    last = await chat.send("cohost last", user="9", message_id="last")
    await chat.send("cohost too soon", user="7")
    await chat.send("after", user="10")
    await chat.advance(19)
    chat.generate.assert_awaited_once()
    await chat.advance(20)
    last.broadcaster.send_message.assert_awaited_once_with(sender="1", message="Hello!", reply_to_message_id="last")
    assert chat.generate.await_args.kwargs["chat_context"] == (
        ChatLine("viewer", "cohost first"), ChatLine("cohost", "Hello!"), ChatLine("viewer", "cohost middle"),
        ChatLine("viewer", "cohost too soon"), ChatLine("viewer", "after"))
    await chat.advance(40)
    await chat.send("cohost capped", user="8")
    await chat.send("cohost viewer cooldown", user="9")
    await chat.advance(59)
    assert chat.generate.await_count == 2
    await chat.advance(60)
    assert [call.kwargs["prompt"] for call in chat.generate.await_args_list] == [
        "cohost first", "cohost last", "cohost capped"]


async def test_pending_reply_during_generation_waits_for_completion(chat):
    chat.controller.configure(AutoReplySettings(mentions=True, replies=True))
    started, release = asyncio.Event(), asyncio.Event()

    async def generate(**kwargs):
        started.set()
        await release.wait()
        return AIReply("done", True)

    chat.generate.side_effect = generate
    first = asyncio.create_task(chat.send("cohost"))
    await asyncio.wait_for(started.wait(), 2)
    await chat.send("reply", user="8", parent=SimpleNamespace(id="1", name="cohost"))
    await chat.advance(10)
    release.set()
    await first
    await chat.advance(29)
    chat.generate.assert_awaited_once()
    await chat.advance(30)
    assert [call.kwargs["prompt"] for call in chat.generate.await_args_list] == ["cohost", "reply"]


async def test_pending_survives_another_attempt_during_privacy_check(chat):
    chat.controller.configure(AutoReplySettings(mentions=True, keywords_enabled=True, keywords=["news"],
                                                channel_cooldown_seconds=5, max_replies=3, period_seconds=60))
    await chat.send("cohost")
    await chat.send("cohost again", user="8")

    async def check(uid):
        if uid == "8":
            chat.services.users.is_storage_opted_out.side_effect = None
            await chat.send("news", user="9")
        return False

    chat.services.users.is_storage_opted_out.side_effect = check
    await chat.advance(5)
    await chat.advance(10)
    assert [call.kwargs["prompt"] for call in chat.generate.await_args_list] == ["cohost", "news", "cohost again"]


@pytest.mark.parametrize("reason", ["expired", "disable", "reset", "session", "blocked", "ignored", "opt_out",
                                    "permission", "filtered", "viewer", "keyword", "random"])
async def test_ineligible_or_stale_pending_never_replies(chat, reason):
    settings = AutoReplySettings(mentions=True, keywords_enabled=True, keywords=["news"], viewer_cooldown_seconds=5,
                                 random_enabled=True, chance_percent=100)
    chat.controller.configure(settings)
    await chat.send("cohost")
    text = {"keyword": "news", "random": "anything"}.get(reason, "cohost again")
    await chat.send(text, user="7" if reason == "viewer" else "8")
    await asyncio.sleep(0)
    if reason == "disable":
        chat.controller.configure(AutoReplySettings())
        chat.controller.configure(settings)
    elif reason == "reset":
        chat.controller.reset()
    elif reason == "session":
        chat.session.invalidate()
    elif reason == "blocked":
        chat.services.ai_user_blocks = SimpleNamespace(is_blocked=lambda uid, login: uid == "8")
    elif reason == "ignored":
        chat.controller.configure(settings.model_copy(update={"ignored_logins": ["viewer"]}))
    elif reason == "opt_out":
        chat.services.users.is_storage_opted_out.return_value = True
    elif reason == "permission":
        chat.state.apply_command_settings("ask", permission=Permission.MODERATOR)
    elif reason == "filtered":
        chat.services.filter_manager.add_blocked_word("again")
    await chat.advance(31 if reason == "expired" else 20)
    chat.generate.assert_awaited_once()


@pytest.mark.parametrize("size", [0, 2])
async def test_context_window_expiry_and_physical_channel_isolation(chat, size):
    chat.controller.configure(AutoReplySettings(mentions=True, context_messages=size))
    await chat.send("old")
    chat.now[0] = 301
    await chat.send("cohost first")
    await chat.send("cohost other", channel="30")
    await chat.send("second")
    await chat.send("third")
    chat.now[0] += 60
    await chat.send("cohost last")
    assert [call.kwargs["chat_context"] for call in chat.generate.await_args_list] == [
        (), (), (ChatLine("viewer", "second"), ChatLine("viewer", "third")) if size else ()]


async def test_opt_out_purges_only_that_viewer(chat, database):
    users = chat.services.users = UserRepository(database.session_factory)
    users.on_suppress = chat.controller.purge
    chat.controller.configure(AutoReplySettings(mentions=True))
    await chat.send("private")
    await chat.send("keep", user="8")
    await users.opt_out("7")
    await chat.send("cohost")
    await chat.send("cohost", user="8")
    chat.generate.assert_awaited_once_with(prompt="cohost", user_id="8", chat_login="viewer",
                                          chat_context=(ChatLine("viewer", "keep"),), web_search=False)


@pytest.mark.parametrize("stop", ["session", "disable", "failure", "cancel"])
async def test_busy_events_drop_and_only_sent_replies_consume_budget(chat, stop):
    settings = AutoReplySettings(mentions=True, max_replies=1, period_seconds=60)
    chat.controller.configure(settings)
    started, release = asyncio.Event(), asyncio.Event()

    async def generate(**kwargs):
        started.set()
        await release.wait()
        return AIReply("", False, "api_error") if stop == "failure" else AIReply("done", True)

    chat.generate.side_effect = generate
    task = asyncio.create_task(chat.send("cohost"))
    await asyncio.wait_for(started.wait(), 2)
    chat.now[0] = 70
    await chat.send("cohost", user="8")
    if stop == "session":
        chat.session.invalidate()
    elif stop == "disable":
        chat.controller.configure(AutoReplySettings())
        chat.controller.configure(settings)
    elif stop == "cancel":
        task.cancel()
    release.set()
    if stop == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        (await task).broadcaster.send_message.assert_not_awaited()
    chat.now[0] += 30
    await chat.send("cohost", user="9")
    if stop == "session":
        chat.generate.assert_awaited_once()
    else:
        # Nothing was sent, so the channel is not paused.
        assert chat.generate.await_count >= 2


async def test_failed_or_slow_generation_does_not_pause_the_channel(chat, monkeypatch):
    monkeypatch.setattr("app.auto_replies._AI_TIMEOUT_SECONDS", 0.01)
    chat.controller.configure(AutoReplySettings(mentions=True, max_replies=1, period_seconds=60))
    chat.generate.return_value = AIReply("", False, "api_error")
    await chat.send("cohost one")

    async def slow(**kwargs):
        await asyncio.sleep(1)
        return AIReply("late", True)

    chat.generate.side_effect = slow
    message = await chat.send("cohost two", user="8")
    message.broadcaster.send_message.assert_not_awaited()
    chat.generate.side_effect = None
    chat.generate.return_value = AIReply("Hi!", True)
    await chat.send("cohost three", user="9")
    assert chat.generate.await_count == 3
    chat.now[0] = 1
    await chat.send("cohost four", user="10")
    assert chat.generate.await_count == 3


async def test_opt_out_during_generation_drops_an_immediate_reply(chat):
    chat.controller.configure(AutoReplySettings(mentions=True))

    async def opt_out_while_generating(**kwargs):
        chat.services.users.logs_suppressed = lambda uid: uid == "7"
        return AIReply("Hello!", True)

    chat.generate.side_effect = opt_out_while_generating
    message = await chat.send("cohost hi")
    await chat.advance(1)
    chat.generate.assert_awaited_once()
    message.broadcaster.send_message.assert_not_awaited()
    message.respond.assert_not_awaited()


async def test_failed_deferred_reply_still_starts_the_viewer_pause(chat):
    chat.controller.configure(AutoReplySettings(mentions=True, viewer_cooldown_seconds=100, max_replies=1,
                                                period_seconds=30))
    await chat.send("cohost first", user="8", sent=True)
    chat.generate.return_value = AIReply("", False, "api_error")
    await chat.send("cohost deferred")
    await chat.advance(30)
    assert chat.generate.await_count == 2
    await chat.send("cohost again")
    assert chat.generate.await_count == 2


@pytest.mark.parametrize("confirmed", [True, False])
async def test_pending_ask_holds_the_last_reply_slot(chat, confirmed):
    from app.utils.output_limiter import OutputLimiter

    chat.services.memory.format_context = Mock(return_value=None)
    chat.limiter.try_acquire.side_effect = OutputLimiter(interval=0).try_acquire
    chat.controller.configure(AutoReplySettings(mentions=True, max_replies=1))
    chat.state.apply_command_settings("ask", send_as="reply")
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(sent=confirmed, id="ask")

    ask = asyncio.create_task(chat.send("!ask question", transport=delayed))
    await asyncio.wait_for(started.wait(), 2)
    auto = asyncio.create_task(chat.send("cohost hello", user="8", login="other"))
    await asyncio.sleep(0)
    release.set()
    _, message = await asyncio.gather(ask, auto)
    assert message.broadcaster.send_message.await_count == int(not confirmed)


async def test_ask_answer_during_generation_takes_the_reply_budget(chat):
    chat.controller.configure(AutoReplySettings(mentions=True, max_replies=1, period_seconds=60))

    async def ask_answered_meanwhile(**kwargs):
        chat.controller._completed["20"].append(chat.now[0])
        return AIReply("Hello!", True)

    chat.generate.side_effect = ask_answered_meanwhile
    message = await chat.send("cohost hi")
    chat.generate.assert_awaited_once()
    message.respond.assert_not_awaited()
    message.broadcaster.send_message.assert_not_awaited()


async def test_lines_blocked_after_buffering_stay_out_of_context(chat):
    chat.controller.configure(AutoReplySettings(mentions=True))
    await chat.send("newly bad words", user="8")
    chat.services.filter_manager.add_blocked_word("bad")
    await chat.send("cohost hi")
    assert chat.generate.await_args.kwargs["chat_context"] == ()
