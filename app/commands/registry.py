"""Declarative command registration and fault-isolated dispatching."""

import logging
import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from contextlib import nullcontext

from app.auto_replies import AutoReplies
from app.command_settings import CommandSettings, COMMAND_TEMPLATES, RaidShoutout
from app.command_restrictions import expiry, utcnow
from app.config.commands import BURST_DEFAULT_MAX_COUNT
from app.config.privacy import PRIVACY_COMMAND
from app.command_scripts import ScriptError, run_script
from app.custom_commands import (COUNT_ADJUSTMENT, MAX_RESPONSE_LENGTH, CustomCommand, CustomCommandStore, STREAM_VARIABLES,
                                 render_response, template_variables)
from app.message_triggers import MessageTriggerStore
from app.runtime_state import RuntimeState
from app.services.facade import ApplicationServices
from app.services.twitch import stream_values
from app.twitch.events import IncomingChatMessage
from app.twitch.permissions import Permission, has_permission
from app.utils.cooldown import CooldownManager, CooldownPolicy
from app.utils.output_limiter import OutputLimiter
from app.utils.text import normalize_command_name, parse_command
from app.utils.logging import event_metadata, operator_event, operator_event_scope
from app.twitch.sending import ChatSender, ChatSessionClosedError
from app.commands.outcomes import (invocation_scope, skip_outcome, fail_outcome,
                                   complete_outcome, current_outcome, start_outcome)


CommandHandler = Callable[["CommandContext", str], Awaitable[None]]
ArgumentValidator = Callable[[str], bool]


@dataclass(frozen=True, slots=True)
class CommandDefinition:
    name: str
    handler: CommandHandler | None = None
    aliases: tuple[str, ...] = ()
    help_text: str | None = None
    required_permission: Permission = Permission.USER
    cooldown: CooldownPolicy = field(default_factory=CooldownPolicy)
    pre_check: Callable[[CommandContext, str], bool] | None = None
    argument_validator: ArgumentValidator | None = None
    silent_invalid_arguments: bool = False
    hidden: bool = False
    enabled_by_default: bool = True
    requires_ai: bool = False
    minimum_permission: Permission = Permission.USER
    supports_send_as: bool = True
    default_send_as: str = "chat"
    description: str = ""
    prepare_reply: Callable[[CommandContext, CommandSettings], Awaitable[str | None]] | None = None

    @property
    def identity_editable(self) -> bool:
        # Trigger edits never change the stable handler/policy identity.
        return True

    @property
    def default_settings(self) -> CommandSettings:
        return CommandSettings(
            enabled=self.enabled_by_default,
            cooldown=self.cooldown,
            permission=self.required_permission,
            aliases=self.aliases,
            primary_name=self.name,
            entry_limit=5 if self.name == "top" and self.prepare_reply else None,
            # !so has a handler, not prepare_reply: its Twitch shoutout is a side effect after cooldown checks.
            chat_template=COMMAND_TEMPLATES.get(self.name) if self.prepare_reply or self.name == "so" else None,
            raid=RaidShoutout() if self.name == "so" else None,
        )


@dataclass(frozen=True, slots=True)
class CommandContext:
    message: IncomingChatMessage
    services: ApplicationServices
    logger: logging.Logger
    output_limiter: OutputLimiter | None = None
    burst_interval_ms: int = 0
    burst_max_count: int = BURST_DEFAULT_MAX_COUNT
    send_as: str | None = None
    auto_replies: AutoReplies | None = None

    def complete(self) -> None:
        """Explicit completion for an operation that intentionally has no reply."""
        complete_outcome()

    def fail(self, reason: str) -> None:
        fail_outcome(reason)

    def skip(self, reason: str, *, stage: str | None = None) -> None:
        skip_outcome(reason, stage=stage)

    def invocation(self, command_id: str) -> str:
        state = getattr(self.services, "runtime_state", None)
        name = command_id if state is None else state.get_command_settings(command_id).primary_name
        prefix = getattr(getattr(self.services, "settings", None), "command_prefix", "!")
        return f"{prefix}{name}"

    def reply_content(self, content: str, *, legacy_mention: bool = False, separator: str = " ") -> str:
        if self.send_as == "mention" or (self.send_as is None and legacy_mention):
            username = self.message.author.username.lstrip("@")
            return f"@{username}{separator}{content}"
        return content

    async def reply(self, content: str, *, legacy_mention: bool = False, separator: str = " ") -> bool:
        return await self.send_reply(self.reply_content(content, legacy_mention=legacy_mention, separator=separator))

    async def send_reply(self, content: str) -> bool:
        return await self.reply_sender().reply(content)

    def reply_sender(self) -> ChatSender:
        responder = self.message.respond_in_thread if self.send_as == "reply" and self.message.message_id else None
        return self._sender(responder)

    def _sender(self, responder=None) -> ChatSender:
        return ChatSender(responder or self.message.respond, self.logger, self.output_limiter,
                          self.message.send_session, filter_manager=getattr(self.services, "filter_manager", None))

    async def reply_burst(
        self,
        content: str,
        count: int,
        interval_ms: int | None = None,
    ) -> list[object]:
        """Await a bounded batch of transport sends; retain every result or exception.

        TwitchIO/Twitch still own API rejection and rate limiting. Cancelling the
        batch cancels its children and waits for their cleanup through gather.
        """
        return await self._sender().reply_burst(
            content, count, self.burst_interval_ms if interval_ms is None else interval_ms, self.burst_max_count,
        )


class CommandRegistry:
    def __init__(self) -> None:
        self._commands: dict[str, CommandDefinition] = {}

    def command(
        self,
        name: str,
        *,
        aliases: tuple[str, ...] = (),
        help_text: str | None = None,
        enabled_by_default: bool = True,
        required_permission: Permission = Permission.USER,
        cooldown: CooldownPolicy | None = None,
        pre_check: Callable[[CommandContext, str], bool] | None = None,
        argument_validator: ArgumentValidator | None = None,
        silent_invalid_arguments: bool = False,
        hidden: bool = False,
        requires_ai: bool = False,
        minimum_permission: Permission = Permission.USER,
        supports_send_as: bool = True,
        default_send_as: str = "chat",
        description: str = "",
    ) -> Callable[[CommandHandler], CommandHandler]:
        def decorator(handler: CommandHandler) -> CommandHandler:
            self.register(
                CommandDefinition(
                    name=name,
                    handler=handler,
                    aliases=aliases,
                    help_text=help_text,
                    enabled_by_default=enabled_by_default,
                    required_permission=required_permission,
                    cooldown=cooldown or CooldownPolicy(),
                    pre_check=pre_check,
                    argument_validator=argument_validator,
                    silent_invalid_arguments=silent_invalid_arguments,
                    hidden=hidden,
                    requires_ai=requires_ai,
                    minimum_permission=minimum_permission,
                    supports_send_as=supports_send_as,
                    default_send_as=default_send_as,
                    description=description,
                )
            )
            return handler

        return decorator

    def register(self, definition: CommandDefinition) -> None:
        command_names = (definition.name, *definition.aliases)
        normalized_names = tuple(normalize_command_name(name) for name in command_names)
        if not all(normalized_names):
            raise ValueError("Command names cannot be empty.")
        if PRIVACY_COMMAND in normalized_names:
            raise ValueError("The optout command is reserved for self-service privacy requests.")
        if len(set(normalized_names)) != len(normalized_names):
            raise ValueError("A command cannot repeat its own name or alias.")
        duplicates = [name for name in normalized_names if name in self._commands]
        if duplicates:
            raise ValueError(f"Command name already registered: {duplicates[0]}")

        normalized_definition = replace(definition, name=normalized_names[0], aliases=normalized_names[1:])
        for command_name in normalized_names:
            self._commands[command_name] = normalized_definition

    def get(self, name: str) -> CommandDefinition | None:
        return self._commands.get(normalize_command_name(name))

    def definitions(self) -> tuple[CommandDefinition, ...]:
        definitions = {definition.name: definition for definition in self._commands.values()}
        return tuple(definitions[name] for name in sorted(definitions))

    def names(self) -> tuple[str, ...]:
        return tuple(
            sorted({definition.name for definition in self._commands.values() if not definition.hidden})
        )

    def help_entries(
        self,
        runtime_state: RuntimeState | None = None,
        custom_commands: CustomCommandStore | None = None,
        prefix: str = "!",
    ) -> tuple[str, ...]:
        # Capture the same namespace used by dispatch, including runtime-only
        # Apply changes. No cached public list can outlive an edit or restore.
        entries: dict[str, str] = {}
        with runtime_state.command_namespace_lock if runtime_state is not None else nullcontext():
            stream_status = None if runtime_state is None else runtime_state.command_stream_status()
            def visible(availability: str) -> bool:
                return stream_status not in ("live", "offline") or availability in (
                    "anytime", "live_only" if stream_status == "live" else "offline_only")
            for definition in self.definitions():
                settings = definition.default_settings if runtime_state is None else runtime_state.get_command_settings(definition.name)
                if definition.hidden or not settings.enabled or settings.removed:
                    continue
                if not visible(settings.stream_availability):
                    continue
                usage = "" if definition.help_text is None else definition.help_text.partition(" ")[2]
                name = settings.primary_name
                entries[name] = f"{prefix}{name}" + (f" {usage}" if usage else "")
            if custom_commands is not None:
                for command in custom_commands.list():
                    if not command.enabled:
                        continue
                    if not visible(command.stream_availability):
                        continue
                    usage = f" [1-{command.burst_max_count}]" if command.response_mode == "burst" and command.burst_allow_override else ""
                    entries[command.name] = f"{prefix}{command.name}{usage}"
        return (*tuple(entries[name] for name in sorted(entries)), f"{prefix}{PRIVACY_COMMAND} - Don't save my data")


def command_unavailable_reason(definition: CommandDefinition, services: ApplicationServices) -> str | None:
    if not definition.requires_ai:
        return None
    provider = getattr(services, "ai", None)
    if provider is None or not getattr(provider, "is_available", False):
        return "AI features are optional. Configure a usable Gemini API key/provider to use this command."
    return None


class CommandDispatcher:
    def __init__(
        self,
        registry: CommandRegistry,
        cooldowns: CooldownManager,
        logger: logging.Logger,
        command_prefix: str,
        max_arguments_length: int = 300,
        output_limiter: OutputLimiter | None = None,
        ai_cooldown_bypass_user_id: str | None = None,
        runtime_state: RuntimeState | None = None,
        custom_commands: CustomCommandStore | None = None,
        message_triggers: MessageTriggerStore | None = None,
    ) -> None:
        self._registry = registry
        self._cooldowns = cooldowns
        self._logger = logger
        self._command_prefix = command_prefix
        self._max_arguments_length = max_arguments_length
        self._output_limiter = output_limiter
        self._ai_cooldown_bypass_user_id = ai_cooldown_bypass_user_id
        self._runtime_state = runtime_state
        self._custom_commands = custom_commands
        self._message_triggers = message_triggers
        self.auto_replies = AutoReplies(cooldowns)
        self._weather_in_flight: set[str] = set()
        self._ask_in_flight: set[str] = set()

    def event_scope(self, message: IncomingChatMessage):
        parsed = parse_command(message.content, self._command_prefix)
        name = parsed[0] if parsed else None
        definition = self._builtin_definition(name) if name else None
        custom = (self._custom_commands.get_by_name(name)
                  if name and definition is None and self._custom_commands else None)
        return operator_event_scope(
            channel=message.channel, username=message.author.username,
            input_message_id=message.message_id,
            source="command" if parsed else "announcement",
            command=definition.name if definition else custom.name if custom else name,
            command_id=f"custom:{custom.id}" if custom else definition.name if definition else None,
            invoked_name=name,
            send_session_ref=getattr(message.send_session, "diagnostic_ref", None),
        )

    def _outcome(self, outcome: str, **context) -> None:
        if outcome == "handler_failed":
            fail_outcome(outcome)
        elif outcome != "unknown_command":
            skip_outcome(outcome)
        operator_event(self._logger, "command.outcome", outcome, **context)

    @staticmethod
    def skip_outcome(reason: str) -> None:
        skip_outcome(reason)

    def outcome_scope(self, message: IncomingChatMessage):
        parsed = parse_command(message.content, self._command_prefix)
        definition = self._builtin_definition(parsed[0]) if parsed else None
        custom = (self._custom_commands.get_by_name(parsed[0])
                  if parsed and definition is None and self._custom_commands else None)
        command_id = (definition.name if definition else f"custom:{custom.id}" if custom else None)
        return invocation_scope(message, None if message.is_outgoing else command_id, self._logger,
                                prefix=self._command_prefix)

    def is_ai_command(self, message: IncomingChatMessage) -> bool:
        parsed = parse_command(message.content, self._command_prefix)
        definition = self._builtin_definition(parsed[0]) if parsed else None
        return definition is not None and definition.requires_ai

    def _builtin_definition(self, command_name: str) -> CommandDefinition | None:
        if self._runtime_state is None:
            return self._registry.get(command_name)
        command_id = self._runtime_state.resolve_command_alias(command_name)
        return None if command_id is None else self._registry.get(command_id)

    def is_ai_request_blocked(self, message: IncomingChatMessage, services: ApplicationServices) -> bool:
        """Also used before content logging in the Twitch adapter."""
        blocks = getattr(services, "ai_user_blocks", None)
        if blocks is None:
            return False
        parsed = parse_command(message.content, self._command_prefix)
        definition = self._builtin_definition(parsed[0]) if parsed is not None else None
        if definition is None or definition.name != "ask" or not blocks.is_blocked(
            message.author.twitch_user_id, message.author.username,
        ):
            return False
        try:
            blocks.remember_observed_id(message.author.username, message.author.twitch_user_id)
        except (ValueError, OSError):
            self._logger.warning("Could not persist observed AI block account ID; request remains blocked")
        operator_event(self._logger, "ai_user_blocked", "ai_user_blocked", reason="ai_user_blocked")
        skip_outcome("ai_user_blocked")
        return True

    def is_command_restricted(self, message: IncomingChatMessage, services: ApplicationServices) -> bool:
        """Shared ingress/dispatch guard; no note or message text enters diagnostics."""
        store = getattr(services, "command_restrictions", None)
        if store is None or message.is_outgoing:
            return False
        parsed = parse_command(message.content, self._command_prefix)
        if parsed and parsed[0] == PRIVACY_COMMAND:
            return False
        definition = self._builtin_definition(parsed[0]) if parsed else None
        custom = (self._custom_commands.get_by_name(parsed[0])
                  if parsed and definition is None and self._custom_commands else None)
        if parsed and definition is None and custom is None:
            return False
        if not parsed and (self._message_triggers is None or not any(
                trigger.enabled and trigger.matches(message.content) for trigger in self._message_triggers.list())):
            return False
        command_id = definition.name if definition else f"custom:{custom.id}" if custom else ""
        # All-command restrictions also cover ordinary-message reactions.
        return self._command_id_restricted(message, services, command_id)

    def _command_id_restricted(self, message: IncomingChatMessage, services: ApplicationServices, command_id: str) -> bool:
        store = getattr(services, "command_restrictions", None)
        if store is None:
            return False
        rule = store.match(message.channel_id, message.author.twitch_user_id, command_id, message.author.username)
        if rule is None:
            return False
        end = expiry(rule.expires_at)
        remaining = max(0, round((end - utcnow()).total_seconds(), 2)) if end else None
        self._outcome("restricted", reason="personal_command_restriction", remaining_seconds=remaining)
        return True

    async def _dispatch_trigger(self, message: IncomingChatMessage, services: ApplicationServices) -> bool:
        if self._message_triggers is None or message.is_outgoing:
            return False
        for trigger in self._message_triggers.list():
            if not trigger.enabled or not trigger.matches(message.content):
                continue
            if random.random() >= trigger.probability:
                continue
            with operator_event_scope(command_id=f"trigger:{trigger.id}", source="announcement"):
                if self._command_id_restricted(message, services, f"trigger:{trigger.id}"):
                    return True
                operator_event(self._logger, "command.input", "received")
                cooldown = self._cooldowns.check_and_record(
                    command_name=f"{message.channel_id or message.channel.casefold()}|trigger:{trigger.id}",
                    user_id=message.author.twitch_user_id,
                    policy=CooldownPolicy(global_seconds=trigger.cooldown_seconds),
                )
                if not cooldown.allowed:
                    self._outcome("cooldown", retry_after_seconds=round(cooldown.retry_after, 2))
                    continue
                response = random.choice(trigger.responses)
                operator_event(self._logger, "command.invoke", "executing")
                await CommandContext(message, services, self._logger, self._output_limiter).reply(response)
                operator_event(self._logger, "command.complete", "handler_completed")
                return True
        return False

    async def _run_custom_command(self, command: CustomCommand, context: CommandContext, arguments: str) -> None:
        count = command.burst_count
        if command.response_mode == "burst" and command.burst_allow_override and arguments.strip():
            count_argument, *tail = arguments.split(maxsplit=1)
            try:
                count = int(count_argument)
            except ValueError:
                self._outcome("invalid_arguments")
                return
            if not 1 <= count <= command.burst_max_count:
                self._outcome("invalid_arguments")
                return
            # The count is a control argument; templates see the remaining text.
            arguments = tail[0] if tail else ""
        sender = context.message.author.username.lstrip("@")
        if command.response_mode == "script":
            response = await self._run_script(command, context, arguments, sender)
            if response is None:
                return
        else:
            response = await self._render_template(command, context, arguments, sender)
        # A leading mention must not hide a match anchored to the start of the body.
        if context.send_as == "mention" and command.response_mode != "burst":
            match = context.services.filter_manager.evaluate_message(response)
            if not match.allowed:
                reason = "custom_output_filter_timeout" if match.timed_out else "custom_output_blocked"
                context.skip(reason, stage="output_filter")
                operator_event(self._logger, "command.outcome", "filters", reason=reason)
                return
        if response:
            if command.response_mode == "burst":
                await context.reply_burst(response, count, interval_ms=command.burst_interval_ms)
            else:
                await context.reply(response)

    async def _run_script(self, command: CustomCommand, context: CommandContext, arguments: str,
                          sender: str) -> str | None:
        parts = arguments.split()
        try:
            text = await run_script(command.responses[0], user=sender,
                                    target=(parts[0].lstrip("@") or sender) if parts else sender,
                                    arguments=arguments, channel=context.message.channel.lstrip("#"))
        except ScriptError as error:
            context.skip(f"script_{error.reason}")
            operator_event(self._logger, "command.outcome", "script_failed", reason=error.reason)
            return None
        return text.encode("utf-8")[:MAX_RESPONSE_LENGTH].decode("utf-8", errors="ignore").strip()

    async def _render_template(self, command: CustomCommand, context: CommandContext, arguments: str,
                               sender: str) -> str:
        template = random.choice(command.responses)
        random_user = sender
        if "{random_user}" in template:
            try:
                excluded = (context.message.author.twitch_user_id, context.services.settings.twitch_bot_user_id)
                recent = await context.services.users.recent_usernames(channel_id=context.message.channel_id, exclude_user_ids=excluded)
                eligible = [name for name in recent if name.casefold() != context.services.settings.twitch_bot_username.casefold()]
                if eligible:
                    random_user = random.choice(eligible)
            except Exception:
                self._logger.exception("Could not load recent chatters for custom command")
        values = {"channel": context.message.channel.lstrip("#")}
        if command.uses_count and self._custom_commands is not None:
            first, *rest = arguments.split(maxsplit=1) or [""]
            adjustment = None
            if (command.response_mode != "burst" and COUNT_ADJUSTMENT.fullmatch(first)
                    and has_permission(context.message.author, Permission.MODERATOR)):
                adjustment, arguments = first, rest[0] if rest else ""
            try:
                counter = await asyncio.to_thread(self._custom_commands.change_count, command.id, adjustment)
            except (OSError, ValueError):
                self._logger.exception("Could not save the counter for a custom command")
                counter = None
            values["count"] = str(command.count if counter is None else counter)
        used = template_variables(template)
        if used & STREAM_VARIABLES:
            values.update(await stream_values(context.services))
        return render_response(command, arguments, sender, random_user, template=template, values=values)

    async def dispatch(self, message: IncomingChatMessage, services: ApplicationServices) -> bool:
        if message.is_outgoing:
            return False
        storage_scope = getattr(getattr(services, "users", None), "storage_scope", None)
        from app.analytics import checked_analytics_scope_for
        analytics_scope = await checked_analytics_scope_for(services, message)
        with ((storage_scope(message.author.twitch_user_id) if storage_scope else nullcontext()),
              analytics_scope, self.event_scope(message), self.outcome_scope(message)):
            try:
                return await self._dispatch(message, services)
            except asyncio.CancelledError:
                fail_outcome("cancelled")
                operator_event(self._logger, "command.outcome", "cancelled")
                raise

    async def _dispatch(self, message: IncomingChatMessage, services: ApplicationServices) -> bool:
        try:
            # Keep the transport-neutral boundary safe as well as Twitch ingress.
            if message.is_outgoing:
                return False
            if self.is_command_restricted(message, services):
                return True
            if self.is_ai_request_blocked(message, services):
                return True
            parsed_command = parse_command(message.content, self._command_prefix)
            if parsed_command is None:
                if message.content.strip().startswith(self._command_prefix):
                    return False
                if await self._dispatch_trigger(message, services):
                    return True
                return await self.auto_replies.dispatch(
                    CommandContext(message, services, self._logger, self._output_limiter, send_as="reply"))

            command_name, arguments = parsed_command
            operator_event(self._logger, "command.input", "received", text=message.content)
            definition = self._builtin_definition(command_name)
            custom = None
            if definition is None:
                custom = None if self._custom_commands is None else self._custom_commands.get_by_name(command_name)
                if custom is None:
                    self._outcome("unknown_command")
                    return False
                async def custom_handler(context: CommandContext, tail: str) -> None:
                    await self._run_custom_command(custom, context, tail)
                definition = CommandDefinition(name=custom.name, handler=custom_handler)
                permission = max(custom.permission, Permission.MODERATOR) if custom.response_mode == "burst" else custom.permission
                settings = CommandSettings(enabled=custom.enabled, permission=permission, cooldown=custom.cooldown,
                                           stream_availability=custom.stream_availability, send_as=custom.send_as,
                                           burst_max_count=custom.burst_max_count)
            else:
                settings = (
                    definition.default_settings
                    if self._runtime_state is None
                    else self._runtime_state.get_command_settings(definition.name)
                )
            cooldown_key = f"custom:{custom.id}" if custom is not None else definition.name
            is_weather = custom is None and definition.name == "weather"
            # A failed AI answer must not silence !ask for everyone: start its global window only once it sends.
            is_ask = custom is None and definition.name == "ask"
            # Recheck the captured identity, even if a native namespace edit raced
            # the early ingress/dispatch lookup. Never gate by a mutable trigger.
            if self._command_id_restricted(message, services, cooldown_key):
                return True

            command_output_limiter = (
                None if custom is not None and custom.response_mode == "burst" else self._output_limiter
            )

            if settings.removed or not settings.enabled:
                self._outcome("disabled")
                return True
            if command_unavailable_reason(definition, services) is not None:
                self._outcome("ai_unavailable")
                return True

            if self._runtime_state is not None and not self._runtime_state.command_stream_available(settings.stream_availability):
                self._outcome("availability")
                return True

            maximum = self._max_arguments_length
            if definition.requires_ai:
                from app.config.ai_setup import effective_ai_setup
                maximum = effective_ai_setup(getattr(services, "settings", None)).max_question_length
            argument_length = len(arguments.strip()) if definition.requires_ai else len(arguments)
            # Weather validates inside its admitted request so invalid cities still
            # consume the viewer's configured personal cooldown.
            if argument_length > maximum and not is_weather:
                self._outcome("invalid_arguments", reason="too_long")
                return True

            if definition.silent_invalid_arguments and (
                definition.argument_validator is not None
                and not definition.argument_validator(arguments)
            ):
                self._outcome("invalid_arguments")
                return True

            if not has_permission(message.author, max(settings.permission, definition.minimum_permission)):
                self._outcome("permissions")
                return True

            if (
                definition.argument_validator is not None
                and not definition.argument_validator(arguments)
            ):
                self._outcome("invalid_arguments")
                await definition.handler(
                    CommandContext(
                        message=message,
                        services=services,
                        logger=self._logger,
                        output_limiter=command_output_limiter,
                        burst_interval_ms=settings.burst_interval_ms,
                        burst_max_count=settings.burst_max_count,
                        send_as=settings.send_as,
                    ),
                    arguments,
                )
                operator_event(self._logger, "command.complete", "handler_completed")
                return True

            # Run pre-check if defined
            if definition.pre_check is not None:
                if not definition.pre_check(
                    CommandContext(
                        message=message,
                        services=services,
                        logger=self._logger,
                        output_limiter=command_output_limiter,
                        burst_interval_ms=settings.burst_interval_ms,
                        burst_max_count=settings.burst_max_count,
                        send_as=settings.send_as,
                    ),
                    arguments
                ):
                    # Pre-check failed - return immediately without cooldown
                    if not definition.requires_ai:
                        self._outcome("invalid_arguments")
                    return True

            context = CommandContext(
                message=message, services=services, logger=self._logger, output_limiter=command_output_limiter,
                burst_interval_ms=settings.burst_interval_ms, burst_max_count=settings.burst_max_count,
                send_as=settings.send_as, auto_replies=self.auto_replies,
            )
            prepared = None
            if definition.prepare_reply is not None:
                prepared = await definition.prepare_reply(context, settings)
                if prepared is None:
                    self._outcome("no_data")
                    return True

            viewers = getattr(services, "priority_viewers", None)
            should_skip_cooldown = (
                viewers is not None and viewers.allows(message.channel_id, message.author.twitch_user_id)
            ) or (is_ask and self._ai_cooldown_bypass_user_id is not None
                  and message.author.twitch_user_id == self._ai_cooldown_bypass_user_id)

            weather_channel = None
            ask_channel = None
            if is_ask:
                ask_channel = message.channel_id or message.channel.casefold()
                if ask_channel in self._ask_in_flight:
                    skip_outcome("cooldown")
                    return True
            if is_weather:
                weather_channel = message.channel_id or message.channel.casefold()
                if weather_channel in self._weather_in_flight:
                    self._outcome("weather_in_flight")
                    return True
                cooldown_key = f"weather:{weather_channel}"
            else:
                # Cooldowns of one channel never block the same command in another channel.
                cooldown_key = f"{message.channel_id or message.channel.casefold()}|{cooldown_key}"

            # Priority viewers neither consume nor wait for any command or role window.
            if not should_skip_cooldown:
                priority = getattr(getattr(services, "settings", None), "cooldown_priority", None)
                roles = priority.roles_for(message.author) if priority is not None else ()
                if roles:
                    cooldown = self._cooldowns.check_and_record_role(
                        cooldown_key, roles, settings.cooldown, defer_global=is_weather or is_ask)
                else:
                    cooldown = self._cooldowns.check_and_record(
                        command_name=cooldown_key,
                        user_id=message.author.twitch_user_id,
                        policy=settings.cooldown,
                        defer_global=is_weather or is_ask,
                    )
                if not cooldown.allowed:
                    skip_outcome("cooldown")
                    self._logger.info(
                        "Command cooldown rejected command=%s user=%s "
                        "retry_after_seconds=%.2f",
                        definition.name,
                        message.author.username,
                        cooldown.retry_after,
                        extra=event_metadata("command.cooldown", outcome="cooldown",
                                             retry_after_seconds=round(cooldown.retry_after, 2)),
                    )
                    return True

            start_outcome(self._logger)
            self._logger.info(
                "Executing command name=%s user=%s",
                definition.name,
                message.author.username,
                extra=event_metadata("command.invoke", outcome="executing"),
            )
            if weather_channel is not None:
                self._weather_in_flight.add(weather_channel)
            if ask_channel is not None:
                self._ask_in_flight.add(ask_channel)
            try:
                if prepared is not None:
                    await context.send_reply(prepared)
                else:
                    await definition.handler(context, arguments)
            finally:
                if weather_channel is not None:
                    self._weather_in_flight.remove(weather_channel)
                    outcome = current_outcome()
                    if outcome is not None and outcome.confirmed and not should_skip_cooldown:
                        self._cooldowns.record_global(cooldown_key, settings.cooldown)
                if ask_channel is not None:
                    self._ask_in_flight.remove(ask_channel)
                    outcome = current_outcome()
                    # Any send attempt counts: an uncertain delivery must not let !ask be spammed.
                    if outcome is not None and outcome.attempted and not should_skip_cooldown:
                        self._cooldowns.record_global(cooldown_key, settings.cooldown)
            operator_event(self._logger, "command.complete", "handler_completed")
            return True
        except Exception as error:
            fail_outcome("handler_failed")
            self._logger.error("Command dispatch failed: %s", type(error).__name__,
                               extra=event_metadata("command.outcome", outcome="handler_failed",
                                                    error_type=type(error).__name__,
                                                    send_active=message.send_session.active if message.send_session is not None else None,
                                                    stage="send_session" if isinstance(error, ChatSessionClosedError)
                                                    else "dispatch_handler"))
            return True
