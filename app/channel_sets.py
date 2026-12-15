"""Per-channel command sets: built-in command settings, custom commands, reactions,
announcements, auto-replies and filters live in ``config/channels/<channel user ID>/``.

The profile-wide ``config.json`` keeps the app settings and AI personalities.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path

from app.app_settings import ChatSettingsModel
from app.auto_replies import AUTO_REPLY_VERSIONS, AutoReplySettings
from app.config.cooldown_priority import CooldownPriority, parse_cooldown_priority
from app.config_file import CONFIG_NAME, CONFIG_VERSION, ConfigFile, _lock_for, encode, new_backup_dir, write_atomic
from app.settings_models import parse
from app.runtime_paths import DEFAULT_FILTERS, DEFAULT_TRIGGERS, FILTER_NAMES, _copy_if_missing

CHANNELS_DIR = "channels"
# The set used while no channel is configured; the first configured channel adopts it.
UNASSIGNED = "unassigned"
CHANNEL_SECTIONS = ("commands", "custom_commands", "triggers", "announcements", "fun")
# Role cooldowns and the reply interval; a set without them uses the profile values.
LIMITS = "limits"
AUTO_REPLIES = "auto_replies"
BACKUP_NAME = "backup-channels"
# Which set is loaded for which connected channel: {"connected": key, "set": key}.
SELECTION_NAME = "selection.json"

logger = logging.getLogger(__name__)


def channel_key(channel_user_id: object) -> str:
    return channel_user_id if isinstance(channel_user_id, str) and re.fullmatch(r"\d{1,32}", channel_user_id) else UNASSIGNED


@dataclass(frozen=True, slots=True)
class ChannelLimits:
    reply_interval_seconds: int
    cooldown_priority: CooldownPriority

    def payload(self) -> dict[str, object]:
        return {"version": 1, "reply_interval_seconds": self.reply_interval_seconds,
                "cooldown_priority": asdict(self.cooldown_priority)}


def parse_limits(reply_interval_seconds: object, cooldown_priority: object) -> ChannelLimits:
    interval = parse(ChatSettingsModel, {"reply_interval_seconds": reply_interval_seconds}).reply_interval_seconds
    return ChannelLimits(interval, parse_cooldown_priority(cooldown_priority))


def read_limits(config: ConfigFile, default: ChannelLimits) -> ChannelLimits:
    try:
        payload = config.load(LIMITS)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        logger.warning("Could not read the channel limits; using the profile limits")
        return default
    try:
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError
        return parse_limits(payload.get("reply_interval_seconds"), payload.get("cooldown_priority"))
    except ValueError:
        logger.warning("Ignoring invalid channel limits; using the profile limits")
        return default


def save_limits(config: ConfigFile, limits: ChannelLimits, loaded: ChannelLimits) -> None:
    config.section(LIMITS).save(limits.payload(), recovered=loaded.payload(), version=1)


def read_auto_replies(config: ConfigFile) -> AutoReplySettings:
    try:
        payload = config.load(AUTO_REPLIES)
        if (not isinstance(payload, dict) or type(payload.get("version")) is not int
                or payload.pop("version") not in AUTO_REPLY_VERSIONS):
            raise ValueError
        return parse(AutoReplySettings, payload)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        logger.warning("Could not read auto-reply settings; auto-replies disabled")
    return AutoReplySettings()


def save_auto_replies(config: ConfigFile, settings: AutoReplySettings, loaded: AutoReplySettings) -> None:
    config.section(AUTO_REPLIES).save(settings.payload(), recovered=loaded.payload(), version=AUTO_REPLY_VERSIONS)


class ChannelConfigFile(ConfigFile):
    """The active channel's ``config.json``; every section of it follows a switch."""

    def __init__(self, root: Path, key: str, connected: str) -> None:
        # ``key`` is the loaded set; ``connected`` is the channel the bot is set up for.
        self.root, self.key, self.connected = root, key, connected
        # One lock for every channel file: a switch waits for a save in progress.
        self.lock = _lock_for(root)

    @property
    def path(self) -> Path:
        return self.root / self.key / CONFIG_NAME

    @property
    def filters(self) -> Path:
        return self.root / self.key / "filters"


def prepare_channel_set(config_dir: Path, key: str) -> None:
    """Move 1.x profile-wide data into ``key`` once, then make sure ``key`` exists.

    The old ``config.json`` and ``filters/`` are copied to ``backup-channels`` first.
    """
    root = config_dir / CHANNELS_DIR
    target = root / key
    _move_global_data(config_dir, target)
    if not (target / CONFIG_NAME).exists():
        unassigned = root / UNASSIGNED
        if key != UNASSIGNED and (unassigned / CONFIG_NAME).exists():
            unassigned.rename(target)
            logger.info("The first configured channel took over the unassigned command set")
        else:
            target.mkdir(parents=True, exist_ok=True)
            write_atomic(target / CONFIG_NAME, encode({
                "schema_version": CONFIG_VERSION,
                "triggers": json.loads(DEFAULT_TRIGGERS.read_text(encoding="utf-8"))}))
    for filename in FILTER_NAMES:
        _copy_if_missing(DEFAULT_FILTERS / filename, target / "filters" / filename)


def _move_global_data(config_dir: Path, target: Path) -> None:
    profile = ConfigFile(config_dir / CONFIG_NAME)
    legacy_filters = config_dir / "filters"
    try:
        document = profile.read()
    except (OSError, ValueError):
        document = {}  # A missing or unreadable profile keeps its own recovery rules.
    sections = {name: document[name] for name in CHANNEL_SECTIONS if name in document}
    if not sections and not legacy_filters.is_dir():
        return
    if profile.path.exists():
        # Refuse a profile the final save would refuse before copying anything out of it.
        profile.checked(profile.path.read_bytes(), {})
    backup = new_backup_dir(config_dir, BACKUP_NAME)
    if profile.path.exists():
        shutil.copy2(profile.path, backup / CONFIG_NAME)
    if legacy_filters.is_dir():
        shutil.copytree(legacy_filters, backup / "filters")
    target.mkdir(parents=True, exist_ok=True)
    # A retry after an interruption keeps the set that was already written.
    if not (target / CONFIG_NAME).exists():
        write_atomic(target / CONFIG_NAME, encode({"schema_version": CONFIG_VERSION, **sections}))
    if legacy_filters.is_dir() and not (target / "filters").exists():
        # Copy beside the target and rename, so an interrupted copy is never taken as done.
        staging = target / "filters.migrating"
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(legacy_filters, staging)
        staging.rename(target / "filters")
    if sections:
        profile.save({}, recovered={}, drop=CHANNEL_SECTIONS)
    if legacy_filters.is_dir():
        shutil.rmtree(legacy_filters)
    logger.info("Moved commands, reactions, announcements and filters into channel set %s; originals in %s",
                target.name, backup.name)


def channel_set_keys(root: Path) -> list[str]:
    try:
        return sorted(path.name for path in root.iterdir() if (path / CONFIG_NAME).is_file())
    except FileNotFoundError:
        return []


def selected_set(root: Path, connected: str) -> str:
    """The set picked for ``connected``; any other connected channel loads its own set."""
    try:
        selection = json.loads((root / SELECTION_NAME).read_text(encoding="utf-8"))
        chosen = selection["set"] if selection["connected"] == connected else connected
    except (OSError, ValueError, TypeError, KeyError):
        return connected
    return chosen if isinstance(chosen, str) and channel_key(chosen) == chosen and (root / chosen / CONFIG_NAME).is_file() else connected


def save_selection(root: Path, connected: str, key: str) -> None:
    write_atomic(root / SELECTION_NAME, encode({"connected": connected, "set": key}))


def copy_channel_set(config_dir: Path, source: str, target: str):
    """Replace ``target`` with a copy of ``source``; the replaced set goes to a backup.

    Returns a callable that puts the replaced set back, for a caller whose next step fails.
    """
    root = config_dir / CHANNELS_DIR
    staged = root / f".{target}.copy"
    shutil.rmtree(staged, ignore_errors=True)
    shutil.copytree(root / source, staged)
    backup = None
    if (root / target).exists():
        backup = new_backup_dir(config_dir, f"{BACKUP_NAME}-{target}")
        backup.rmdir()
        (root / target).rename(backup)

    def undo() -> None:
        # The copy moves aside (never deleted) so a failed restore loses nothing.
        if (root / target).exists():
            shutil.rmtree(staged, ignore_errors=True)
            (root / target).rename(staged)
        if backup is not None:
            backup.rename(root / target)
        logger.warning("Restored command set %s after a failed copy", target)

    try:
        staged.rename(root / target)
    except BaseException:
        undo()
        raise
    logger.info("Copied command set %s to %s", source, target)
    return undo
