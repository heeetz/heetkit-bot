"""Transport-neutral chat event types consumed by commands."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.twitch.sending import ChatSendSession


ChatResponder = Callable[[str], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class ChatAuthor:
    twitch_user_id: str
    username: str
    is_subscriber: bool = False
    is_vip: bool = False
    is_moderator: bool = False
    is_broadcaster: bool = False
    is_bot: bool = False


@dataclass(frozen=True, slots=True)
class IncomingChatMessage:
    channel: str
    content: str
    author: ChatAuthor
    respond: ChatResponder
    is_outgoing: bool = False
    message_id: str | None = None
    send_session: "ChatSendSession | None" = None
    channel_id: str = ""
    respond_in_thread: ChatResponder | None = None
    observed_at: datetime | None = None
    parent_user_id: str | None = None
    parent_user_login: str | None = None
    parent_message_body: str | None = None
    privacy_allowed: bool = False
    parent_message_id: str | None = None
    channel_display_name: str | None = None
