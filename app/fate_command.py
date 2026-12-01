"""``!fate`` as an ordinary custom command, installed once per profile.

Until 1.7.1 ``!fate`` was a built-in with its answers in the ``fun`` section of
``config.json``. The migration copies ``config.json`` to ``backup-fate``, saves the
replacement custom command, then removes the old ``fun`` section and ``fate``
settings. It repeats safely after an interruption.
"""

from __future__ import annotations

import logging
from uuid import NAMESPACE_URL, uuid5

from app.command_settings import CommandSettings, _parse_override
from app.config_file import ConfigFile, new_backup_dir
from app.custom_commands import MAX_RESPONSES, CustomCommandStore
from app.twitch.permissions import Permission
from app.utils.cooldown import CooldownPolicy

logger = logging.getLogger(__name__)

FATE_ID = str(uuid5(NAMESPACE_URL, "heetkit:legacy-builtin:fate"))
DEFAULT_FATES = ("Tomorrow brings a new opportunity.",)
# The shipped settings of the former built-in.
FATE_DEFAULTS = CommandSettings(True, CooldownPolicy(global_seconds=15.0), Permission.USER, primary_name="fate")


def fate_custom_command(settings: CommandSettings, fates: list[str], used_names: set[str]) -> dict:
    """The custom-command form of the built-in; names other commands own are dropped."""
    name = settings.primary_name
    suffix = 1
    while name in used_names:
        suffix += 1
        name = f"{settings.primary_name}{suffix}"
    return {
        "name": name, "enabled": settings.enabled and not settings.removed,
        # Old answers were plain text: keep braces literal and each answer on one line.
        "responses": [" ".join(fate.replace("{", "{{").replace("}", "}}").splitlines())
                      for fate in fates[:MAX_RESPONSES]],
        "permission": settings.permission.name,
        "per_user_seconds": settings.cooldown.per_user_seconds,
        "global_seconds": settings.cooldown.global_seconds,
        "aliases": [alias for alias in settings.aliases if alias not in used_names and alias != name],
        "response_mode": "random", "stream_availability": settings.stream_availability,
        "send_as": settings.send_as or "mention",
    }


def install_fate(custom: CustomCommandStore, config: ConfigFile) -> None:
    def load(name, default):
        try:
            return config.load(name)
        except FileNotFoundError:
            return default

    try:
        fun = load("fun", None)
        commands = load("commands", {})
    except (OSError, UnicodeError, ValueError):
        return  # Leave unreadable profiles to the recovery rules of their stores.
    if not isinstance(commands, dict):
        return
    legacy = fun is not None or "fate" in commands
    if legacy:
        with config.lock:
            backup = new_backup_dir(config.path.parent, "backup-fate")
            backup.joinpath(config.path.name).write_bytes(config.path.read_bytes())
    if "fate" not in custom.installed_defaults:
        raw = commands.get("fate", {})
        effective = _parse_override("fate", raw if isinstance(raw, dict) else {}, FATE_DEFAULTS).apply(FATE_DEFAULTS)
        fates = fun.get("fates") if isinstance(fun, dict) and fun.get("version") == 1 else None
        valid = isinstance(fates, list) and fates and all(isinstance(fate, str) and fate.strip() for fate in fates)
        if valid and len(fates) > MAX_RESPONSES:
            logger.warning("Kept the first %d of %d fate answers", MAX_RESPONSES, len(fates))
        if effective.removed and not valid:
            custom.mark_installed("fate")  # Removed and never customized: nothing to keep.
        else:
            used = {name for command in custom.list() for name in (command.name, *command.aliases)}
            command = fate_custom_command(effective, list(fates) if valid else list(DEFAULT_FATES), used)
            custom.save(command, migration_id=FATE_ID, install="fate")
    if legacy:
        config.save({"commands": {key: value for key, value in commands.items() if key != "fate"}},
                    recovered={"commands": commands}, drop=("fun",))
        logger.info("Moved !fate into custom commands; previous config.json in %s", backup.name)
