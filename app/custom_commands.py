"""Validated local custom commands; Script mode runs in the sandbox of ``app.command_scripts``."""

from __future__ import annotations

import logging
import random
import re
from datetime import datetime
from string import Formatter
from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import RLock
from uuid import UUID, uuid4
from typing import Annotated, Literal
from pydantic import AfterValidator, Field, StrictBool, StrictInt, StrictStr, model_validator

from app.settings_models import (SettingsModel, CommandName, CooldownSeconds, BurstInterval,
    CreationOrder, PermissionName, StreamAvailability, SendAs, single_line, parse)

from app.errors import UserError
from app.twitch.permissions import Permission
from app.command_order import CommandCreationOrder
from app.config_file import ConfigFile
from app.utils.cooldown import CooldownPolicy
from app.utils.text import CHAT_RESPONSE_BYTES, normalize_command_name


logger = logging.getLogger(__name__)
SCHEMA_VERSION = 2
MAX_RESPONSE_LENGTH = CHAT_RESPONSE_BYTES
MAX_POSITIONAL_ARGUMENTS = 9
MAX_RESPONSES = 100
MAX_SCRIPT_LENGTH = 5000
VARIABLES = ("sender", "target", "args", *(f"arg{i}" for i in range(1, MAX_POSITIONAL_ARGUMENTS + 1)), "random_user",
             "channel", "time", "game", "title", "uptime", "count")
# Variables that take a value after a colon: {random:1-100}, {pick:a|b|c}.
OPTION_VARIABLES = ("random", "pick")
STREAM_VARIABLES = frozenset({"game", "title", "uptime"})
MAX_RANDOM_BOUND = 1_000_000_000
MAX_COUNT = 1_000_000_000
# A moderator's first argument that changes a counter instead of adding one: +N, -N or =N.
COUNT_ADJUSTMENT = re.compile(r"[+\-=]\d{1,10}")
_RANDOM_RANGE = re.compile(r"\s*(-?\d{1,10})\s*-\s*(-?\d{1,10})\s*")


@dataclass(frozen=True, slots=True)
class CustomCommand:
    id: str
    name: str
    enabled: bool
    responses: tuple[str, ...]
    permission: Permission
    cooldown: CooldownPolicy
    aliases: tuple[str, ...]
    response_mode: str
    burst_count: int = 1
    burst_allow_override: bool = False
    burst_interval_ms: int = 0
    burst_max_count: int = 10
    stream_availability: str = "anytime"
    send_as: str = "chat"
    count: int = 0
    creation_order: int = 0

    @property
    def uses_count(self) -> bool:
        if self.response_mode == "script":
            return False
        return any("count" in template_variables(response) for response in self.responses)

    def to_json(self, *, include_order: bool = True) -> dict[str, object]:
        result: dict[str, object] = {
            "id": self.id,
            "name": self.name,
            "enabled": self.enabled,
            "responses": list(self.responses),
            "permission": self.permission.name,
            "per_user_seconds": self.cooldown.per_user_seconds,
            "global_seconds": self.cooldown.global_seconds,
            "aliases": list(self.aliases),
            "response_mode": self.response_mode,
        }
        if self.response_mode == "burst":
            result.update(burst_count=self.burst_count, burst_allow_override=self.burst_allow_override)
            result["burst_max_count"] = self.burst_max_count
            if self.burst_interval_ms:
                result["burst_interval_ms"] = self.burst_interval_ms
        if self.stream_availability != "anytime":
            result["stream_availability"] = self.stream_availability
        if self.send_as != "chat":
            result["send_as"] = self.send_as
        if self.count:
            result["count"] = self.count
        if include_order and self.creation_order:
            result["creation_order"] = self.creation_order
        return result


def _random_range(spec: str) -> tuple[int, int]:
    match = _RANDOM_RANGE.fullmatch(spec)
    low, high = (int(match[1]), int(match[2])) if match else (1, 0)
    if low > high or max(abs(low), abs(high)) > MAX_RANDOM_BOUND:
        raise UserError("custom_commands.random_variable_needs_range", variable="{random}", example="{random:1-100}")
    return low, high


def _pick_options(spec: str) -> list[str]:
    options = [option.strip() for option in spec.split("|") if option.strip()]
    if len(options) < 2:
        raise UserError("custom_commands.pick_variable_needs_two_options", variable="{pick}", example="{pick:yes|no}")
    return options


def _response(value: object) -> str:
    try:
        fields = list(Formatter().parse(value))
    except ValueError:
        raise UserError("custom_commands.response_has_invalid_variable_placeholder")
    for _, name, spec, conversion in fields:
        if name is None:
            continue
        if conversion or "{" in spec or "}" in spec:
            raise UserError("custom_commands.response_has_invalid_variable_placeholder")
        if name == "random":
            _random_range(spec)
        elif name == "pick":
            _pick_options(spec)
        elif name not in VARIABLES or spec:
            raise UserError("custom_commands.response_contains_unknown_variable")
    return value.strip()


def template_variables(template: str) -> set[str]:
    """Names used by a validated template, for loading only the data it needs."""
    return {name for _, name, _, _ in Formatter().parse(template) if name}


class CustomCommandModel(SettingsModel):
    id: UUID
    name: CommandName
    enabled: StrictBool
    # Templates are single lines up to 2000 characters; a Script is one multi-line source.
    responses: Annotated[list[Annotated[StrictStr, Field(max_length=MAX_SCRIPT_LENGTH)]], Field(strict=True, min_length=1, max_length=MAX_RESPONSES)]
    permission: PermissionName
    per_user_seconds: CooldownSeconds
    global_seconds: CooldownSeconds
    aliases: Annotated[list[CommandName], Field(strict=True, max_length=10)]
    response_mode: Literal["single", "random", "burst", "script"] | None = None
    burst_count: Annotated[StrictInt, Field(ge=1, le=10)] = 1
    burst_allow_override: StrictBool = False
    burst_interval_ms: BurstInterval = 0
    burst_max_count: Annotated[StrictInt, Field(ge=1, le=20)] = 10
    stream_availability: StreamAvailability = "anytime"
    send_as: SendAs = "chat"
    count: Annotated[StrictInt, Field(ge=0, le=MAX_COUNT)] = 0
    creation_order: CreationOrder = 0

    @model_validator(mode="after")
    def command_rules(self):
        if self.response_mode is None:
            if "response_mode" in self.model_fields_set:
                raise UserError("validation.choice", field="response_mode", options="single, random, burst, script")
            self.response_mode = "random" if len(self.responses) > 1 else "single"
        if self.response_mode == "script":
            if not self.responses[0].strip():
                raise UserError("custom_commands.script_is_empty")
            self.responses = [self.responses[0].strip()]
        else:
            for value in self.responses:
                if len(value) > 2000:
                    raise UserError("validation.too_long", field="responses", max="2000")
                try:
                    single_line(value)
                except ValueError:
                    raise UserError("validation.text", field="responses")
            self.responses = [_response(value) for value in self.responses]
        if self.response_mode != "random" and len(self.responses) != 1:
            raise UserError("custom_commands.single_burst_modes_require_exactly_one")
        if self.response_mode == "burst":
            if Permission[self.permission] < Permission.MODERATOR:
                raise UserError("custom_commands.burst_mode_requires_moderator_broadcaster_permission")
            if self.burst_count > self.burst_max_count:
                raise UserError("validation.minimum", field="burst_max_count", limit=str(self.burst_count))
        elif self.model_fields_set & {"burst_count", "burst_allow_override", "burst_interval_ms", "burst_max_count"}:
            raise UserError("custom_commands.burst_settings_require_burst_response_mode")
        if len({self.name, *self.aliases}) != 1 + len(self.aliases):
            raise UserError("custom_commands.command_name_aliases_unique")
        return self


def parse_custom_command(raw: object, *, command_id: str | None = None) -> CustomCommand:
    if command_id is not None and isinstance(raw, dict):
        raw = {**raw, "id": command_id}
    item = parse(CustomCommandModel, raw)
    values = item.model_dump(exclude={"per_user_seconds", "global_seconds", "permission", "id"})
    return CustomCommand(**{**values, "responses": tuple(item.responses), "aliases": tuple(item.aliases)},
        id=str(item.id), permission=Permission[item.permission],
        cooldown=CooldownPolicy(item.per_user_seconds, item.global_seconds))


def render_response(command: CustomCommand, arguments: str, sender: str, random_user: str,
                    *, template: str | None = None, values: dict[str, str] | None = None) -> str:
    """Expand a validated template; ``values`` adds channel and stream data."""
    parts = arguments.split()
    known = {"sender": sender, "target": (parts[0].lstrip("@") or sender) if parts else sender,
             "args": arguments, "random_user": random_user, **(values or {})}
    known.update({f"arg{i}": parts[i - 1] if i <= len(parts) else "" for i in range(1, MAX_POSITIONAL_ARGUMENTS + 1)})
    template = template if template is not None else random.choice(command.responses)
    expanded = []
    for literal, name, spec, _ in Formatter().parse(template):
        expanded.append(literal)
        if name == "random":
            expanded.append(str(random.randint(*_random_range(spec))))
        elif name == "pick":
            expanded.append(random.choice(_pick_options(spec)))
        elif name == "time":
            expanded.append(datetime.now().strftime("%H:%M"))
        elif name is not None:
            expanded.append(known.get(name, ""))
    return "".join(expanded).encode("utf-8")[:MAX_RESPONSE_LENGTH].decode("utf-8", errors="ignore").strip()


class CustomCommandStore:
    """Keep immutable command snapshots behind one lock; publish after atomic save."""

    def __init__(self, config: ConfigFile, built_in_names: set[str], *, namespace_lock=None,
                 creation_order: CommandCreationOrder | None = None) -> None:
        self._section = config.section("custom_commands")
        self._config = config
        # The channel set the commands in memory came from; a channel file follows switches.
        self._loaded_key = getattr(config, "key", None)
        self._built_in_names = built_in_names | {"optout"}
        self._builtin_names_provider: Callable[[], set[str]] | None = None
        self._lock = namespace_lock if namespace_lock is not None else RLock()
        self._commands: dict[str, CustomCommand] = {}
        self._lookup: dict[str, str] = {}
        # Shipped default commands already added once; deleting one must not bring it back.
        self.installed_defaults: tuple[str, ...] = ()
        self._creation_order = creation_order or CommandCreationOrder()
        self._load()

    def reload(self) -> None:
        """Read the section again, for example after a channel switch."""
        with self._lock:
            self.installed_defaults = ()
            self._publish({})
            self._load()

    def list(self) -> tuple[CustomCommand, ...]:
        with self._lock:
            return tuple(sorted(self._commands.values(), key=lambda command: command.name))

    def get_by_name(self, name: str) -> CustomCommand | None:
        with self._lock:
            return self._commands.get(self._lookup.get(normalize_command_name(name), ""))

    def save(self, raw: object, *, migration_id: str | None = None, install: str | None = None) -> CustomCommand:
        if not isinstance(raw, dict):
            raise UserError("custom_commands.custom_command_must_be_an_object")
        with self._lock:
            requested_id = raw.get("id")
            if requested_id is not None and requested_id not in self._commands:
                raise UserError("custom_commands.unknown_custom_command_id")
            if requested_id is not None:
                current = self._commands[requested_id]
                # An edit keeps the live counter unless it sends a new value.
                raw = {"stream_availability": current.stream_availability, "send_as": current.send_as,
                       "count": current.count, **raw}
            command = parse_custom_command({**raw, "creation_order": 0}, command_id=requested_id or migration_id or str(uuid4()))
            order = self._commands[requested_id].creation_order if requested_id is not None else self._creation_order.next()
            command = replace(command, creation_order=order)
            updated = dict(self._commands)
            updated[command.id] = command
            self._validate_collisions(updated)
            installed = self.installed_defaults if install is None else (*self.installed_defaults, install)
            self._write(updated, installed)
            self._publish(updated)
            self.installed_defaults = installed
            return command

    def change_count(self, identifier: str, adjustment: str | None = None) -> int | None:
        """Add one, or apply a COUNT_ADJUSTMENT; return the saved value (None if deleted)."""
        with self._lock:
            current = self._commands.get(identifier)
            if current is None:
                return None
            if adjustment is None:
                value = current.count + 1
            elif adjustment[0] == "=":
                value = int(adjustment[1:])
            else:
                value = current.count + int(adjustment)
            updated = {**self._commands, identifier: replace(current, count=min(max(value, 0), MAX_COUNT))}
            self._write(updated)
            self._publish(updated)
            return updated[identifier].count

    def mark_installed(self, name: str) -> None:
        with self._lock:
            installed = (*self.installed_defaults, name)
            self._write(self._commands, installed)
            self.installed_defaults = installed

    def delete(self, identifier: str) -> None:
        with self._lock:
            if identifier not in self._commands:
                raise UserError("custom_commands.unknown_custom_command_id")
            updated = dict(self._commands)
            del updated[identifier]
            self._write(updated)
            self._publish(updated)

    def _validate_collisions(self, commands: dict[str, CustomCommand]) -> None:
        used = set(self._built_in_names) if self._builtin_names_provider is None else self._builtin_names_provider()
        for command in commands.values():
            for name in (command.name, *command.aliases):
                if name in used:
                    raise UserError("custom_commands.command_name_alias_already_exists", name=str(name))
                used.add(name)

    def bind_builtin_names(self, provider: Callable[[], set[str]]) -> None:
        with self._lock:
            self._builtin_names_provider = provider

    def _publish(self, commands: dict[str, CustomCommand]) -> None:
        self._creation_order.observe(max((command.creation_order for command in commands.values()), default=0))
        self._commands = commands
        self._lookup = {name: command.id for command in commands.values() for name in (command.name, *command.aliases)}

    def _load(self) -> None:
        self._loaded_key = getattr(self._config, "key", None)
        try:
            payload = self._section.load()
        except FileNotFoundError:
            return
        except (OSError, UnicodeError, ValueError) as error:
            logger.warning("Could not load custom commands: %s", type(error).__name__)
            return
        if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != SCHEMA_VERSION or not isinstance(payload.get("commands"), list):
            logger.warning("Ignoring unsupported or malformed custom command data")
            return
        commands: dict[str, CustomCommand] = {}
        used = set(self._built_in_names)
        for raw in payload["commands"]:
            try:
                command = parse_custom_command(raw)
                if command.id in commands or any(name in used for name in (command.name, *command.aliases)):
                    raise UserError("custom_commands.duplicate_command_id_name_or_alias")
            except ValueError as error:
                logger.warning("Ignoring invalid custom command: %s", error)
                continue
            commands[command.id] = command
            used.update((command.name, *command.aliases))
        installed = payload.get("installed_defaults", [])
        if isinstance(installed, list):
            self.installed_defaults = tuple(name for name in installed if isinstance(name, str))
        self._publish(commands)

    def _write(self, commands: dict[str, CustomCommand], installed: tuple[str, ...] | None = None) -> None:
        installed = self.installed_defaults if installed is None else installed
        with self._config.lock:
            # A save that raced a channel switch (a counter in a worker thread) must not
            # write the previous channel's commands into the newly loaded channel's file.
            if getattr(self._config, "key", None) != self._loaded_key:
                raise ValueError("custom commands belong to another channel set")
            self._section.save(self.payload(commands.values(), installed),
                               recovered=self.payload(self._commands.values(), self.installed_defaults),
                               version=SCHEMA_VERSION)

    @staticmethod
    def payload(commands, installed: tuple[str, ...]) -> dict[str, object]:
        return {"version": SCHEMA_VERSION, "commands": [command.to_json() for command in commands],
                **({"installed_defaults": list(installed)} if installed else {})}
