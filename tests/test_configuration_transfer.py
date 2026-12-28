"""Portable Desktop/Server compatibility and hostile input, without live accounts."""

from dataclasses import asdict
import base64
import io
import json
import shutil
import os
import stat
import zipfile
from concurrent.futures import Future

import pytest

from app.channel_sets import parse_limits
from app.app_settings import AIModelPair, AppSettingsStore
from app.runtime_paths import FILTER_NAMES
from app.configuration_transfer import (
    GROUPS,
    ConfigurationTransfer, MAX_ARCHIVE, MAX_CONFIGURATION, pack_configuration, unpack_configuration,
)
from app.config.settings import Settings
from app.container import build_application
from app.filter_settings import apply_filter_settings, save_filter_settings, validate_filter_input
from app.management import ApplicationManagement
from app.runtime_paths import FILTER_NAMES
from app.webview_host import DESKTOP_OPERATIONS, WebUIBridge
from app.config_file import CONFIG_VERSION, ConfigFile
from config_helpers import read_section, write_section


@pytest.fixture
async def profiles(tmp_path, monkeypatch):
    applications = []

    def create(name, channel_user_id="200"):
        root = tmp_path / name
        monkeypatch.setenv("HEETKIT_DATA_DIR", str(root))
        for field in Settings.model_fields:
            monkeypatch.delenv(field.upper(), raising=False)
        config = root / "config"
        (config / "filters").mkdir(parents=True)
        for filename in FILTER_NAMES:
            (config / "filters" / filename).write_text("", encoding="utf-8")
        settings = Settings(twitch_client_secret="secret-client-sentinel", gemini_api_key="secret-gemini-sentinel",
                            twitch_bot_username="syntheticbot", twitch_bot_user_id="100", twitch_channel="syntheticchannel",
                            twitch_channel_user_id=channel_user_id, twitch_client_id="syntheticclient",
                            twitch_token_file=str(root / "auth" / "tokens.json"),
                            database_url="sqlite+aiosqlite:///" + str(root / "history.db"))
        application = build_application(settings)
        applications.append(application)
        store = AppSettingsStore(ConfigFile(config / "config.json"))
        return ConfigurationTransfer(application, store)

    async def no_network(*args, **kwargs):
        raise AssertionError("External network is forbidden")

    monkeypatch.setattr("httpx.AsyncClient.send", no_network)
    yield create
    for app in applications:
        await app.shutdown()


async def test_import_published_commands_entry_merges_into_help(profiles):
    source, target = profiles("source-1-6"), profiles("destination")
    payload, _, _ = unpack_configuration(source.export()["archive_base64"])
    help_settings = payload["commands"]["help"]
    help_settings["aliases"] = ["guide"]
    payload["commands"]["commands"] = {
        **help_settings, "primary_name": "catalog", "aliases": ["pages"],
        "permission": "MODERATOR", "cooldown": {"per_user_seconds": 0, "global_seconds": 15},
    }
    encoded = pack_configuration(payload)
    preview = target.preview(encoded)
    commands_preview = next(section for section in preview["sections"] if section["name"] == "commands")
    assert "!commands" not in commands_preview["details"]
    target.apply(encoded, preview["preview_token"], True)

    settings = target.state.get_command_settings("help")
    assert settings.aliases == ("commands", "guide", "catalog", "pages")
    assert settings.permission.name == help_settings["permission"]
    assert settings.cooldown.global_seconds == help_settings["cooldown"]["global_seconds"]
    saved = target.state._command_section.load()
    assert "commands" not in saved
    assert saved["help"]["aliases"] == list(settings.aliases)


async def test_import_legacy_community_command_as_custom_burst(profiles):
    source, target = profiles("legacy-community"), profiles("destination-community")
    payload, _, _ = unpack_configuration(source.export()["archive_base64"])
    payload["commands"]["tg"] = {**payload["commands"]["ping"], "primary_name": "tg",
        "aliases": ["community"], "burst_interval_ms": 200, "burst_max_count": 20}
    payload["responses"] = {"fate": ["Old fate"], "tg": ["Community {sender}"]}
    encoded = pack_configuration(payload)
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    command = target.custom.get_by_name("community")
    assert (command.name, command.response_mode, command.burst_max_count, command.burst_interval_ms) == ("tg", "burst", 20, 200)
    assert command.responses == ("Community {{sender}}",)
    assert "tg" not in target.snapshot()["commands"]
    assert "responses" not in target.snapshot()


async def test_older_export_custom_title_keeps_its_name(profiles):
    source, target = profiles("source-1-7"), profiles("destination-1-7")
    payload, _, _ = unpack_configuration(source.export()["archive_base64"])
    del payload["commands"]["title"], payload["commands"]["game"]
    payload["custom_commands"] = [{"id": "00000000-0000-4000-8000-000000000002", "name": "title", "enabled": True,
        "responses": ["Old title"], "permission": "USER", "per_user_seconds": 0, "global_seconds": 0, "aliases": []}]
    encoded = pack_configuration(payload)
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    assert target.custom.get_by_name("title").responses == ("Old title",)
    assert target.state.get_command_settings("title").removed
    assert not target.state.get_command_settings("game").removed


async def test_import_legacy_fate_as_custom_random_command(profiles):
    from app.fate_command import FATE_ID
    source, target = profiles("legacy-fate"), profiles("destination-fate")
    payload, _, _ = unpack_configuration(source.export()["archive_base64"])
    payload["custom_commands"] = [item for item in payload["custom_commands"] if item["id"] != FATE_ID]
    payload["commands"]["fate"] = {**payload["commands"]["ping"], "primary_name": "fate", "aliases": ["destiny"],
                                   "permission": "USER", "send_as": "reply"}
    payload["responses"] = {"fate": ["Old {fate}", "Second"]}
    encoded = pack_configuration(payload)
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    command = target.custom.get_by_name("destiny")
    assert (command.id, command.name, command.response_mode, command.send_as) == (FATE_ID, "fate", "random", "reply")
    assert command.responses == ("Old {{fate}}", "Second")
    assert "fate" not in target.snapshot()["commands"]
    target.custom.delete(FATE_ID)
    assert "fate" in target.custom.installed_defaults


async def test_openai_transfer_retains_options_clears_consent_excludes_keys_and_rolls_back(profiles, monkeypatch):
    from dataclasses import asdict
    from pydantic import SecretStr
    from app.config.ai_setup import AISetup, AIModelSelection
    source, target = profiles("openai-desktop"), profiles("openai-server")
    source.app.settings.openai_api_key = SecretStr("private-openai-key-sentinel")
    setup = AISetup(AIModelSelection("openai", "gpt-6-luna", "none", True),
                    AIModelSelection("deepseek", "deepseek-flash", "off", True), True)
    source.settings.update_ai_setup(asdict(setup))
    source.app.settings.ai_setup = setup
    source.app.settings.ai_provider = "openai"
    encoded = source.export()["archive_base64"]
    payload, _, _ = unpack_configuration(encoded)
    assert "private-openai-key-sentinel" not in json.dumps(payload)
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    assert target.app.settings.ai_setup.primary == setup.primary
    assert not target.app.settings.ai_setup.cross_provider_acknowledged
    assert target.app.settings.openai_api_key is None
    target.app.settings.openai_model = "gpt-destination"
    original = target.publish
    def fail_publish(*args):
        original(*args)
        raise OSError("synthetic publication failure")
    with monkeypatch.context() as scoped:
        scoped.setattr(target, "publish", fail_publish)
        with pytest.raises(OSError):
            target.apply(encoded, target.preview(encoded)["preview_token"], True)
    assert target.app.settings.openai_model == "gpt-destination"


async def test_announcements_transfer_both_hosts_legacy_preservation_and_rollback(profiles, monkeypatch):
    from app.announcements import AnnouncementStore
    from uuid import uuid4
    source, target = profiles("announcement-desktop"), profiles("announcement-server")
    target.state.server_runtime = True
    raw = {"id": str(uuid4()), "name": "Community", "enabled": True, "messages": ["Join us", "Welcome"],
        "message_mode": "random", "interval_seconds": 900, "min_messages": 5,
        "stream_availability": "offline_only", "delivery_mode": "highlighted"}
    source.announcements.save([raw])
    encoded = source.export()["archive_base64"]
    payload, _, _ = unpack_configuration(encoded)
    assert payload["announcements"] == [raw]  # availability travels from Desktop too
    preview = target.preview(encoded)
    assert next(section for section in preview["sections"] if section["name"] == "announcements")["details"] == ["Community"]
    target.apply(encoded, preview["preview_token"], True)
    assert AnnouncementStore(target.announcements._section.file).list() == source.announcements.list()
    assert target.app.announcement_scheduler.snapshot()[0]["status"]["next_run_at"] is None
    # Older archives without a delivery type remain regular, never gain moderation behavior.
    legacy_target = profiles("legacy-announcement-server")
    legacy_payload = {**payload, "announcements": [{key: value for key, value in raw.items() if key != "delivery_mode"}]}
    legacy_encoded = pack_configuration(legacy_payload)
    legacy_target.apply(legacy_encoded, legacy_target.preview(legacy_encoded)["preview_token"], True)
    assert legacy_target.announcements.list()[0].delivery_mode == "regular"
    payload["announcements"] = []
    clearing = pack_configuration(payload)
    before = file_state(target)
    preview = target.preview(clearing)
    original = target.publish
    def fail_publish(*args):
        original(*args)
        raise OSError("synthetic publication failure")
    with monkeypatch.context() as scoped:
        scoped.setattr(target, "publish", fail_publish)
        with pytest.raises(OSError):
            target.apply(clearing, preview["preview_token"], True)
    assert file_state(target) == before
    assert target.announcements.list()[0].to_json() == raw
    target.apply(clearing, target.preview(clearing)["preview_token"], True)
    assert not target.announcements.list()
    # Reject injected operational status, duplicate IDs and dangerous intervals.
    for invalid in ([{**raw, "status": {}}], [raw, raw], [{**raw, "interval_seconds": 0}]):
        payload["announcements"] = invalid
        with pytest.raises(ValueError):
            target.preview(pack_configuration(payload))


async def test_setup_transfer_preserves_nonsecrets_and_requires_destination_routing_consent(profiles):
    from dataclasses import asdict
    from app.config.ai_setup import AIModelSelection, AISetup
    from app.config.profile_settings import apply_ai_app_settings
    source, target = profiles("source-setup"), profiles("destination-setup")
    setup = AISetup(AIModelSelection("deepseek", "deepseek-v4-pro", "high", True),
                    AIModelSelection("gemini", "gemini-2.5-flash", "off", True),
                    cross_provider_acknowledged=True, shared_instructions="Custom shared", max_answer_length=400)
    source.settings.update_ai_setup(asdict(setup))
    source.app.settings.ai_setup = setup
    source.app.settings.ai_provider = "deepseek"
    encoded = source.export()["archive_base64"]
    preview = target.preview(encoded)
    ai_details = next(section for section in preview["sections"] if section["name"] == "ai")["details"]
    assert {"code": "fallback_unacknowledged", "params": {}} in ai_details
    assert {"code": "primary", "params": {"provider": "deepseek", "model": "deepseek-v4-pro", "thinking": "high", "search": "on"}} in ai_details
    target.apply(encoded, preview["preview_token"], True)
    saved = AppSettingsStore(target.settings._section.file).snapshot().ai.setup
    assert saved.primary == setup.primary and saved.fallback == setup.fallback
    assert saved.shared_instructions == "Custom shared" and saved.max_answer_length == 400
    assert not saved.cross_provider_acknowledged
    assert target.app.settings.ai_setup == saved
    # Consent is deliberately absent after restart, too.
    reloaded = apply_ai_app_settings(Settings(), AppSettingsStore(target.settings._section.file).snapshot())
    assert not reloaded.ai_setup.cross_provider_acknowledged


def seed(transfer):
    state = transfer.state
    state.apply_command_settings("followage", primary_name="fortune", aliases=["destiny"], display_name="Destiny", enabled=False)
    state.create_ai_personality("Portable", "Be concise.")
    state.apply_ai_personality("Portable", "Use a friendly style.")
    state.apply_profile_instructions("Profile instructions.")
    transfer.custom.save({"name": "hello", "enabled": True, "responses": ["Hi {sender}!"],
                          "permission": "USER", "per_user_seconds": 2, "global_seconds": 1,
                          "aliases": ["greeting"]})
    transfer.blocks.block("blocked_viewer", "12345")
    transfer.triggers.save([{"id": "hello", "enabled": True, "match_mode": "exact", "text": "hello",
                            "case_sensitive": False, "probability": 1, "cooldown_seconds": 5,
                            "responses": ["Welcome"]}])
    apply_filter_settings(transfer.app.services.filter_manager, validate_filter_input({
        "words": ["blockedword"], "phrases": ["blocked phrase"], "patterns": [r"danger\d+"]}))
    state.set_ai_memory_enabled(False)


def file_state(transfer):
    return {path: path.read_bytes() if path.exists() else None for path in transfer.paths()}


async def test_both_provider_choices_transfer_without_credentials_and_legacy_stays_gemini(profiles):
    from app.config.profile_settings import apply_ai_app_settings
    source, target = profiles("source-providers"), profiles("target-providers")
    path = source.settings._section.path
    write_section(path, "app", {"version": 1, "ai": {
        "provider": "deepseek", "selected_model": "gemini-custom", "fallback_model": "gemini-backup",
        "deepseek_selected_model": "deepseek-custom", "deepseek_fallback_model": "deepseek-backup",
    }})
    source.settings = AppSettingsStore(ConfigFile(path))
    source.app.settings = apply_ai_app_settings(source.app.settings, source.settings.snapshot())
    source.app.settings.deepseek_api_key = "PRIVATE-DEEPSEEK-KEY"
    target.app.settings.deepseek_api_key = "PRIVATE-DESTINATION-KEY"
    encoded = source.export()["archive_base64"]
    payload, _, _ = unpack_configuration(encoded)
    assert "PRIVATE" not in json.dumps(payload)
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    reloaded = apply_ai_app_settings(Settings(), AppSettingsStore(target.settings._section.file).snapshot())
    assert reloaded.ai_provider == "deepseek" and reloaded.deepseek_model == "deepseek-custom"
    assert reloaded.gemini_model == "gemini-custom"
    assert target.app.settings.deepseek_api_key == "PRIVATE-DESTINATION-KEY"
    payload["ai"]["selected_model"] = "deepseek-flash"
    with pytest.raises(ValueError):
        target.preview(pack_configuration(payload))


async def test_desktop_export_server_preview_import_round_trip_and_restart(profiles):
    source = profiles("desktop")
    seed(source)
    source.state.apply_command_settings("followage", send_as="reply")
    # Exercise the actual desktop adapter: submit the shared coroutine through a
    # synthetic host, without opening a window or accessing keyrings/accounts.
    def submit(coroutine):
        future = Future()
        try:
            coroutine.send(None)
        except StopIteration as completed:
            future.set_result(completed.value)
        return future

    bridge = WebUIBridge(type("Host", (), {"application": source.app, "submit": staticmethod(submit)})(), app_settings=source.settings)
    random_responses = [f"Random reply {index} to {{sender}}" for index in range(30)]
    assert bridge.save_custom_command({
        "name": "randompool", "enabled": True, "response_mode": "random", "responses": random_responses, "send_as": "mention",
        "count": 42, "permission": "USER", "per_user_seconds": 0, "global_seconds": 0, "aliases": [],
    }) == {"ok": True}
    destination = source.config.parent / "portable.zip"
    bridge._window = type("Window", (), {"create_file_dialog": lambda *args, **kwargs: (str(destination),)})()
    exported = bridge.export_configuration()
    assert exported == {"ok": True, "saved": True}
    assert all(name in DESKTOP_OPERATIONS for name in (
        "export_configuration", "preview_configuration_import", "apply_configuration_import"))
    assert bridge._backend.application is source.app
    encoded = base64.b64encode(destination.read_bytes()).decode()
    payload, manifest, _ = unpack_configuration(encoded)
    assert manifest["format_version"] == 1
    assert payload["commands"]["followage"]["aliases"] == ["destiny"]
    assert payload["commands"]["followage"]["primary_name"] == "fortune"
    assert next(item for item in payload["custom_commands"] if item["name"] == "randompool")["responses"] == random_responses
    assert "secret-client-sentinel" not in json.dumps(payload)
    assert "secret-gemini-sentinel" not in json.dumps(payload)
    assert "twitch" not in payload and "window" not in payload
    target = profiles("server")
    target.settings.update_desktop(start_minimized=True, minimize_to_tray=True, close_to_tray=True, auto_start_bot=True)
    target.settings.update_operation_mode("disabled")
    target.settings.update_twitch(channel="keepchannel", channel_user_id="888")
    target.app.settings.gemini_api_key = "destination-secret"
    extra = json.loads(target.settings._section.path.read_text())
    extra["future_unrelated"] = {"keep": True}
    target.settings._section.path.write_text(json.dumps(extra), encoding="utf-8")
    target.settings._section.path.parent.parent.joinpath("history.db").write_bytes(b"private history sentinel")
    target.settings._section.path.parent.parent.joinpath("auth").mkdir()
    tokens = target.settings._section.path.parent.parent / "auth" / "tokens.json"
    tokens.write_bytes(b"private OAuth sentinel")
    before = file_state(target)
    preview = target.preview(encoded)
    assert file_state(target) == before
    assert not (target.config / "import-backups").exists()
    assert len(preview["sections"]) == 9 and preview["preserved"] and preview["effects"]
    assert {section["name"] for section in preview["sections"]} == {
        "commands", "triggers", "announcements", "filters", "restrictions", "limits", "auto_replies", "personalities", "ai"}
    server = ApplicationManagement(target.app, target.settings)
    server._configuration_transfer = target
    result = await server.apply_configuration_import(encoded, preview["preview_token"], True)
    assert result["ok"]
    # The legacy AI block arrives as a restriction of the loaded channel.
    assert target.snapshot() == {**source.snapshot(), "blocked_users": [], "restrictions": target.snapshot()["restrictions"]}
    assert target.settings.snapshot().twitch.channel == "keepchannel"
    assert target.settings.snapshot().startup.auto_start_bot
    assert target.settings.snapshot().startup.operation_mode == "disabled"
    assert target.settings.snapshot().window.start_minimized
    assert json.loads(target.settings._section.path.read_text())["future_unrelated"] == {"keep": True}
    assert target.app.settings.gemini_api_key == "destination-secret"
    assert tokens.read_bytes() == b"private OAuth sentinel"
    assert tokens.parent.parent.joinpath("history.db").read_bytes() == b"private history sentinel"
    assert not target.blocks.list()
    assert target.restrictions.match(target.app.settings.twitch_channel_user_id, "12345", "ask", "renamed")
    assert target.custom.get_by_name("greeting").name == "hello"
    assert not target.app.services.filter_manager.evaluate_message("blockedword").allowed
    backup = next((target.config / "import-backups").iterdir())
    record = json.loads((backup / "manifest.json").read_text())
    assert len(record["files"]) == len(before)
    for item, (path, data) in zip(record["files"], before.items()):
        assert item["path"] == path.relative_to(target.config).as_posix()
        if data is not None:
            assert (backup / item["backup"]).read_bytes() == data
    # The canonical existing stores reload the same saved state.
    replacement = build_application(target.app.settings)
    try:
        assert replacement.custom_commands.get_by_name("greeting").responses == ("Hi {sender}!",)
        assert replacement.custom_commands.get_by_name("randompool").responses == tuple(random_responses)
        assert replacement.custom_commands.get_by_name("randompool").response_mode == "random"
        assert replacement.custom_commands.get_by_name("randompool").send_as == "mention"
        assert replacement.custom_commands.get_by_name("randompool").count == 42
        assert replacement.services.runtime_state.active_ai_personality == "Portable"
        assert replacement.services.runtime_state.profile_instructions == "Profile instructions."
        assert replacement.services.runtime_state.get_command_settings("followage").aliases == ("destiny",)
        assert replacement.services.runtime_state.get_command_settings("followage").primary_name == "fortune"
        assert replacement.services.runtime_state.get_command_settings("followage").send_as == "reply"
        assert replacement.services.command_restrictions.match(target.app.settings.twitch_channel_user_id, "12345", "ask", "renamed")
        assert replacement.dispatcher._message_triggers.list()[0].id == "hello"
        assert not AppSettingsStore(target.settings._section.file).snapshot().ai.memory_enabled
    finally:
        await replacement.shutdown()
    # Reverse transport uses the same format too.
    reverse = unpack_configuration(target.export()["archive_base64"])[0]
    assert reverse == {**payload, "blocked_users": [], "restrictions": reverse["restrictions"]}
    assert [rule["twitch_user_id"] for rule in reverse["restrictions"]] == ["12345"]


async def test_import_rejects_too_many_random_templates_without_writes(profiles):
    transfer = profiles("profile")
    seed(transfer)
    payload, _, _ = unpack_configuration(transfer.export()["archive_base64"])
    payload["custom_commands"][0].update(response_mode="random", responses=[f"Reply {index}" for index in range(101)])
    before = file_state(transfer)
    snapshot = transfer.snapshot()
    with pytest.raises(ValueError) as error:
        transfer.preview(pack_configuration(payload))
    assert error.value.code == "validation.too_many"
    assert file_state(transfer) == before
    assert transfer.snapshot() == snapshot
    assert not (transfer.config / "import-backups").exists()


@pytest.mark.parametrize("change", ["unconfirmed", "wrong_zip", "state_changed", "disk_changed", "expired", "replay"])
async def test_confirmation_is_bound_to_archive_and_destination(profiles, change):
    transfer = profiles("profile")
    encoded = transfer.export()["archive_base64"]
    preview = transfer.preview(encoded)
    token = preview["preview_token"]
    if change == "wrong_zip":
        payload, _, _ = unpack_configuration(encoded)
        payload["ai"]["memory_enabled"] = not payload["ai"]["memory_enabled"]
        encoded = pack_configuration(payload)
    elif change == "state_changed":
        transfer.state.apply_profile_instructions("Changed since preview")
    elif change == "disk_changed":
        transfer.config_file.path.write_text('{"schema_version":1,"external":true}')
    elif change == "expired":
        _, digest, fingerprint = transfer.pending[token]
        transfer.pending[token] = (0, digest, fingerprint)
    elif change == "replay":
        transfer.apply(encoded, token, True)
    before = file_state(transfer)
    with pytest.raises(ValueError):
        transfer.apply(encoded, token, change != "unconfirmed")
    assert file_state(transfer) == before


def zip_bytes(entries, compression=zipfile.ZIP_STORED):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=compression) as archive:
        for name, value in entries:
            archive.writestr(name, value)
    return base64.b64encode(output.getvalue()).decode()


@pytest.mark.parametrize("kind", ["traversal", "absolute", "backslash", "duplicate", "unexpected", "symlink",
                                        "directory", "bomb", "oversized", "corrupt", "bad_base64", "bad_manifest",
                                        "wrong_version", "duplicate_json", "nan", "bad_hash"])
async def test_hostile_archives_are_rejected_without_writes(profiles, kind):
    transfer = profiles("profile")
    good = transfer.export()["archive_base64"]
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(good))) as archive:
        manifest = archive.read("manifest.json")
        config = archive.read("configuration.json")
    entries = [("manifest.json", manifest), ("configuration.json", config)]
    if kind in ("traversal", "absolute", "backslash", "unexpected"):
        entries[1] = ({"traversal": "../configuration.json", "absolute": "/configuration.json",
                       "backslash": "..\\configuration.json", "unexpected": "auth/tokens.json"}[kind], config)
    elif kind == "duplicate":
        entries.append(entries[1])
    elif kind in ("symlink", "directory"):
        info = zipfile.ZipInfo("configuration.json")
        info.create_system = 3
        info.external_attr = ((stat.S_IFLNK if kind == "symlink" else stat.S_IFDIR) | 0o777) << 16
        entries[1] = (info, config)
    elif kind == "bomb":
        entries[1] = ("configuration.json", b"x" * MAX_CONFIGURATION)
    elif kind == "oversized":
        entries[1] = ("configuration.json", b"x" * (MAX_ARCHIVE + 1))
    elif kind in ("wrong_version", "bad_hash"):
        value = json.loads(manifest)
        if kind == "wrong_version":
            value["format_version"] = 999
        else:
            value["files"]["configuration.json"]["sha256"] = "0" * 64
        entries[0] = ("manifest.json", json.dumps(value))
    elif kind in ("bad_manifest", "duplicate_json", "nan"):
        entries[0] = ("manifest.json", {"bad_manifest": "[]", "duplicate_json": '{"format":1,"format":2}',
                                       "nan": '{"format":NaN}'}[kind])
    encoded = zip_bytes(entries, zipfile.ZIP_DEFLATED if kind == "bomb" else zipfile.ZIP_STORED)
    if kind == "corrupt":
        encoded = base64.b64encode(b"not a ZIP").decode()
    elif kind == "bad_base64":
        encoded = "***"
    before = file_state(transfer)
    with pytest.raises(ValueError):
        transfer.preview(encoded)
    assert file_state(transfer) == before
    assert not (transfer.config / "import-backups").exists()


@pytest.mark.parametrize("change", ["permission_floor", "primary_collision", "primary_custom_alias", "primary_duplicate_alias",
    "primary_empty", "primary_invalid", "primary_case", "collision", "custom_collision", "privacy_collision", "invalid_template",
    "unknown_field", "invalid_bool", "invalid_language", "invalid_models", "bad_regex", "unknown_personality",
    "duplicate_personality", "duplicate_block", "invalid_id", "duplicate_trigger"])
async def test_domain_security_and_regression_validation(profiles, change):
    transfer = profiles("profile")
    seed(transfer)
    payload, _, _ = unpack_configuration(transfer.export()["archive_base64"])
    if change == "permission_floor":
        payload["commands"]["erase"]["permission"] = "USER"
    elif change == "primary_collision":
        payload["commands"]["ask"]["primary_name"] = "erase"
    elif change == "primary_custom_alias":
        payload["commands"]["ask"]["primary_name"] = "greeting"
    elif change == "primary_duplicate_alias":
        payload["commands"]["followage"].update(primary_name="destiny", aliases=["destiny"])
    elif change == "primary_empty":
        payload["commands"]["followage"]["primary_name"] = ""
    elif change == "primary_invalid":
        payload["commands"]["followage"]["primary_name"] = "two words"
    elif change == "primary_case":
        payload["commands"]["followage"]["primary_name"] = "ASK"
    elif change == "collision":
        payload["commands"]["followage"]["aliases"] = ["ask"]
    elif change == "custom_collision":
        payload["custom_commands"][0]["name"] = "followage"
    elif change == "privacy_collision":
        payload["custom_commands"][0]["aliases"] = ["optout"]
    elif change == "invalid_template":
        payload["custom_commands"][0]["responses"] = ["{__import__}"]
    elif change == "unknown_field":
        payload["api_key"] = "must not import"
    elif change == "invalid_bool":
        payload["ai"]["memory_enabled"] = 1
    elif change == "invalid_language":
        payload["ai"]["response_language"]["mode"] = "untrusted"
    elif change == "invalid_models":
        payload["ai"]["selected_model"] = "../../model"
    elif change == "bad_regex":
        payload["filters"]["patterns"] = ["["]
    elif change == "unknown_personality":
        payload["personalities"]["active_personality"] = "Missing"
    elif change == "duplicate_personality":
        payload["personalities"]["overrides"]["PORTABLE"] = "conflict"
    elif change == "duplicate_block":
        payload["blocked_users"].append(payload["blocked_users"][0])
    elif change == "invalid_id":
        payload["blocked_users"][0]["twitch_user_id"] = "not an ID"
    elif change == "duplicate_trigger":
        payload["triggers"].append(payload["triggers"][0])
    before = file_state(transfer)
    with pytest.raises((ValueError, TypeError)):
        transfer.preview(pack_configuration(payload))
    assert file_state(transfer) == before


@pytest.mark.parametrize("failure", ["backup", "stage", "replace", "publish"])
async def test_failure_restores_disk_and_unsaved_runtime_exactly(profiles, failure, monkeypatch):
    source = profiles("source")
    seed(source)
    target = profiles("target")
    assert ApplicationManagement(source.app, source.settings).save_auto_replies({"mentions": True})["ok"]
    target.state.apply_profile_instructions("Keep unsaved destination")
    before = file_state(target)
    active = target.snapshot()
    encoded = source.export()["archive_base64"]
    token = target.preview(encoded)["preview_token"]
    if failure == "publish":
        original_publish = target.publish

        def fail_after_publication(*args):
            original_publish(*args)
            raise OSError("synthetic publication failure")

        monkeypatch.setattr(target, "publish", fail_after_publication)
    elif failure in ("backup", "stage"):
        monkeypatch.setattr(target, {"backup": "write_new", "stage": "stage", "publish": "publish"}[failure],
                            lambda *args: (_ for _ in ()).throw(OSError("synthetic failure")))
    else:
        original = os.replace
        count = 0

        def fail_once(source, destination):
            nonlocal count
            count += 1
            if count == 4:
                raise OSError("synthetic replacement failure")
            return original(source, destination)

        monkeypatch.setattr("app.configuration_transfer.os.replace", fail_once)
    with pytest.raises(OSError):
        target.apply(encoded, token, True)
    assert file_state(target) == before
    assert target.snapshot() == active
    assert not list(target.config.rglob(".configuration-*"))


async def test_future_or_corrupt_destination_refuses_overwrite(profiles):
    transfer = profiles("profile")
    encoded = transfer.export()["archive_base64"]
    for contents in ('{"version":999}', 'corrupt JSON'):
        transfer.settings._section.path.write_text(contents)
        token = transfer.preview(encoded)["preview_token"]
        before = file_state(transfer)
        with pytest.raises((ValueError, TypeError)):
            transfer.apply(encoded, token, True)
        assert file_state(transfer) == before


async def test_symlink_destination_is_rejected(profiles, tmp_path):
    transfer = profiles("profile")
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    try:
        transfer.custom._section.path.symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    with pytest.raises(ValueError):
        transfer.preview(transfer.export()["archive_base64"])
    assert outside.read_text() == "{}"


@pytest.mark.parametrize("value", ["\\ud800", "\\udfff"])
async def test_invalid_unicode_is_rejected_before_writes(profiles, value):
    transfer = profiles("profile")
    payload, _, _ = unpack_configuration(transfer.export()["archive_base64"])
    payload["personalities"]["profile_instructions"] = json.loads('"' + value + '"')
    before = file_state(transfer)
    with pytest.raises(ValueError):
        transfer.preview(pack_configuration(payload))
    assert file_state(transfer) == before


async def test_deflated_compatible_archive_and_saved_edit_after_import(profiles):
    source = profiles("source")
    seed(source)
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(source.export()["archive_base64"]))) as archive:
        encoded = zip_bytes([(name, archive.read(name)) for name in archive.namelist()], zipfile.ZIP_DEFLATED)
    target = profiles("target")
    token = target.preview(encoded)["preview_token"]
    target.apply(encoded, token, True)
    # Imported collections continue to use ordinary edits/persistence, including
    # aliases, permission floors and custom command IDs; no parallel store exists.
    target.custom.save({**target.custom.get_by_name("hello").to_json(), "responses": ["Edited {sender}"]})
    target.state.save_ai_personality("Portable", "Edited style")
    target.state.set_ai_enabled(False)
    assert target.custom.get_by_name("hello").responses == ("Edited {sender}",)
    assert target.state.get_ai_personality_prompt("Portable") == "Edited style"
    assert not target.state.ai_enabled


async def test_legacy_command_archive_defaults_to_factory_primary_names(profiles):
    source, target = profiles("legacy-source"), profiles("legacy-target")
    seed(source)
    payload, _, _ = unpack_configuration(source.export()["archive_base64"])
    for value in payload["commands"].values():
        value.pop("primary_name")
    encoded = pack_configuration(payload)
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    followage = target.state.get_command_settings("followage")
    assert followage.primary_name == "followage"
    assert followage.aliases == ("destiny",) and not followage.enabled
    assert target.state.get_command_settings("ask").primary_name == "ask"


async def test_rollback_storage_failure_retains_exact_original_backups(profiles, monkeypatch):
    source = profiles("source")
    seed(source)
    target = profiles("target")
    target.state.save_profile_instructions("Destination instructions")
    before = file_state(target)
    encoded = source.export()["archive_base64"]
    token = target.preview(encoded)["preview_token"]
    original = os.replace
    count = 0

    def fail_from_fifth(source, destination):
        nonlocal count
        count += 1
        if count >= 5:
            raise OSError("persistent storage failure")
        return original(source, destination)

    monkeypatch.setattr("app.configuration_transfer.os.replace", fail_from_fifth)
    with pytest.raises(OSError, match="rollback needs recovery"):
        target.apply(encoded, token, True)
    backup = next((target.config / "import-backups").iterdir())
    record = json.loads((backup / "manifest.json").read_text())
    for item, data in zip(record["files"], before.values()):
        if data is not None:
            assert (backup / item["backup"]).read_bytes() == data


async def test_unrelated_sections_and_app_policy_fields_are_preserved(profiles):
    transfer = profiles("profile")
    transfer.settings.update_ai_memory(enabled=True)
    path = transfer.settings._section.path
    existing = read_section(path, "app")
    existing["ai"].pop("ask_cooldown_bypass_user_id")
    existing["ai"]["cooldown_bypass_user_id"] = "999"
    write_section(path, "app", existing)
    transfer.settings = AppSettingsStore(transfer.settings._section.file)
    write_section(path, "future_section", {"version": 1, "future_option": "keep"})
    encoded = transfer.export()["archive_base64"]
    token = transfer.preview(encoded)["preview_token"]
    transfer.apply(encoded, token, True)
    assert read_section(path, "future_section")["future_option"] == "keep"
    assert transfer.settings.snapshot().ai.ask_cooldown_bypass_user_id == "999"
    assert read_section(path, "app")["ai"]["ask_cooldown_bypass_user_id"] == "999"
    assert "cooldown_bypass_user_id" not in read_section(path, "app")["ai"]
    assert not transfer.app.services.priority_viewers.allows("200", "999")
    assert "999" not in json.dumps(unpack_configuration(encoded)[0]["ai"])


async def test_role_cooldowns_transfer_and_older_archives_keep_the_destination(profiles):
    source, target = profiles("priority-source"), profiles("priority-target")
    for profile, name, account in ((source, "source_viewer", "777"), (target, "local_viewer", "888")):
        profile.app.services.priority_viewers.save("200", {account: name})
    roles = {"moderator": {"enabled": True, "cooldown_seconds": 15.0},
             "vip": {"enabled": True, "cooldown_seconds": 0.0},
             "subscriber": {"enabled": False, "cooldown_seconds": 0.0}}
    source.app.apply_limits(parse_limits(5, roles))
    encoded = source.export()["archive_base64"]
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    assert asdict(target.app.limits.cooldown_priority) == roles
    assert target.app.settings.cooldown_priority == target.app.limits.cooldown_priority
    assert target.app.channel_config.load("limits")["cooldown_priority"] == roles

    payload, _, _ = unpack_configuration(source.export()["archive_base64"])
    assert "source_viewer" not in json.dumps(payload)
    assert target.app.services.priority_viewers.allows("200", "888")
    assert not target.app.services.priority_viewers.allows("200", "777")
    del payload["cooldown_priority"]  # An archive from 1.7.1 or earlier.
    other = profiles("priority-older")
    other.app.apply_limits(parse_limits(5, {"subscriber": {"enabled": True, "cooldown_seconds": 5}}))
    encoded = pack_configuration(payload)
    other.apply(encoded, other.preview(encoded)["preview_token"], True)
    assert other.app.limits.cooldown_priority.subscriber.enabled


@pytest.mark.parametrize("case", ["cancel", "missing_window", "invalid_extension", "write_failure"])
async def test_native_export_cancel_and_errors_preserve_destination(profiles, monkeypatch, case):
    import webview

    transfer = profiles("desktop")
    destination = transfer.config.parent / "portable.zip"
    destination.write_bytes(b"existing destination")
    bridge = WebUIBridge(type("Host", (), {"application": transfer.app})(), app_settings=transfer.settings)
    monkeypatch.setattr(bridge, "_wait_for_backend", lambda coroutine, **_: (coroutine.close(), transfer.export())[1])
    dialogs = []

    def dialog(*args, **kwargs):
        dialogs.append((args, kwargs))
        return None if case == "cancel" else (str(destination if case != "invalid_extension" else destination.with_suffix(".json")),)

    if case != "missing_window":
        bridge._window = type("Window", (), {"create_file_dialog": staticmethod(dialog)})()
    if case == "write_failure":
        monkeypatch.setattr(ConfigurationTransfer, "stage", lambda *args: (_ for _ in ()).throw(OSError("private path sentinel")))
    result = bridge.export_configuration()
    assert result.get("cancelled") is True if case == "cancel" else result["ok"] is False
    if dialogs:
        assert dialogs[0][0] == (webview.FileDialog.SAVE,)
        assert dialogs[0][1]["file_types"] == ("Configuration ZIP (*.zip)",)
    assert destination.read_bytes() == b"existing destination"
    assert "private path sentinel" not in json.dumps(result)
    assert webview.settings["ALLOW_DOWNLOADS"] is False


async def test_bridge_import_shows_the_coded_reason(profiles):
    transfer = profiles("desktop")
    bridge = WebUIBridge(type("Host", (), {"application": transfer.app})(), app_settings=transfer.settings)
    encoded = transfer.export()["archive_base64"]
    preview = await bridge.preview_configuration_import(encoded)
    # A changed profile is reported as such, not as a generic rejected ZIP.
    transfer.app.apply_limits(parse_limits(7, {}))
    result = await bridge.apply_configuration_import(encoded, preview["preview_token"], True)
    assert result["error_code"] == "configuration_transfer.preview_expired_configuration_changed_preview_zip"


async def test_import_uses_normalized_model_values_from_existing_validator(profiles):
    transfer = profiles("profile")
    payload, _, _ = unpack_configuration(transfer.export()["archive_base64"])
    selected, fallback = payload["ai"]["selected_model"], payload["ai"]["fallback_model"]
    payload["ai"].update(selected_model=" " + selected + " ", fallback_model=" " + fallback + " ")
    encoded = pack_configuration(payload)
    transfer.apply(encoded, transfer.preview(encoded)["preview_token"], True)
    assert transfer.app.settings.gemini_model == selected
    assert transfer.app.settings.gemini_fallback_model == fallback
    assert transfer.settings.snapshot().ai.providers["gemini"] == AIModelPair(selected, fallback)


@pytest.mark.parametrize("old_format", [False, True])
async def test_desktop_import_preserves_destination_server_availability(profiles, old_format):
    source = profiles("desktop")
    seed(source)
    target = profiles("server")
    seed(target)  # Same names, independently created custom UUIDs.
    target.state.server_runtime = True
    target.state.apply_command_settings("ask", stream_availability="live_only")
    existing = target.custom.get_by_name("hello")
    target.custom.save({**existing.to_json(), "stream_availability": "offline_only"})
    encoded = source.export()["archive_base64"]
    payload, _, _ = unpack_configuration(encoded)
    assert "stream_availability" not in payload["commands"]["ask"]
    assert "stream_availability" not in payload["custom_commands"][0]
    if old_format:
        # Old format-1 archives also lack the optional new field.
        encoded = pack_configuration(payload)
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    assert target.state.get_command_settings("ask").stream_availability == "live_only"
    assert target.custom.get_by_name("greeting").stream_availability == "offline_only"
    replacement = build_application(target.app.settings)
    try:
        assert replacement.services.runtime_state.get_command_settings("ask").stream_availability == "live_only"
        assert replacement.custom_commands.get_by_name("hello").stream_availability == "offline_only"
        assert not replacement.services.runtime_state.server_runtime
        assert replacement.services.runtime_state.command_stream_available("live_only")
    finally:
        await replacement.shutdown()


async def test_server_export_transfers_explicit_anytime_and_restrictions(profiles):
    source = profiles("server-source")
    seed(source)
    source.state.server_runtime = True
    source.state.apply_command_settings("ask", stream_availability="live_only")
    target = profiles("server-target")
    seed(target)
    target.state.server_runtime = True
    existing = target.custom.get_by_name("hello")
    target.custom.save({**existing.to_json(), "stream_availability": "offline_only"})
    encoded = source.export()["archive_base64"]
    payload, _, _ = unpack_configuration(encoded)
    assert payload["commands"]["ask"]["stream_availability"] == "live_only"
    assert payload["custom_commands"][0]["stream_availability"] == "anytime"
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    assert target.state.get_command_settings("ask").stream_availability == "live_only"
    assert target.custom.get_by_name("hello").stream_availability == "anytime"
    # Server ZIPs also load on Desktop without enabling Server enforcement.
    target.state.server_runtime = False
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    assert target.state.command_stream_available("live_only")


async def test_restrictions_transfer_on_request_without_private_notes(profiles):
    source, target = profiles("restricted-desktop"), profiles("restricted-server")
    def restrict(transfer, note, user_id, channel_id="200"):
        store = transfer.app.services.command_restrictions
        store.save({"username": "viewer", "command_ids": ["ask"], "expires_at": None, "note": note,
                    "scope": "channel" if channel_id else "global_ai"},
                   channel_id=channel_id, user_id=user_id, valid_command_ids={"ask"})
        return store._path.read_bytes()
    restrict(source, "SOURCE PRIVATE NOTE", "123")
    restrict(target, "OTHER CHANNEL NOTE", "789", channel_id="300")
    original = restrict(target, "DESTINATION PRIVATE NOTE", "456")
    encoded = source.export()["archive_base64"]
    payload, _, _ = unpack_configuration(encoded)
    assert "SOURCE PRIVATE NOTE" not in json.dumps(payload)
    assert [(rule["twitch_user_id"], rule["channel_id"]) for rule in payload["restrictions"]] == [("123", None)]
    store = target.app.services.command_restrictions
    others = [name for name in GROUPS if name != "restrictions"]
    preview = target.preview(encoded)
    assert "restrictions" in {section["name"] for section in preview["sections"]}
    target.apply(encoded, preview["preview_token"], True, others)
    assert store._path.read_bytes() == original
    preview = target.preview(encoded)
    target.apply(encoded, preview["preview_token"], True, ["restrictions"])
    # The loaded channel's rules are replaced; another channel keeps its own.
    assert store.match("200", "123", "ask") and not store.match("200", "456", "ask")
    assert [rule.note for rule in store.list() if rule.channel_id == "300"] == ["OTHER CHANNEL NOTE"]
    assert "SOURCE PRIVATE NOTE" not in store._path.read_text()
    payload["command_restrictions"] = [{"note": "INJECTED NOTE"}]
    with pytest.raises(ValueError):
        target.preview(pack_configuration(payload))


async def test_restrictions_import_without_a_channel_and_join_the_first_channel(profiles):
    source = profiles("server-source")
    source.app.services.command_restrictions.save(
        {"username": "viewer", "command_ids": ["ask"], "expires_at": None, "note": "", "scope": "channel"},
        channel_id="200", user_id="123", valid_command_ids={"ask"})
    encoded = source.export()["archive_base64"]
    target = profiles("fresh-desktop", channel_user_id="")
    target.apply(encoded, target.preview(encoded)["preview_token"], True)
    store = target.app.services.command_restrictions
    assert [(rule.twitch_user_id, rule.channel_id) for rule in store.list()] == [("123", None)]
    assert store.match("200", "123", "ask")
    # Unassigned rules travel on to the next profile.
    assert [rule["twitch_user_id"] for rule in unpack_configuration(
        target.export(None, ["restrictions"])["archive_base64"])[0]["restrictions"]] == ["123"]
    # Connecting a channel assigns the unassigned rules to it.
    store.migrate_ai_blocks(target.app.services.ai_user_blocks, "555")
    assert [rule.channel_id for rule in store.list()] == ["555"]


async def test_channel_without_valid_auto_replies_stays_off_and_preserves_recovery(profiles):
    transfer = profiles("auto-migration")
    panel = ApplicationManagement(transfer.app, transfer.settings)
    config = transfer.channel_file
    assert not transfer.app.dispatcher.auto_replies.settings.enabled
    raw = {**config.read(), "auto_replies": {"version": 1, "mentions": True}}
    config.path.write_text(json.dumps(raw), encoding="utf-8")
    panel.select_command_set("300")
    panel.select_command_set("200")
    settings = panel.get_auto_replies()["settings"]
    assert settings["mentions"] and settings["web_search"] is False
    assert config.read() == raw
    for version in (1, 2, 3):
        raw = {**config.read(), "auto_replies": {"version": version, "mentions": True, "max_replies": 31}}
        config.path.write_text(json.dumps(raw), encoding="utf-8")
        before = config.path.read_bytes()
        panel.select_command_set("300")
        panel.select_command_set("200")
        assert not transfer.app.dispatcher.auto_replies.settings.enabled and config.path.read_bytes() == before
        assert panel.save_auto_replies({"mentions": True})["ok"] == (version < 3)
        if version < 3:
            assert any(path.read_bytes() == before for path in config.path.parent.glob("*.recovery"))
        else:
            assert config.path.read_bytes() == before


@pytest.mark.parametrize("limits", [(60, 2, 300, 180), (20, 3, 120, 60), (10, 6, 120, 30), (21, 3, 120, 60)])
async def test_v1_auto_replies_keep_preset_and_custom_limits_on_save_and_import(profiles, limits):
    transfer = profiles("auto-v1")
    panel = ApplicationManagement(transfer.app, transfer.settings)
    config = transfer.channel_file
    fields = ("channel_cooldown_seconds", "max_replies", "period_seconds", "viewer_cooldown_seconds")
    old = dict(zip(fields, limits), random_enabled=True, chance_percent=12, keywords=["hello"])
    raw = {**config.read(), "auto_replies": {"version": 1, **old}}
    config.path.write_text(json.dumps(raw), encoding="utf-8")
    panel.select_command_set("300")
    panel.select_command_set("200")
    settings = panel.get_auto_replies()["settings"]
    assert settings.items() >= old.items() and settings["random_mode"] == "skip"
    assert config.read() == raw
    before = config.path.read_bytes()
    assert panel.save_auto_replies({**settings, "random_mode": "answer"})["ok"]
    assert config.load("auto_replies") == {"version": 2, **settings, "random_mode": "answer"}
    assert any(path.read_bytes() == before for path in config.path.parent.glob("*.recovery"))
    archive = pack_configuration({"auto_replies": old})
    transfer.apply(archive, transfer.preview(archive)["preview_token"], True)
    assert config.load("auto_replies") == {"version": 2, **settings}


async def test_auto_replies_optional_channel_transfer_and_adoption(profiles):
    source, target = profiles("auto-source"), profiles("auto-target", channel_user_id="")
    panel = ApplicationManagement(source.app, source.settings)
    assert "auto_replies" not in source.channel_file.read()
    assert panel.save_auto_replies({"mentions": True, "keywords": ["wow"], "web_search": True})["ok"]
    assert panel.select_command_set("300")["ok"]
    assert panel.save_auto_replies({"replies": True})["ok"]
    encoded = source.export("200", ["auto_replies"])["archive_base64"]
    assert panel.get_auto_replies()["settings"]["replies"]
    preview = target.preview(encoded)
    section, = preview["sections"]
    assert section["channel"] and section["incoming_count"] == 1 and section["current_count"] == 0
    target.apply(encoded, preview["preview_token"], True)
    target.app.use_channel("400")
    settings = target.app.dispatcher.auto_replies.settings
    assert settings.mentions and not settings.replies and settings.keywords == ["wow"] and settings.web_search
    for groups in (["limits"], None):
        archive = source.export(groups=None if groups else ["limits"])["archive_base64"]
        target.apply(archive, target.preview(archive)["preview_token"], True, groups)
        assert target.channel_file.load("auto_replies") == settings.payload()
    with pytest.raises(ValueError):
        target.preview(pack_configuration({"auto_replies": {"ignored_logins": ["@Foo", "foo"]}}))
    with pytest.raises(ValueError):
        target.preview(pack_configuration({"auto_replies": {"web_search": 1}}))
    with pytest.raises(ValueError):
        target.preview(pack_configuration({"auto_replies": {"random_mode": "unknown"}}))
    assert panel.copy_command_set("200", True, "300")["ok"]
    panel.select_command_set("200")
    assert panel.get_auto_replies()["settings"]["replies"]


async def test_filters_import_keeps_unsaved_settings_out_of_later_saves(profiles):
    target = profiles("partial")
    state = target.state
    original = state.get_command_settings("followage")
    state.apply_command_settings("followage", enabled=not original.enabled)
    state.apply_profile_instructions("Temporary instructions")
    encoded = profiles("source").export()["archive_base64"]
    target.apply(encoded, target.preview(encoded)["preview_token"], True, ["filters"])
    assert state.get_command_settings("followage").enabled != original.enabled
    assert state.profile_instructions == "Temporary instructions"
    other = state.get_command_settings("ask")
    state.save_command_settings("ask", enabled=not other.enabled, cooldown=other.cooldown, permission=other.permission)
    state.create_ai_personality("Saved", "Be brief.")
    restored = profiles("partial").state
    assert restored.get_command_settings("ask").enabled != other.enabled
    assert restored.get_command_settings("followage") == original
    assert restored.profile_instructions != "Temporary instructions"


async def test_import_resets_scheduler_only_for_selected_announcements(profiles, monkeypatch):
    from unittest.mock import Mock
    target = profiles("scheduler")
    reset = Mock()
    monkeypatch.setattr(target.app.announcement_scheduler, "reset", reset)
    encoded = target.export()["archive_base64"]
    for groups in (["filters"], ["announcements"]):
        target.apply(encoded, target.preview(encoded)["preview_token"], True, groups)
        assert reset.call_count == int("announcements" in groups)


async def test_export_does_not_install_defaults_in_another_set(profiles):
    transfer = profiles("readonly")
    other = transfer.channel_file.root / "300"
    other.mkdir()
    config = other / "config.json"
    original = json.dumps({"schema_version": CONFIG_VERSION}).encode()
    config.write_bytes(original)
    payload, _, _ = unpack_configuration(transfer.export("300")["archive_base64"])
    assert config.read_bytes() == original
    assert list(other.iterdir()) == [config]
    assert payload["custom_commands"] == []


async def test_export_never_redirects_concurrent_count(profiles, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    transfer = profiles("counter")
    panel = ApplicationManagement(transfer.app, transfer.settings)
    transfer.custom.save({"name": "shared", "enabled": True, "responses": ["{count}"], "permission": "USER",
                          "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    identifier = transfer.custom.get_by_name("shared").id
    assert panel.select_command_set("300")["ok"]
    assert panel.select_command_set("200")["ok"]
    assert panel.copy_command_set("300", True, "200")["ok"]
    locked = transfer.locked
    with ThreadPoolExecutor(max_workers=1) as pool:
        def count_before_snapshot():
            pool.submit(transfer.custom.change_count, identifier).result(timeout=5)
            return locked()
        monkeypatch.setattr(transfer, "locked", count_before_snapshot)
        payload, _, _ = unpack_configuration(transfer.export("300", ["commands"])["archive_base64"])
    assert next(item for item in payload["custom_commands"] if item["id"] == identifier).get("count", 0) == 0
    assert transfer.custom.get_by_name("shared").count == 1
    assert panel.select_command_set("300")["ok"]
    assert transfer.custom.get_by_name("shared").count == 0
    assert panel.select_command_set("200")["ok"]
    assert transfer.custom.get_by_name("shared").count == 1


async def test_export_picks_a_channel_and_sections_and_import_keeps_the_rest(profiles):
    source, target = profiles("sections-source"), profiles("sections-target")
    source.custom.save({"name": "fromsource", "enabled": True, "responses": ["Hi"], "permission": "USER",
                        "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    management = ApplicationManagement(source.app, source.settings)
    management.select_command_set("300")
    source.custom.save({"name": "otherchannel", "enabled": True, "responses": ["Hi"], "permission": "USER",
                        "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    assert management.set_reply_interval(7)["ok"]
    source.app.services.filter_manager.replace_blocked_words(["appliedunsaved"])
    # Export the connected channel's commands while another set stays loaded.
    payload, _, _ = unpack_configuration(source.export("200", ["commands", "limits"])["archive_base64"])
    assert set(payload) == {"commands", "custom_commands", "cooldown_priority", "reply_interval"}
    assert {item["name"] for item in payload["custom_commands"]} >= {"fromsource"}
    assert "otherchannel" not in {item["name"] for item in payload["custom_commands"]}
    assert payload["reply_interval"] == 5
    assert source.channel_file.key == "300" and source.custom.get_by_name("otherchannel") is not None
    assert not source.app.services.filter_manager.filter_message("appliedunsaved")
    # A load that fails half way puts the previous set back instead of mixing two channels.
    reload = source.app.message_triggers.reload
    source.app.message_triggers.reload = lambda: (_ for _ in ()).throw(OSError())
    with pytest.raises(OSError):
        source.app.load_command_set("200")
    source.app.message_triggers.reload = reload
    assert source.channel_file.key == "300" and source.custom.get_by_name("otherchannel") is not None
    assert source.custom.get_by_name("fromsource") is None
    # A counter saved after a switch it raced must not write this set into the other channel.
    other = source.custom.get_by_name("otherchannel")
    source.channel_file.key = "200"
    with pytest.raises(ValueError):
        source.custom.change_count(other.id)
    source.channel_file.key = "300"
    with pytest.raises(ValueError):
        source.export("999", None)
    with pytest.raises(ValueError):
        source.export(None, [])

    target.custom.save({"name": "keepme", "enabled": True, "responses": ["Hi"], "permission": "USER",
                        "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    target.state.save_profile_instructions("Destination instructions.")
    encoded = source.export(None, None)["archive_base64"]
    filter_file = target.channel_file.filters / FILTER_NAMES[0]
    filter_file.parent.mkdir(parents=True, exist_ok=True)
    filter_file.write_text("# kept comment\n", encoding="utf-8")
    profile_bytes = target.config_file.path.read_bytes()
    preview = target.preview(encoded)
    target.apply(encoded, preview["preview_token"], True, ["limits"])
    assert target.app.limits.reply_interval_seconds == 7
    # Unselected groups keep their files byte for byte, comments included.
    assert filter_file.read_text(encoding="utf-8") == "# kept comment\n"
    assert target.config_file.path.read_bytes() == profile_bytes
    assert target.custom.get_by_name("keepme") is not None
    assert target.state.profile_instructions == "Destination instructions."
    # A partial archive keeps every section it does not carry.
    partial = pack_configuration(unpack_configuration(source.export(None, ["commands"])["archive_base64"])[0])
    preview = target.preview(partial)
    assert [section["name"] for section in preview["sections"]] == ["commands"]
    target.apply(partial, preview["preview_token"], True)
    assert target.custom.get_by_name("otherchannel") is not None and target.custom.get_by_name("keepme") is None
    assert target.state.profile_instructions == "Destination instructions."
    assert target.app.limits.reply_interval_seconds == 7


async def test_channel_switch_loads_that_channels_commands_reactions_announcements_and_filters(profiles):
    transfer = profiles("channels")
    app, state = transfer.app, transfer.state
    state.save_builtin_enabled("followage", False)
    state.save_profile_instructions("Profile instructions.")
    transfer.custom.save({"name": "hello", "enabled": True, "responses": ["Hi {sender}!"], "permission": "USER",
                          "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    transfer.triggers.save([{"id": "hello", "enabled": True, "match_mode": "exact", "text": "hello",
                             "case_sensitive": False, "probability": 1, "cooldown_seconds": 5,
                             "responses": ["Welcome"]}])
    transfer.announcements.save([{"name": "First", "enabled": True, "messages": ["First channel"],
                                  "message_mode": "single", "interval_seconds": 600, "min_messages": 0,
                                  "stream_availability": "anytime"}])
    save_filter_settings(app.services.filter_manager, validate_filter_input(
        {"words": ["firstword"], "phrases": [], "patterns": []}), app.filters_directory)
    first = transfer.snapshot()

    app.use_channel("300")
    second = transfer.snapshot()
    assert [item["name"] for item in second["custom_commands"]] == ["fate"]  # Defaults of a new channel.
    assert second["commands"]["followage"]["enabled"] is True
    assert second["announcements"] == [] and all(item["id"] != "hello" for item in second["triggers"])
    assert "firstword" not in second["filters"]["words"]
    assert second["personalities"] == first["personalities"]  # Personalities stay profile-wide.
    transfer.custom.save({"name": "only300", "enabled": True, "responses": ["Hi"], "permission": "USER",
                          "per_user_seconds": 0, "global_seconds": 0, "aliases": []})

    app.use_channel("200")
    assert transfer.snapshot() == first
    app.use_channel("300")
    assert transfer.custom.get_by_name("only300") is not None
    assert transfer.custom.get_by_name("hello") is None


async def test_command_set_picker_keeps_another_channels_set_until_the_connected_channel_changes(profiles):
    transfer = profiles("picker")
    management = ApplicationManagement(transfer.app, transfer.settings)
    transfer.custom.save({"name": "home", "enabled": True, "responses": ["Hi"], "permission": "USER",
                          "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    assert management.select_command_set("../200")["ok"] is False

    result = management.select_command_set("300")
    assert (result["active"], result["connected"]) == ("300", "200")
    assert management.get_app_status()["command_set"] == "300"
    assert transfer.custom.get_by_name("home") is None
    transfer.custom.save({"name": "guest", "enabled": True, "responses": ["Hi"], "permission": "USER",
                          "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    assert management.set_reply_interval(9)["ok"]

    restarted = build_application(transfer.app.settings)
    try:
        assert restarted.channel_config.key == "300" and restarted.settings.reply_interval_seconds == 9
        restarted.use_channel("400")
        assert restarted.channel_config.key == "400"
        restarted.use_channel("200")
        assert restarted.custom_commands.get_by_name("home") is not None
    finally:
        await restarted.shutdown()

    bridge = WebUIBridge(type("Host", (), {"application": transfer.app})(), app_settings=transfer.settings)
    for arguments in ({}, {"source": None}):
        assert not bridge.call("copy_command_set", {"target": "200", "confirmed": True, **arguments})["ok"]
        assert not list(transfer.config.glob("backup-channels-200*"))
    assert management.copy_command_set("200", False, "300")["ok"] is False
    assert management.copy_command_set("300", True, "300")["ok"] is False  # The loaded set itself.
    # The confirmed source must still be the loaded set.
    assert management.copy_command_set("200", True, "200")["error_code"] == "management.command_set_changed_review_copy"
    restrictions = transfer.restrictions
    restrictions.save({"username": "guestviewer", "command_ids": [], "expires_at": None, "note": "", "scope": "channel"},
                      channel_id="300", user_id="555", valid_command_ids=set())
    assert restrictions.set_channel == "300"
    assert management.get_command_restrictions()["channel_id"] == "300"
    assert management.copy_command_set("200", True, "300")["ok"]
    assert list(transfer.config.glob("backup-channels-200*"))
    management.select_command_set("200")
    assert transfer.custom.get_by_name("guest") is not None and transfer.custom.get_by_name("home") is None
    assert management.get_reply_interval()["seconds"] == 9
    assert transfer.app.services.twitch.output_limiter.interval == 9
    assert restrictions.set_channel == "200" and restrictions.match("200", "555", "ping")
    assert [row["channel_id"] for row in management.get_command_restrictions()["restrictions"]] == ["200"]

    # A migrated username-only AI block copies as a rule the next start still loads,
    # and a failed restriction write puts the replaced set back.
    from uuid import uuid4
    from app.command_restrictions import CommandRestriction, CommandRestrictionStore
    restrictions._save((*restrictions._rules, CommandRestriction(
        uuid4().hex, "200", None, "oldname", ("ask",), None, "", legacy_ai=True)))
    assert management.copy_command_set("300", True, "200")["ok"]
    assert [rule.username for rule in CommandRestrictionStore(restrictions._path).list()
            if rule.channel_id == "300"] == ["guestviewer", "oldname"]
    marker = transfer.app.channel_config.root / "300" / "marker"
    marker.write_text("kept", encoding="utf-8")
    before = restrictions._rules
    restrictions._write = lambda *args: (_ for _ in ()).throw(OSError())
    assert management.copy_command_set("300", True, "200")["ok"] is False
    assert marker.read_text(encoding="utf-8") == "kept" and restrictions._rules == before


async def test_a_1_7_1_profile_upgrades_into_the_connected_channel_without_losses(profiles):
    from app.config.profile_settings import apply_twitch_app_settings

    transfer = profiles("upgrade-1-7-1")
    seed(transfer)
    transfer.state.save_builtin_enabled("followage", False)
    transfer.state.save_profile_instructions("Profile instructions.")
    transfer.announcements.save([{"name": "Rules", "enabled": True, "messages": ["Be kind"], "message_mode": "single",
                                  "interval_seconds": 600, "min_messages": 0, "stream_availability": "anytime"}])
    save_filter_settings(transfer.app.services.filter_manager, validate_filter_input(
        {"words": ["oldword"], "phrases": [], "patterns": []}), transfer.channel_file.filters)
    transfer.restrictions.save({"username": "viewer", "command_ids": ["ping"], "expires_at": None, "note": "Kept note"},
                               channel_id="200", user_id="555", valid_command_ids={"ping"})
    config, channels = transfer.config, transfer.channel_file.root
    # Rebuild the 1.7.1 layout: channel sections and filters lived in the profile itself,
    # limits in its app settings.
    channel_sections = json.loads((channels / "200" / "config.json").read_text(encoding="utf-8"))
    channel_sections.pop("schema_version")
    document = json.loads((config / "config.json").read_text(encoding="utf-8"))
    document["app"] = {**document.get("app", {"version": 1}), "chat": {"reply_interval_seconds": 9},
                       "cooldown_priority": {"moderator": {"enabled": True, "cooldown_seconds": 30.0}}}
    (config / "config.json").write_text(json.dumps({**document, **channel_sections}), encoding="utf-8")
    shutil.copytree(channels / "200" / "filters", config / "filters", dirs_exist_ok=True)
    shutil.rmtree(channels)
    old_profile = (config / "config.json").read_bytes()
    restrictions = (config / "command_restrictions.json").read_bytes()

    settings = apply_twitch_app_settings(transfer.app.settings, AppSettingsStore(ConfigFile(config / "config.json")).snapshot())
    upgraded = build_application(settings)
    try:
        assert upgraded.channel_config.key == "200"
        assert upgraded.custom_commands.get_by_name("greeting").name == "hello"
        assert not upgraded.services.runtime_state.get_command_settings("followage").enabled
        assert upgraded.services.runtime_state.profile_instructions == "Profile instructions."
        assert [item.id for item in upgraded.message_triggers.list()] == ["hello"]
        assert [item.name for item in upgraded.announcements.list()] == ["Rules"]
        upgraded._load_filters()
        assert not upgraded.services.filter_manager.evaluate_message("oldword").allowed
        assert upgraded.services.command_restrictions.match("200", "555", "ping").note == "Kept note"
        assert upgraded.settings.reply_interval_seconds == 9
        assert upgraded.services.twitch.output_limiter.interval == 9
        assert upgraded.settings.cooldown_priority.moderator.cooldown_seconds == 30
        assert old_profile in [path.read_bytes() for path in config.glob("backup-channels*/config.json")]
        # Earlier rules stay; a still unmigrated AI block becomes a rule of this channel.
        assert {rule.id for rule in upgraded.services.command_restrictions.list()} >= {
            rule["id"] for rule in json.loads(restrictions)["restrictions"]}
        assert upgraded.services.command_restrictions.match("200", "12345", "ask", "blocked_viewer")
        assert not (config / "filters").exists()
    finally:
        await upgraded.shutdown()
