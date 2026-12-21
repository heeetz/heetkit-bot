"""Focused migration and reset behavior for the platform runtime root."""

import json
import shutil
from pathlib import Path

import pytest

from sqlalchemy.engine import make_url

from app.app_settings import AppSettingsStore
from app.config_file import LEGACY_FILES, ConfigFile
from app.custom_commands import CustomCommandStore
from app.errors import UserError
from app.channel_sets import CHANNELS_DIR, UNASSIGNED, prepare_channel_set
from app.runtime_paths import DEFAULT_FILTERS, DEFAULT_TRIGGERS, RuntimePaths, prepare_runtime_data
from app.runtime_state import RuntimeState


def test_missing_files_create_directories_and_seed_filter_defaults(tmp_path: Path) -> None:
    legacy = tmp_path / "checkout" / "data"
    (legacy / "filters").mkdir(parents=True)
    (legacy / "filters" / "blocked_patterns.txt").write_text("safe-pattern\n", encoding="utf-8")
    paths = RuntimePaths(tmp_path / "appdata")

    token_file, database_url = prepare_runtime_data(
        f"sqlite+aiosqlite:///{legacy / 'missing.db'}",
        paths=paths,
    )

    assert all(directory.is_dir() for directory in (paths.config, paths.data, paths.auth, paths.cache))
    assert set(json.loads(paths.config_file.read_text(encoding="utf-8"))) == {"schema_version", "triggers"}
    assert not paths.database.exists()
    assert not paths.tokens.exists()
    assert token_file == str(paths.tokens)
    assert make_url(database_url).database == str(paths.database)
    assert not paths.filters.exists()  # Filters are seeded per channel set.


def test_initialization_preserves_existing_profile_bytes(tmp_path: Path) -> None:
    legacy = tmp_path / "checkout" / "data"
    legacy.mkdir(parents=True)
    paths = RuntimePaths(tmp_path / "profile")
    paths.config.mkdir(parents=True)
    paths.auth.mkdir()
    paths.data.mkdir()
    # Include unsupported/malformed files: initialization must preserve them,
    # even when their readers would currently fall back to neutral defaults.
    files = {
        paths.config_file: b"unreadable current settings",
        paths.tokens: b"current synthetic token",
        paths.database: b"current database must not be opened by migration",
    }
    for destination, content in files.items():
        destination.write_bytes(content)
        (legacy / destination.name).write_bytes(b"obsolete checkout data")
    for _ in range(2):
        prepare_runtime_data(f"sqlite+aiosqlite:///{legacy / 'storage.db'}", paths=paths)
        assert all(path.read_bytes() == content for path, content in files.items())


def test_1_6_profile_moves_into_config_json_once_with_complete_backup(tmp_path: Path) -> None:
    paths = RuntimePaths(tmp_path / "profile")
    paths.config.mkdir(parents=True)
    command = {"id": "d309228e-92a3-422a-8284-70f52c41cce7", "name": "hello", "enabled": True,
               "responses": ["Привіт"], "permission": "USER", "per_user_seconds": 0, "global_seconds": 0, "aliases": []}
    legacy = {
        "app_settings.json": {"version": 1, "startup": {"operation_mode": "manual"}, "interface": {"language": "uk"}},
        "command_settings.json": {"ping": {"enabled": False}, "future": {"keep": True}},
        "custom_commands.json": {"version": 2, "commands": [command]},
        "message_triggers.json": {"version": 1, "triggers": []},
        "personality_settings.json": {"active_personality": "local", "overrides": {"local": "Keep my style"}},
        "announcements.json": {"version": 1, "announcements": []},
    }
    originals = {name: json.dumps(payload, ensure_ascii=False).encode("utf-8") for name, payload in legacy.items()}
    originals["custom_commands.json"] = b"\xef\xbb\xbf" + originals["custom_commands.json"]  # Windows editor BOM
    originals["fun_settings.json"] = b'{"version":1,"fates":["unfinished'
    people = paths.config / "ai_user_blocks.json"
    people.write_bytes(b'{"version":1,"users":[]}')
    for name, data in originals.items():
        (paths.config / name).write_bytes(data)

    prepare_runtime_data("sqlite+aiosqlite:///:memory:", paths=paths)

    backup = paths.config / "backup-1.6"
    assert {path.name: path.read_bytes() for path in backup.iterdir()} == originals
    assert not any((paths.config / name).exists() for name in originals)
    assert people.read_bytes() == b'{"version":1,"users":[]}'
    document = json.loads(paths.config_file.read_text(encoding="utf-8"))
    assert document == {"schema_version": 1, **{section: legacy[name] for section, name in LEGACY_FILES.items()
                                                if name in legacy}}  # The unreadable file stays in the backup only.
    config = ConfigFile(paths.config_file)
    assert AppSettingsStore(config).snapshot().interface.language == "uk"
    assert CustomCommandStore(config, set()).get_by_name("hello").responses == ("Привіт",)
    assert RuntimeState(config).active_ai_personality == "local"

    migrated = paths.config_file.read_bytes()
    prepare_runtime_data("sqlite+aiosqlite:///:memory:", paths=paths)
    assert paths.config_file.read_bytes() == migrated
    assert list(paths.config.glob("backup-1.6*")) == [backup]


def test_profile_wide_commands_and_filters_move_into_the_channel_set_once(tmp_path: Path) -> None:
    paths = RuntimePaths(tmp_path / "profile")
    prepare_runtime_data("sqlite+aiosqlite:///:memory:", paths=paths)
    sections = {"commands": {"ping": {"enabled": False}}, "custom_commands": {"version": 2, "commands": []},
                "announcements": {"version": 1, "announcements": []}, "fun": {"version": 1}}
    document = {**json.loads(paths.config_file.read_text(encoding="utf-8")), **sections,
                "app": {"version": 1, "interface": {"language": "uk"}}}
    paths.config_file.write_text(json.dumps(document), encoding="utf-8")
    paths.filters.mkdir()
    (paths.filters / "blocked_words.txt").write_text("ownword\n", encoding="utf-8")
    original = paths.config_file.read_bytes()

    prepare_channel_set(paths.config, "200")

    channel = paths.config / CHANNELS_DIR / "200"
    moved = json.loads((channel / "config.json").read_text(encoding="utf-8"))
    assert moved == {"schema_version": 1, "triggers": document["triggers"], **sections}
    assert set(json.loads(paths.config_file.read_text(encoding="utf-8"))) == {"schema_version", "app"}
    assert (channel / "filters" / "blocked_words.txt").read_text(encoding="utf-8") == "ownword\n"
    assert (channel / "filters" / "blocked_phrases.txt").read_bytes() == (DEFAULT_FILTERS / "blocked_phrases.txt").read_bytes()
    assert not paths.filters.exists()
    backup = paths.config / "backup-channels"
    assert (backup / "config.json").read_bytes() == original
    assert (backup / "filters" / "blocked_words.txt").read_text(encoding="utf-8") == "ownword\n"

    prepare_channel_set(paths.config, "200")
    assert list(paths.config.glob("backup-channels*")) == [backup]
    assert not (channel / "filters.migrating").exists()
    assert json.loads((channel / "config.json").read_text(encoding="utf-8")) == moved


def test_interrupted_filter_move_is_redone_on_the_next_start(tmp_path: Path, monkeypatch) -> None:
    paths = RuntimePaths(tmp_path / "profile")
    prepare_runtime_data("sqlite+aiosqlite:///:memory:", paths=paths)
    paths.filters.mkdir()
    for name in ("blocked_words.txt", "blocked_phrases.txt"):
        (paths.filters / name).write_text(f"own {name}\n", encoding="utf-8")
    copytree = shutil.copytree
    def interrupted(source, destination, **kwargs):
        if CHANNELS_DIR not in Path(destination).parts:
            return copytree(source, destination, **kwargs)
        Path(destination).mkdir(parents=True)
        shutil.copy2(Path(source) / "blocked_words.txt", destination)
        raise OSError("power loss")
    monkeypatch.setattr(shutil, "copytree", interrupted)
    with pytest.raises(OSError):
        prepare_channel_set(paths.config, "200")
    monkeypatch.setattr(shutil, "copytree", copytree)
    prepare_channel_set(paths.config, "200")
    filters = paths.config / CHANNELS_DIR / "200" / "filters"
    assert (filters / "blocked_phrases.txt").read_text(encoding="utf-8") == "own blocked_phrases.txt\n"
    assert not paths.filters.exists()


@pytest.mark.parametrize("filters_only", [False, True])
def test_future_profile_is_refused_before_migration(tmp_path: Path, filters_only) -> None:
    paths = RuntimePaths(tmp_path / "profile")
    prepare_runtime_data("sqlite+aiosqlite:///:memory:", paths=paths)
    document = {"schema_version": 99}
    if filters_only:
        paths.filters.mkdir(exist_ok=True)
        (paths.filters / "blocked_patterns.txt").write_bytes(b"rule")
    else:
        document["commands"] = {"ping": {"enabled": False}}
    paths.config_file.write_text(json.dumps(document), encoding="utf-8")
    original = paths.config_file.read_bytes()
    with pytest.raises(UserError):
        prepare_channel_set(paths.config, "200")
    assert paths.config_file.read_bytes() == original
    if filters_only:
        assert (paths.filters / "blocked_patterns.txt").read_bytes() == b"rule"
    assert not (paths.config / CHANNELS_DIR / "200").exists()


def test_first_channel_takes_the_unassigned_set_and_another_starts_from_defaults(tmp_path: Path) -> None:
    paths = RuntimePaths(tmp_path / "profile")
    prepare_runtime_data("sqlite+aiosqlite:///:memory:", paths=paths)
    prepare_channel_set(paths.config, UNASSIGNED)
    unassigned = paths.config / CHANNELS_DIR / UNASSIGNED
    (unassigned / "filters" / "blocked_words.txt").write_text("ownword\n", encoding="utf-8")

    prepare_channel_set(paths.config, "200")
    prepare_channel_set(paths.config, "300")

    assert not unassigned.exists()
    first, second = (paths.config / CHANNELS_DIR / key for key in ("200", "300"))
    assert (first / "filters" / "blocked_words.txt").read_text(encoding="utf-8") == "ownword\n"
    assert (second / "filters" / "blocked_words.txt").read_bytes() == (DEFAULT_FILTERS / "blocked_words.txt").read_bytes()
    assert json.loads((second / "config.json").read_text(encoding="utf-8")) == {
        "schema_version": 1, "triggers": json.loads(DEFAULT_TRIGGERS.read_text(encoding="utf-8"))}
