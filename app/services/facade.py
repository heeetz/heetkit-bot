"""Service bundle injected into command execution."""

from dataclasses import dataclass

from app.services.contracts import AIService, WeatherService
from app.database.repository import UserRepository
from app.services.memory import AIMemoryService
from app.services.filter_manager import FilterManager
from app.services.ai_request_policy import AIRequestPolicy
from app.config.settings import Settings
from app.runtime_state import RuntimeState
from app.services.twitch import TwitchAPIService
from app.ai_user_blocks import AIUserBlocklist
from app.custom_commands import CustomCommandStore
from app.command_restrictions import CommandRestrictionStore
from app.priority_viewers import PriorityViewers


@dataclass(frozen=True, slots=True)
class ApplicationServices:
    users: UserRepository
    ai: AIService
    weather: WeatherService
    filter_manager: FilterManager
    ai_request_policy: AIRequestPolicy
    settings: Settings
    runtime_state: RuntimeState | None = None
    memory: AIMemoryService | None = None
    twitch: TwitchAPIService | None = None
    ai_user_blocks: AIUserBlocklist | None = None
    custom_commands: CustomCommandStore | None = None
    command_restrictions: CommandRestrictionStore | None = None
    analytics: object | None = None
    priority_viewers: PriorityViewers | None = None
