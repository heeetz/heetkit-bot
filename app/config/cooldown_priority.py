"""Chat roles that skip command cooldowns and share their own role cooldown instead."""

from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import StrictBool

from app.settings_models import NonNegativeSeconds, SettingsModel, parse
from app.twitch.events import ChatAuthor

PRIORITY_ROLES = ("moderator", "vip", "subscriber")


@dataclass(frozen=True, slots=True)
class PriorityRole:
    enabled: bool = False
    # One window per command shared by everyone with this role; 0 means none.
    cooldown_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class CooldownPriority:
    moderator: PriorityRole = field(default_factory=PriorityRole)
    vip: PriorityRole = field(default_factory=PriorityRole)
    subscriber: PriorityRole = field(default_factory=PriorityRole)

    def roles_for(self, author: ChatAuthor) -> tuple[tuple[str, float], ...]:
        """Enabled roles the author holds, as (role, role cooldown seconds)."""
        held = {"moderator": author.is_moderator, "vip": author.is_vip, "subscriber": author.is_subscriber}
        return tuple((name, role.cooldown_seconds) for name in PRIORITY_ROLES
                     if held[name] and (role := getattr(self, name)).enabled)


class PriorityRoleModel(SettingsModel):
    enabled: StrictBool = False
    cooldown_seconds: NonNegativeSeconds = 0.0


class CooldownPriorityModel(SettingsModel):
    moderator: PriorityRoleModel = PriorityRoleModel()
    vip: PriorityRoleModel = PriorityRoleModel()
    subscriber: PriorityRoleModel = PriorityRoleModel()


def parse_cooldown_priority(value: object) -> CooldownPriority:
    parsed = parse(CooldownPriorityModel, value)
    return CooldownPriority(**{name: PriorityRole(**getattr(parsed, name).model_dump()) for name in PRIORITY_ROLES})
