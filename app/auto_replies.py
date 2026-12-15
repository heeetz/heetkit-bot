"""Channel rules and session-only chat context for automatic AI replies."""

import asyncio
import random
import re
from collections import defaultdict, deque
from time import monotonic
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import ConfigDict, Field, StrictBool, StrictInt, field_validator

from app.ai_user_blocks import Username
from app.config.ai_setup import effective_ai_setup
from app.services.ai_request_policy import PolicyDecision
from app.services.contracts import ChatLine
from app.services.twitch import stream_values
from app.settings_models import SettingsModel, SingleLine
from app.twitch.events import IncomingChatMessage
from app.twitch.permissions import has_permission
from app.utils.cooldown import CooldownManager, CooldownPolicy
from app.utils.logging import privacy_log_scope

if TYPE_CHECKING:
    from app.commands.registry import CommandContext


_PENDING_SECONDS = 30
# A short chat reply that arrives later than this is stale; !ask keeps the longer provider timeout.
_AI_TIMEOUT_SECONDS = 15
AUTO_REPLY_VERSIONS = (1, 2)
_BufferedLine = tuple[float, str, ChatLine]


def _fold(text: str) -> str:
    return " ".join(text.casefold().split())


def _sent_by_bot(sent, message_id: str | None, text: str | None) -> bool:
    return any(message_id == sent_id if message_id and sent_id else text == body for sent_id, body in sent)


def _addresses_streamer(message: IncomingChatMessage, text: str) -> bool:
    # Local heuristic: question marks, whole second-person words in en/uk/ru, or a channel name.
    return ("?" in text or re.search(
        r"\b(you|your|yours|yourself|ти|ты|ви|вы|тебе|тебя|тобі|тобою|тобой|твій|твой|твоя|твоє|твое|твоё|"
        r"твої|твои|вас|вам|вами|ваш|ваша|ваше|ваші|ваши)\b", text) is not None
        or any(name and re.search(rf"(?<!\w){re.escape(_fold(name))}(?!\w)", text)
               for name in (message.channel, message.channel_display_name)))


class AutoReplySettings(SettingsModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mentions: StrictBool = False
    replies: StrictBool = False
    keywords_enabled: StrictBool = False
    random_enabled: StrictBool = False
    random_mode: Literal["skip", "answer"] = "skip"
    web_search: StrictBool = False
    keywords: list[Annotated[SingleLine, Field(max_length=80)]] = Field(default_factory=list, max_length=50)
    chance_percent: StrictInt = Field(1, ge=0, le=100)
    context_messages: StrictInt = Field(10, ge=0, le=20)
    channel_cooldown_seconds: StrictInt = Field(20, ge=5, le=3600)
    max_replies: StrictInt = Field(3, ge=1, le=30)
    period_seconds: StrictInt = Field(120, ge=30, le=3600)
    viewer_cooldown_seconds: StrictInt = Field(60, ge=5, le=3600)
    ignored_logins: list[Username] = Field(
        default_factory=lambda: ["nightbot", "streamelements", "moobot", "fossabot", "streamlabs"], max_length=100)

    @field_validator("keywords", "ignored_logins")
    @classmethod
    def distinct(cls, values):
        if len(set(map(_fold, values))) != len(values):
            raise ValueError
        return values

    @property
    def enabled(self) -> bool:
        return (self.mentions or self.replies or (self.keywords_enabled and bool(self.keywords))
                or (self.random_enabled and self.chance_percent > 0))

    def payload(self) -> dict:
        return {"version": AUTO_REPLY_VERSIONS[-1], **self.model_dump()}

    def match(self, message: IncomingChatMessage, bot_id: str, login: str, sent=()) -> str | None:
        streamer = bot_id == message.channel_id
        parent_is_bot = (message.parent_user_id == bot_id if message.parent_user_id
                         else (message.parent_user_login or "").casefold() == login)
        if parent_is_bot and streamer:
            parent_is_bot = _sent_by_bot(sent, message.parent_message_id, message.parent_message_body)
        if self.replies and parent_is_bot:
            return "replies"
        text = _fold(message.content)
        if self.mentions and not streamer and re.search(rf"(?<![\w@])@?{re.escape(login)}(?![\w@])", text):
            return "mentions"
        if self.keywords_enabled and any(re.search(rf"(?<!\w){re.escape(_fold(word))}(?!\w)", text)
                                         for word in self.keywords):
            return "keywords"
        if not self.random_enabled or not self.chance_percent:
            return None
        if (message.parent_user_id or message.parent_user_login or message.parent_message_id) and not parent_is_bot:
            return None
        if any(target != login for target in re.findall(r"(?<!\w)@([a-z0-9_]+)", text)):
            return None
        if self.random_mode == "skip" and _addresses_streamer(message, text):
            return None
        return "random" if random.random() < self.chance_percent / 100 else None


class AutoReplies:
    def __init__(self, cooldowns: CooldownManager, *, clock=monotonic, sleep=asyncio.sleep):
        self.settings = AutoReplySettings()
        self._clock = clock
        self._sleep = sleep
        self._cooldowns = cooldowns
        self._lines: dict[str, deque[_BufferedLine]] = {}
        self._sent: dict[str, deque[tuple[str | None, str]]] = {}
        self._completed: dict[str, deque[float]] = defaultdict(deque)
        self._delivery: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._busy: dict[str, asyncio.Event] = {}
        self._pending: dict[str, tuple[str, asyncio.Task]] = {}
        self._disabled = 0

    def reset(self) -> None:
        self._disabled += 1
        self._lines = {}
        self._sent.clear()
        for _, task in self._pending.values():
            task.cancel()
        self._pending.clear()

    def disable(self) -> None:
        self.reset()

    def configure(self, settings: AutoReplySettings) -> None:
        if not settings.enabled:
            self.disable()
        elif settings.context_messages != self.settings.context_messages:
            self._lines = {key: deque(lines, maxlen=settings.context_messages) for key, lines in self._lines.items()}
        self.settings = settings

    def purge(self, user_id: str) -> None:
        self._sent.pop(user_id, None)
        for channel, (author, task) in tuple(self._pending.items()):
            if author == user_id:
                task.cancel()
                del self._pending[channel]
        for channel, lines in self._lines.items():
            self._lines[channel] = deque((line for line in lines if line[1] != user_id), maxlen=lines.maxlen)

    async def send_ask(self, context: "CommandContext", question: str, answer: str, outgoing: str) -> bool:
        async with self._delivery[context.message.channel_id]:
            if not await context.send_reply(outgoing):
                return False
            self._note_ask(context, question, answer, outgoing)
            return True

    def _note_ask(self, context: "CommandContext", question: str, answer: str, outgoing: str) -> None:
        """Count a delivered !ask answer toward the auto-reply budget and keep it as chat context."""
        message, settings = context.message, self.settings
        channel = message.channel_id
        if not settings.enabled or not channel.strip():
            return
        policy = CooldownPolicy(settings.viewer_cooldown_seconds, settings.channel_cooldown_seconds)
        self._cooldowns.record_global(f"auto_reply:{channel}", policy)
        now = self._clock()
        self._completed[channel].append(now)
        bot_id = context.services.settings.twitch_bot_user_id
        if bot_id == channel:
            self._sent.setdefault(channel, deque(maxlen=20)).append((None, outgoing.strip()))
        lines = self._lines.setdefault(channel, deque(maxlen=settings.context_messages))
        user_id, login = message.author.twitch_user_id, message.author.username.strip().casefold()
        if message.privacy_allowed and user_id and login and not self._excluded(context, user_id, login):
            lines.append((now, user_id, ChatLine(login, question)))
        lines.append((now, bot_id, ChatLine(context.services.settings.twitch_bot_username.casefold(), answer)))

    def _excluded(self, context: "CommandContext", user_id: str, login: str) -> bool:
        services, channel = context.services, context.message.channel_id
        return (login in self.settings.ignored_logins or services.users.logs_suppressed(user_id)
                or (services.ai_user_blocks is not None and services.ai_user_blocks.is_blocked(user_id, login))
                or (services.command_restrictions is not None
                    and services.command_restrictions.match(channel, user_id, "ask", login) is not None))

    async def _chat_context(self, context: "CommandContext", previous, limit: int) -> tuple[ChatLine, ...]:
        message, services = context.message, context.services
        parent_id = (message.parent_user_id or "").strip()
        login = (message.parent_user_login or "").strip().casefold()
        body = (message.parent_message_body or "").strip()
        parent = None
        if (self.settings.context_messages and parent_id and login and body and login not in self.settings.ignored_logins
                and services.filter_manager.evaluate_message(body).allowed
                and services.ai_request_policy.check(body) == PolicyDecision.ALLOW):
            try:
                opted_out = await services.users.is_storage_opted_out(parent_id)
            except Exception as error:
                context.logger.error("Could not check storage opt-out: %s", type(error).__name__)
                opted_out = True
            if opted_out:
                previous = tuple(line for line in previous if line[1] != parent_id)
            elif not self._excluded(context, parent_id, login):
                parent = ChatLine(login, body[:limit], is_parent=True)

        # A viewer can opt out while the parent lookup is in flight.
        # Filters may have changed since a line was buffered.
        lines = [ChatLine(line.login, line.text[:limit]) for _, uid, line in previous
                 if not self._excluded(context, uid, line.login)
                 and services.filter_manager.evaluate_message(line.text).allowed
                 and services.ai_request_policy.check(line.text) == PolicyDecision.ALLOW]
        if parent:
            if lines and lines[-1] == ChatLine(parent.login, parent.text):
                lines.pop()
            lines.append(parent)
        return tuple(lines)

    def _channel_delay(self, channel: str) -> float:
        now = self._clock()
        completed = self._completed[channel]
        period = self.settings.period_seconds
        while completed and completed[0] <= now - period:
            completed.popleft()
        cap = self.settings.max_replies
        delay = self._cooldowns.remaining(f"auto_reply:{channel}", None, self.settings.channel_cooldown_seconds)
        if len(completed) >= cap:
            delay = max(delay, completed[-cap] + period - now)
        return delay

    def _defer(self, context: "CommandContext", line: _BufferedLine, trigger: str) -> None:
        channel, session = context.message.channel_id, context.message.send_session
        task = asyncio.create_task(self._answer_pending(context, line, trigger))
        self._pending[channel] = (line[1], task)
        session.tasks.add(task)

        def finished(done):
            session.tasks.discard(done)
            if self._pending.get(channel) == (line[1], done):
                del self._pending[channel]

        task.add_done_callback(finished)

    async def _answer_pending(self, context: "CommandContext", line: _BufferedLine, trigger: str) -> None:
        channel = context.message.channel_id
        expires = line[0] + _PENDING_SECONDS
        try:
            if channel in self._busy:
                try:
                    async with asyncio.timeout(expires - self._clock()):
                        await self._busy[channel].wait()
                except TimeoutError:
                    return
            now = self._clock()
            delay = self._channel_delay(channel)
            if now + delay > expires:
                return
            if delay:
                await self._sleep(delay)
            if self._clock() > expires or await context.services.users.is_storage_opted_out(line[1]):
                return
            await self._dispatch(context, line, trigger)
        except Exception as error:
            context.logger.error("Pending auto-reply failed: %s", type(error).__name__)

    async def dispatch(self, context: "CommandContext") -> bool:
        return await self._dispatch(context)

    async def _dispatch(self, context: "CommandContext", pending: _BufferedLine | None = None, trigger=None) -> bool:
        message, services = context.message, context.services
        settings, session = self.settings, message.send_session
        if not settings.enabled or not message.privacy_allowed or session is None or not session.active:
            return False
        state = services.runtime_state
        if state is None or not state.ai_enabled:
            return False
        author, channel = message.author, message.channel_id
        user_id, login = author.twitch_user_id, author.username.strip().casefold()
        bot_id, bot_login = services.settings.twitch_bot_user_id, services.settings.twitch_bot_username.casefold()
        prompt = message.content.strip()
        limit = effective_ai_setup(services.settings).max_question_length
        if (not channel.strip() or not user_id.strip() or not login or not bot_id or not bot_login or not prompt
                or not services.ai.is_available or len(prompt) > limit):
            return False
        sent = self._sent.get(channel, ())
        if user_id == bot_id == channel:
            if _sent_by_bot(sent, message.message_id, message.content):
                return False
        elif author.is_bot or user_id == bot_id or login == bot_login:
            return False

        ask = state.get_command_settings("ask")
        if (not state.command_stream_available(ask.stream_availability) or not has_permission(author, ask.permission)
                or self._excluded(context, user_id, login)
                or not services.filter_manager.evaluate_message(prompt).allowed
                or services.ai_request_policy.check(prompt) != PolicyDecision.ALLOW):
            return False

        now = self._clock()
        lines = self._lines.setdefault(channel, deque(maxlen=settings.context_messages))
        while lines and lines[0][0] < now - 300:
            lines.popleft()
        if pending is None:
            previous = tuple(lines)
            line = (now, user_id, ChatLine(login, prompt))
            lines.append(line)
            trigger = settings.match(message, bot_id, bot_login, sent)
            if not trigger:
                return False
        else:
            if now - pending[0] > _PENDING_SECONDS or not getattr(settings, trigger):
                return False
            if self._pending.get(channel) != (user_id, asyncio.current_task()):
                return False
            del self._pending[channel]
            line = pending
            previous = tuple(item for item in lines if item is not pending)

        key = f"auto_reply:{channel}"
        policy = CooldownPolicy(settings.viewer_cooldown_seconds, settings.channel_cooldown_seconds)
        if self._cooldowns.remaining(key, user_id, policy.per_user_seconds):
            return False
        direct = trigger in ("mentions", "replies")
        if direct and channel in self._pending:
            self._pending.pop(channel)[1].cancel()
        # Another attempt may have started while the pending author's privacy was checked.
        if channel in self._busy or self._channel_delay(channel):
            if direct:
                self._defer(context, line, trigger)
            return False
        # Every admitted attempt, deferred ones included, starts the viewer's pause.
        self._cooldowns.check_and_record(key, user_id, policy, defer_global=True)

        from app.commands.ai import valid_envelope

        self._busy[channel] = asyncio.Event()
        disabled = self._disabled
        try:
            with privacy_log_scope(True, count_metrics=True):
                stream = {}
                if trigger == "random":
                    stream["addressed_to_streamer"] = True
                    if settings.random_mode == "answer":
                        values = await stream_values(services)
                        stream.update(stream_title=values["title"], stream_category=values["game"])
                chat_context = await self._chat_context(context, previous, limit)
                if (not session.active or disabled != self._disabled or not state.ai_enabled
                        or settings is not self.settings or self._excluded(context, user_id, login)):
                    return True
                try:
                    async with asyncio.timeout(_AI_TIMEOUT_SECONDS):
                        reply = await services.ai.generate_reply(
                            prompt=prompt, user_id=user_id, chat_context=chat_context, chat_login=login,
                            web_search=settings.web_search, **stream)
                except TimeoutError:
                    return True
                async with self._delivery[channel]:
                    # Recheck eligibility after generation and any in-flight !ask send.
                    if (not session.active or disabled != self._disabled or not state.ai_enabled
                            or not reply.is_available or reply.status != "success" or not valid_envelope(reply.text)
                            or self._excluded(context, user_id, login) or self._channel_delay(channel)):
                        return True
                    sender = context.reply_sender()
                    if not await sender.reply(reply.text):
                        return True
                    self._cooldowns.record_global(key, policy)
                    self._completed[channel].append(self._clock())
                    if disabled == self._disabled and channel in self._lines:
                        self._lines[channel].append((self._clock(), bot_id, ChatLine(bot_login, reply.text)))
                        if bot_id == channel:
                            sent = self._sent.setdefault(channel, deque(maxlen=20))
                            sent.append((sender.last_message_id, reply.text.strip()))
        finally:
            self._busy.pop(channel).set()
        return True
