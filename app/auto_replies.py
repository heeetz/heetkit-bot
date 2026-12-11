"""Channel rules and session-only chat context for automatic AI replies."""

import random
import re
from collections import defaultdict, deque
from time import monotonic
from typing import TYPE_CHECKING, Annotated

from pydantic import ConfigDict, Field, StrictBool, StrictInt, field_validator

from app.ai_user_blocks import Username
from app.config.ai_setup import effective_ai_setup
from app.services.ai_request_policy import PolicyDecision
from app.services.contracts import ChatLine
from app.settings_models import SettingsModel, SingleLine
from app.twitch.events import IncomingChatMessage
from app.twitch.permissions import has_permission
from app.utils.cooldown import CooldownManager, CooldownPolicy
from app.utils.logging import privacy_log_scope

if TYPE_CHECKING:
    from app.commands.registry import CommandContext


def _fold(text: str) -> str:
    return " ".join(text.casefold().split())


class AutoReplySettings(SettingsModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mentions: StrictBool = False
    replies: StrictBool = False
    keywords_enabled: StrictBool = False
    random_enabled: StrictBool = False
    web_search: StrictBool = False
    keywords: list[Annotated[SingleLine, Field(max_length=80)]] = Field(default_factory=list, max_length=50)
    chance_percent: StrictInt = Field(1, ge=0, le=100)
    context_messages: StrictInt = Field(10, ge=0, le=20)
    channel_cooldown_seconds: StrictInt = Field(20, ge=5, le=3600)
    max_per_minute: StrictInt = Field(2, ge=1, le=6)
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
        return {"version": 1, **self.model_dump()}

    def match(self, message: IncomingChatMessage, bot_id: str, login: str) -> str | None:
        if self.replies:
            if message.parent_user_id:
                if message.parent_user_id == bot_id:
                    return "replies"
            elif (message.parent_user_login or "").casefold() == login:
                return "replies"
        text = _fold(message.content)
        if self.mentions and re.search(rf"(?<![\w@])@?{re.escape(login)}(?![\w@])", text):
            return "mentions"
        if self.keywords_enabled and any(re.search(rf"(?<!\w){re.escape(_fold(word))}(?!\w)", text)
                                         for word in self.keywords):
            return "keywords"
        if self.random_enabled and random.random() < self.chance_percent / 100:
            return "random"
        return None


class AutoReplies:
    def __init__(self, cooldowns: CooldownManager, *, clock=monotonic):
        self.settings = AutoReplySettings()
        self._clock = clock
        self._cooldowns = cooldowns
        self._lines: dict[str, deque[tuple[float, str, ChatLine]]] = {}
        self._completed: dict[str, deque[float]] = defaultdict(deque)
        self._busy: set[str] = set()
        self._disabled = 0

    def reset(self) -> None:
        self._lines = {}

    def disable(self) -> None:
        self._disabled += 1
        self.reset()

    def configure(self, settings: AutoReplySettings) -> None:
        if not settings.enabled:
            self.disable()
        elif settings.context_messages != self.settings.context_messages:
            self._lines = {key: deque(lines, maxlen=settings.context_messages) for key, lines in self._lines.items()}
        self.settings = settings

    def purge(self, user_id: str) -> None:
        for channel, lines in self._lines.items():
            self._lines[channel] = deque((line for line in lines if line[1] != user_id), maxlen=lines.maxlen)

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
        lines = [ChatLine(line.login, line.text[:limit]) for _, uid, line in previous
                 if not self._excluded(context, uid, line.login)]
        if parent:
            if lines and lines[-1] == ChatLine(parent.login, parent.text):
                lines.pop()
            lines.append(parent)
        return tuple(lines)

    async def dispatch(self, context: "CommandContext") -> bool:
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
                or author.is_bot or user_id == bot_id or login == bot_login
                or not services.ai.is_available or len(prompt) > limit):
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
        previous = tuple(lines)
        lines.append((now, user_id, ChatLine(login, prompt)))
        if not settings.match(message, bot_id, bot_login) or channel in self._busy:
            return False
        completed = self._completed[channel]
        while completed and completed[0] <= now - 60:
            completed.popleft()
        if len(completed) >= settings.max_per_minute:
            return False
        key = f"auto_reply:{channel}"
        policy = CooldownPolicy(settings.viewer_cooldown_seconds, settings.channel_cooldown_seconds)
        if not self._cooldowns.check_and_record(key, user_id, policy, defer_global=True).allowed:
            return False

        from app.commands.ai import valid_envelope

        self._busy.add(channel)
        disabled = self._disabled
        try:
            with privacy_log_scope(True):
                chat_context = await self._chat_context(context, previous, limit)
                if (not session.active or disabled != self._disabled or not state.ai_enabled
                        or settings is not self.settings or self._excluded(context, user_id, login)):
                    return True
                reply = await services.ai.generate_reply(prompt=prompt, user_id=user_id, chat_context=chat_context,
                                                         chat_login=login, web_search=settings.web_search)
                if (session.active and disabled == self._disabled and state.ai_enabled
                        and reply.is_available and reply.status == "success" and valid_envelope(reply.text)):
                    if await context.send_reply(reply.text) and disabled == self._disabled and channel in self._lines:
                        self._lines[channel].append((self._clock(), bot_id, ChatLine(bot_login, reply.text)))
        finally:
            self._cooldowns.record_global(key, policy)
            completed.append(self._clock())
            self._busy.remove(channel)
        return True
