"""Bounded portable configuration, coordinated with the existing profile stores.

Only generated, validated configuration is written. ZIP member names never become
filesystem paths. All calls run synchronously on the owning core loop, under the
stores' existing locks, so bot events cannot observe a partial publication.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import os
import re
import secrets
import stat
import tempfile
import time
import zipfile
import zlib
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from typing import Annotated

from pydantic import Field

from app.errors import UserError, UserOSError
from app.ai_user_blocks import BlockedAIUser, normalize_ai_username, verified_user_id
from app.app_settings import APP_SETTINGS_VERSION, LEGACY_AI_MODEL_FIELDS, AIModelPair
from app.announcements import AnnouncementStore, parse_announcements
from app.config_file import encode as encode_config
from app.command_settings import CommandSettings, CommandSettingsOverride, merge_commands_into_help, validate_raid
from app.config.ai_language import validate_response_language
from app.config.ai_models import validate_ai_provider, validate_provider_models
from app.config.ai_setup import parse_ai_setup
from app.auto_replies import AUTO_REPLY_VERSIONS, AutoReplySettings
from app.channel_sets import (
    AUTO_REPLIES, LIMITS, ChannelConfigFile, channel_key, channel_set_keys, parse_limits, read_auto_replies, read_limits,
)
from app.settings_models import parse
from app.command_restrictions import MAX_RULES, parse_restriction, utcnow
from app.config.commands import YIELDING_BUILTINS
from app.config.personalities import AI_PERSONALITY_PROMPTS
from app.custom_commands import CustomCommandStore, parse_custom_command
from app.filter_settings import apply_filter_settings, validate_filter_input
from app.fate_command import DEFAULT_FATES, FATE_ID, FATE_DEFAULTS, fate_custom_command
from app.legacy_tg import LegacyMessage, tg_custom_command
from app.message_triggers import MessageTriggerStore, _TRIGGER_FIELDS, parse_message_trigger
from app.personality_settings import (
    validate_personality_name, validate_personality_prompt, validate_profile_instructions,
)
from app.runtime_paths import FILTER_NAMES
from app.runtime_state import RuntimeState
from app.services.filter_loader import load_filters_from_directory
from app.services.filter_manager import FilterManager
from app.settings_models import field_value
from app.settings_recovery import preserve_settings_recovery
from app.version import VERSION


FORMAT_VERSION = 1
MAX_ARCHIVE = 1024 * 1024
MAX_CONFIGURATION = 768 * 1024
MAX_LOCAL_FILE = 8 * 1024 * 1024
MAX_TRANSFER_BODY = 4 * ((MAX_ARCHIVE + 2) // 3) + 1024
SECTIONS = ("commands", "custom_commands", "personalities", "ai", "filters", "blocked_users", "triggers", "announcements")
# Archives up to 1.7.1 also carry built-in !fate settings and answers (and the older !tg message).
LEGACY_SECTIONS = ("responses",)
# Added later; an archive without one keeps the destination's value.
OPTIONAL_SECTIONS = ("cooldown_priority", "reply_interval", "restrictions", AUTO_REPLIES)
# What the panel offers to export or import, and the archive sections each one covers.
# An archive holds any of them; a missing or unselected one keeps the destination's.
GROUPS = {
    "commands": ("commands", "custom_commands", "responses"),
    "triggers": ("triggers",),
    "announcements": ("announcements",),
    "filters": ("filters",),
    "restrictions": ("restrictions", "blocked_users"),
    "limits": ("cooldown_priority", "reply_interval"),
    AUTO_REPLIES: (AUTO_REPLIES,),
    "personalities": ("personalities",),
    "ai": ("ai",),
}
CHANNEL_GROUPS = ("commands", "triggers", "announcements", "filters", "restrictions", "limits", AUTO_REPLIES)
# Stable codes; the panel owns the text in each language (frontend i18n/settings.ts, transfer).
EFFECTS = ["apply_now", "in_flight"]
PRESERVED = ["twitch", "credentials", "history", "local_settings"]


def _groups(value):
    """The selected groups; ``None`` means all of them."""
    if value is None:
        return tuple(GROUPS)
    if (not isinstance(value, list) or not value or len(value) > len(GROUPS)
            or any(not isinstance(item, str) or item not in GROUPS for item in value) or len(set(value)) != len(value)):
        raise UserError("configuration_transfer.select_sections_to_transfer")
    return tuple(name for name in GROUPS if name in value)


def _present_groups(payload):
    return tuple(name for name, sections in GROUPS.items() if any(section in payload for section in sections))


def _fact(code, **params):
    """A labelled preview detail; plain strings in details are data such as names."""
    return {"code": code, "params": params}


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise UserError("configuration_transfer.duplicate_configuration_key")
        result[key] = value
    return result


def _constant(_value):
    raise UserError("configuration_transfer.non_finite_configuration_value")


def _json(raw):
    value = json.loads(raw, object_pairs_hook=_object, parse_constant=_constant)

    def check(item, depth=0):
        if depth > 16:
            raise UserError("configuration_transfer.configuration_nesting_exceeds_its_limit")
        if isinstance(item, str):
            item.encode("utf-8")  # Reject escaped lone surrogates as invalid text.
        elif isinstance(item, dict):
            for key, entry in item.items():
                check(key, depth + 1)
                check(entry, depth + 1)
        elif isinstance(item, list):
            for entry in item:
                check(entry, depth + 1)

    check(value)
    return value


def _encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True).encode("utf-8")


def _fields(value, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise UserError("configuration_transfer.unexpected_or_missing_configuration_fields")


def _legacy_answers(value, maximum):
    return field_value(Annotated[list[LegacyMessage], Field(strict=True, min_length=1, max_length=maximum)],
                       value, "responses")


def _list(value, maximum):
    if not isinstance(value, list) or len(value) > maximum:
        raise UserError("configuration_transfer.configuration_collection_exceeds_limit")
    return value


def pack_configuration(configuration):
    raw = _encode(configuration)
    if len(raw) > MAX_CONFIGURATION:
        raise UserError("configuration_transfer.configuration_exceeds_portable_transfer_limit_768")
    manifest = {"format": "heetkit-configuration", "format_version": FORMAT_VERSION,
                "application_version": VERSION,
                "files": {"configuration.json": {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}}}
    output = io.BytesIO()
    # Stored output avoids rejecting our own highly repetitive prompts as bombs.
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("manifest.json", _encode(manifest))
        archive.writestr("configuration.json", raw)
    return base64.b64encode(output.getvalue()).decode("ascii")


def unpack_configuration(encoded):
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_ARCHIVE + 2) // 3):
        raise UserError("configuration_transfer.select_configuration_zip_most_1_mib")
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_ARCHIVE:
            raise ValueError
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) != 2 or {item.filename for item in members} != {"manifest.json", "configuration.json"}:
                raise ValueError
            if archive.comment:
                raise ValueError
            contents = {}
            for item in members:
                kind = stat.S_IFMT(item.external_attr >> 16)
                limit = 4096 if item.filename == "manifest.json" else MAX_CONFIGURATION
                if (item.orig_filename != item.filename or kind not in (0, stat.S_IFREG)
                        or item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or item.extra or not 0 < item.file_size <= limit
                        or item.file_size > max(1, item.compress_size) * 100):
                    raise ValueError
                with archive.open(item) as source:
                    data = source.read(limit + 1)
                if len(data) != item.file_size:
                    raise ValueError
                contents[item.filename] = data
        manifest = _json(contents["manifest.json"])
        _fields(manifest, ("format", "format_version", "application_version", "files"))
        if (manifest["format"] != "heetkit-configuration" or type(manifest["format_version"]) is not int
                or manifest["format_version"] != FORMAT_VERSION
                or not isinstance(manifest["application_version"], str)
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[A-Za-z0-9.+-]*)", manifest["application_version"])):
            raise ValueError
        _fields(manifest["files"], ("configuration.json",))
        record = manifest["files"]["configuration.json"]
        _fields(record, ("size", "sha256"))
        data = contents["configuration.json"]
        if (type(record["size"]) is not int or record["size"] != len(data)
                or record["sha256"] != hashlib.sha256(data).hexdigest()):
            raise ValueError
        return _json(data), manifest, hashlib.sha256(raw).hexdigest()
    except (ValueError, TypeError, UnicodeError, RecursionError, binascii.Error, zipfile.BadZipFile,
            NotImplementedError, RuntimeError, EOFError, OSError, zlib.error) as error:
        raise UserError("configuration_transfer.invalid_unsupported_unsafe_configuration_zip") from error


class ConfigurationTransfer:
    def __init__(self, application, app_settings):
        self.app = application
        self.settings = app_settings
        self.state = application.services.runtime_state
        self.custom = application.custom_commands
        self.blocks = application.services.ai_user_blocks
        self.restrictions = application.services.command_restrictions
        self.triggers = application.dispatcher._message_triggers
        self.announcements = application.announcements
        self.config_file = app_settings._section.file
        # Commands, reactions, announcements and filters of the active channel set.
        self.channel_file = application.channel_config
        self.config = self.config_file.path.parent
        self.pending = {}

    @contextmanager
    def locked(self):
        with ExitStack() as stack:
            for lock in (self.state.command_namespace_lock, self.settings._lock,
                         self.restrictions._lock, self.blocks._lock, self.triggers._lock, self.announcements._lock,
                         self.config_file.lock, self.channel_file.lock):
                stack.enter_context(lock)
            yield

    def snapshot(self, channel=None):
        if channel in (None, self.channel_file.key):
            config = self.channel_file
            state, custom = self.state, self.custom
            triggers, announcements = self.triggers, self.announcements
            filters, limits = self.app.services.filter_manager, self.app.limits
            auto_replies = self.app.dispatcher.auto_replies.settings
        else:
            # Loading a channel into the running bot also migrates and installs defaults.
            config = ChannelConfigFile(self.channel_file.root, channel, self.channel_file.connected)
            state = RuntimeState(channel_config=config)
            custom = CustomCommandStore(config, self.custom._built_in_names)
            state.bind_custom_commands(custom)
            state.configure_commands(self.app.registry.definitions())
            triggers, announcements = MessageTriggerStore(config), AnnouncementStore(config)
            filters = FilterManager()
            if config.filters.is_dir():
                load_filters_from_directory(filters, config.filters)
            limits = read_limits(config, self.app.profile_limits)
            auto_replies = read_auto_replies(config)
        words, phrases, patterns = filters.snapshot()
        customs = [item.to_json(include_order=False) for item in custom.list()]
        return {
            "commands": {name: {**{key: item for key, item in asdict(value).items()
                                   if key not in {"burst_interval_ms", "burst_max_count"}
                                   and (key not in {"send_as", "entry_limit", "chat_template", "raid"} or item is not None)},
                                   "permission": value.permission.name, "aliases": list(value.aliases)}
                         for name in state.runtime_toggleable_commands
                         for value in (state.get_command_settings(name),)},
            "custom_commands": customs,
            "personalities": asdict(self.state.get_personality_settings_snapshot()[0]),
            "ai": {"memory_enabled": self.state.ai_memory_enabled,
                   "provider": self.app.settings.ai_provider,
                   "selected_model": self.app.settings.gemini_model,
                   "fallback_model": self.app.settings.gemini_fallback_model,
                   "deepseek_selected_model": self.app.settings.deepseek_model,
                   "deepseek_fallback_model": self.app.settings.deepseek_fallback_model,
                   "openai_selected_model": self.app.settings.openai_model,
                   "openai_fallback_model": self.app.settings.openai_fallback_model,
                   "setup": asdict(self.app.settings.ai_setup) if self.app.settings.ai_setup is not None else None,
                   "response_language": asdict(self.app.settings.ai_response_language)},
            "filters": {"words": list(words), "phrases": list(phrases), "patterns": [item.pattern for item in patterns]},
            "blocked_users": [asdict(item) for item in self.blocks.list()],
            "triggers": [item.to_json(include_order=False) for item in triggers.list()],
            "announcements": [item.to_json() for item in announcements.list()],
            "cooldown_priority": asdict(limits.cooldown_priority),
            "reply_interval": limits.reply_interval_seconds,
            AUTO_REPLIES: auto_replies.model_dump(),
            # Private notes never leave the profile.
            "restrictions": [{**asdict(rule), "channel_id": None, "command_ids": list(rule.command_ids), "note": ""}
                             for rule in self.channel_restrictions(config.key)],
        }

    def channel_restrictions(self, key):
        """Active rules of the selected channel, rules for all channels and not yet assigned rules."""
        channel, now = verified_user_id(key), utcnow()
        return tuple(rule for rule in self.restrictions.list() if rule.active(now) and (
            rule.scope == "global_ai" or rule.channel_id is None or channel is not None and rule.channel_id == channel))

    def validate(self, payload):
        from app.management import ApplicationManagement

        if not isinstance(payload, dict) or not payload or set(payload) - {*SECTIONS, *LEGACY_SECTIONS, *OPTIONAL_SECTIONS}:
            raise UserError("configuration_transfer.unexpected_or_missing_configuration_fields")
        for name in _present_groups(payload):
            # A group travels whole; only sections added later may be missing.
            _fields({key: None for key in GROUPS[name] if key in payload},
                    [key for key in GROUPS[name] if key in payload or key in SECTIONS])
        incoming = set(payload)
        # A missing section keeps the destination's.
        payload = {**{key: value for key, value in self.snapshot().items() if key in SECTIONS}, **payload}
        command_names = set(self.state.runtime_toggleable_commands)
        incoming_names = payload["commands"].keys() if isinstance(payload["commands"], dict) else set()
        has_legacy_fate = "fate" in incoming_names and "responses" in payload
        optional_commands = ({"top", "rank", *YIELDING_BUILTINS} & command_names) - incoming_names
        has_old_commands = "commands" in incoming_names and "commands" not in command_names
        has_legacy_tg = "tg" in incoming_names
        _fields(payload["commands"], (command_names - optional_commands)
                | ({"commands"} if has_old_commands else set()) | ({"tg"} if has_legacy_tg else set())
                | ({"fate"} if has_legacy_fate else set()))
        commands = {}
        for name, value in payload["commands"].items():
            optional_fields = {"stream_availability", "primary_name", "send_as", "entry_limit", "chat_template",
                               "raid", "burst_interval_ms", "burst_max_count"}
            fields = set(CommandSettings.__dataclass_fields__) - optional_fields
            if isinstance(value, dict):
                fields |= optional_fields & value.keys()
            _fields(value, fields)
            _fields(value["cooldown"], ("per_user_seconds", "global_seconds"))
            cooldown = value["cooldown"]
            # Same finite/nonnegative and administrative bounds as management edits.
            _, policy, permission = ApplicationManagement._parse_command_settings(
                value["enabled"], cooldown["per_user_seconds"], cooldown["global_seconds"], value["permission"])
            current = (CommandSettings(True, policy, permission, primary_name="tg") if name == "tg" else
                       FATE_DEFAULTS if name == "fate" else
                       self.state.get_command_settings("help" if has_old_commands and name == "commands" else name))
            commands[name] = CommandSettings(**{"primary_name": name,
                                                 "stream_availability": current.stream_availability,
                                                 "entry_limit": current.entry_limit, "chat_template": current.chat_template,
                                                 **value, "raid": validate_raid(value["raid"]) if "raid" in value else current.raid,
                                                 "cooldown": policy, "permission": permission,
                                                 "aliases": tuple(_list(value["aliases"], 10))})
        incoming_custom_names = {name for raw in payload["custom_commands"] if isinstance(raw, dict)
                                 for name in (raw.get("name"), *(raw.get("aliases") or ()))} \
            if isinstance(payload["custom_commands"], list) else set()
        for name in optional_commands:
            commands[name] = self.state.get_command_settings(name)
            if name in YIELDING_BUILTINS and name in incoming_custom_names:
                # An older export's custom command keeps a name that is now a built-in.
                commands[name] = replace(commands[name], enabled=False, removed=True)
        customs = {}
        existing_commands = {item.id: item for item in self.custom.list()}
        for raw in _list(payload["custom_commands"], 1000):
            if not isinstance(raw, dict) or set(raw) - {"id", "name", "enabled", "responses", "permission",
                    "per_user_seconds", "global_seconds", "aliases", "response_mode", "burst_count",
                    "burst_allow_override", "burst_interval_ms", "burst_max_count", "stream_availability", "send_as",
                    "count"}:
                raise UserError("configuration_transfer.unknown_custom_command_fields")
            if "stream_availability" not in raw:
                # Desktop/older exports carry no Server policy. Preserve the
                # matching destination command, also when its local UUID differs.
                existing = next((item for item in self.custom.list() if item.id == raw.get("id")), None)
                if existing is None and isinstance(raw.get("name"), str):
                    existing = next((item for item in self.custom.list() if item.name == raw["name"]), None)
                if existing is not None:
                    raw = {**raw, "stream_availability": existing.stream_availability}
            command = parse_custom_command(raw)
            if command.id in existing_commands:
                command = replace(command, creation_order=existing_commands[command.id].creation_order)
            if command.id in customs:
                raise UserError("configuration_transfer.duplicate_custom_command")
            customs[command.id] = command
        if "responses" in payload:
            _fields(payload["responses"], ("fate", "tg") if has_legacy_tg else ("fate",))
        if has_legacy_tg:
            message, = _legacy_answers(payload["responses"]["tg"], 1)
            command = parse_custom_command(tg_custom_command(commands.pop("tg"), message))
            if command.id in customs:
                raise UserError("configuration_transfer.duplicate_custom_command")
            customs[command.id] = command
        if has_legacy_fate:
            fates = _legacy_answers(payload["responses"]["fate"], 1000)
            settings = commands.pop("fate")
            if FATE_ID not in customs and not (settings.removed and tuple(fates) == DEFAULT_FATES):
                used = {name for item in customs.values() for name in (item.name, *item.aliases)}
                command = parse_custom_command({**fate_custom_command(settings, fates, used), "id": FATE_ID})
                customs[command.id] = command
        # Validate the complete replacement namespace, rather than conflicting
        # with destination commands that this import will itself replace.
        candidate = RuntimeState()
        candidate.configure_commands(self.app.registry.definitions())
        old_commands = commands.pop("commands") if has_old_commands else None
        candidate._command_settings = commands
        candidate._persisted_command_overrides = {name: CommandSettingsOverride(enabled=False, removed=True)
                                                  for name, value in commands.items() if value.removed}
        candidate._custom_commands = SimpleNamespace(list=lambda: tuple(customs.values()))
        if old_commands is not None:
            commands["help"] = merge_commands_into_help(commands["help"], old_commands, candidate._used_command_names("help"))
        for name, value in commands.items():
            if candidate._validated_command_settings(name, value) != value:
                raise UserError("configuration_transfer.removed_commands_disabled")
        used = candidate.reserved_command_names()
        for command in customs.values():
            for name in (command.name, *command.aliases):
                if name in used:
                    raise UserError("configuration_transfer.duplicate_command_name_alias")
                used.add(name)
        personality = payload["personalities"]
        _fields(personality, ("active_personality", "overrides", "profile_instructions"))
        prompts = personality["overrides"]
        if (not isinstance(prompts, dict) or not 1 <= len(prompts) <= 200
                or not AI_PERSONALITY_PROMPTS.keys() <= prompts.keys()):
            raise UserError("configuration_transfer.invalid_personality_collection")
        names = set()
        for name, prompt in prompts.items():
            if validate_personality_name(name) != name or name.casefold() in names:
                raise UserError("configuration_transfer.invalid_duplicate_personality_name")
            names.add(name.casefold())
            validate_personality_prompt(prompt)
        if not isinstance(personality["active_personality"], str) or personality["active_personality"] not in prompts:
            raise UserError("configuration_transfer.unknown_active_personality")
        validate_profile_instructions(personality["profile_instructions"])
        ai = payload["ai"]
        _fields(ai, {"memory_enabled", "selected_model", "fallback_model", "response_language", "provider",
                     "deepseek_selected_model", "deepseek_fallback_model", "openai_selected_model",
                     "openai_fallback_model", "setup"})
        setup = parse_ai_setup(ai["setup"], require_consent=False) if ai["setup"] is not None else None
        if "ai" in incoming and setup and setup.fallback and setup.fallback.provider != setup.primary.provider:
            # Portable consent never grants a new destination permission to route.
            setup = replace(setup, cross_provider_acknowledged=False)
        if type(ai["memory_enabled"]) is not bool:
            raise UserError("configuration_transfer.invalid_ai_memory_setting")
        selected_model, fallback_model = validate_provider_models("gemini", ai["selected_model"], ai["fallback_model"])
        deepseek_selected, deepseek_fallback = validate_provider_models("deepseek", ai["deepseek_selected_model"], ai["deepseek_fallback_model"])
        openai_selected, openai_fallback = validate_provider_models("openai", ai["openai_selected_model"], ai["openai_fallback_model"])
        ai = {**ai, "provider": validate_ai_provider(ai["provider"]), "selected_model": selected_model,
              "fallback_model": fallback_model, "deepseek_selected_model": deepseek_selected,
              "deepseek_fallback_model": deepseek_fallback, "openai_selected_model": openai_selected,
              "openai_fallback_model": openai_fallback}
        if setup and setup.primary.provider != ai["provider"]:
            raise UserError("configuration_transfer.ai_provider_primary_selection_disagree")
        _fields(ai["response_language"], ("mode", "allowed_languages", "fallback_language"))
        language = validate_response_language(**ai["response_language"])
        filters = validate_filter_input(payload["filters"])
        users, names, ids = [], set(), set()
        for raw in _list(payload["blocked_users"], 5000):
            _fields(raw, ("username", "twitch_user_id"))
            name = normalize_ai_username(raw["username"])
            identifier = raw["twitch_user_id"]
            if name in names or (identifier is not None and (verified_user_id(identifier) is None or identifier in ids)):
                raise UserError("configuration_transfer.invalid_duplicate_ai_user_block")
            users.append(BlockedAIUser(name, identifier))
            names.add(name)
            ids.add(identifier)
        triggers, used = [], set()
        trigger_order = {item.id: item.creation_order for item in self.triggers.list()}
        for raw in _list(payload["triggers"], 100):
            _fields(raw, _TRIGGER_FIELDS - {"creation_order"})
            trigger = parse_message_trigger(raw)
            if trigger.id in used:
                raise UserError("configuration_transfer.duplicate_trigger_id")
            triggers.append(replace(trigger, creation_order=trigger_order.get(trigger.id, 0)))
            used.add(trigger.id)
        # Channel rules travel without their channel; import gives them the loaded one.
        rules = [replace(parse_restriction({**raw, "channel_id": None if raw.get("scope") == "global_ai" else "1"}),
                         channel_id=None) if isinstance(raw, dict) else parse_restriction(raw)
                 for raw in _list(payload.get("restrictions", []), MAX_RULES)]
        if len({rule.id for rule in rules}) != len(rules):
            raise UserError("configuration_transfer.duplicate_restriction")
        limits = parse_limits(payload.get("reply_interval", self.app.limits.reply_interval_seconds),
                              payload["cooldown_priority"] if "cooldown_priority" in payload
                              else asdict(self.app.limits.cooldown_priority))
        return SimpleNamespace(commands=commands, customs=customs,
                               personality=personality, ai=ai, setup=setup, language=language, filters=filters,
                               users=tuple(users), triggers=tuple(triggers),
                               announcements=parse_announcements(payload["announcements"]),
                               limits=limits,
                               auto_replies=parse(AutoReplySettings, payload[AUTO_REPLIES]) if AUTO_REPLIES in payload else None,
                               restrictions=tuple(rules) if "restrictions" in payload else None)

    def paths(self):
        return [self.config_file.path, self.channel_file.path, self.blocks._path,
                *(self.channel_file.filters / name for name in FILTER_NAMES), self.restrictions._path]

    def originals(self):
        originals = {}
        for path in self.paths():
            if path is None or not path.is_relative_to(self.config):
                raise UserError("configuration_transfer.configuration_stores_do_not_share_this_profile")
            # Refuse local links/reparse points too; backup and replacement must
            # remain inside the profile even when its contents were edited manually.
            for part in (path, *path.parents):
                if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
                    raise UserError("configuration_transfer.linked_configuration_paths_are_not_supported")
            try:
                with path.open("rb") as source:
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        raise UserError("configuration_transfer.configuration_must_use_regular_files")
                    data = source.read(MAX_LOCAL_FILE + 1)
                if len(data) > MAX_LOCAL_FILE:
                    raise UserError("configuration_transfer.existing_configuration_exceeds_backup_limit")
            except FileNotFoundError:
                data = None
            originals[path] = data
        return originals

    def fingerprint(self, originals):
        digest = hashlib.sha256(_encode(self.snapshot()))
        for path, data in originals.items():
            digest.update(str(path.relative_to(self.config)).encode())
            digest.update(b"missing" if data is None else hashlib.sha256(data).digest())
        return digest.hexdigest()

    def export(self, channel=None, groups=None):
        """The selected groups; channel groups come from ``channel`` (default: the loaded set)."""
        groups = _groups(groups)
        if channel is not None and (not isinstance(channel, str) or channel_key(channel) != channel
                                    or channel not in channel_set_keys(self.channel_file.root)):
            raise UserError("management.unknown_command_set")
        with self.locked():
            payload = {key: value for key, value in self.snapshot(channel).items()
                       if any(key in GROUPS[name] for name in groups)}
            if "commands" in groups and self.state.server_runtime:
                for raw in payload["custom_commands"]:
                    raw.setdefault("stream_availability", "anytime")
            elif "commands" in groups:
                for raw in (*payload["commands"].values(), *payload["custom_commands"]):
                    raw.pop("stream_availability", None)
            # Normalize tuples through JSON before using the strict wire validators.
            self.validate(_json(_encode(payload)))
            return {"ok": True, "filename": f"HeetKit-configuration-{VERSION}.zip",
                    "archive_base64": pack_configuration(payload)}

    def preview(self, encoded):
        payload, manifest, digest = unpack_configuration(encoded)
        with self.locked():
            parsed = self.validate(payload)
            if "commands" in payload and "commands" not in parsed.commands:
                payload["commands"].pop("commands", None)
            fingerprint = self.fingerprint(self.originals())
            current = self.snapshot()
            now = time.monotonic()
            self.pending = {key: value for key, value in self.pending.items() if value[0] > now}
            if len(self.pending) >= 8:
                del self.pending[next(iter(self.pending))]
            token = secrets.token_urlsafe(32)
            self.pending[token] = (now + 600, digest, fingerprint)
        sections = []
        for group in _present_groups(payload):
            names = [name for name in GROUPS[group] if name in payload and name != "responses"]
            sections.append({"name": group, "channel": group in CHANNEL_GROUPS,
                             "incoming_count": sum(self.count(name, payload[name]) for name in names),
                             "current_count": sum(self.count(name, current[name]) for name in names),
                             "details": [item for name in names for item in self.details(name, payload[name])]})
        return {"ok": True, "preview_token": token, "format_version": FORMAT_VERSION,
                "application_version": manifest["application_version"], "channel": self.channel_file.key,
                "sections": sections, "effects": EFFECTS, "preserved": PRESERVED}

    @staticmethod
    def count(name, value):
        if name == "personalities":
            return len(value["overrides"])
        if name == "filters":
            return sum(map(len, value.values()))
        if name == "cooldown_priority":
            return sum(1 for role in value.values() if isinstance(role, dict) and role.get("enabled"))
        if name == AUTO_REPLIES:
            return len(ConfigurationTransfer.details(name, value))
        if name == "reply_interval":
            return 1
        return len(value)

    @staticmethod
    def details(name, value):
        if name == AUTO_REPLIES:
            return [_fact("auto_" + key) for key in ("replies", "mentions", "keywords_enabled", "random_enabled")
                    if value.get(key)]
        if name == "commands":
            return ["!" + key for key in value]
        if name == "custom_commands":
            return ["!" + item["name"] for item in value]
        if name == "announcements":
            return [item["name"] for item in value]
        if name == "personalities":
            return [_fact("selected_personality", name=value["active_personality"]), *value["overrides"],
                    _fact("profile_instructions")]
        if name == "ai":
            setup = value.get("setup")
            if setup:
                def selection(code, item):
                    return _fact(code, provider=item["provider"], model=item["model"], thinking=item["thinking"],
                                 search="on" if item["search"] else "off")
                fallback = setup.get("fallback")
                routing = [_fact("fallback_unacknowledged")] if fallback and fallback["provider"] != setup["primary"]["provider"] else []
                return routing + [_fact("memory_on" if value["memory_enabled"] else "memory_off"),
                    selection("primary", setup["primary"]),
                    selection("fallback", fallback) if fallback else _fact("fallback_off"),
                    _fact("limits", question=setup.get("max_question_length", 300), answer=setup.get("max_answer_length", 220)),
                    _fact("shared_default" if setup.get("shared_instructions") is None else "shared_custom"),
                    _fact("response_language", mode=value["response_language"]["mode"])]
            prefix = value["provider"] + "_" if value.get("provider", "gemini") != "gemini" else ""
            return [_fact("memory_on" if value["memory_enabled"] else "memory_off"),
                    _fact("provider", provider=value.get("provider", "gemini")),
                    _fact("model", model=value[prefix + "selected_model"]),
                    _fact("fallback_model", model=value[prefix + "fallback_model"]),
                    _fact("response_language", mode=value["response_language"]["mode"])]
        if name == "filters":
            return [_fact("count", name=key, count=len(entries)) for key, entries in value.items()]
        if name == "cooldown_priority":
            return [_fact("role_cooldown", role=role, seconds=item["cooldown_seconds"])
                    for role, item in value.items() if item["enabled"]]
        if name == "reply_interval":
            return [_fact("reply_interval", seconds=value)]
        return [item["username" if name in ("blocked_users", "restrictions") else "id"] for item in value]

    def apply(self, encoded, token, confirmed, groups=None):
        if confirmed is not True or not isinstance(token, str):
            raise UserError("configuration_transfer.preview_explicitly_confirm_configuration_import_first")
        groups = _groups(groups)
        payload, _, digest = unpack_configuration(encoded)
        if isinstance(payload, dict):
            # Unselected groups keep the destination's settings.
            payload = {key: value for key, value in payload.items() if any(key in GROUPS[name] for name in groups)}
            if not payload:
                raise UserError("configuration_transfer.select_sections_to_transfer")
        with self.locked():
            plan = self.pending.pop(token, None)
            originals = self.originals()
            if (plan is None or plan[0] <= time.monotonic() or plan[1] != digest
                    or plan[2] != self.fingerprint(originals)):
                raise UserError("configuration_transfer.preview_expired_configuration_changed_preview_zip")
            parsed = self.validate(payload)
            selected = _present_groups(payload)
            self.commit(parsed, originals, selected)
            if "announcements" in selected:
                self.app.announcement_scheduler.reset()
        return {"ok": True, "effects": EFFECTS}

    def commit(self, parsed, originals, groups):
        state = self.state
        overrides = {name: CommandSettingsOverride.from_settings(value, state.get_command_default_settings(name))
                     for name, value in parsed.commands.items()}
        overrides = {name: value for name, value in overrides.items() if not value.is_empty}
        old_app = self.settings.snapshot()
        # The custom connection is machine-local: the destination keeps its own.
        providers = {**old_app.ai.providers, **{
            provider: AIModelPair(parsed.ai[selected], parsed.ai[fallback])
            for provider, (selected, fallback) in LEGACY_AI_MODEL_FIELDS.items()}}
        new_ai = replace(old_app.ai, memory_enabled=parsed.ai["memory_enabled"], provider=parsed.ai["provider"],
                         providers=providers, response_language=parsed.language, setup=parsed.setup)
        # Existing recovery rules refuse corrupt/future local settings. Exact import
        # backups additionally preserve every affected file, even fully valid ones.
        original = originals[self.config_file.path]
        document = self.config_file.checked(original, {"personalities": None, "app": APP_SETTINGS_VERSION})
        channel_original = originals[self.channel_file.path]
        versions = {"commands": None, "custom_commands": 2, "triggers": 1, "announcements": 1, LIMITS: 1}
        if parsed.auto_replies is not None:
            versions[AUTO_REPLIES] = AUTO_REPLY_VERSIONS
        channel_document = self.channel_file.checked(channel_original, versions)
        app_payload = document.get("app", {"version": APP_SETTINGS_VERSION, **asdict(old_app)})
        legacy = {name for fields in LEGACY_AI_MODEL_FIELDS.values() for name in fields}
        legacy.add("cooldown_bypass_user_id")
        stored_ai = {key: value for key, value in app_payload.get("ai", {}).items() if key not in legacy}
        app_payload = {**app_payload, "ai": {**stored_ai, **asdict(new_ai)}}
        limits = parsed.limits
        # The imported list replaces !fate too, so a deleted !fate is not installed again.
        installed = tuple(dict.fromkeys((*self.custom.installed_defaults, "fate")))
        sections = {"personalities": parsed.personality, "app": app_payload}
        channel_sections = {
            "commands": {name: value.to_json() for name, value in overrides.items() if not value.is_empty},
            "custom_commands": self.custom.payload(parsed.customs.values(), installed),
            "triggers": {"version": 1, "triggers": [item.to_json() for item in parsed.triggers]},
            "announcements": {"version": 1, "announcements": [item.to_json() for item in parsed.announcements]},
            LIMITS: limits.payload(),
        }
        if parsed.auto_replies is not None:
            channel_sections[AUTO_REPLIES] = parsed.auto_replies.payload()
        # Unselected groups keep their stored sections and files byte for byte.
        selected = {section for name in groups for section in GROUPS[name]} | {
            LIMITS for name in groups if name == "limits"} | {"app" for name in groups if name == "ai"}
        sections = {key: value for key, value in sections.items() if key in selected}
        channel_sections = {key: value for key, value in channel_sections.items() if key in selected}
        files = {}
        if sections:
            if original is not None:
                self.config_file.preserve(original)
            files[self.config_file.path] = encode_config({**document, **sections})
        if channel_sections:
            if channel_original is not None:
                self.channel_file.preserve(channel_original)
            files[self.channel_file.path] = encode_config({**channel_document, **channel_sections})
        if "filters" in groups:
            for path, rules in zip(self.paths()[3:6], (parsed.filters[0], parsed.filters[1], [rule.pattern for rule in parsed.filters[2]])):
                files[path] = "".join(f"{rule}\n" for rule in rules).encode("utf-8")
        migrated_rules = self.restrictions._rules
        if "restrictions" in groups:
            preserve_settings_recovery(self.blocks._path, None, version=1)
            files[self.blocks._path] = _encode(self.blocks._payload(()))
            # Legacy AI blocks of older archives merge after the imported rules.
            migrated_rules = self.restrictions.migrated_ai_rules(
                parsed.users, self.app.settings.twitch_channel_user_id,
                self.imported_rules(self.restrictions._rules, parsed.restrictions))
        if migrated_rules != self.restrictions._rules:
            # The store's own encoder: the same validation and size limit as loading.
            files[self.restrictions._path] = self.restrictions.encode(migrated_rules)
        backup_root = self.config / "import-backups"
        if backup_root.is_symlink() or (hasattr(backup_root, "is_junction") and backup_root.is_junction()):
            raise UserError("configuration_transfer.linked_backup_directories_are_not_supported")
        backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = Path(tempfile.mkdtemp(prefix="configuration-", dir=backup_root))
        for index, (path, data) in enumerate(originals.items()):
            if data is not None:
                self.write_new(backup / f"{index}.original", data)
        self.write_new(backup / "manifest.json", _encode({"files": [
            {"path": path.relative_to(self.config).as_posix(), "backup": f"{index}.original" if data is not None else None}
            for index, (path, data) in enumerate(originals.items())]}))
        staged, replaced = {}, []
        # Publication is last. Capture just owned configuration attributes so an
        # unexpected publication failure can also restore active unsaved settings.
        owners = (state, self.custom, self.settings, self.blocks, self.restrictions, self.triggers, self.announcements,
                  self.app.services.filter_manager, self.app.dispatcher.auto_replies)
        snapshots = [(owner, dict(vars(owner))) for owner in owners]
        old_effective = (self.app.settings.gemini_model, self.app.settings.gemini_fallback_model,
                         self.app.settings.ai_response_language, self.app.settings.ai_provider,
                         self.app.settings.deepseek_model, self.app.settings.deepseek_fallback_model,
                         self.app.settings.openai_model, self.app.settings.openai_fallback_model,
                         self.app.settings.ai_setup, self.app.limits)
        try:
            for path, data in files.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                staged[path] = self.stage(path, data)
            for path, temporary in staged.items():
                os.replace(temporary, path)
                replaced.append(path)
            self.publish(parsed, overrides, replace(old_app, ai=new_ai), installed, groups)
            if "limits" in groups:
                self.app.apply_limits(limits)
            if "restrictions" in groups:
                self.blocks._users = ()
                self.restrictions._rules = migrated_rules
            if parsed.auto_replies is not None:
                self.app.dispatcher.auto_replies.configure(parsed.auto_replies)
            if ("commands" in groups or parsed.auto_replies is not None) and not state.ai_enabled:
                self.app.dispatcher.auto_replies.disable()
        except BaseException:
            rollback_failed = False
            for path in reversed(replaced):
                try:
                    if originals[path] is None:
                        path.unlink(missing_ok=True)
                    else:
                        temporary = self.stage(path, originals[path])
                        try:
                            os.replace(temporary, path)
                        finally:
                            temporary.unlink(missing_ok=True)
                except OSError:
                    rollback_failed = True
            for owner, snapshot in snapshots:
                vars(owner).clear()
                vars(owner).update(snapshot)
            (self.app.settings.gemini_model, self.app.settings.gemini_fallback_model,
             self.app.settings.ai_response_language, self.app.settings.ai_provider,
             self.app.settings.deepseek_model, self.app.settings.deepseek_fallback_model,
             self.app.settings.openai_model, self.app.settings.openai_fallback_model,
             self.app.settings.ai_setup, old_limits) = old_effective
            if "limits" in groups:
                self.app.apply_limits(old_limits)
            if rollback_failed:
                raise UserOSError("configuration_transfer.import_rollback_needs_recovery_from_config") from None
            raise
        finally:
            for temporary in staged.values():
                temporary.unlink(missing_ok=True)

    def imported_rules(self, rules, incoming):
        """Replace the loaded channel's rules and the same rules for all channels."""
        if incoming is None:
            return rules
        # Without a channel, channel rules stay unassigned until the first channel connects.
        channel = verified_user_id(self.channel_file.key)
        others = {rule.id for rule in rules if rule.scope == "channel" and rule.channel_id != channel}
        incoming = tuple(replace(rule, channel_id=channel, id=uuid4().hex if rule.id in others else rule.id)
                         if rule.scope == "channel" else rule for rule in incoming)
        notes = {rule.id: rule.note for rule in rules}
        incoming = tuple(replace(rule, note=notes.get(rule.id, "")) for rule in incoming)
        ids = {rule.id for rule in incoming}
        kept = tuple(rule for rule in rules
                     if not (rule.scope == "channel" and rule.channel_id == channel) and rule.id not in ids)
        if len(kept) + len(incoming) > MAX_RULES:
            raise UserError("command_restrictions.most_1000_active_restrictions_supported")
        return (*kept, *incoming)

    @staticmethod
    def write_new(path, data):
        with path.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())

    @staticmethod
    def stage(path, data):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".configuration-", delete=False) as output:
                temporary = Path(output.name)
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            return temporary
        except BaseException:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise

    def publish(self, parsed, overrides, app_settings, installed, groups):
        state = self.state
        if "commands" in groups:
            state._command_settings = parsed.commands
            state._persisted_command_overrides = overrides
            self.custom._publish(parsed.customs)
            self.custom.installed_defaults = installed
        if "personalities" in groups:
            state._personality_prompts = dict(parsed.personality["overrides"])
            state._persisted_personality_overrides = dict(parsed.personality["overrides"])
            state._active_ai_personality = state._persisted_active_ai_personality = parsed.personality["active_personality"]
            state._profile_instructions = state._persisted_profile_instructions = parsed.personality["profile_instructions"]
        if "triggers" in groups:
            self.triggers._triggers = parsed.triggers
        if "announcements" in groups:
            self.announcements._announcements = parsed.announcements
        if "ai" in groups:
            state.set_ai_memory_enabled(parsed.ai["memory_enabled"])
            self.settings._settings = app_settings
            self.app.settings.gemini_model = parsed.ai["selected_model"]
            self.app.settings.gemini_fallback_model = parsed.ai["fallback_model"]
            self.app.settings.ai_provider = parsed.ai["provider"]
            self.app.settings.deepseek_model = parsed.ai["deepseek_selected_model"]
            self.app.settings.deepseek_fallback_model = parsed.ai["deepseek_fallback_model"]
            self.app.settings.openai_model = parsed.ai["openai_selected_model"]
            self.app.settings.openai_fallback_model = parsed.ai["openai_fallback_model"]
            self.app.settings.ai_response_language = parsed.language
            self.app.settings.ai_setup = parsed.setup
        if "filters" in groups:
            apply_filter_settings(self.app.services.filter_manager, parsed.filters)
