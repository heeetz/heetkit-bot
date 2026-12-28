"""Small adapters for Twitch API calls used by command services."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from twitchio import Client
from twitchio.exceptions import HTTPException
from app.config.settings import Settings
from app.ai_user_blocks import verified_user_id
from app.services.filter_manager import FilterManager
from app.twitch.message_correlation import ChatMessageCorrelation
from app.twitch.sending import ChatSender, ChatSendSession, ChatSessionClosedError
from app.utils.output_limiter import OutputLimiter
from app.utils.logging import event_metadata
from app.utils.text import format_duration

logger = logging.getLogger(__name__)

CATEGORY_CACHE_TTL_SECONDS = 90.0


@dataclass(frozen=True, slots=True)
class StreamInfo:
    """Channel title and category; ``started_at`` is set only while live."""
    title: str | None
    game: str | None
    started_at: datetime | None = None

    @property
    def live(self) -> bool:
        return self.started_at is not None

    def uptime_seconds(self, now: datetime | None = None) -> int | None:
        if self.started_at is None:
            return None
        return max(0, int(((now or datetime.now(UTC)) - self.started_at).total_seconds()))


async def stream_values(services) -> dict[str, str]:
    """Chat text for {game}, {title} and {uptime}; blank when Twitch is unreachable."""
    twitch = getattr(services, "twitch", None)
    info = await twitch.get_stream_info() if twitch is not None else None
    if info is None:
        return {"game": "", "title": "", "uptime": ""}
    uptime = info.uptime_seconds()
    return {"game": info.game or "", "title": info.title or "",
            "uptime": "offline" if uptime is None else format_duration(uptime)}


@dataclass(frozen=True, slots=True)
class ShoutoutTarget:
    user_id: str
    login: str
    display_name: str
    game: str = ""

    def values(self) -> dict[str, str]:
        return {"game": self.game, "link": f"https://twitch.tv/{self.login}"}


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True, slots=True)
class _AcceptedAnnouncement:
    # The announcement endpoint confirms success with HTTP 204, without an ID.
    sent: bool = True


class TwitchAPIService:
    """Expose the already-authenticated TwitchIO client to command handlers."""

    def __init__(
        self,
        *,
        category_cache_ttl: float = CATEGORY_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = monotonic,
        output_limiter: OutputLimiter | None = None,
        filter_manager: FilterManager | None = None,
    ) -> None:
        self._client: Any | None = None
        self._channel_user_id: str | None = None
        self._token_user_id: str | None = None
        self._category_cache_ttl = category_cache_ttl
        self._clock = clock
        self._cached_stream: StreamInfo | None = None
        self._stream_cached_at: float | None = None
        self._monitor_client: Client | None = None
        # Application-owned: preserve echo/replay protection across session binds.
        self.chat_messages = ChatMessageCorrelation()
        self.output_limiter = output_limiter if output_limiter is not None else OutputLimiter()
        self._filter_manager = filter_manager
        self._send_session = ChatSendSession()
        self._retiring_sends: set[asyncio.Task] = set()
        self._channel_name: str | None = None
        self._chat_stopping = False
        self.human_messages = 0
        self.on_chat_session_changed: Callable[[], None] | None = None
        # (channel ID, raider ID) -> monotonic time; EventSub may deliver one raid more than once.
        self.recent_raids: dict[tuple[str, str], float] = {}
        self.analytics = None
        self.leaderboards = None

    @property
    def chat_connected(self) -> bool:
        return self._client is not None and self._send_session.active

    @property
    def chat_stopping(self) -> bool:
        return self._chat_stopping

    def record_human_message(self, message) -> None:
        """Count accepted, current-session ingress, never our own output/echo.

        EventSub IDs are reserved by the ingress adapter before this hook. Keep
        only a counter: no message bodies or viewer identities are retained.
        """
        if (self.chat_connected and message.send_session is self._send_session
                and message.channel.casefold() == (self._channel_name or "").casefold()
                # On the streamer's own account, typed messages count; our sends were dropped as echoes.
                and (message.author.twitch_user_id != self._token_user_id
                     or self._token_user_id == self._channel_user_id)
                and not message.is_outgoing and not message.author.is_bot):
            self.human_messages += 1
            event_metadata("activity.observed")

    async def get_broadcaster_live(self, settings: Settings) -> bool:
        """Get Streams using TwitchIO's app authentication, even without chat.

        No user-token cache, EventSub session, OAuth listener or extra scopes.
        The caller bounds requests and handles unknown status/backoff.
        """
        settings.validate_twitch_configuration()
        if self._monitor_client is None:
            client = Client(client_id=settings.twitch_client_id,
                client_secret=settings.twitch_client_secret.get_secret_value())
            self._monitor_client = client
            try:
                await client.login(load_tokens=False, save_tokens=False)
            except BaseException:
                await self.close_stream_monitor()
                raise
        streams = self._monitor_client.fetch_streams(
            user_ids=[settings.twitch_channel_user_id], first=1, max_results=1)
        return await anext(streams, None) is not None

    async def close_stream_monitor(self) -> None:
        client, self._monitor_client = self._monitor_client, None
        if client is not None:
            await client.close(save_tokens=False)

    def bind(self, client: Any, channel_user_id: str, token_user_id: str, *, channel_name: str | None = None) -> None:
        self.suspend_chat()
        self._client = client
        self._channel_user_id = channel_user_id
        self._token_user_id = token_user_id
        self._cached_stream = None
        self._stream_cached_at = None
        self._channel_name = channel_name or channel_user_id
        self._chat_stopping = False

    def chat_session(self, client: Any) -> ChatSendSession:
        if client is not self._client:
            raise ChatSessionClosedError("Twitch chat session has been replaced.")
        return self._send_session

    def leaderboard_connection(self):
        return (self._channel_user_id, self._send_session) if self.chat_connected else (None, None)

    async def fetch_connected_broadcast(self, channel, session):
        if self.leaderboard_connection() != (channel, session):
            raise ChatSessionClosedError("Twitch chat session has been replaced.")
        streams = self._client.fetch_streams(user_ids=[channel], token_for=self._token_user_id,
                                             first=1, max_results=1)
        return await anext(streams, None)

    def suspend_chat(self) -> None:
        """Invalidate captured senders synchronously, before lifecycle work yields."""
        if self.analytics is not None and self._channel_user_id:
            self.analytics.connection(self._channel_user_id, False)
        self._send_session.invalidate()
        if self.leaderboards is not None:
            self.leaderboards.connection_changed()
        for task in self._send_session.tasks:
            self._retiring_sends.add(task)
            task.add_done_callback(self._retiring_sends.discard)
        if self.on_chat_session_changed is not None:
            self.on_chat_session_changed()

    def set_chat_ready(self, client: Any, ready: bool) -> None:
        if client is not self._client:
            return
        if ready and not self._chat_stopping:
            if not self._send_session.active:
                self._send_session = ChatSendSession(active=True)
                if self.leaderboards is not None:
                    self.leaderboards.connection_changed()
                if self.analytics is not None and self._channel_user_id:
                    self.analytics.connection(self._channel_user_id, True)
                self.human_messages = 0
                if self.on_chat_session_changed is not None:
                    self.on_chat_session_changed()
        else:
            self.suspend_chat()

    def stop_chat(self) -> None:
        self._chat_stopping = True
        self.suspend_chat()

    async def unbind(self, client: Any) -> None:
        if client is not self._client:
            return
        self.stop_chat()
        self._client = self._channel_user_id = self._token_user_id = None
        self._cached_stream = self._stream_cached_at = None
        if self._retiring_sends:
            await asyncio.gather(*tuple(self._retiring_sends), return_exceptions=True)

    def chat_sender(self) -> ChatSender:
        """Capture a sender now; delayed callers must keep it across their awaits.

        A sender never follows a later connection/channel binding. This is the
        seam for non-command producers; it does not schedule or queue messages.
        """
        client, channel, account = self._client, self._channel_user_id, self._token_user_id
        session, channel_name = self._send_session, self._channel_name
        if client is None or not session.active:
            raise ChatSessionClosedError("Twitch chat is not connected.")

        async def send(content: str) -> object:
            async def respond(text: str) -> object:
                return await client.create_partialuser(channel).send_message(
                    message=text, sender=account, token_for=account,
                )

            return await self.chat_messages.send(account, channel, respond, content)

        return ChatSender(send, logger, self.output_limiter, session, filter_manager=self._filter_manager,
                          context={"source": "announcement", "channel": channel_name})

    async def begin_authorization(self) -> str:
        """Issue state on the backend loop for the currently bound bot session."""
        if self._client is None:
            raise ValueError("Twitch authorization is not ready. Try again after starting the bot.")
        return self._client.begin_authorization()

    def announcement_sender(self) -> ChatSender:
        """Capture highlighted output with the same limiter and session ownership.

        Announcement notifications are separate from our ChatMessage subscription.
        Their successful 204 has no message ID, so do not use ordinary message-ID
        correlation (which would quarantine unrelated same-account chat).
        """
        client, channel, account = self._client, self._channel_user_id, self._token_user_id
        session, channel_name = self._send_session, self._channel_name
        if client is None or not session.active:
            raise ChatSessionClosedError("Twitch chat is not connected.")

        async def send(content: str) -> object:
            await client.create_partialuser(channel).send_announcement(
                moderator=account, message=content, color="primary", token_for=account,
            )
            return _AcceptedAnnouncement()

        return ChatSender(send, logger, self.output_limiter, session, filter_manager=self._filter_manager,
                          context={"source": "announcement", "channel": channel_name})

    async def get_stream_info(self) -> StreamInfo | None:
        """Title, category and live start of the bound channel; None when unknown.

        Successful, offline and failed lookups are cached for the same TTL so
        chat commands and variables cannot turn into one API call per message.
        """
        now = self._clock()
        if self._stream_cached_at is not None and now - self._stream_cached_at < self._category_cache_ttl:
            return self._cached_stream

        info: StreamInfo | None = None
        if self._client is not None and self._channel_user_id is not None:
            try:
                streams = self._client.fetch_streams(
                    user_ids=[self._channel_user_id], token_for=self._token_user_id, first=1, max_results=1)
                stream = await anext(streams, None)
                if stream is not None:
                    info = StreamInfo(_text(getattr(stream, "title", None)), _text(getattr(stream, "game_name", None)),
                                      getattr(stream, "started_at", None) or datetime.now(UTC))
                else:
                    channels = await self._client.fetch_channels(
                        broadcaster_ids=[self._channel_user_id], token_for=self._token_user_id)
                    channel = channels[0] if channels else None
                    info = StreamInfo(_text(getattr(channel, "title", None)), _text(getattr(channel, "game_name", None)))
            except Exception as error:
                logger.warning("Could not refresh Twitch stream info: %s", type(error).__name__)

        self._cached_stream = info
        self._stream_cached_at = now
        return info

    async def get_current_category(self) -> str | None:
        """Return the live channel category for AI context."""
        info = await self.get_stream_info()
        return info.game if info is not None and info.live else None

    async def get_followed_at(self, user_id: str) -> datetime | None:
        if self._client is None or self._channel_user_id is None or self._token_user_id is None:
            return None

        channel_users = await self._client.fetch_users(
            ids=[self._channel_user_id],
            token_for=self._token_user_id,
        )
        if not channel_users:
            return None

        followers = await channel_users[0].fetch_followers(
            user=user_id,
            first=1,
            max_results=1,
            token_for=self._token_user_id,
        )
        follower = await anext(followers.followers, None)
        return None if follower is None else follower.followed_at

    async def resolve_user_id(self, username: str) -> str | None:
        """Resolve an offline-capable login through the existing authenticated client."""
        return (await self.resolve_user_ids([username])).get(username)

    async def resolve_user_ids(self, usernames: list[str]) -> dict[str, str]:
        """Resolve current logins in batches at edit time, without relying on stale chat history."""
        if self._client is None:
            return {}
        resolved = {}
        try:
            for start in range(0, len(usernames), 100):
                batch = usernames[start:start + 100]
                users = await self._client.fetch_users(logins=batch, token_for=self._token_user_id)
                for user in users:
                    login = getattr(user, "name", "").lower()
                    if login in batch and (uid := verified_user_id(getattr(user, "id", None))):
                        resolved[login] = uid
        except Exception as error:
            logger.warning("Could not resolve Twitch logins error_type=%s", type(error).__name__)
            return {}
        return resolved

    async def get_shoutout_target(self, login: str) -> ShoutoutTarget | None:
        """The channel of ``login`` with its last category; None when it does not exist."""
        if self._client is None:
            return None
        users = await self._client.fetch_users(logins=[login], token_for=self._token_user_id)
        user = next((user for user in users if getattr(user, "name", "").lower() == login), None)
        if user is None or verified_user_id(getattr(user, "id", None)) is None:
            return None
        return ShoutoutTarget(str(user.id), user.name, getattr(user, "display_name", None) or user.name,
                              await self.get_channel_game(str(user.id)))

    async def get_channel_game(self, user_id: str) -> str:
        """Category of any channel, live or last streamed; blank when unknown."""
        if self._client is None:
            return ""
        try:
            channels = await self._client.fetch_channels(broadcaster_ids=[user_id], token_for=self._token_user_id)
        except Exception as error:
            logger.warning("Could not read the shoutout channel category: %s", type(error).__name__)
            return ""
        return (_text(getattr(channels[0], "game_name", None)) or "") if channels else ""

    async def send_shoutout(self, user_id: str) -> str:
        """Twitch's own shoutout card; best effort, returns an outcome code.

        Twitch accepts it only while live, once per 2 minutes and once per hour for one
        channel, from the broadcaster or a moderator with ``moderator:manage:shoutouts``.
        """
        client, channel, account = self._client, self._channel_user_id, self._token_user_id
        if client is None or channel is None or user_id == channel:
            return "skipped"
        try:
            await client.create_partialuser(channel).send_shoutout(
                to_broadcaster=user_id, moderator=account, token_for=account)
        except HTTPException as error:
            outcome = {400: "not_live", 401: "authorization_required", 403: "permission_denied",
                       429: "cooldown"}.get(error.status, "failed")
            logger.info("Twitch shoutout not sent outcome=%s", outcome,
                        extra=event_metadata("twitch.shoutout", outcome=outcome))
            return outcome
        except Exception as error:
            logger.warning("Twitch shoutout failed: %s", type(error).__name__)
            return "failed"
        logger.info("Twitch shoutout sent", extra=event_metadata("twitch.shoutout", outcome="sent"))
        return "sent"

    async def delete_recent_messages(self, count: int) -> tuple[int, str]:
        """Delete the bot's last ``count`` chat messages; returns (deleted, outcome code).

        Twitch deletes messages younger than 6 hours, never the broadcaster's own, and needs
        the bot as moderator with ``moderator:manage:chat_messages``.
        """
        client, channel, account = self._client, self._channel_user_id, self._token_user_id
        if client is None or channel is None or account is None:
            return 0, "not_connected"
        if account == channel:
            return 0, "broadcaster_account"
        deleted = 0
        for message_id in self.chat_messages.recent_sent(account, channel)[:count]:
            # Never call without an ID: Twitch would clear the whole chat.
            if not message_id:
                continue
            try:
                await client.create_partialuser(channel).delete_chat_messages(
                    moderator=account, message_id=message_id, token_for=account)
            except HTTPException as error:
                if error.status != 404:  # 404: already deleted or too old.
                    outcome = {401: "authorization_required", 403: "permission_denied"}.get(error.status, "failed")
                    logger.info("Twitch chat message not deleted outcome=%s", outcome,
                                extra=event_metadata("twitch.delete_message", outcome=outcome))
                    return deleted, outcome
            except Exception as error:
                logger.warning("Twitch chat message delete failed: %s", type(error).__name__)
                return deleted, "failed"
            else:
                deleted += 1
            self.chat_messages.forget_sent(account, channel, message_id)
        logger.info("Twitch chat messages deleted count=%d", deleted,
                    extra=event_metadata("twitch.delete_message", outcome="deleted", count=deleted))
        return deleted, "deleted" if deleted else "nothing_to_delete"
