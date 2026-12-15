"""Thread-safe runtime controls shared by the bot and local control panel."""

from collections.abc import Callable, Iterable
from dataclasses import replace
import logging
from threading import RLock
from time import monotonic
from typing import Literal

from app.errors import UserError, UserRuntimeError
from app.command_settings import (
    CommandNameConflict,
    CommandSettings,
    CommandSettingsDefinition,
    CommandSettingsOverride,
    load_command_overrides,
    merge_commands_into_help,
    save_command_overrides,
    validate_command_aliases,
    validate_display_name,
    validate_primary_name,
    validate_command_template,
    validate_raid,
)
from app.config.personalities import AI_PERSONALITY_PROMPTS
from app.config_file import ConfigFile
from app.personality_settings import (
    PersonalitySettings,
    load_personality_settings,
    save_personality_settings,
    validate_personality_name,
    validate_personality_prompt,
    validate_profile_instructions,
)
from app.twitch.permissions import Permission
from app.utils.cooldown import CooldownPolicy
from app.config.ai import AI_MEMORY_ENABLED
from app.config.personalities import ACTIVE_AI_PERSONALITY


TwitchConnectionState = Literal[
    "stopped", "connecting", "connected", "reconnecting", "auth_required", "failed"
]


class RuntimeState:
    def __init__(
        self,
        config: ConfigFile | None = None,
        *,
        channel_config: ConfigFile | None = None,
    ) -> None:
        self._lock = RLock()
        self._command_defaults: dict[str, CommandSettings] = {}
        self._command_definitions: dict[str, CommandSettingsDefinition] = {}
        self._custom_commands = None
        # Only the headless BotRuntime enables this boundary. Desktop retains
        # stored Server preferences but never enforces them or polls Twitch.
        self.server_runtime = False
        self.server_stream_status: Callable[[], str] | None = None
        self.on_ai_disabled: Callable[[], None] | None = None
        self._command_settings: dict[str, CommandSettings] = {}
        self._persisted_command_overrides: dict[str, CommandSettingsOverride] = {}
        # Built-in command settings belong to the active channel set when there is one.
        commands_config = channel_config or config
        self._command_section = None if commands_config is None else commands_config.section("commands")
        self._personality_section = None if config is None else config.section("personalities")
        self._ai_memory_enabled = AI_MEMORY_ENABLED
        personality_settings = (
            PersonalitySettings(ACTIVE_AI_PERSONALITY, {})
            if self._personality_section is None
            else load_personality_settings(
                self._personality_section,
                AI_PERSONALITY_PROMPTS,
                ACTIVE_AI_PERSONALITY,
            )
        )
        self._persisted_personality_overrides = dict(personality_settings.overrides)
        self._personality_prompts = dict(AI_PERSONALITY_PROMPTS)
        self._personality_prompts.update(self._persisted_personality_overrides)
        self._persisted_active_ai_personality = personality_settings.active_personality
        self._active_ai_personality = personality_settings.active_personality
        self._persisted_profile_instructions = personality_settings.profile_instructions
        self._profile_instructions = personality_settings.profile_instructions
        self._bot_running = False
        self._twitch_connection_state: TwitchConnectionState = "stopped"
        self._raid_subscription_degraded = False
        self._twitch_recovery: dict | None = None
        self._started_at: float | None = None
        self._uptime_started_at = monotonic()

    @property
    def available_personalities(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._personality_prompts)

    @property
    def runtime_toggleable_commands(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._command_settings)

    def configure_commands(self, definitions: Iterable[CommandSettingsDefinition]) -> None:
        with self._lock:
            definitions = tuple(definitions)
            self._command_definitions = {definition.name: definition for definition in definitions}
            self._command_defaults = {
                definition.name: definition.default_settings
                for definition in definitions
            }
            self._persisted_command_overrides = (
                {}
                if self._command_section is None
                else load_command_overrides(
                    self._command_section,
                    self._command_defaults,
                )
            )
            old_commands = (self._persisted_command_overrides.pop("commands", None)
                            if "commands" not in self._command_defaults else None)
            self._command_settings = {
                name: self._persisted_command_overrides.get(
                    name,
                    CommandSettingsOverride(),
                ).apply(defaults)
                for name, defaults in self._command_defaults.items()
            }
            if old_commands is not None:
                help_settings = merge_commands_into_help(
                    self._command_settings["help"], old_commands, self._used_command_names("help"),
                )
                self._command_settings["help"] = help_settings
                override = self._persisted_command_overrides.get("help", CommandSettingsOverride())
                self._persisted_command_overrides["help"] = replace(override, aliases=help_settings.aliases)
            self._apply_loaded_command_policies()

    @property
    def command_namespace_lock(self):
        """Share one reentrant lock with custom-command namespace mutations."""
        return self._lock

    def bind_custom_commands(self, store) -> None:
        with self._lock:
            self._custom_commands = store
            self._apply_loaded_command_policies()
            store.bind_builtin_names(self.reserved_command_names)

    def _apply_loaded_command_policies(self) -> None:
        for name, settings in tuple(self._command_settings.items()):
            validated = self._validated_command_settings(name, settings, loading=True)
            self._command_settings[name] = validated
            if validated != settings:
                # Lossy input still gets an exact recovery copy at the next save.
                changed = {key: getattr(validated, key) for key in (
                    "enabled", "permission", "aliases", "display_name", "primary_name", "burst_interval_ms", "burst_max_count", "send_as"
                ) if getattr(validated, key) != getattr(settings, key)}
                override = self._persisted_command_overrides.get(name, CommandSettingsOverride())
                self._persisted_command_overrides[name] = replace(override, **changed)

    def reserved_command_names(self) -> set[str]:
        with self._lock:
            custom_names = {alias for command in self._custom_commands.list() for alias in (command.name, *command.aliases)} if self._custom_commands is not None else set()
            # A removed built-in yields even its own name to a custom command that owns it.
            names = {name for name in self._command_defaults
                     if not (self._command_settings[name].removed and name in custom_names)} | {"optout"}
            for name, defaults in self._command_defaults.items():
                names.update(defaults.aliases)
                saved = self._persisted_command_overrides.get(name, CommandSettingsOverride()).apply(defaults)
                for settings in (self._command_settings[name], saved):
                    identity = {settings.primary_name, *settings.aliases}
                    names.update(identity - custom_names if settings.removed else identity)
            return names

    def resolve_command_alias(self, alias: str) -> str | None:
        with self._lock:
            removed_match = None
            for name, settings in self._command_settings.items():
                if alias == settings.primary_name or alias in settings.aliases:
                    if not settings.removed:
                        return name
                    removed_match = name
            if removed_match and self._custom_commands is not None and self._custom_commands.get_by_name(alias):
                return None
            return removed_match

    def _validated_command_settings(self, name: str, settings: CommandSettings, *, loading: bool = False) -> CommandSettings:
        definition = self._command_definitions[name]
        defaults = self._command_defaults[name]
        minimum = getattr(definition, "minimum_permission", Permission.USER)
        if settings.permission < minimum:
            if not loading:
                raise UserError("runtime_state.command_requires_least_permission", permission=str(minimum.name.title()))
            settings = replace(settings, permission=minimum)
        if settings.removed:
            settings = replace(settings, enabled=False)
        settings = replace(settings, burst_interval_ms=0, burst_max_count=defaults.burst_max_count)
        if settings.send_as is not None and not getattr(definition, "supports_send_as", True):
            if not loading:
                raise UserError("runtime_state.command_uses_fixed_delivery_mode")
            settings = replace(settings, send_as=None)
        if settings.entry_limit is not None and defaults.entry_limit is None:
            raise UserError("runtime_state.only_top_supports_leaderboard_entry_limit")
        if settings.chat_template is not None:
            if defaults.chat_template is None:
                raise UserError("runtime_state.command_does_not_support_leaderboard_message")
            settings = replace(settings, chat_template=validate_command_template(name, settings.chat_template))
        if settings.raid is not None:
            if defaults.raid is None:
                raise UserError("runtime_state.only_so_supports_raid_shoutouts")
            settings = replace(settings, raid=validate_raid(settings.raid))
        if not getattr(definition, "identity_editable", True):
            if settings.aliases != defaults.aliases or settings.display_name != defaults.display_name:
                if not loading:
                    raise UserError("runtime_state.command_s_identity_protected")
                settings = replace(settings, aliases=defaults.aliases, display_name=defaults.display_name)
        validate_primary_name(settings.primary_name)
        # Keep legacy removed identities for explicit re-enablement, even if a
        # different command now owns one of their names.
        if settings.removed:
            return settings
        used = self._used_command_names(name)
        if settings.primary_name in used:
            if not loading:
                raise CommandNameConflict(settings.primary_name)
            logging.getLogger(__name__).warning("Ignoring colliding primary name for command=%s", name)
            settings = replace(settings, primary_name=defaults.primary_name)
        conflicting_alias = next((alias for alias in settings.aliases if alias in used or alias == settings.primary_name), None)
        if conflicting_alias is not None:
            if not loading:
                raise CommandNameConflict(conflicting_alias)
            logging.getLogger(__name__).warning("Ignoring colliding aliases for command=%s", name)
            settings = replace(settings, aliases=defaults.aliases)
        return settings

    def _used_command_names(self, name: str) -> set[str]:
        used = (set(self._command_defaults) - {name}) | {"optout"}
        current = self._command_settings[name]
        current_saved = self._persisted_command_overrides.get(name, CommandSettingsOverride()).apply(self._command_defaults[name])
        existing_identity = {current.primary_name, *current.aliases, current_saved.primary_name, *current_saved.aliases}
        for other, other_defaults in self._command_defaults.items():
            if other != name:
                used.update(other_defaults.aliases)
                saved = self._persisted_command_overrides.get(other, CommandSettingsOverride()).apply(other_defaults)
                for other_settings in (self._command_settings[other], saved):
                    identity = {other_settings.primary_name, *other_settings.aliases}
                    used.update(identity - existing_identity if other_settings.removed else identity)
        if self._custom_commands is not None:
            used.update(alias for command in self._custom_commands.list() for alias in (command.name, *command.aliases))
        return used

    def get_command_settings(self, command_name: str) -> CommandSettings:
        with self._lock:
            try:
                return self._command_settings[command_name]
            except KeyError as error:
                raise UserError("runtime_state.unknown_command", command=str(command_name)) from error

    def get_command_default_settings(self, command_name: str) -> CommandSettings:
        with self._lock:
            try:
                return self._command_defaults[command_name]
            except KeyError as error:
                raise UserError("runtime_state.unknown_command", command=str(command_name)) from error

    def command_settings_are_saved(self, command_name: str) -> bool:
        with self._lock:
            current = self.get_command_settings(command_name)
            defaults = self.get_command_default_settings(command_name)
            saved = self._persisted_command_overrides.get(
                command_name,
                CommandSettingsOverride(),
            ).apply(defaults)
            return current == self._validated_command_settings(command_name, saved, loading=True)

    def has_saved_command_override(self, command_name: str) -> bool:
        with self._lock:
            self.get_command_default_settings(command_name)
            return command_name in self._persisted_command_overrides

    def apply_command_settings(
        self,
        command_name: str,
        *,
        enabled: bool | None = None,
        cooldown: CooldownPolicy | None = None,
        permission: Permission | None = None,
        aliases: object = None,
        display_name: object = None,
        primary_name: object = None,
        burst_interval_ms: int | None = None,
        burst_max_count: int | None = None,
        entry_limit: int | None = None,
        chat_template: str | None = None,
        stream_availability: str | None = None,
        send_as: str | None = None,
        raid: object = None,
    ) -> CommandSettings:
        with self._lock:
            current = self.get_command_settings(command_name)
            updated = replace(current,
                enabled=current.enabled if enabled is None else enabled,
                cooldown=current.cooldown if cooldown is None else cooldown,
                permission=current.permission if permission is None else permission,
                aliases=current.aliases if aliases is None else validate_command_aliases(aliases),
                display_name=current.display_name if display_name is None else validate_display_name(display_name),
                primary_name=current.primary_name if primary_name is None else validate_primary_name(primary_name),
                burst_interval_ms=current.burst_interval_ms if burst_interval_ms is None else burst_interval_ms,
                burst_max_count=current.burst_max_count if burst_max_count is None else burst_max_count,
                entry_limit=current.entry_limit if entry_limit is None else entry_limit,
                chat_template=current.chat_template if chat_template is None else chat_template,
                stream_availability=current.stream_availability if stream_availability is None else stream_availability,
                send_as=current.send_as if send_as is None else send_as,
                raid=current.raid if raid is None else validate_raid(raid),
            )
            updated = self._validated_command_settings(command_name, updated)
            self._publish_command_settings(command_name, updated)
            return updated

    def _publish_command_settings(self, name: str, settings: CommandSettings) -> None:
        self._command_settings[name] = settings
        if name == "ask" and not self.ai_enabled and self.on_ai_disabled is not None:
            self.on_ai_disabled()

    def save_command_override(self, command_name: str) -> None:
        with self._lock:
            current = self.get_command_settings(command_name)
            self._save_command_settings(command_name, current)

    def save_command_settings(
        self,
        command_name: str,
        *,
        enabled: bool,
        cooldown: CooldownPolicy,
        permission: Permission,
        aliases: object = None,
        display_name: object = None,
        primary_name: object = None,
        burst_interval_ms: int | None = None,
        burst_max_count: int | None = None,
        entry_limit: int | None = None,
        chat_template: str | None = None,
        stream_availability: str | None = None,
        send_as: str | None = None,
        raid: object = None,
        reactivate_removed: bool = False,
    ) -> CommandSettings:
        with self._lock:
            current = self.get_command_settings(command_name)
            updated = replace(current,
                enabled=enabled,
                removed=current.removed and not (enabled and reactivate_removed),
                cooldown=cooldown,
                permission=permission,
                aliases=current.aliases if aliases is None else validate_command_aliases(aliases),
                display_name=current.display_name if display_name is None else validate_display_name(display_name),
                primary_name=current.primary_name if primary_name is None else validate_primary_name(primary_name),
                burst_interval_ms=current.burst_interval_ms if burst_interval_ms is None else burst_interval_ms,
                burst_max_count=current.burst_max_count if burst_max_count is None else burst_max_count,
                entry_limit=current.entry_limit if entry_limit is None else entry_limit,
                chat_template=current.chat_template if chat_template is None else chat_template,
                stream_availability=current.stream_availability if stream_availability is None else stream_availability,
                send_as=current.send_as if send_as is None else send_as,
                raid=current.raid if raid is None else validate_raid(raid),
            )
            updated = self._validated_command_settings(command_name, updated)
            self._save_command_settings(command_name, updated)
            self._publish_command_settings(command_name, updated)
            return updated

    def _save_command_settings(
        self,
        command_name: str,
        settings: CommandSettings,
    ) -> None:
        if self._command_section is None:
            raise UserRuntimeError("runtime_state.command_settings_persistence_not_configured")
        with self._lock:
            defaults = self._command_defaults[command_name]
            override = CommandSettingsOverride.from_settings(settings, defaults)
            overrides = dict(self._persisted_command_overrides)
            if override.is_empty:
                overrides.pop(command_name, None)
            else:
                overrides[command_name] = override
            save_command_overrides(
                self._command_section, overrides,
                recovered_overrides=self._persisted_command_overrides,
            )
            self._persisted_command_overrides = overrides

    def reset_command_settings(self, command_name: str, *, preserve_enabled: bool = False) -> CommandSettings:
        with self._lock:
            try:
                defaults = self._command_defaults[command_name]
            except KeyError as error:
                raise UserError("runtime_state.unknown_command", command=str(command_name)) from error
            updated = defaults
            if preserve_enabled:
                current = self._command_settings[command_name]
                updated = replace(defaults, enabled=current.enabled, removed=current.removed)
            overrides = dict(self._persisted_command_overrides)
            override = CommandSettingsOverride.from_settings(updated, defaults)
            if override.is_empty:
                overrides.pop(command_name, None)
            else:
                overrides[command_name] = override
            if self._command_section is not None:
                save_command_overrides(
                    self._command_section, overrides,
                    recovered_overrides=self._persisted_command_overrides,
                )
            self._persisted_command_overrides = overrides
            self._publish_command_settings(command_name, updated)
            return updated

    def remove_builtin_command(self, command_name: str) -> None:
        with self._lock:
            updated = replace(self.get_command_settings(command_name), enabled=False, removed=True)
            self._save_command_settings(command_name, updated)
            self._publish_command_settings(command_name, updated)

    def save_builtin_enabled(self, command_name: str, enabled: bool) -> None:
        with self._lock:
            current = self.get_command_settings(command_name)
            defaults = self._command_defaults[command_name]
            saved = self._persisted_command_overrides.get(command_name, CommandSettingsOverride()).apply(defaults)
            updated = replace(current, enabled=enabled, removed=current.removed and not enabled)
            updated_saved = replace(saved, enabled=enabled, removed=saved.removed and not enabled)
            self._validated_command_settings(command_name, updated)
            self._validated_command_settings(command_name, updated_saved)
            self._save_command_settings(command_name, updated_saved)
            self._publish_command_settings(command_name, updated)

    def reset_all_command_settings(self, *, preserve_enabled: bool = False) -> None:
        with self._lock:
            if self._command_section is None:
                raise UserRuntimeError("runtime_state.command_settings_persistence_not_configured")
            updated = dict(self._command_defaults)
            overrides: dict[str, CommandSettingsOverride] = {}
            if preserve_enabled:
                for name, current in self._command_settings.items():
                    defaults = updated[name]
                    updated[name] = replace(defaults, enabled=current.enabled, removed=current.removed)
                    override = CommandSettingsOverride.from_settings(updated[name], defaults)
                    if not override.is_empty:
                        overrides[name] = override
            save_command_overrides(self._command_section, overrides, recovered_overrides=self._persisted_command_overrides)
            self._persisted_command_overrides = overrides
            self._command_settings = updated

    def is_command_enabled(self, command_name: str) -> bool:
        return self.command_enabled(command_name)

    def command_stream_status(self) -> str | None:
        if not self.server_runtime:
            return None
        return "unknown" if self.server_stream_status is None else self.server_stream_status()

    def command_stream_available(self, availability: str) -> bool:
        if not self.server_runtime or availability == "anytime":
            return True
        return self.command_stream_status() == {"live_only": "live", "offline_only": "offline"}.get(availability, "unavailable")

    def set_command_enabled(self, command_name: str, enabled: bool) -> None:
        with self._lock:
            if command_name in self._command_settings:
                self.apply_command_settings(command_name, enabled=enabled)

    def command_enabled(self, command_name: str) -> bool:
        with self._lock:
            settings = self._command_settings.get(command_name)
            return True if settings is None else settings.enabled and not settings.removed

    @property
    def ai_enabled(self) -> bool:
        return self.command_enabled("ask")

    def set_ai_enabled(self, enabled: bool) -> None:
        """Persist only Ask enablement, then publish it without saving other edits."""
        with self._lock:
            current = self.get_command_settings("ask")
            if enabled and current.removed:
                raise UserError("runtime_state.find_ai_command_under_disabled_commands")
            defaults = self.get_command_default_settings("ask")
            saved = self._persisted_command_overrides.get(
                "ask", CommandSettingsOverride(),
            ).apply(defaults)
            self._save_command_settings("ask", replace(saved, enabled=enabled))
            self._publish_command_settings("ask", replace(current, enabled=enabled))

    @property
    def ai_memory_enabled(self) -> bool:
        with self._lock:
            return self._ai_memory_enabled

    def set_ai_memory_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._ai_memory_enabled = enabled

    @property
    def active_ai_personality(self) -> str:
        with self._lock:
            return self._active_ai_personality

    def set_active_ai_personality(self, personality: str) -> None:
        with self._lock:
            self.get_ai_personality_prompt(personality)
            self._active_ai_personality = personality

    def save_active_ai_personality(self, personality: str) -> None:
        """Persist selection independently of prompt edits and profile instructions."""
        with self._lock:
            self.get_ai_personality_prompt(personality)
            if (
                personality not in AI_PERSONALITY_PROMPTS
                and personality not in self._persisted_personality_overrides
            ):
                raise UserError("runtime_state.save_custom_personality_before_setting_active")
            self._save_personality_settings(personality, self._persisted_personality_overrides)
            self._persisted_active_ai_personality = personality
            self._active_ai_personality = personality

    def get_active_ai_instructions(self) -> tuple[str, str, str]:
        """Read request instructions together so rename/delete cannot invalidate the name."""
        with self._lock:
            name = self._active_ai_personality
            return name, self._personality_prompts[name], self._profile_instructions

    def get_personality_settings_snapshot(self) -> tuple[PersonalitySettings, PersonalitySettings]:
        """Return effective prompts and persisted settings together for the editor."""
        with self._lock:
            return (
                PersonalitySettings(
                    self._active_ai_personality, dict(self._personality_prompts), self._profile_instructions,
                ),
                PersonalitySettings(
                    self._persisted_active_ai_personality, dict(self._persisted_personality_overrides),
                    self._persisted_profile_instructions,
                ),
            )

    def get_ai_personality_prompt(self, personality: str) -> str:
        with self._lock:
            try:
                return self._personality_prompts[personality]
            except KeyError as error:
                raise UserError("personalities.unknown_ai_personality", personality=str(personality)) from error

    def get_builtin_ai_personality_prompt(self, personality: str) -> str:
        self.get_ai_personality_prompt(personality)
        return AI_PERSONALITY_PROMPTS.get(personality, "")

    def personality_prompt_is_saved(self, personality: str) -> bool:
        with self._lock:
            current = self.get_ai_personality_prompt(personality)
            saved = self._persisted_personality_overrides.get(
                personality,
                self.get_builtin_ai_personality_prompt(personality),
            )
            return current == saved

    def has_saved_personality_override(self, personality: str) -> bool:
        with self._lock:
            self.get_builtin_ai_personality_prompt(personality)
            return personality in self._persisted_personality_overrides

    @property
    def active_ai_personality_is_saved(self) -> bool:
        with self._lock:
            return self._active_ai_personality == self._persisted_active_ai_personality

    def apply_ai_personality(self, personality: str, prompt: object) -> None:
        parsed_prompt = validate_personality_prompt(prompt)
        personality = validate_personality_name(personality)
        with self._lock:
            self._personality_prompts[personality] = parsed_prompt
            self._active_ai_personality = personality

    def save_ai_personality(self, personality: str, prompt: object) -> None:
        parsed_prompt = validate_personality_prompt(prompt)
        with self._lock:
            self.get_ai_personality_prompt(personality)
            built_in_prompt = AI_PERSONALITY_PROMPTS.get(personality)
            overrides = dict(self._persisted_personality_overrides)
            if personality in AI_PERSONALITY_PROMPTS and parsed_prompt == built_in_prompt:
                overrides.pop(personality, None)
            else:
                overrides[personality] = parsed_prompt
            self._save_personality_settings(self._persisted_active_ai_personality, overrides)
            self._persisted_personality_overrides = overrides
            self._personality_prompts[personality] = parsed_prompt

    def _validate_new_personality_name(self, name: object) -> str:
        name = validate_personality_name(name)
        if any(existing.casefold() == name.casefold() for existing in self._personality_prompts):
            raise UserError("runtime_state.personality_name_already_exists")
        return name

    def create_ai_personality(self, name: object, prompt: object) -> str:
        parsed_prompt = validate_personality_prompt(prompt)
        with self._lock:
            name = self._validate_new_personality_name(name)
            overrides = {**self._persisted_personality_overrides, name: parsed_prompt}
            self._save_personality_settings(self._persisted_active_ai_personality, overrides)
            self._persisted_personality_overrides = overrides
            self._personality_prompts[name] = parsed_prompt
            return name

    def _require_custom_personality(self, name: str) -> str:
        prompt = self.get_ai_personality_prompt(name)
        if name in AI_PERSONALITY_PROMPTS:
            raise UserError("runtime_state.built_personalities_cannot_renamed_deleted")
        return prompt

    def rename_ai_personality(self, personality: str, name: object) -> str:
        with self._lock:
            prompt = self._require_custom_personality(personality)
            name = self._validate_new_personality_name(name)
            overrides = dict(self._persisted_personality_overrides)
            overrides.pop(personality, None)
            overrides[name] = prompt
            saved_active = self._persisted_active_ai_personality
            if personality in (saved_active, self._active_ai_personality):
                saved_active = name
            self._save_personality_settings(saved_active, overrides)
            self._persisted_personality_overrides = overrides
            self._persisted_active_ai_personality = saved_active
            del self._personality_prompts[personality]
            self._personality_prompts[name] = prompt
            if self._active_ai_personality == personality:
                self._active_ai_personality = name
            return name

    def delete_ai_personality(self, personality: str) -> None:
        with self._lock:
            self._require_custom_personality(personality)
            overrides = dict(self._persisted_personality_overrides)
            overrides.pop(personality, None)
            saved_active = self._persisted_active_ai_personality
            if personality in (saved_active, self._active_ai_personality):
                saved_active = "neutral"
            self._save_personality_settings(saved_active, overrides)
            self._persisted_personality_overrides = overrides
            self._persisted_active_ai_personality = saved_active
            del self._personality_prompts[personality]
            if self._active_ai_personality == personality:
                self._active_ai_personality = "neutral"

    def reset_ai_personality(self, personality: str) -> None:
        with self._lock:
            built_in_prompt = self.get_builtin_ai_personality_prompt(personality)
            overrides = dict(self._persisted_personality_overrides)
            if personality in AI_PERSONALITY_PROMPTS:
                overrides.pop(personality, None)
            else:
                overrides[personality] = built_in_prompt
            if self._personality_section is not None:
                self._save_personality_settings(
                    self._persisted_active_ai_personality,
                    overrides,
                )
            self._persisted_personality_overrides = overrides
            self._personality_prompts[personality] = built_in_prompt

    def _save_personality_settings(
        self,
        active_personality: str,
        overrides: dict[str, str],
        profile_instructions: str | None = None,
    ) -> None:
        if self._personality_section is None:
            raise UserRuntimeError("runtime_state.personality_settings_persistence_not_configured")
        save_personality_settings(
            self._personality_section,
            PersonalitySettings(
                active_personality, overrides,
                self._persisted_profile_instructions if profile_instructions is None else profile_instructions,
            ),
            recovered_settings=PersonalitySettings(
                self._persisted_active_ai_personality, self._persisted_personality_overrides,
                self._persisted_profile_instructions,
            ),
        )

    @property
    def profile_instructions(self) -> str:
        with self._lock:
            return self._profile_instructions

    @property
    def profile_instructions_are_saved(self) -> bool:
        with self._lock:
            return self._profile_instructions == self._persisted_profile_instructions

    def apply_profile_instructions(self, instructions: object) -> None:
        parsed = validate_profile_instructions(instructions)
        with self._lock:
            self._profile_instructions = parsed

    def save_profile_instructions(self, instructions: object) -> None:
        parsed = validate_profile_instructions(instructions)
        with self._lock:
            self._save_personality_settings(
                self._persisted_active_ai_personality,
                self._persisted_personality_overrides,
                parsed,
            )
            self._persisted_profile_instructions = parsed
            self._profile_instructions = parsed

    def reset_profile_instructions(self) -> None:
        self.save_profile_instructions("")

    def set_bot_running(self, running: bool) -> None:
        with self._lock:
            self._bot_running = running
            self._started_at = monotonic() if running else None
            if running:
                self._twitch_connection_state = "connecting"
            elif self._twitch_connection_state not in ("auth_required", "failed"):
                self._twitch_connection_state = "stopped"

    @property
    def twitch_connected(self) -> bool:
        with self._lock:
            return self._twitch_connection_state == "connected"

    @property
    def twitch_connection_state(self) -> TwitchConnectionState:
        with self._lock:
            return self._twitch_connection_state

    def set_twitch_connection_state(self, state: TwitchConnectionState) -> None:
        with self._lock:
            self._twitch_connection_state = state

    @property
    def raid_subscription_degraded(self) -> bool:
        with self._lock:
            return self._raid_subscription_degraded

    def set_raid_subscription_degraded(self, degraded: bool) -> None:
        with self._lock:
            self._raid_subscription_degraded = degraded

    @property
    def twitch_recovery(self) -> dict | None:
        with self._lock:
            return dict(self._twitch_recovery) if self._twitch_recovery else None

    def set_twitch_recovery(self, progress: dict | None) -> None:
        with self._lock:
            self._twitch_recovery = dict(progress) if progress else None

    def elapsed_seconds(self) -> int:
        with self._lock:
            return max(0, int(monotonic() - self._uptime_started_at))

    def status(self) -> tuple[bool, int]:
        with self._lock:
            if not self._bot_running or self._started_at is None:
                return False, 0
            return True, max(0, int(monotonic() - self._started_at))
