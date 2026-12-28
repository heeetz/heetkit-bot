"""Private cooldown exemptions, pinned to Twitch channel and account IDs."""

import json
import logging
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.ai_user_blocks import Username
from app.config_file import encode, write_atomic
from app.errors import UserError
from app.settings_models import UserId, parse
from app.settings_recovery import _unique_object, preserve_settings_recovery

MAX_VIEWERS = 1000
ViewerNames = Annotated[list[Username], Field(max_length=MAX_VIEWERS)]


class _Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Annotated[StrictInt, Field(ge=1, le=1)]
    channels: dict[UserId, Annotated[dict[UserId, Username], Field(max_length=MAX_VIEWERS)]]

    @field_validator("channels")
    @classmethod
    def unique_labels(cls, channels):
        if any(len(set(accounts.values())) != len(accounts) for accounts in channels.values()):
            raise UserError("priority_viewers.storage")
        return channels


class PriorityViewers:
    """The shared backend loop publishes a new snapshot only after an atomic save."""

    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            data = json.loads(path.read_bytes(), object_pairs_hook=_unique_object)
            self._policy = parse(_Policy, data)
        except FileNotFoundError:
            self._policy = _Policy(version=1, channels={})
        except (OSError, ValueError, RecursionError):
            logging.getLogger(__name__).warning("Could not load priority viewers; cooldown exemptions disabled")
            self._policy = None

    def allows(self, channel: str | None, user_id: str) -> bool:
        return self._policy is not None and user_id in self._policy.channels.get(channel, {})

    def by_name(self, channel: str) -> dict[str, str]:
        if self._policy is None:
            raise UserError("priority_viewers.storage")
        return {name: uid for uid, name in self._policy.channels.get(channel, {}).items()}

    def save(self, channel: str, viewers: dict[str, str]) -> None:
        if self._policy is None:
            raise UserError("priority_viewers.storage")
        channels = self._policy.channels.copy()
        if viewers:
            channels[channel] = viewers
        else:
            channels.pop(channel, None)
        updated = parse(_Policy, {"version": 1, "channels": channels})
        preserve_settings_recovery(self._path, self._policy.model_dump(), version=1)
        write_atomic(self._path, encode(updated.model_dump()))
        self._policy = updated
