"""!fate is a custom command installed once per profile, migrating 1.7 answers and settings."""

import json
import logging

import pytest

from app.command_restrictions import CommandRestrictionStore
from app.config_file import ConfigFile
from app.custom_commands import CustomCommandStore, render_response
from app.fate_command import DEFAULT_FATES, FATE_ID, install_fate
from app.twitch.permissions import Permission
from config_helpers import read_section, write_section


def start(path):
    store = CustomCommandStore(ConfigFile(path), {"ping", "ask"})
    install_fate(store, ConfigFile(path))
    return store


def test_new_profile_gets_fate_once_and_a_deleted_fate_stays_deleted(tmp_path):
    path = tmp_path / "config.json"
    fate, = start(path).list()
    assert (fate.id, fate.name, fate.response_mode, fate.send_as) == (FATE_ID, "fate", "random", "mention")
    assert fate.responses == DEFAULT_FATES and fate.cooldown.global_seconds == 15
    store = start(path)
    assert store.list() == (fate,)
    store.delete(FATE_ID)
    assert start(path).list() == ()
    assert not list(tmp_path.glob("backup-fate*"))


def test_saved_answers_and_settings_move_with_a_backup(tmp_path, caplog):
    path = tmp_path / "config.json"
    answers = [f"Answer {{literal}} {index}" for index in range(120)]
    write_section(path, "fun", {"version": 1, "fates": answers})
    write_section(path, "commands", {"ping": {"enabled": False}, "fate": {
        "enabled": False, "permission": "VIP", "cooldown": {"per_user_seconds": 3, "global_seconds": 7},
        "aliases": ["destiny", "taken"], "primary_name": "fortune", "send_as": "reply"}})
    write_section(path, "custom_commands", {"version": 2, "commands": [{
        "id": "00000000-0000-4000-8000-000000000003", "name": "taken", "enabled": True, "responses": ["Mine"],
        "permission": "USER", "per_user_seconds": 0, "global_seconds": 0, "aliases": []}]})
    original = path.read_bytes()
    with caplog.at_level(logging.WARNING):
        store = start(path)
    assert "Kept the first 100 of 120 fate answers" in caplog.text
    fate = store.get_by_name("fortune")
    assert (fate.id, fate.enabled, fate.permission, fate.send_as, fate.aliases) == (
        FATE_ID, False, Permission.VIP, "reply", ("destiny",))
    assert (fate.cooldown.per_user_seconds, fate.cooldown.global_seconds) == (3, 7)
    assert len(fate.responses) == 100
    assert render_response(fate, "", "viewer", "viewer", template=fate.responses[0]) == "Answer {literal} 0"
    document = json.loads(path.read_text())
    assert "fun" not in document and document["commands"] == {"ping": {"enabled": False}}
    assert document["custom_commands"]["installed_defaults"] == ["fate"]
    backup, = tmp_path.glob("backup-fate*")
    assert (backup / "config.json").read_bytes() == original
    assert start(path).list() == store.list()
    assert len(list(tmp_path.glob("backup-fate*"))) == 1


def test_interrupted_cleanup_finishes_without_a_second_command(tmp_path):
    path = tmp_path / "config.json"
    write_section(path, "fun", {"version": 1, "fates": ["Kept"]})
    store = start(path)
    write_section(path, "fun", {"version": 1, "fates": ["Left over"]})
    assert [command.responses for command in start(path).list()] == [("Kept",)]
    assert "fun" not in json.loads(path.read_text())


@pytest.mark.parametrize("fun", [None, {"version": 1, "fates": ["Custom"]}])
def test_a_removed_fate_is_kept_only_with_custom_answers(tmp_path, fun):
    path = tmp_path / "config.json"
    write_section(path, "commands", {"fate": {"removed": True, "enabled": False}})
    if fun:
        write_section(path, "fun", fun)
    commands = start(path).list()
    assert [(command.enabled, command.responses) for command in commands] == ([(False, ("Custom",))] if fun else [])
    assert read_section(path, "custom_commands")["installed_defaults"] == ["fate"]


def test_unreadable_profile_is_left_to_its_stores(tmp_path):
    path = tmp_path / "config.json"
    path.write_bytes(b"{bad")
    store = CustomCommandStore(ConfigFile(path), set())
    install_fate(store, ConfigFile(path))
    assert path.read_bytes() == b"{bad" and store.list() == ()


def test_restrictions_follow_fate_to_its_custom_id(tmp_path):
    path = tmp_path / "restrictions.json"
    path.write_text(json.dumps({"version": 2, "restrictions": [{
        "id": "a" * 32, "channel_id": "100", "twitch_user_id": "200", "username": "viewer",
        "command_ids": ["fate", "ask"], "expires_at": None, "note": "", "scope": "channel", "legacy_ai": False}]}))
    store = CommandRestrictionStore(path)
    store.rename_command("fate", f"custom:{FATE_ID}")
    assert CommandRestrictionStore(path).list()[0].command_ids == (f"custom:{FATE_ID}", "ask")
