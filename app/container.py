"""Application composition root for explicit dependency wiring."""

from dataclasses import dataclass, field

import httpx
import logging

from app.commands.ai import register_ai_commands
from app.commands.fun import register_fun_commands
from app.commands.info import register_info_commands, register_weather_commands
from app.commands.leaderboard import register_leaderboard_commands
from app.commands.social import register_social_commands
from app.commands.shoutout import register_shoutout_commands
from app.commands.moderation import register_moderation_commands
from app.commands.registry import CommandDispatcher, CommandRegistry
from app.command_order import CommandCreationOrder
from app.custom_commands import CustomCommandStore
from app.announcements import AnnouncementStore, AnnouncementScheduler
from app.ai_user_blocks import AIUserBlocklist, verified_user_id
from app.utils.output_limiter import OutputLimiter
from app.command_restrictions import CommandRestrictionStore
from app.message_triggers import MessageTriggerStore
from app.runtime_paths import RuntimePaths
from app.config_file import ConfigFile
from app.channel_sets import (
    ChannelConfigFile, ChannelLimits, CHANNELS_DIR, channel_key, prepare_channel_set, read_limits, save_selection,
    read_auto_replies, selected_set,
)
from app.config.commands import YIELDING_BUILTINS
from app.legacy_tg import migrate_tg
from app.fate_command import FATE_ID, install_fate
from app.config.settings import Settings
from app.database.database import Database
from app.database.repository import AIMemoryRepository, UserRepository
from app.analytics import Analytics
from app.leaderboards import Leaderboards
from app.services.facade import ApplicationServices
from app.services.memory import AIMemoryService
from app.services.weather import OpenMeteoWeatherService
from app.services.ai_service import SharedAIService
from app.services.ai_playground import AIPlayground
from app.services.filter_manager import FilterManager
from app.services.ai_request_policy import AIRequestPolicy
from app.services.twitch import TwitchAPIService
from app.runtime_state import RuntimeState
from app.utils.cooldown import CooldownManager
from app.utils.logging import get_logger


@dataclass(slots=True)
class Application:
    settings: Settings
    database: Database
    http_client: httpx.AsyncClient
    ai_service: SharedAIService
    services: ApplicationServices
    registry: CommandRegistry
    dispatcher: CommandDispatcher
    custom_commands: CustomCommandStore | None = None
    announcements: AnnouncementStore | None = None
    channel_config: ChannelConfigFile | None = None
    message_triggers: MessageTriggerStore | None = None
    ai_playground: AIPlayground = field(init=False)
    announcement_scheduler: AnnouncementScheduler | None = field(init=False, default=None)
    # The profile limits apply to channel sets without their own.
    profile_limits: ChannelLimits | None = field(init=False, default=None)
    limits: ChannelLimits | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.ai_playground = AIPlayground(self.settings, self.services)
        if self.announcements is not None:
            self.announcement_scheduler = AnnouncementScheduler(self.announcements,
                self.services.twitch, self.settings, self.services.runtime_state)

    async def startup(self) -> None:
        await self.database.initialize()
        if leaderboards := getattr(getattr(self.services, "twitch", None), "leaderboards", None):
            await leaderboards.start()
        if getattr(self.services, "analytics", None) is not None:
            await self.services.analytics.start()
        self._load_filters()
        if self.announcement_scheduler is not None:
            self.announcement_scheduler.start()

    @property
    def filters_directory(self):
        return self.channel_config.filters if self.channel_config is not None else RuntimePaths.default().filters

    def _load_filters(self) -> None:
        # Optional filter files should not prevent the rest of the app from starting.
        try:
            from app.services.filter_loader import load_filters_from_directory
            load_filters_from_directory(self.services.filter_manager, directory_path=str(self.filters_directory))
        except Exception:
            logger = logging.getLogger(__name__)
            logger.exception("Filter loading failed unexpectedly; existing rules remain active")

    def apply_limits(self, limits: ChannelLimits) -> None:
        self.limits = limits
        self.settings.reply_interval_seconds = limits.reply_interval_seconds
        self.settings.cooldown_priority = limits.cooldown_priority
        self.services.twitch.output_limiter.interval = limits.reply_interval_seconds

    def use_channel(self, channel_user_id: object) -> None:
        """A newly connected channel loads its own command set."""
        connected = channel_key(channel_user_id)
        config = self.channel_config
        if config is None or connected == config.connected:
            return
        config.connected = connected
        self.load_command_set(connected)

    def load_command_set(self, key: str, *, for_export: bool = False) -> None:
        """Load another channel's set, kept until the connected channel changes.

        A failed load puts the previous set back, so the running bot never keeps a mix
        of two channels. ``for_export`` loads a set only for a snapshot: no saved
        selection, no auto-reply or announcement timer changes.
        """
        config = self.channel_config
        prepare_channel_set(config.root.parent, key)
        if key != config.key:
            previous = config.key
            try:
                self._switch_command_set(key, for_export)
            except BaseException:
                if config.key != previous:
                    try:
                        self._switch_command_set(previous, for_export)
                    except Exception:
                        logging.getLogger(__name__).exception("Could not restore the previous command set")
                raise
            if not for_export:
                logging.getLogger(__name__).info("Loaded the command set of the configured channel")
        if not for_export:
            save_selection(config.root, config.connected, key)

    def _switch_command_set(self, key: str, for_export: bool) -> None:
        config = self.channel_config
        with config.lock:
            config.key = key
            if not for_export:
                self.dispatcher.auto_replies.reset()
                self.dispatcher.auto_replies.configure(read_auto_replies(config))
        self.services.command_restrictions.set_channel = verified_user_id(key)
        state = self.services.runtime_state
        load_channel_commands(self.custom_commands, config, state, self.registry)
        self.apply_limits(read_limits(config, self.profile_limits))
        self.message_triggers.reload()
        self.announcements.reload()
        manager = self.services.filter_manager
        # Rules of the previous channel must not survive a missing file of this one.
        manager.replace_blocked_words([])
        manager.replace_blocked_phrases([])
        manager.replace_blocked_patterns([])
        self._load_filters()
        if self.announcement_scheduler is not None and not for_export:
            self.announcement_scheduler.reset()

    async def shutdown(self) -> None:
        try:
            if leaderboards := getattr(getattr(self.services, "twitch", None), "leaderboards", None):
                await leaderboards.close()
        finally:
            await self._close_services()

    async def _close_services(self) -> None:
        try:
            try:
                try:
                    if self.announcement_scheduler is not None:
                        await self.announcement_scheduler.close()
                finally:
                    await self.ai_playground.close()
            finally:
                await self.ai_service.aclose()
        finally:
            try:
                await self.http_client.aclose()
            finally:
                try:
                    if getattr(self.services, "analytics", None) is not None:
                        await self.services.analytics.close()
                finally:
                    await self.database.close()


def build_application(settings: Settings) -> Application:
    paths = RuntimePaths.default()
    database = Database(settings.database_url, history_limit=settings.ai_history_max_entries,
                        context_limit=settings.ai_context_max_entries)
    http_client = httpx.AsyncClient(timeout=httpx.Timeout(8.0))
    user_repository = UserRepository(database.session_factory)
    analytics = Analytics(database.path.with_name(database.path.name + ".analytics.sqlite3") if database.path else None)
    user_repository.analytics = analytics
    memory_repository = AIMemoryRepository(database.session_factory)
    filter_manager = FilterManager()
    ai_request_policy = AIRequestPolicy()
    twitch_api = TwitchAPIService(output_limiter=OutputLimiter(settings.reply_interval_seconds))
    twitch_api.analytics = analytics
    twitch_api.leaderboards = Leaderboards(user_repository, twitch_api, settings)
    memory = AIMemoryService(memory_repository)
    config = ConfigFile(paths.config_file)
    connected = channel_key(settings.twitch_channel_user_id)
    prepare_channel_set(paths.config, connected)
    key = selected_set(paths.config / CHANNELS_DIR, connected)
    channel_config = ChannelConfigFile(paths.config / CHANNELS_DIR, key, connected)
    runtime_state = RuntimeState(config, channel_config=channel_config)
    ai_service = SharedAIService(
        settings,
        runtime_state=runtime_state,
        filter_manager=filter_manager,
        safety_salt_path=paths.auth / "ai_safety_salt",
    )
    registry = CommandRegistry()
    register_fun_commands(registry)
    register_weather_commands(registry)
    register_info_commands(registry)
    register_ai_commands(registry)
    register_social_commands(registry)
    register_leaderboard_commands(registry)
    register_shoutout_commands(registry)
    register_moderation_commands(registry)
    creation_order = CommandCreationOrder()
    custom_commands = CustomCommandStore(
        channel_config,
        {name for definition in registry.definitions() for name in (definition.name, *definition.aliases)}
        - YIELDING_BUILTINS,
        namespace_lock=runtime_state.command_namespace_lock,
        creation_order=creation_order,
    )
    load_channel_commands(custom_commands, channel_config, runtime_state, registry, reload=False)
    services = ApplicationServices(
        users=user_repository,
        memory=memory,
        ai=ai_service,
        weather=OpenMeteoWeatherService(http_client),
        filter_manager=filter_manager,
        ai_request_policy=ai_request_policy,
        settings=settings,
        runtime_state=runtime_state,
        twitch=twitch_api,
        ai_user_blocks=AIUserBlocklist(paths.config / "ai_user_blocks.json"),
        custom_commands=custom_commands,
        command_restrictions=CommandRestrictionStore(paths.config / "command_restrictions.json"),
        analytics=analytics,
    )
    services.command_restrictions.migrate_ai_blocks(services.ai_user_blocks, settings.twitch_channel_user_id)
    services.command_restrictions.rename_command("fate", f"custom:{FATE_ID}")
    services.command_restrictions.set_channel = verified_user_id(key)
    message_triggers = MessageTriggerStore(channel_config, creation_order=creation_order)
    dispatcher = CommandDispatcher(
        registry=registry,
        cooldowns=CooldownManager(),
        logger=get_logger("app.commands"),
        command_prefix=settings.command_prefix,
        max_arguments_length=settings.command_max_arguments_length,
        output_limiter=twitch_api.output_limiter,
        ai_cooldown_bypass_user_id=settings.ai_cooldown_bypass_user_id,
        runtime_state=runtime_state,
        custom_commands=custom_commands,
        message_triggers=message_triggers,
    )
    application = Application(
        settings=settings,
        database=database,
        http_client=http_client,
        ai_service=ai_service,
        services=services,
        registry=registry,
        custom_commands=custom_commands,
        dispatcher=dispatcher,
        announcements=AnnouncementStore(channel_config),
        channel_config=channel_config,
        message_triggers=message_triggers,
    )
    dispatcher.auto_replies.configure(read_auto_replies(channel_config))
    user_repository.on_suppress = dispatcher.auto_replies.purge
    runtime_state.on_ai_disabled = dispatcher.auto_replies.disable

    def reset_chat() -> None:
        dispatcher.auto_replies.reset()
        application.announcement_scheduler.reset()

    twitch_api.on_chat_session_changed = reset_chat
    application.profile_limits = ChannelLimits(settings.reply_interval_seconds, settings.cooldown_priority)
    application.apply_limits(read_limits(channel_config, application.profile_limits))
    return application


def load_channel_commands(custom_commands, config, runtime_state, registry, *, reload=True) -> None:
    """Custom and built-in commands of the active channel set, legacy entries migrated."""
    if reload:
        custom_commands.reload()
    migrate_tg(custom_commands, config)
    install_fate(custom_commands, config)
    runtime_state.bind_custom_commands(custom_commands)
    runtime_state.configure_commands(registry.definitions())
    for name in YIELDING_BUILTINS:
        if custom_commands.get_by_name(name) and not runtime_state.has_saved_command_override(name):
            runtime_state.remove_builtin_command(name)
