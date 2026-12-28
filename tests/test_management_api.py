"""Private HTTP integration against synthetic profiles and the real shared core."""

import asyncio
import hashlib
import json
import logging
import os
import socket
import ssl
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from app.headless import HeadlessLogFilter
from aiohttp import web

from app import headless
from app.app_settings import AppSettings, AppSettingsStore
from app.bot_runtime import BotRuntime
from app.config.profile_settings import apply_ai_app_settings
from app.config.settings import Settings
from app.container import build_application
from app.management_api import ManagementAPI, ManagementConfig, load_management_token
from app.operations import CHANNEL_WRITES
from app.runtime_paths import RuntimePaths, prepare_runtime_data
from app.utils.logging import RecentLogBuffer, OperatorActivityHandler, event_metadata
from app.services.contracts import AIGenerationDetails, AIReply
from app.config_file import ConfigFile


TOKEN = "synthetic_management_token_" + "x" * 32
REMOTE_ORIGIN = "https://server.example-tailnet.ts.net"


@pytest.fixture(autouse=True)
def private_profile(tmp_path, monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    for name in ("HEETKIT_MANAGEMENT_TOKEN", "HEETKIT_MANAGEMENT_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HEETKIT_DATA_DIR", str(tmp_path / "profile"))
    async def no_network(*args, **kwargs):
        raise AssertionError("External network is forbidden in management tests")
    monkeypatch.setattr("httpx.AsyncClient.send", no_network)
    async def no_lookup(*args):
        return None
    monkeypatch.setattr("app.services.twitch.TwitchAPIService.resolve_user_id", no_lookup)


def settings():
    paths = RuntimePaths.default()
    value = Settings(twitch_client_id="synthetic-client", twitch_client_secret="private-client-sentinel",
        twitch_bot_username="syntheticbot", twitch_bot_user_id="100",
        twitch_channel="syntheticchannel", twitch_channel_user_id="200",
        twitch_token_file=str(paths.tokens), database_url="sqlite+aiosqlite:///" + str(paths.database))
    prepare_runtime_data(value.database_url)
    paths.tokens.write_text(json.dumps({"100": {"token": "synthetic-access", "refresh": "synthetic-refresh"}}), encoding="utf-8")
    return value


@pytest.fixture
async def api(unused_tcp_port):
    app = build_application(settings())
    AppSettingsStore(ConfigFile(RuntimePaths.default().config_file)).update_operation_mode("manual")
    runtime = BotRuntime(app, logging.getLogger("test"), headless=True)
    await runtime.startup()
    server = ManagementAPI(runtime, ManagementConfig(TOKEN, port=unused_tcp_port), RecentLogBuffer())
    await server.start()
    async with aiohttp.ClientSession(headers={"Authorization": "Bearer " + TOKEN}, trust_env=False) as client:
        async def call(method, path, **kwargs):
            if method == "POST" and path.startswith("/v1/ops/") and "json" not in kwargs and "data" not in kwargs:
                kwargs["json"] = {}
            if path.removeprefix("/v1/ops/") in CHANNEL_WRITES and isinstance(kwargs.get("json"), dict):
                kwargs["json"] = {"expected_command_set": "200", **kwargs["json"]}
            async with client.request(method, f"http://127.0.0.1:{unused_tcp_port}" + path, **kwargs) as response:
                return response.status, await response.json(), response.headers
        yield server, call
    await server.close()
    await runtime.shutdown()


async def test_authentication_origin_host_and_private_surface(api):
    server, call = api
    for headers, expected in [
        ({"Authorization": ""}, 401),
        ({"Authorization": "Bearer wrong"}, 401),
        ({"Origin": "http://evil.test"}, 403),
        ({"Origin": "null"}, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Host": "evil.test"}, 403),
    ]:
        status, body, _ = await call("POST", "/v1/ops/get_app_status", headers=headers)
        assert status == expected
        assert TOKEN not in json.dumps(body)
    status, body, headers = await call("POST", "/v1/ops/get_app_status")
    assert status == 200 and body["account"] == "syntheticbot"
    state = server.runtime.application.services.runtime_state
    for degraded in (True, False):
        state.set_raid_subscription_degraded(degraded)
        assert (await call("POST", "/v1/ops/get_snapshot"))[1]["status"]["raid_subscription_degraded"] is degraded
    assert headers["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in headers
    for path in ("/v1/ops/get_credentials", "/v1/ops/_backend", "/v1/ops/open_profile_folder", "/v1/ops/not_an_operation"):
        assert (await call("POST", path, json={}))[0] == 404
    assert (await call("OPTIONS", "/v1/ops/get_app_status"))[0] == 405
    assert (await call("GET", "/v1/ops/get_app_status?token=secret"))[0] == 400
    for path in ("/v1/ops/get_ai_provider_settings", "/v1/ops/get_diagnostics"):
        _, body, _ = await call("POST", path)
        assert "private-client-sentinel" not in json.dumps(body)
        assert TOKEN not in json.dumps(body)


@pytest.mark.parametrize("operation,payload,field", [
    ("copy_command_set", {"target": "300", "confirmed": True}, "source"),
    ("save_announcements", {"announcements": []}, "revision"),
])
@pytest.mark.parametrize("null", [False, True])
async def test_required_edit_preconditions(api, operation, payload, field, null):
    _, call = api
    arguments = {**payload, field: None} if null else payload
    assert (await call("POST", f"/v1/ops/{operation}", json=arguments))[0] == 400


async def test_announcements_authenticated_settings_status_and_shared_monitor(api):
    from app.announcements import AnnouncementStore
    from uuid import uuid4
    server, call = api
    assert (await call("POST", "/v1/ops/get_announcements", headers={"Authorization": ""}))[0] == 401
    loaded = (await call("POST", "/v1/ops/get_announcements"))[1]
    assert loaded["ok"] and loaded["announcements"] == [] and len(loaded["revision"]) == 64
    raw = {"id": str(uuid4()), "name": "Community", "enabled": True, "messages": ["Join us"],
        "message_mode": "single", "interval_seconds": 60, "min_messages": 1,
        "stream_availability": "live_only", "delivery_mode": "highlighted"}
    assert (await call("POST", "/v1/ops/save_announcements", json={"announcements": [raw], "revision": loaded["revision"]}))[1]["ok"]
    _, conflict, _ = await call("POST", "/v1/ops/save_announcements",
                                 json={"announcements": [], "revision": loaded["revision"]})
    assert conflict["error_code"] == "announcements.announcements_changed_reload_them_before"
    current = (await call("POST", "/v1/ops/get_announcements"))[1]
    row = current["announcements"][0]
    assert {key: value for key, value in row.items() if key != "status"} == raw
    assert row["status"]["next_run_at"] is None
    assert not server.policy._monitoring  # Manual disconnected does not poll
    saved = AnnouncementStore(server.runtime.application.announcements._section.file)
    assert saved.list()[0].to_json() == raw
    for payload in ({"announcements": [{**raw, "interval_seconds": 1}]},
                    {"announcements": [{**raw, "status": {}}]}, {"announcements": [raw], "extra": True}):
        assert (await call("POST", "/v1/ops/save_announcements", json={**payload, "revision": current["revision"]}))[0] == 400
    # Collection bounds permit more than the ordinary 64 KiB body, still bounded.
    large = [{**raw, "id": str(uuid4()), "messages": ["x" * 450] * 30, "message_mode": "random"} for _ in range(6)]
    assert len(json.dumps({"announcements": large})) > 65536
    assert (await call("POST", "/v1/ops/save_announcements", json={"announcements": large, "revision": current["revision"]}))[1]["ok"]
    current = (await call("POST", "/v1/ops/get_announcements"))[1]
    assert len(current["announcements"]) == 6
    assert (await call("POST", "/v1/ops/save_announcements", json={"announcements": [], "revision": current["revision"]}))[1]["ok"]


async def test_analytics_private_scoped_windows_controls_and_memory_limits(api):
    server, call = api
    app = server.runtime.application
    collector = app.services.analytics
    for path, payload in (("/v1/ops/get_analytics", {"days": 7}), ("/v1/ops/configure_analytics", {"enabled": False}),
                          ("/v1/ops/configure_leaderboard_counting", {"enabled": False}),
                          ("/v1/ops/reset_analytics", {"confirmed": True}), ("/v1/ops/save_ai_memory_limits", {"stored": 10, "context": 2})):
        assert (await call("POST", path, json=payload, headers={"Authorization": ""}))[0] == 401
        assert (await call("POST", path, json=payload, headers={"Origin": "https://evil.test"}))[0] == 403
    assert (await call("POST", "/v1/ops/get_ai_memory_limits", headers={"Authorization": ""}))[0] == 401
    collector.record("command.attempts", channel_id="200", dimension="ping", value=4)
    collector.record("command.success", channel_id="200", dimension="ping", value=1)
    collector.record("command.skipped", channel_id="200", dimension="ping", value=3)
    collector.record("ai.attempts", channel_id="playground", dimension="deepseek/test", value=99)
    collector.record("command.attempts", channel_id="201", dimension="other", value=77)
    await collector.flush()
    for days in (1, 7, 30, 60):
        status, result, _ = await call("POST", "/v1/ops/get_analytics", json={"days": days})
        assert status == 200 and result["ok"] and len(result["series"]) == (24 if days == 1 else days)
        assert result["totals"]["command.attempts"] == 4
        assert result["totals"]["command.skipped"] == 3
        assert "ai.attempts" not in result["totals"]
        assert result["retained_users"] == 0 and result["channel_id"] == "200"
        assert not result["connected"] and "data_start" in result["metadata"]
        assert result["count_chat_messages"] is True
    for payload in ({"days": True}, {"days": 2}, {"days": "7"}, {"channel_id": "201"}, {"days": 7, "extra": 1}):
        assert (await call("POST", "/v1/ops/get_analytics", json=payload))[0] == 400
    for stored, context in ((0, 1), (501, 1), (10, 51), (5, 6), (True, 1), (10, "2")):
        assert (await call("POST", "/v1/ops/save_ai_memory_limits", json={"stored": stored, "context": context}))[0] == 400
    response = await call("POST", "/v1/ops/save_ai_memory_limits", json={"stored": 10, "context": 2})
    assert response[1] == {"ok": True, "stored": 10, "context": 2, "pruning_pending": False}
    assert (await call("POST", "/v1/ops/get_ai_memory_limits"))[1] == {"ok": True, "stored": 10, "context": 2}
    saved = AppSettingsStore(ConfigFile(RuntimePaths.default().config_file)).snapshot().ai
    assert (saved.history_max_entries, saved.context_max_entries) == (10, 2)
    assert (await call("POST", "/v1/ops/configure_leaderboard_counting", json={"enabled": False}))[1]["ok"]
    paused = (await call("POST", "/v1/ops/get_analytics", json={}))[1]
    assert paused["enabled"] and not paused["count_chat_messages"]
    assert (await call("POST", "/v1/ops/configure_analytics", json={"enabled": False}))[1]["ok"]
    assert not (await call("POST", "/v1/ops/get_analytics", json={}))[1]["enabled"]
    both_paused = (await call("POST", "/v1/ops/get_analytics", json={}))[1]
    assert not both_paused["enabled"] and not both_paused["count_chat_messages"]
    assert (await call("POST", "/v1/ops/configure_leaderboard_counting", json={"enabled": True}))[1]["ok"]
    resumed = (await call("POST", "/v1/ops/get_analytics", json={}))[1]
    assert not resumed["enabled"] and resumed["count_chat_messages"]
    assert (await call("POST", "/v1/ops/configure_analytics", json={"enabled": True}))[1]["ok"]
    both_enabled = (await call("POST", "/v1/ops/get_analytics", json={}))[1]
    assert both_enabled["enabled"] and both_enabled["count_chat_messages"]
    assert (await call("POST", "/v1/ops/reset_analytics", json={"confirmed": False}))[0] == 400
    assert (await call("POST", "/v1/ops/reset_analytics", json={"confirmed": True}))[1]["ok"]
    assert (await call("POST", "/v1/ops/get_analytics", json={}))[1]["totals"] == {}
    assert (await collector.snapshot("playground"))["rows"] == []
    assert (await call("POST", "/v1/ops/configure_leaderboard_counting", json={"enabled": "false"}))[0] == 400
    assert (await call("POST", "/v1/ops/configure_leaderboard_counting", json={"enabled": False}))[1]["ok"]
    assert (await call("POST", "/v1/ops/reset_analytics", json={"confirmed": True}))[1]["ok"]
    assert not (await call("POST", "/v1/ops/get_analytics", json={}))[1]["count_chat_messages"]
    assert (await call("POST", "/v1/ops/configure_analytics", json={"enabled": "false"}))[0] == 400
    assert (await call("POST", "/v1/ops/configure_analytics", json={"enabled": True}))[1]["ok"]
    app.services.users.retained_count = AsyncMock(side_effect=OSError("private path"))
    app.settings.twitch_channel_user_id = ""
    missing = (await call("POST", "/v1/ops/get_analytics", json={}))[1]
    assert missing["channel_id"] is None and missing["retained_users"] is None


async def test_analytics_current_names_preserve_stable_history_and_daily_only_totals(api):
    server, call = api
    app = server.runtime.application
    collector = app.services.analytics
    collector.clock = lambda: datetime(2026, 11, 3, 12, 30, tzinfo=timezone.utc)
    app.settings.command_prefix = "$"
    custom = app.custom_commands.save({"name": "oldname", "enabled": True, "responses": ["Synthetic"],
        "permission": "USER", "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    stable = "custom:" + custom.id
    collector.record("command.attempts", channel_id="200", dimension=stable, value=2)
    collector.record("command.attempts", channel_id="200", dimension="ping", value=3)
    collector.record("command.attempts", channel_id="200", dimension="other")
    await collector.flush()
    # Simulate preserved data from before hourly collection, never distribute it.
    with collector._lock, collector._connection:
        collector._connection.execute("INSERT INTO daily VALUES (?,?,?,?,?)", ("2026-11-03", "200", "custom:deleted", "command.attempts", 5))
    _, first, _ = await call("POST", "/v1/ops/get_analytics", json={"days": 1})
    assert first["resolution"] == "hour" and len(first["series"]) == 24
    assert first["totals"]["command.attempts"] == 11
    assert sum(row["metrics"].get("command.attempts", 0) for row in first["series"]) == 6
    labels = {row["name"]: row["label"] for row in first["commands"]}
    assert {key: labels[key] for key in (stable, "ping", "other")} == {stable: "$oldname", "ping": "$ping", "other": "Other commands (collection limit)"}
    assert "custom:deleted" not in labels
    app.custom_commands.save({"id": custom.id, "name": "renamed", "enabled": True, "responses": ["Synthetic"], "permission": "USER", "per_user_seconds": 0, "global_seconds": 0, "aliases": []})
    app.services.runtime_state.apply_command_settings("ping", primary_name="pong")
    collector.record("command.attempts", channel_id="200", dimension=stable, value=1)
    await collector.flush()
    _, renamed, _ = await call("POST", "/v1/ops/get_analytics", json={"days": 7})
    commands = {row["name"]: row for row in renamed["commands"]}
    assert commands[stable]["label"] == "$renamed" and commands[stable]["metrics"]["command.attempts"] == 3
    assert commands["ping"]["label"] == "$pong"
    app.custom_commands.delete(custom.id)
    _, deleted, _ = await call("POST", "/v1/ops/get_analytics", json={"days": 7})
    assert all(row["name"] != stable for row in deleted["commands"])


async def test_analytics_inventory_refresh_disabled_aliases_range_and_popularity(api):
    server, call = api
    app = server.runtime.application
    collector = app.services.analytics
    collector.clock = lambda: datetime(2026, 11, 3, 12, 30, tzinfo=timezone.utc)
    app.settings.command_prefix = "$"
    app.services.runtime_state.apply_command_settings("ping", enabled=False, primary_name="zping", aliases=("pingalias",))

    async def query(days=7):
        return (await call("POST", "/v1/ops/get_analytics", json={"days": days}))[1]

    initial = await query()
    assert {row["name"] for row in initial["commands"]} == {definition.name for definition in app.registry.definitions()} | {
        "custom:" + command.id for command in app.custom_commands.list()}
    assert all(row["metrics"] == {} for row in initial["commands"])
    custom = app.custom_commands.save({"name": "alpha", "enabled": False, "responses": ["Synthetic"],
        "permission": "USER", "per_user_seconds": 0, "global_seconds": 0, "aliases": ["aliasalpha"]})
    stable = "custom:" + custom.id
    refreshed = await query()
    assert next(row for row in refreshed["commands"] if row["name"] == stable) == {"name": stable, "label": "$alpha", "metrics": {}}
    collector.record("command.attempts", channel_id="200", dimension=stable, value=2)
    collector.record("command.attempts", channel_id="200", dimension="ping", value=2)
    collector.record("command.attempts", channel_id="200", dimension="custom:deleted", value=4)
    collector.record("command.attempts", channel_id="200", dimension="custom:older-deleted", value=9,
                     at=datetime(2026, 11, 1, tzinfo=timezone.utc))
    collector.record("command.attempts", channel_id="201", dimension="ping", value=100)
    await collector.flush()
    for days in (1, 7):
        result = await query(days)
        rows = result["commands"]
        assert len({row["name"] for row in rows}) == len(rows)
        assert not any(row["label"] in ("$aliasalpha", "$pingalias") for row in rows)
        active = [row["name"] for row in rows if row["metrics"].get("command.attempts", 0)]
        assert active == [stable, "ping"]
        assert rows == sorted(rows, key=lambda row: (-row["metrics"].get("command.attempts", 0), row["label"], row["name"]))
        assert all(not row["metrics"] for row in rows[len(active):])
    app.custom_commands.delete(custom.id)
    deleted = await query()
    assert all(row["name"] != stable for row in deleted["commands"])
    # A new zero-activity inventory survives pause/reset without inventing observations.
    await collector.configure(False)
    await collector.reset()
    result = await query()
    assert result["totals"] == {} and not result["enabled"]
    assert all(row["metrics"] == {} for row in result["commands"])


async def test_command_restrictions_authenticated_identity_errors_private_notes_and_immediate_removal(api, monkeypatch):
    server, call = api
    app = server.runtime.application
    assert (await call("POST", "/v1/ops/get_command_restrictions", headers={"Authorization": ""}))[0] == 401
    raw = {"username": "viewer", "command_ids": ["ask"], "expires_at": None, "note": "PRIVATE RESTRICTION NOTE"}
    assert (await call("POST", "/v1/ops/save_command_restriction", json={"data": raw},
                       headers={"Authorization": ""}))[0] == 401
    async def switch_during_lookup(_):
        app.load_command_set("777")
        return "123"

    with monkeypatch.context() as lookup:
        lookup.setattr(app.services.twitch, "resolve_user_id", switch_during_lookup)
        conflict = (await call("POST", "/v1/ops/save_command_restriction", json={"data": raw}))[1]
        assert conflict["error_code"] == "management.command_set_changed"
        assert not app.services.command_restrictions.list()
        app.load_command_set("200")
    unresolved = (await call("POST", "/v1/ops/save_command_restriction", json={"data": raw}))[1]
    assert not unresolved["ok"] and unresolved["error_code"] == "management.could_not_resolve_login_verified_twitch"
    monkeypatch.setattr(app.services.twitch, "resolve_user_id", AsyncMock(return_value="123"))
    # Every factory command stays selectable, even hidden/admin/disabled/removed.
    app.services.runtime_state.remove_builtin_command("title")
    app.services.runtime_state.apply_command_settings("ask", primary_name="question")
    result = (await call("POST", "/v1/ops/save_command_restriction", json={"data": raw}))[1]
    assert result["ok"]
    assert {row["id"] for row in result["commands"]} == {row.name for row in app.registry.definitions()} | {
        "custom:" + command.id for command in app.custom_commands.list()}
    assert {"ask", "erase", "seen", "help", "title"} <= {row["id"] for row in result["commands"]}
    assert "commands" not in {row["id"] for row in result["commands"]}
    assert next(row["label"] for row in result["commands"] if row["id"] == "ask") == "!question"
    rule = result["restrictions"][0]
    assert rule["channel_id"] == "200" and rule["twitch_user_id"] == "123"
    assert rule["note"] == raw["note"]
    assert app.services.command_restrictions.match("200", "123", "ask")
    for changes in ({"note": "x" * 201}, {"command_ids": ["optout"]}, {"twitch_user_id": "456"}):
        invalid = (await call("POST", "/v1/ops/save_command_restriction", json={"data": {**raw, **changes}}))[1]
        assert not invalid["ok"]
        assert raw["note"] not in json.dumps(invalid)
    updated = (await call("POST", "/v1/ops/save_command_restriction",
                         json={"data": {**raw, "id": rule["id"], "command_ids": []}}))[1]
    assert updated["ok"] and app.services.command_restrictions.match("200", "123", "commands")
    from app.twitch.events import IncomingChatMessage, ChatAuthor
    cooldown = Mock()
    monkeypatch.setattr(app.dispatcher._cooldowns, "check_and_record", cooldown)
    for definition in app.registry.definitions():
        name = app.services.runtime_state.get_command_settings(definition.name).primary_name
        incoming = IncomingChatMessage("channel", "!" + name, ChatAuthor("123", "renamed"),
                                       AsyncMock(), channel_id="200")
        assert await app.dispatcher.dispatch(incoming, app.services)
        incoming.respond.assert_not_awaited()
    cooldown.assert_not_called()
    assert (await call("POST", "/v1/ops/get_command_restrictions"))[1] == updated
    assert raw["note"] not in json.dumps((await call("POST", "/v1/ops/get_recent_logs", json={}))[1])
    removed = (await call("POST", "/v1/ops/remove_command_restriction", json={"restriction_id": rule["id"]}))[1]
    assert removed["ok"] and removed["restrictions"] == []
    assert app.services.command_restrictions.match("200", "123", "ask") is None


async def test_optout_authenticated_management_shared_storage_and_chat_updates(api, monkeypatch):
    server, call = api
    services = server.runtime.application.services
    for path, data in (("get_opt_outs", {}), ("add_opt_out", {"username": "viewer"}),
                       ("withdraw_opt_out", {"twitch_user_id": "123", "confirmed": True})):
        assert (await call("POST", "/v1/ops/" + path, json=data,
                           headers={"Authorization": ""}))[0] == 401
    assert not (await call("POST", "/v1/ops/add_opt_out", json={"username": "unknown"}))[1]["ok"]
    monkeypatch.setattr(services.twitch, "resolve_user_id", AsyncMock(return_value="123"))
    added = (await call("POST", "/v1/ops/add_opt_out", json={"username": "viewer"}))[1]
    assert added["ok"] and added["users"][0]["username"] == "viewer"
    assert await services.users.is_storage_opted_out("123")
    # Chat uses the same repository; a fresh management read sees its update.
    await services.users.opt_out("456", username="chatviewer")
    listing = (await call("POST", "/v1/ops/get_opt_outs", json={"query": "chat", "limit": 1}))[1]
    assert listing["total"] == 1 and listing["users"][0]["twitch_user_id"] == "456"
    for invalid in ({"limit": 1000}, {"offset": -1}, {"query": []}):
        assert (await call("POST", "/v1/ops/get_opt_outs", json=invalid))[0] == 400
    assert (await call("POST", "/v1/ops/withdraw_opt_out",
                       json={"twitch_user_id": "123", "confirmed": False}))[0] == 400
    assert (await call("POST", "/v1/ops/withdraw_opt_out",
                       json={"twitch_user_id": "123", "confirmed": True}))[1]["ok"]
    assert not await services.users.is_storage_opted_out("123")


async def test_global_ai_scope_and_legacy_management_no_invisible_blocks(api, monkeypatch):
    server, call = api
    app = server.runtime.application
    services = app.services
    services.ai_user_blocks.block("unresolved")
    listing = (await call("POST", "/v1/ops/get_command_restrictions"))[1]
    row = listing["restrictions"][0]
    assert row["identity_state"] == "unresolved" and row["twitch_user_id"] is None
    assert row["channel_id"] == "200" and not services.ai_user_blocks.list()
    raw = {"username": "viewer", "scope": "global_ai", "command_ids": ["ask"], "expires_at": None, "note": "private"}
    monkeypatch.setattr(services.twitch, "resolve_user_id", AsyncMock(return_value="123"))
    saved = (await call("POST", "/v1/ops/save_command_restriction", json={"data": raw}))[1]
    assert saved["ok"] and services.command_restrictions.match("999", "123", "ask")
    assert not services.command_restrictions.match("999", "123", "commands")
    # A rule for all channels can cover any commands.
    every = {**raw, "username": "other", "command_ids": []}
    monkeypatch.setattr(services.twitch, "resolve_user_id", AsyncMock(return_value="124"))
    assert (await call("POST", "/v1/ops/save_command_restriction", json={"data": every}))[1]["ok"]
    assert services.command_restrictions.match("999", "124", "commands")
    monkeypatch.setattr(services.twitch, "resolve_user_id", AsyncMock(return_value="123"))
    retry = {key: row[key] for key in ("id", "username", "command_ids", "expires_at", "note", "scope")}
    assert (await call("POST", "/v1/ops/save_command_restriction", json={"data": retry}))[1]["ok"]
    assert services.command_restrictions.get(row["id"]).twitch_user_id == "123"
    # Factory reset preserves restrictions and opt-outs.
    await services.users.opt_out("456", username="other")
    assert (await call("POST", "/v1/ops/reset_all_builtin_commands", json={}))[1]["ok"]
    assert len(services.command_restrictions.list()) == 3
    assert await services.users.is_storage_opted_out("456")


async def test_ai_setup_save_reload_validation_and_guide_use_authenticated_shared_operations(api):
    server, call = api
    status, result, _ = await call("POST", "/v1/ops/get_ai_setup")
    # A new profile starts with no providers; one is added from the list.
    assert status == 200 and result["providers"] == []
    # Custom on Server: public HTTPS only; Private networks only under the environment ceiling.
    application = server.runtime.application
    application.settings.custom_ai_network = "public"
    assert (await call("POST", "/v1/ops/get_ai_setup"))[1]["private_networks_allowed"] is False
    save = lambda **body: call("POST", "/v1/ops/save_ai_connection", json=body)
    status, body, _ = await save(provider="custom", base_url="http://localhost:1234/v1")
    assert status == 400 and body["error_code"] == "ai_models.custom_base_url_server_public_https"
    status, body, _ = await save(provider="custom", base_url="http://localhost:1234/v1", private_network=True)
    assert status == 400 and body["error_code"] == "ai_connections.private_networks_disabled"
    assert (await save(provider="custom", base_url="https://llm.example.com/v1", api_key="PRIVATE-CUSTOM-KEY"))[1] \
        == {"ok": True, "id": "custom", "key_removed": False}
    custom = lambda rows: next(row for row in rows["providers"] if row["id"] == "custom")
    row = custom((await call("POST", "/v1/ops/get_ai_setup"))[1])
    assert row["base_url"] == "https://llm.example.com/v1"
    assert (row["credential"]["configured"], row["credential"]["source"]) == (True, "server_file")
    assert "value" not in row["credential"]
    assert application.settings.custom_api_key.get_secret_value() == "PRIVATE-CUSTOM-KEY"
    assert "custom_api_key" not in {item["name"] for item in server.credential_statuses()}
    application.settings.custom_ai_network = "private"
    status, body, _ = await save(connection_id="custom", base_url="http://100.101.102.103:1234/v1")
    assert status == 400 and body["error_code"] == "ai_models.custom_base_url_server_public_https"
    assert (await save(connection_id="custom", base_url="http://100.101.102.103:1234/v1", private_network=True))[1] \
        == {"ok": True, "id": "custom", "key_removed": True}
    assert application.settings.custom_api_key is None
    # Further providers of a type use their own key in the Server file; keys must differ.
    added = (await save(provider="openai", api_key="PRIVATE-OPENAI-1"))[1]
    second = (await save(provider="openai", api_key="PRIVATE-OPENAI-2", label="Spare"))[1]
    assert (added["id"], second["id"][:7]) == ("openai", "openai-")
    assert (await save(provider="openai", api_key="PRIVATE-OPENAI-2"))[1]["error_code"] == "ai_connections.duplicate_key"
    assert application.settings.ai_keys[second["id"]].get_secret_value() == "PRIVATE-OPENAI-2"
    status, body, _ = await call("POST", "/v1/ops/replace_credential", json={"name": second["id"] + "_api_key", "value": "x"})
    assert status == 400 and body["error_code"] == "credentials.unknown_credential"
    for connection_id in ("custom", second["id"], "openai"):
        assert (await call("POST", "/v1/ops/remove_ai_connection", json={"connection_id": connection_id}))[1] == {"ok": True}
    assert (await call("POST", "/v1/ops/get_ai_setup"))[1]["providers"] == []
    settings = result["settings"]
    settings.update(shared_instructions="Owner custom instructions", max_question_length=42, max_answer_length=120)
    assert (await call("POST", "/v1/ops/save_ai_setup", json={"settings": settings}))[1]["ok"]
    assert (await call("POST", "/v1/ops/get_ai_setup"))[1]["settings"] == settings
    settings["primary"]["thinking"] = "invented"
    status, result, _ = await call("POST", "/v1/ops/save_ai_setup", json={"settings": settings})
    assert status == 400 and result["error_code"] == "ai_capabilities.thinking_choice_unavailable_model_choose_supported"
    assert (await call("POST", "/v1/ops/get_ai_setup"))[1]["settings"]["primary"]["thinking"] != "invented"
    status, result, _ = await call("POST", "/v1/ops/save_setup_guide", json={"dismissed": True, "ai_skipped": True})
    assert status == 200 and result["dismissed"] and result["ai_skipped"]
    assert server.service.get_setup_guide() == result
    settings["primary"]["thinking"] = "default"
    settings["shared_instructions"] = "🙂" * 20000
    assert (await call("POST", "/v1/ops/save_ai_setup", json={"settings": settings}))[1]["ok"]
    assert (await call("POST", "/v1/ops/get_ai_setup"))[1]["settings"]["shared_instructions"] == "🙂" * 20000
    # Saving only the instructions keeps a model another editor saved meanwhile.
    settings["max_answer_length"] = 150
    assert (await call("POST", "/v1/ops/save_ai_setup", json={"settings": settings}))[1]["ok"]
    result = (await call("POST", "/v1/ops/save_ai_shared_instructions", json={"text": "Only text"}))[1]
    assert result["ok"]
    saved = (await call("POST", "/v1/ops/get_ai_setup"))[1]["settings"]
    assert result["settings"] == saved
    assert (saved["shared_instructions"], saved["max_answer_length"]) == ("Only text", 150)


async def test_channel_writes_reject_a_stale_editor(api):
    server, call = api
    initial = (await call("POST", "/v1/ops/get_app_status"))[1]["command_set"]
    app = server.runtime.application
    app.load_command_set("777")
    before = server.service.get_commands()
    for name, payload in (
        ("save_builtin_enabled", {"command_name": "ping", "enabled": False}),
        ("save_filters", {"payload": {"words": ["blocked"], "phrases": [], "patterns": []}}),
        ("set_ai_enabled", {"enabled": False}),
        ("set_reply_interval", {"seconds": 0}),
        ("save_auto_replies", {"settings": {"mentions": True}}),
        ("save_announcements", {"announcements": [], "revision": app.announcements.revision()}),
        ("save_message_triggers", {"triggers": []}),
        ("save_command_restriction", {"data": {"username": "viewer", "command_ids": [],
                                              "expires_at": None, "note": ""}}),
    ):
        status, result, _ = await call("POST", "/v1/ops/" + name, json={**payload, "expected_command_set": initial})
        assert status == 400 and result["error_code"] == "management.command_set_changed", name
    assert server.service.get_commands() == before
    assert server.service.get_reply_interval()["seconds"] == 5
    assert not server.service.get_auto_replies()["settings"]["mentions"]


async def test_auto_reply_settings_follow_the_loaded_channel(api):
    server, call = api
    app = server.runtime.application
    get = "/v1/ops/get_auto_replies"
    save = "/v1/ops/save_auto_replies"
    initial = (await call("POST", get))[1]
    assert not initial["settings"]["mentions"]
    status, result, _ = await call("POST", save, json={"settings": {"mentions": True, "ignored_logins": ["@Bot"]}})
    assert status == 200 and result["settings"]["ignored_logins"] == ["bot"]
    for invalid in ({"context_messages": 21}, {"mentions": 1}, {"keywords": ["One", "one"]}, {"unknown": True}):
        assert (await call("POST", save, json={"settings": invalid}))[0] == 400
    app.load_command_set("777")
    assert (await call("POST", get))[1]["settings"] == initial["settings"]
    app.load_command_set(initial["command_set"])
    assert (await call("POST", get))[1] == result


async def test_reply_interval_saves_and_spaces_every_bot_message(api):
    server, call = api
    limiter = server.runtime.application.services.twitch.output_limiter
    assert (await call("POST", "/v1/ops/get_reply_interval"))[1] == {"ok": True, "command_set": "200", "seconds": 5}
    status, result, _ = await call("POST", "/v1/ops/set_reply_interval", json={"seconds": 0})
    assert status == 200 and result == {"ok": True, "command_set": "200", "seconds": 0}
    assert limiter.interval == 0 and limiter.try_acquire() and limiter.try_acquire()
    assert server.runtime.application.channel_config.load("limits")["reply_interval_seconds"] == 0
    status, result, _ = await call("POST", "/v1/ops/set_reply_interval", json={"seconds": 61})
    assert status == 400 and result["error_code"] == "validation.maximum" and limiter.interval == 0


async def test_priority_viewers_pin_verified_ids_and_keep_channel_boundaries(api):
    server, call = api
    app = server.runtime.application
    client = Mock()
    client.fetch_users = AsyncMock(return_value=[Mock(id="555"), Mock(id="556")])
    for user, name in zip(client.fetch_users.return_value, ("alice", "bob")):
        user.name = name
    app.services.twitch.bind(client, "200", "100")
    path = "/v1/ops/set_priority_viewers"
    data = {"viewers": [" @Alice ", "ALICE", "bob"], "expected_viewers": []}
    status, result, _ = await call("POST", path, json=data)
    assert status == 200 and result == {"ok": True, "command_set": "200", "viewers": ["alice", "bob"]}
    client.fetch_users.assert_awaited_once_with(logins=["alice", "bob"], token_for="100")
    store = app.services.priority_viewers
    assert store.allows("200", "555") and not store.allows("300", "555")
    assert not store.allows(None, "555") and not store.allows("200", "alice")
    # A stale panel cannot restore removed entries or overwrite a concurrent edit.
    assert (await call("POST", path, json=data))[1]["error_code"] == "priority_viewers.changed"
    data["expected_viewers"] = result["viewers"]
    data["viewers"] = ["alice", "unknown"]
    client.fetch_users.return_value[0].id = "777"
    assert (await call("POST", path, json=data))[1]["error_code"] == "priority_viewers.unverified"
    client.fetch_users.assert_awaited_with(logins=["unknown"], token_for="100")
    assert store.allows("200", "556") and not store.allows("200", "777")
    data["viewers"] = ["alice"]
    assert (await call("POST", path, json=data))[1]["ok"]
    assert client.fetch_users.await_count == 2
    assert store.allows("200", "555") and not store.allows("200", "556")
    assert (await call("POST", "/v1/ops/copy_command_set",
                       json={"source": "200", "target": "300", "confirmed": True}))[1]["ok"]
    app.load_command_set("300")
    assert (await call("POST", "/v1/ops/get_cooldown_priority"))[1]["viewers"] == []
    assert not store.allows("300", "555")
    assert (await call("POST", path, json=data))[1]["error_code"] == "management.command_set_changed"
    app.use_channel("300")
    app.use_channel("200")
    assert (await call("POST", "/v1/ops/get_cooldown_priority"))[1]["viewers"] == ["alice"]


async def test_priority_viewers_recheck_channel_after_twitch_lookup(api):
    server, call = api
    app = server.runtime.application

    async def switch(logins):
        app.load_command_set("300")
        return {"alice": "555"}

    app.services.twitch.resolve_user_ids = switch
    _, result, _ = await call("POST", "/v1/ops/set_priority_viewers",
                              json={"viewers": ["alice"], "expected_viewers": []})
    assert result["error_code"] == "management.command_set_changed"
    assert not any(app.services.priority_viewers.allows(key, "555") for key in ("200", "300"))


async def test_role_cooldowns_save_and_apply_to_the_running_dispatcher(api):
    server, call = api
    settings = server.runtime.application.settings
    roles = {"moderator": {"enabled": True, "cooldown_seconds": 10.0},
             "vip": {"enabled": False, "cooldown_seconds": 0.0},
             "subscriber": {"enabled": False, "cooldown_seconds": 0.0}}
    status, result, _ = await call("POST", "/v1/ops/set_cooldown_priority", json={"roles": roles})
    assert status == 200 and result == {"ok": True, "command_set": "200", "roles": roles}
    assert settings.cooldown_priority.moderator.cooldown_seconds == 10
    assert (await call("POST", "/v1/ops/get_cooldown_priority"))[1]["roles"] == roles
    assert server.runtime.application.channel_config.load("limits")["cooldown_priority"] == roles
    # Each channel keeps its own limits; a channel without them starts from the profile limits.
    application = server.runtime.application
    application.load_command_set("777")
    assert not settings.cooldown_priority.moderator.enabled
    assert (await call("POST", "/v1/ops/get_reply_interval"))[1]["seconds"] == 5
    application.load_command_set(application.channel_config.connected)
    assert settings.cooldown_priority.moderator.enabled
    status, result, _ = await call("POST", "/v1/ops/set_cooldown_priority",
                                   json={"roles": {"vip": {"enabled": True, "cooldown_seconds": -1}}})
    assert status == 400 and settings.cooldown_priority.moderator.enabled and not settings.cooldown_priority.vip.enabled


async def test_playground_routes_authenticate_and_isolate_the_shared_slot(api):
    from app.webview_host import WebUIBridge
    from types import SimpleNamespace

    server, call = api
    control = server.runtime.application.ai_playground
    entered, release = asyncio.Event(), asyncio.Event()

    async def generate(**kwargs):
        assert kwargs == {"prompt": "Synthetic question", "user_id": "", "memory_context": None, "stream_category": None}
        entered.set()
        await release.wait()
        return AIReply("Synthetic answer", True, generation=AIGenerationDetails("DeepSeek", "deepseek-v4-pro", "high"))

    control.services.ai.generate_reply = generate
    for action, payload in (("start_ai_playground", {"prompt": "Synthetic question"}),
                            ("get_ai_playground_result", {"request_id": "unknown"}), ("cancel_ai_playground", {"request_id": "unknown"})):
        assert (await call("POST", "/v1/ops/" + action, json=payload, headers={"Authorization": ""}))[0] == 401
    async def session():
        return {"Authorization": "Bearer " + (await call("POST", "/v1/session", json={}))[1]["token"]}
    owner, other = await session(), await session()
    status, started, headers = await call("POST", "/v1/ops/start_ai_playground", json={"prompt": "Synthetic question"}, headers=owner)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    await entered.wait()
    # Native and HTTP adapters use the same application's single request slot.
    desktop = WebUIBridge(SimpleNamespace(application=server.runtime.application))
    assert not (await desktop._start_ai_playground("duplicate"))["ok"]
    payload = {"request_id": started["request_id"]}
    for headers in (other, {}):
        for action in ("get_ai_playground_result", "cancel_ai_playground"):
            status, body, _ = await call("POST", "/v1/ops/" + action, json=payload, headers=headers)
            assert status == 400 and "Synthetic" not in str(body)
    assert (await call("POST", "/v1/ops/start_ai_playground", json={"prompt": "duplicate"}, headers=other))[0] == 400
    assert (await call("POST", "/v1/ops/get_app_status", headers=owner))[0] == 200  # Generation never holds the HTTP lock.
    release.set()
    await control.task
    status, result, _ = await call("POST", "/v1/ops/get_ai_playground_result", json=payload, headers=owner)
    assert status == 200 and result["text"] == "Synthetic answer"
    assert result["generation"]["provider"] == "DeepSeek" and result["generation"]["thinking"] == "high"
    with pytest.raises(ValueError):
        await desktop._get_ai_playground_result(started["request_id"])
    for payload in ({"prompt": 3}, {"prompt": "x" * 301}, {"prompt": "hello", "owner": "forged"}):
        assert (await call("POST", "/v1/ops/start_ai_playground", json=payload, headers=owner))[0] == 400


@pytest.mark.parametrize("reason", ["logout", "expiry", "capacity", "shutdown"])
async def test_playground_session_end_revokes_results_and_cancels_once(api, monkeypatch, reason):
    server, call = api
    monkeypatch.setattr("app.management_api.MAX_SESSIONS", 1)
    token = (await call("POST", "/v1/session", json={}))[1]["token"]
    owner = hashlib.sha256(token.encode("ascii")).digest()
    headers = {"Authorization": "Bearer " + token}
    if reason == "expiry":
        server.sessions[owner] = time.monotonic() + 0.2
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    control = server.runtime.application.ai_playground

    async def stubborn(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            return AIReply("PRIVATE late answer", True)

    control.services.ai.generate_reply = stubborn
    started = (await call("POST", "/v1/ops/start_ai_playground", json={"prompt": "Synthetic question"}, headers=headers))[1]
    await entered.wait()
    shutdown = None
    if reason == "logout":
        assert (await call("POST", "/v1/session/logout", json={}, headers=headers))[0] == 200
    elif reason == "capacity":
        status, rejected, _ = await call("POST", "/v1/session", json={})
        assert status == 400 and rejected["error_code"] == "management_api.session_limit_reached_sign_out_first"
        assert not cleaning.is_set() and not control.task.cancelling()
        assert (await call("POST", "/v1/session/logout", json={}, headers=headers))[0] == 200
    elif reason == "shutdown":
        shutdown = asyncio.create_task(server.close())
    await asyncio.wait_for(cleaning.wait(), 2)
    task = control.task
    try:
        assert not control.start("duplicate during cleanup")["ok"]
        with pytest.raises(ValueError):
            control.get(started["request_id"], owner=owner)
        control.revoke(owner)  # Repeated revocation cannot interrupt provider cleanup.
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        await task
        if shutdown is not None:
            await shutdown
    assert task.result() == {"status": "cancelled"}
    assert control.request_id is None


async def test_playground_http_timeout_and_errors_never_expose_provider_payloads(api, monkeypatch, caplog):
    server, call = api
    control = server.runtime.application.ai_playground
    control.services.ai.generate_reply = AsyncMock(side_effect=RuntimeError("PRIVATE credential and prompt"))
    async def run():
        started = (await call("POST", "/v1/ops/start_ai_playground", json={"prompt": "Synthetic question"}))[1]
        await control.task
        return (await call("POST", "/v1/ops/get_ai_playground_result", json={"request_id": started["request_id"]}))[1]
    result = await run()
    assert result["status"] == "api_error" and "PRIVATE" not in str(result) + caplog.text
    cancelled = asyncio.Event()
    async def waiting(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    control.services.ai.generate_reply = waiting
    monkeypatch.setattr("app.services.ai_playground.AI_REQUEST_TIMEOUT_SECONDS", 0.02)
    result = await run()
    assert result["status"] == "timeout" and cancelled.is_set()


async def test_server_availability_http_save_reset_and_monitor_demand(api, monkeypatch):
    server, call = api
    async def offline(*args):
        return False
    monkeypatch.setattr(server.runtime.application.services.twitch, "get_broadcaster_live", offline)
    payload = {"command_name": "ask", "enabled": True, "per_user_seconds": 0,
        "global_seconds": 0, "permission": "USER", "options": {
            "primary_name": "question", "aliases": ["ask"], "stream_availability": "live_only"}}
    _, result, _ = await call("POST", "/v1/ops/save_command_settings", json=payload)
    assert result["ok"]
    _, result, _ = await call("POST", "/v1/ops/get_commands")
    ask = next(item for item in result["commands"] if item["name"] == "ask")
    assert ask["stream_availability"] == "live_only" and ask["saved"]
    assert ask["primary_name"] == "question" and ask["aliases"] == ["ask"]
    assert ask["default_settings"]["stream_availability"] == "anytime"
    assert not server.policy._monitoring  # Manual is stopped.
    # Exercise demand notification through the actual fixed HTTP dispatcher,
    # without starting a real Twitch session or calling a provider.
    server.policy.desired_running = True
    _, result, _ = await call("POST", "/v1/ops/save_command_settings", json=payload)
    assert result["ok"] and server.policy._monitoring
    await call("POST", "/v1/ops/reset_command_settings", json={"command_name": "ask"})
    assert not server.policy._monitoring
    assert server.runtime.application.services.runtime_state.get_command_settings("ask").primary_name == "ask"
    _, result, _ = await call("POST", "/v1/ops/save_command_settings", json={**payload,
        "options": {"stream_availability": "invalid"}})
    assert not result["ok"]
    _, result, _ = await call("POST", "/v1/ops/save_custom_command", json={"command": {
        "name": "crosshair", "enabled": True, "responses": ["crosshair"], "permission": "USER",
        "per_user_seconds": 0, "global_seconds": 0, "aliases": [], "stream_availability": "offline_only"}})
    assert result["ok"] and server.policy._monitoring
    _, result, _ = await call("POST", "/v1/ops/get_custom_commands")
    custom = result["commands"][0]
    assert custom["stream_availability"] == "offline_only"
    await call("POST", "/v1/ops/delete_custom_command", json={"identifier": custom["id"]})
    assert not server.policy._monitoring


async def test_unrelated_cookies_are_ignored_without_granting_authority(api):
    server, call = api
    origin = f"http://127.0.0.1:{server.config.port}"
    cookie = "unrelated=private-cookie-sentinel; admin=" + TOKEN
    browser = {"Cookie": cookie, "Origin": origin, "Sec-Fetch-Site": "same-origin"}
    for method, path in (("POST", "/v1/ops/get_app_status"), ("POST", "/v1/session"),
                         ("POST", "/v1/ops/set_ai_memory_enabled")):
        status, body, headers = await call(method, path, headers=browser | {"Authorization": ""},
            **({"json": {}} if method == "POST" else {}))
        assert status == 401 and "private-cookie-sentinel" not in json.dumps(body)
        assert "Set-Cookie" not in headers and not server.sessions
    status, body, headers = await call("POST", "/v1/session", json={}, headers=browser)
    assert status == 200 and "Set-Cookie" not in headers
    browser["Authorization"] = "Bearer " + body["token"]
    assert (await call("POST", "/v1/ops/get_app_status", headers=browser))[0] == 200
    assert (await call("POST", "/v1/ops/set_ai_memory_enabled", json={"enabled": False}, headers=browser))[0] == 200
    assert not server.runtime.application.services.runtime_state.ai_memory_enabled
    for change in ({"Origin": "http://evil.test"}, {"Origin": "null"},
                   {"Host": "evil.test"}, {"Sec-Fetch-Site": "cross-site"},
                   {"Sec-Fetch-Site": "same-site"}):
        assert (await call("POST", "/v1/ops/set_ai_memory_enabled", json={"enabled": True}, headers=browser | change))[0] == 403
    assert not server.runtime.application.services.runtime_state.ai_memory_enabled
    assert (await call("POST", "/v1/session/logout", json={}, headers=browser))[0] == 200
    assert (await call("POST", "/v1/ops/get_app_status", headers=browser))[0] == 401


@pytest.mark.parametrize("authority", ["127.0.0.2:8765", "127.23.45.67:9765", "[::1]:9765"])
async def test_exact_loopback_origin_uses_published_authority_not_container_port(api, authority):
    server, call = api
    server.config = ManagementConfig(TOKEN, host="0.0.0.0", port=server.config.port, allowed_host=authority)
    headers = {"Host": authority, "Origin": "http://" + authority, "Sec-Fetch-Site": "same-origin",
               "Cookie": "unrelated=value"}
    assert (await call("POST", "/v1/session", json={}, headers=headers))[0] == 200
    for origin in ("http://127.0.0.1:8765", "http://localhost:8765", "http://" + authority + "/",
                   "http://127.evil.test:8765", "http://127.0.0.2:9999"):
        assert (await call("POST", "/v1/session", json={}, headers=headers | {"Origin": origin}))[0] == 403
    assert (await call("POST", "/v1/session", json={}, headers=headers | {"Host": "127.0.0.1:8765"}))[0] == 403
    for name, value in (("Host", authority), ("Origin", "http://" + authority),
                        ("Authorization", "Bearer " + TOKEN)):
        # Raw HTTP preserves duplicates that HTTP clients may normalize away.
        duplicates = list(headers.items()) + [("Authorization", "Bearer " + TOKEN), (name, value)]
        fields = "\r\n".join(f"{key}: {item}" for key, item in duplicates)
        raw = f"POST /v1/session HTTP/1.1\r\n{fields}\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{{}}"
        reader, writer = await asyncio.open_connection("127.0.0.1", server.config.port)
        try:
            writer.write(raw.encode("ascii"))
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), 2)
            assert response.split(b"\r\n", 1)[0].split()[1] in (b"400", b"401", b"403"), name
        finally:
            writer.close()
            await writer.wait_closed()


async def test_strict_bounded_json_and_no_partial_mutation(api):
    server, call = api
    for raw in ('{"enabled":true,"enabled":false}', '{"enabled":NaN}', '[]', '{ ',
                '{"enabled":true,"secret":"private-sentinel"}', '{"enabled":"yes"}'):
        status, body, _ = await call("POST", "/v1/ops/set_ai_enabled", data=raw,
            headers={"Content-Type": "application/json"})
        assert status == 400
        assert "private-sentinel" not in json.dumps(body)
    assert (await call("POST", "/v1/ops/set_ai_enabled", data="{}"))[0] == 415


async def test_operations_endpoint_validates_names_fields_and_method(api):
    server, call = api
    status, body, _ = await call("POST", "/v1/ops/get_app_status", json={})
    assert status == 200 and body["account"] == "syntheticbot" and "operation" in body
    assert (await call("POST", "/v1/ops/set_ai_enabled", json={"enabled": False}))[0] == 200
    assert (await call("POST", "/v1/ops/get_ai_status", json={}))[1]["enabled"] is False
    for path, payload, expected in [
        ("/v1/ops/no_such_operation", {}, 404),
        ("/v1/ops/_backend", {}, 404),
        ("/v1/ops/get_credentials", {}, 404),  # Desktop-only
        ("/v1/ops/set_ai_enabled", {"enabled": True, "extra": 1}, 400),
        ("/v1/ops/set_ai_enabled", {}, 400),
        ("/v1/ops/begin_twitch_authorization", {"owner": "x"}, 400),  # host context never comes from input
    ]:
        assert (await call("POST", path, json=payload))[0] == expected, path
    assert (await call("GET", "/v1/ops/get_app_status"))[0] == 404


async def test_operation_mode_auth_validation_persistence_and_disabled_start(api, monkeypatch, caplog):
    server, call = api
    for headers, expected in (({"Authorization": ""}, 401), ({"Origin": "http://evil.test"}, 403)):
        assert (await call("POST", "/v1/ops/set_bot_mode", json={"mode": "always_on"}, headers=headers))[0] == expected
    assert server.policy.mode == "manual"
    for payload in ({}, {"mode": "future"}, {"mode": []}, {"mode": True},
                    {"mode": "manual", "path": "private-sentinel"}):
        status, result, _ = await call("POST", "/v1/ops/set_bot_mode", json=payload)
        assert status == 400 and "private-sentinel" not in json.dumps(result)
    assert server.policy.mode == "manual"
    assert (await call("POST", "/v1/ops/set_bot_mode", json={"mode": "disabled"}))[0] == 200
    assert (await call("POST", "/v1/ops/start_bot", json={}))[0] == 400
    assert not server.runtime.bot_active
    for path in ("/v1/ops/get_app_status", "/v1/ops/get_snapshot", "/v1/ops/get_diagnostics"):
        status, result, _ = await call("POST", path)
        operation = result["status"]["operation"] if path.endswith("snapshot") else result["operation"]
        assert status == 200 and operation["mode"] == "disabled"
        assert operation["stream_status"] == "unknown"
        assert "private-client-sentinel" not in json.dumps(operation)
    assert (await call("POST", "/v1/ops/set_ai_memory_enabled", json={"enabled": False}))[0] == 200
    store = AppSettingsStore(ConfigFile(RuntimePaths.default().config_file))
    assert store.snapshot().startup.operation_mode == "disabled"
    assert not store.snapshot().ai.memory_enabled
    original = store._section.path.read_bytes()
    def fail(*args, **kwargs):
        raise OSError("private-path-sentinel")
    monkeypatch.setattr("app.config_file.os.replace", fail)
    with caplog.at_level("ERROR", logger="app.management_api"):
        status, result, _ = await call("POST", "/v1/ops/set_bot_mode", json={"mode": "always_on"})
    assert status == 500 and "private-path-sentinel" not in json.dumps(result)
    [record] = [record for record in caplog.records if getattr(record, "event_kind", "") == "management.failed"]
    assert (record.event_operation, record.event_error) == ("set_bot_mode", "OSError")
    assert HeadlessLogFilter().filter(record) and "private-path-sentinel" not in record.getMessage()
    assert server.policy.mode == "disabled" and store._section.path.read_bytes() == original


async def test_configuration_transfer_authenticated_preview_confirm_and_live_apply(api):
    from app.configuration_transfer import pack_configuration, unpack_configuration

    server, call = api
    for path in ("export_configuration", "preview_configuration_import", "apply_configuration_import"):
        for headers, expected in (({"Authorization": ""}, 401), ({"Origin": "http://evil.test"}, 403)):
            assert (await call("POST", "/v1/ops/" + path, json={}, headers=headers))[0] == expected
    status, exported, headers = await call("POST", "/v1/ops/export_configuration", json={})
    assert status == 200 and headers["Cache-Control"] == "no-store"
    payload, _, _ = unpack_configuration(exported["archive_base64"])
    payload["ai"]["memory_enabled"] = False
    # Exercise the transfer-specific body allowance with an ordinary stored ZIP
    # larger than the API's normal 64 KiB JSON limit.
    payload["personalities"]["profile_instructions"] = "Portable instructions. " * 2100
    encoded = pack_configuration(payload)
    assert len(encoded) > 65536
    status, preview, _ = await call("POST", "/v1/ops/preview_configuration_import", json={"archive_base64": encoded})
    assert status == 200 and preview["sections"] and preview["preserved"]
    assert server.runtime.application.services.runtime_state.ai_memory_enabled
    arguments = {"archive_base64": encoded, "preview_token": preview["preview_token"], "confirmed": False}
    assert (await call("POST", "/v1/ops/apply_configuration_import", json=arguments))[0] == 400
    arguments["confirmed"] = True
    assert (await call("POST", "/v1/ops/apply_configuration_import", json=arguments))[0] == 200
    assert not server.runtime.application.services.runtime_state.ai_memory_enabled
    assert server.runtime.application.services.runtime_state.profile_instructions.startswith("Portable instructions.")
    assert (await call("POST", "/v1/ops/apply_configuration_import", json=arguments))[0] == 400
    assert (await call("POST", "/v1/ops/preview_configuration_import", json={"archive_base64": "private-sentinel"}))[0] == 400
    # Normal mutations retain their original body limit; no arbitrary filenames,
    # local paths, additional fields or download URLs enter the transport.
    assert (await call("POST", "/v1/ops/set_ai_memory_enabled", json={"padding": "x" * 66000}))[0] == 413
    assert (await call("POST", "/v1/ops/export_configuration", json={"path": "auth/tokens.json"}))[0] == 400
    assert (await call("POST", "/v1/ops/set_ai_enabled", data=b"x" * 65537,
        headers={"Content-Type": "application/json"}))[0] == 413
    assert (await call("POST", "/v1/ops/set_ai_enabled", json={}, headers={"Content-Encoding": "gzip"}))[0] == 400
    before = server.service.get_commands()
    result = await call("POST", "/v1/ops/save_command_settings", json={"command_name": "erase", "enabled": True,
        "per_user_seconds": 0, "global_seconds": 0, "permission": "USER"})
    assert result[0] == 400  # immutable administrative permission floor
    assert server.service.get_commands() == before


async def test_management_applies_and_persists_existing_stores(api):
    server, call = api
    async def save(path, payload):
        status, body, _ = await call("POST", path, json=payload)
        assert status == 200, body
        assert body.get("ok", True)
        return body
    await save("/v1/ops/save_command_settings", {"command_name": "ping", "enabled": False,
        "per_user_seconds": 7, "global_seconds": 3, "permission": "MODERATOR",
        "options": {"aliases": ["latency"], "display_name": "Latency", "send_as": "reply"}})
    toggle = {"command_name": "ping", "enabled": True}
    assert (await call("POST", "/v1/ops/save_builtin_enabled", json=toggle, headers={"Authorization": ""}))[0] == 401
    await save("/v1/ops/save_builtin_enabled", toggle)
    assert server.runtime.application.services.runtime_state.command_enabled("ping")
    await save("/v1/ops/save_builtin_enabled", {**toggle, "enabled": False})
    custom = {"name": "greeting", "enabled": True, "responses": ["Hi {sender}"], "permission": "USER",
              "per_user_seconds": 4, "global_seconds": 2, "aliases": ["salute"], "send_as": "mention"}
    await save("/v1/ops/save_custom_command", {"command": custom})
    await save("/v1/ops/set_ai_enabled", {"enabled": False})
    await save("/v1/ops/set_ai_memory_enabled", {"enabled": False})
    await save("/v1/ops/save_ai_setup", {"settings": {
        "primary": {"provider": "gemini", "model": "gemini-synthetic-a", "thinking": "default", "search": False},
        "fallback": {"provider": "gemini", "model": "gemini-synthetic-b", "thinking": "default", "search": False},
    }})
    await save("/v1/ops/update_ai_language_settings", {"mode": "limited", "allowed_languages": ["en"], "fallback_language": "en"})
    await save("/v1/ops/create_personality", {"name": "Synthetic", "prompt": "Synthetic prompt"})
    await save("/v1/ops/save_personality", {"personality": "Synthetic", "prompt": "Edited prompt"})
    await save("/v1/ops/set_active_personality", {"personality": "Synthetic"})
    await save("/v1/ops/save_profile_instructions", {"prompt": "Synthetic instructions"})
    await save("/v1/ops/save_filters", {"payload": {"words": ["syntheticblocked"], "phrases": [], "patterns": []}})
    status, rejected_rule, _ = await call("POST", "/v1/ops/save_filters", json={
        "payload": {"words": [], "phrases": [], "patterns": ["# comment", "["]},
    })
    assert status == 400
    assert rejected_rule == {
        "ok": False,
        "error_code": "management_api.invalid_regex_rule", "error_params": {},
        "invalid_rule": {"category": "patterns", "index": 1},
    }
    result = await save("/v1/ops/test_filters", {"text": "syntheticblocked", "source": "active", "payload": None})
    assert result["decision"] == "BLOCK"
    await save("/v1/ops/block_ai_user_only", {"username": "syntheticviewer"})
    trigger = {"id": "hello", "enabled": True, "match_mode": "exact", "text": "hello",
               "case_sensitive": False, "probability": 1, "cooldown_seconds": 10, "responses": ["Hi"]}
    initial = await save("/v1/ops/save_message_triggers", {"triggers": [trigger]})
    status, loaded, _ = await call("POST", "/v1/ops/get_message_triggers")
    assert status == 200 and loaded == initial
    # Editing one rule can resend a collection larger than the ordinary POST cap.
    many = [trigger, *[{**trigger, "id": f"rule-{index}", "responses": ["x" * 450] * 10}
                       for index in range(20)]]
    updated = await save("/v1/ops/save_message_triggers", {"triggers": many, "revision": initial["revision"]})
    assert [{key: value for key, value in reaction.items() if key != "creation_order"}
            for reaction in updated["triggers"]] == many
    orders = [reaction["creation_order"] for reaction in updated["triggers"]]
    assert orders == sorted(set(orders))
    assert orders[0] == initial["triggers"][0]["creation_order"]
    status, stale, _ = await call("POST", "/v1/ops/save_message_triggers", json={"triggers": [], "revision": initial["revision"]})
    assert status == 400 and stale["error_code"] == "message_triggers.chat_reactions_changed_reload_them_before"
    assert server.runtime.application.services.runtime_state.active_ai_personality == "Synthetic"
    assert not server.runtime.application.services.runtime_state.ai_memory_enabled
    assert server.runtime.application.dispatcher._message_triggers.list()[0].matches("HELLO")
    # Load a second composition only after inspecting persisted settings. No live
    # account, private profile, desktop host or second Twitch session is involved.
    profile = AppSettingsStore(ConfigFile(RuntimePaths.default().config_file)).snapshot()
    clone_settings = apply_ai_app_settings(settings(), profile)
    # This verifies configuration stores; the running composition exclusively owns
    # the persistent database. Use an independent synthetic database for the clone.
    clone_settings.database_url = "sqlite+aiosqlite:///:memory:"
    clone = build_application(clone_settings)
    await clone.startup()
    try:
        state = clone.services.runtime_state
        command = state.get_command_settings("ping")
        assert not command.enabled and command.aliases == ("latency",)
        assert command.permission.name == "MODERATOR" and command.cooldown.per_user_seconds == 7
        assert command.send_as == "reply"
        assert not state.ai_enabled and not profile.ai.memory_enabled
        assert clone.settings.ai_setup.primary.model == "gemini-synthetic-a"
        assert state.active_ai_personality == "Synthetic"
        assert clone.custom_commands.get_by_name("salute").responses == ("Hi {sender}",)
        assert clone.custom_commands.get_by_name("salute").send_as == "mention"
        assert not clone.services.filter_manager.filter_message("syntheticblocked")
        assert clone.services.command_restrictions.match("200", "123", "ask", "syntheticviewer")
        assert not clone.services.ai_user_blocks.list()
        assert clone.dispatcher._message_triggers.list()[0].id == "hello"
    finally:
        await clone.shutdown()


async def test_serialized_updates_failures_limits_and_safe_logs(api, monkeypatch):
    server, call = api
    replies = await asyncio.gather(*[call("POST", "/v1/ops/set_ai_memory_enabled", json={"enabled": bool(n % 2)}) for n in range(8)])
    assert all(reply[0] == 200 for reply in replies)
    persisted = AppSettingsStore(ConfigFile(RuntimePaths.default().config_file)).snapshot().ai.memory_enabled
    assert persisted == server.runtime.application.services.runtime_state.ai_memory_enabled
    record = logging.LogRecord("test", logging.ERROR, "", 0, "private-token-sentinel", (), None)
    record.event_kind = "twitch.connected"
    server.log_buffer.append(record, "private-token-sentinel")
    _, body, _ = await call("POST", "/v1/ops/get_recent_logs", json={})
    assert body["entries"][0]["message"] == "Twitch lifecycle: twitch.connected"
    assert "private-token-sentinel" not in json.dumps(body)
    def fail(*args, **kwargs):
        raise OSError("private-path-secret-sentinel")
    monkeypatch.setattr(server.service._app_settings, "update_ai_memory", fail)
    status, body, _ = await call("POST", "/v1/ops/set_ai_memory_enabled", json={"enabled": not persisted})
    assert status == 500 and "private-path-secret-sentinel" not in json.dumps(body)
    assert persisted == server.runtime.application.services.runtime_state.ai_memory_enabled
    # Each session has its own budget; the shared ceiling still covers them all.
    _, created, _ = await call("POST", "/v1/session", json={})
    tab = {"Authorization": "Bearer " + created["token"]}
    tab_digest = hashlib.sha256(created["token"].encode("ascii")).digest()
    started = asyncio.get_running_loop().time()
    assert (await call("POST", "/v1/ops/get_app_status", headers=tab))[0] == 200
    server.caller_requests[tab_digest].extend([started] * 119)
    assert (await call("POST", "/v1/ops/get_app_status", headers=tab))[0] == 429
    assert (await call("POST", "/v1/ops/get_app_status"))[0] == 200
    assert (await call("POST", "/v1/session/logout_all", json={}))[0] == 200
    assert (await call("POST", "/v1/ops/get_app_status"))[0] == 200
    assert tab_digest not in server.caller_requests
    server.requests.extend([started] * 600)
    assert (await call("POST", "/v1/ops/get_app_status"))[0] == 429


async def test_authenticated_activity_matches_desktop_without_raw_prose(api):
    from app.webview_host import WebUIBridge
    from types import SimpleNamespace
    server, call = api
    handler = OperatorActivityHandler(server.log_buffer)
    for kind, outcome, text in [("command.input", "received", "!ping <literal>"),
                                ("command.outcome", "cooldown", None),
                                ("chat.outgoing", "uncertain_send", "@viewer exact reply")]:
        record = logging.LogRecord("tests.activity", logging.WARNING, "", 0, "PRIVATE RAW PROSE", (), None)
        for key, value in event_metadata(kind, request_id="shared", command="ping", source="command",
                                         outcome=outcome, retry_after_seconds=12.5).items():
            setattr(record, key, value)
        record.event_text = text
        handler.emit(record)
    assert (await call("POST", "/v1/ops/get_recent_logs", headers={"Authorization": ""}, json={}))[0] == 401
    status, body, headers = await call("POST", "/v1/ops/get_recent_logs", json={})
    assert status == 200 and headers["Cache-Control"] == "no-store"
    desktop = WebUIBridge(SimpleNamespace(), log_buffer=server.log_buffer).get_recent_logs()
    assert body["entries"] == desktop["entries"]
    assert body["next_after_id"] == desktop["next_after_id"]
    assert "PRIVATE RAW PROSE" not in json.dumps(body)
    assert [entry["text"] for entry in body["entries"]] == ["!ping <literal>", None, "@viewer exact reply"]
    assert body["entries"][1]["context"]["retry_after_seconds"] == 12.5


async def test_recent_commands_share_logs_and_return_only_five_terminal_events(api):
    from app.webview_host import WebUIBridge
    from types import SimpleNamespace
    server, call = api
    handler = OperatorActivityHandler(server.log_buffer)

    def emit(kind, outcome, **context):
        record = logging.LogRecord("tests.activity", logging.INFO, "", 0, "PRIVATE PROSE", (), None)
        for key, value in event_metadata(kind, outcome=outcome, **context).items():
            setattr(record, key, value)
        handler.emit(record)

    for i in range(6):
        name = f"test{i}"
        emit("command.invoke", "executing", command=name)
        emit("command.terminal", "success", command=name, reason="confirmed_delivery",
             username="viewer_" + name, input_message_id="PRIVATE ID")
        emit("command.complete", "handler_completed", command=name)
    emit("command.terminal", "skipped", command="PRIVATE BLOCKED", reason="filters")
    assert (await call("POST", "/v1/ops/get_recent_commands", headers={"Authorization": ""}))[0] == 401
    status, body, headers = await call("POST", "/v1/ops/get_recent_commands")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert "PRIVATE" not in json.dumps(body)
    desktop = WebUIBridge(SimpleNamespace(), log_buffer=server.log_buffer)
    assert body == desktop.get_recent_commands()
    assert [entry["context"]["command"] for entry in body["entries"]] == [f"test{i}" for i in range(5, 0, -1)]
    assert [entry["context"]["username"] for entry in body["entries"]] == [f"viewer_test{i}" for i in range(5, 0, -1)]
    assert all(entry["event_kind"] == "command.terminal" for entry in body["entries"])
    assert all(entry in desktop.get_recent_logs()["entries"] for entry in body["entries"])


async def test_authenticated_correlation_and_filter_projection_is_sanitized(api):
    server, call = api
    handler = OperatorActivityHandler(server.log_buffer)
    for kind, outcome, reason in [("chat.correlation", "input_paused", "send_timeout"),
                                  ("chat.correlation", "input_dropped", "quarantine"),
                                  ("chat.correlation", "input_resumed", "quarantine_expired"),
                                  ("chat.filtered", "filters", "content_filter")]:
        record = logging.LogRecord("app.headless.chat", logging.INFO, "", 0, "PRIVATE prose", (), None)
        for key, value in event_metadata(kind, inherit_context=False, outcome=outcome,
                                         reason=reason, remaining_seconds=0, drop_count=2).items():
            setattr(record, key, value)
        record.event_text = "PRIVATE rejected text"
        handler.emit(record)
    assert (await call("POST", "/v1/ops/get_recent_logs", headers={"Authorization": ""}, json={}))[0] == 401
    status, body, headers = await call("POST", "/v1/ops/get_recent_logs", json={})
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert len(body["entries"]) == 4
    assert "PRIVATE" not in json.dumps(body)
    assert all(e["text"] is None for e in body["entries"])


async def test_partial_connections_headers_and_operation_deadlines_are_bounded(api, monkeypatch):
    server, call = api
    monkeypatch.setattr("app.management_api.CONNECTION_SECONDS", 0.1)
    reader, writer = await asyncio.open_connection("127.0.0.1", server.config.port)
    try:
        writer.write(b"GET /v1/ops/get_app_status HTTP/1.1\r\nHost:")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 1) == b""
    finally:
        writer.close()
        await writer.wait_closed()
    monkeypatch.setattr("app.management_api.CONNECTION_SECONDS", 35)
    connections = []
    try:
        for _ in range(33):
            connections.append(await asyncio.open_connection("127.0.0.1", server.config.port))
        assert await asyncio.wait_for(connections[-1][0].read(), 1) == b""
    finally:
        for _, connection in connections:
            connection.close()
        await asyncio.gather(*(connection.wait_closed() for _, connection in connections))
    reader, writer = await asyncio.open_connection("127.0.0.1", server.config.port)
    try:
        writer.write(b"GET /v1/ops/get_app_status HTTP/1.1\r\nHost: " + b"x" * 3000 + b"\r\n\r\n")
        await writer.drain()
        assert b"400" in await asyncio.wait_for(reader.read(), 1)
    finally:
        writer.close()
        await writer.wait_closed()
    async def slow_operation(enabled):
        await asyncio.sleep(10)
    monkeypatch.setattr(server.service, "_save_ai_memory_enabled", slow_operation)
    monkeypatch.setattr("app.management_api.REQUEST_SECONDS", 0.05)
    assert (await call("POST", "/v1/ops/set_ai_memory_enabled", json={"enabled": True}))[0] == 504
    from dataclasses import replace
    from app.management_api import OPERATIONS

    monkeypatch.setattr("app.management_api.REQUEST_SECONDS", 2)
    name = "save_command_restriction"
    monkeypatch.setitem(OPERATIONS, name, replace(OPERATIONS[name], timeout=0.05))
    monkeypatch.setattr(server.service, "_save_command_restriction", lambda data: asyncio.sleep(0.3))
    raw = {"username": "viewer", "command_ids": ["ask"], "expires_at": None, "note": ""}
    status, result, _ = await call("POST", "/v1/ops/save_command_restriction", json={"data": raw})
    assert (status, result["error_code"]) == (504, "webview_host.saving_restriction_timed_out_cancelled_refresh")
    assert not server.lock.locked()


async def test_api_cleanup_failure_still_closes_application(monkeypatch, unused_tcp_port):
    value = settings()
    stop = asyncio.Event()
    closed = []
    real_shutdown = __import__("app.container", fromlist=["Application"]).Application.shutdown
    async def shutdown(application):
        closed.append(True)
        await real_shutdown(application)
    async def session(**kwargs):
        kwargs["services"].runtime_state.set_twitch_connection_state("connected")
        stop.set()
        await kwargs["stop_event"].wait()
    async def fail_close(server):
        # Close the socket first; then exercise the runtime's failure path.
        if server.runner:
            await server.runner.cleanup()
        raise OSError("private-cleanup-sentinel")
    monkeypatch.setattr("app.container.Application.shutdown", shutdown)
    monkeypatch.setattr("app.bot_runtime.run_twitch_bot", session)
    monkeypatch.setattr(ManagementAPI, "close", fail_close)
    assert await headless.run_headless(value, AppSettings(), stop, startup_timeout=5, shutdown_timeout=2,
        management_config=ManagementConfig(TOKEN, port=unused_tcp_port)) == 1
    assert closed == [True]


async def test_headless_api_stop_start_keeps_supervisor_and_state(monkeypatch, unused_tcp_port):
    value = settings()
    stop = asyncio.Event()
    sessions = []
    async def session(**kwargs):
        sessions.append(kwargs["services"])
        kwargs["services"].runtime_state.set_twitch_connection_state("connected")
        await kwargs["stop_event"].wait()
    monkeypatch.setattr("app.bot_runtime.run_twitch_bot", session)
    config = ManagementConfig(TOKEN, port=unused_tcp_port)
    worker = asyncio.create_task(headless.run_headless(value, AppSettings(), stop,
        startup_timeout=5, shutdown_timeout=2, management_config=config))
    try:
        async with aiohttp.ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as client:
            for _ in range(100):
                if sessions:
                    break
                await asyncio.sleep(0.02)
            assert sessions
            for path in ("stop", "start", "stop", "start"):
                async with client.post(f"http://127.0.0.1:{unused_tcp_port}/v1/ops/{path}_bot", json={}) as response:
                    assert response.status == 200, await response.text()
                await asyncio.sleep(0.15)
                assert not worker.done()
            assert len(sessions) == 3 and sessions[0] is sessions[-1]
    finally:
        stop.set()
        assert await asyncio.wait_for(worker, 5) == 0
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", unused_tcp_port)) != 0


@pytest.mark.parametrize("mode", ["always_on", "stream_only", "manual", "disabled"])
async def test_process_restarts_honor_modes_with_management_available(monkeypatch, unused_tcp_port, mode):
    value = settings()
    store = AppSettingsStore(ConfigFile(RuntimePaths.default().config_file))
    store.update_operation_mode(mode)
    sessions = []
    async def session(**kwargs):
        sessions.append(True)
        kwargs["services"].runtime_state.set_twitch_connection_state("connected")
        await kwargs["stop_event"].wait()
    async def offline(*args):
        return False
    monkeypatch.setattr("app.bot_runtime.run_twitch_bot", session)
    monkeypatch.setattr("app.services.twitch.TwitchAPIService.get_broadcaster_live", offline)
    for _ in range(2):
        stop = asyncio.Event()
        worker = asyncio.create_task(headless.run_headless(value, store.snapshot(), stop,
            startup_timeout=5, shutdown_timeout=2, management_config=ManagementConfig(TOKEN, port=unused_tcp_port)))
        try:
            async with aiohttp.ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as client:
                for _ in range(200):
                    try:
                        async with client.post(f"http://127.0.0.1:{unused_tcp_port}/v1/ops/get_app_status", json={}) as response:
                            body = await response.json()
                        if not body["operation"]["pending"]:
                            break
                    except aiohttp.ClientConnectionError:
                        pass
                    await asyncio.sleep(0.01)
                assert body["operation"]["mode"] == mode
                assert body["running"] == (mode == "always_on")
                if mode == "manual":
                    async with client.post(f"http://127.0.0.1:{unused_tcp_port}/v1/ops/start_bot", json={}) as response:
                        assert response.status == 200
                    await asyncio.sleep(0.1)
                assert not worker.done()
        finally:
            stop.set()
            assert await asyncio.wait_for(worker, 5) == 0
    assert len(sessions) == (2 if mode in {"manual", "always_on"} else 0)


def _shutdown_task_frames(task):
    """Bounded await locations only: never task names, source lines or frame locals."""
    frames = []
    current = task.get_coro()
    for _ in range(16):
        code = getattr(current, "cr_code", None)
        frame = getattr(current, "cr_frame", None)
        if code is not None:
            frames.append((code.co_name, frame.f_lineno if frame is not None else None))
        current = getattr(current, "cr_await", None)
        if current is None:
            break
    return frames


@pytest.fixture
def shutdown_diagnostics(monkeypatch):
    """Retain phase durations and sample pending awaits before timeout cancellation."""
    from app.analytics import Analytics
    from app.container import Application
    from app.database.database import Database
    from app.operation_policy import OperationPolicy

    phases, applications = [], []
    build = headless.build_application
    def capture(value):
        application = build(value)
        applications.append(application)
        return application
    monkeypatch.setattr(headless, "build_application", capture)
    for owner, method in ((OperationPolicy, "close"), (BotRuntime, "stop_bot"),
                          (BotRuntime, "shutdown"), (Application, "shutdown"),
                          (Analytics, "close"), (Analytics, "flush"), (Database, "close")):
        def wrap(original, label):
            async def measured(*args, **kwargs):
                start = time.perf_counter()
                phases.append((label, "enter"))
                try:
                    return await original(*args, **kwargs)
                finally:
                    phases.append((label, round(time.perf_counter() - start, 6)))
            return measured
        monkeypatch.setattr(owner, method, wrap(getattr(owner, method), owner.__name__ + "." + method))
    cancel = headless._cancel_task
    async def capture_before_cancel(task, **kwargs):
        if getattr(task.get_coro(), "__name__", None) == "shutdown" and not task.done():
            tasks = [task, *(item for item in asyncio.all_tasks() if item is not task and not item.done())]
            pending = [_shutdown_task_frames(item) for item in tasks[:32]]
            logging.getLogger(__name__).warning("Shutdown deadline diagnostics: phases=%s pending=%s",
                phases[-32:], pending[:32])
        return await cancel(task, **kwargs)
    monkeypatch.setattr(headless, "_cancel_task", capture_before_cancel)
    return applications


async def test_shutdown_diagnostics_capture_before_cancellation(shutdown_diagnostics, caplog):
    entered = asyncio.Event()
    async def shutdown():
        private_payload = "PRIVATE-SHUTDOWN-SENTINEL"
        entered.set()
        await asyncio.Event().wait()
        return private_payload
    task = asyncio.create_task(shutdown(), name="PRIVATE-TASK-SENTINEL")
    await entered.wait()
    assert await headless._cancel_task(task)
    assert task.cancelled()
    assert "Shutdown deadline diagnostics" in caplog.text and "shutdown" in caplog.text
    assert "PRIVATE" not in caplog.text


async def test_shutdown_task_locations_exclude_private_locals_and_task_names():
    async def waiting():
        private_payload = "PRIVATE-DIAGNOSTIC-SENTINEL"
        await asyncio.Event().wait()
        return private_payload
    task = asyncio.create_task(waiting(), name="PRIVATE-TASK-SENTINEL")
    try:
        await asyncio.sleep(0)
        locations = _shutdown_task_frames(task)
        assert locations and len(locations) <= 16
        assert "PRIVATE" not in str(locations)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_terminal_twitch_failure_leaves_browser_management_alive(monkeypatch, unused_tcp_port, shutdown_diagnostics):
    value = settings()
    stop = asyncio.Event()
    failed = asyncio.Event()
    async def session(**kwargs):
        kwargs["services"].runtime_state.set_twitch_connection_state("auth_required")
        failed.set()
        await kwargs["stop_event"].wait()
    monkeypatch.setattr("app.bot_runtime.run_twitch_bot", session)
    worker = asyncio.create_task(headless.run_headless(value, AppSettings(), stop,
        startup_timeout=5, shutdown_timeout=2, management_config=ManagementConfig(TOKEN, port=unused_tcp_port)))
    try:
        await asyncio.wait_for(failed.wait(), 5)
        await asyncio.sleep(0.2)
        async with aiohttp.ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as client:
            async with client.post(f"http://127.0.0.1:{unused_tcp_port}/v1/ops/get_app_status", json={}) as response:
                body = await response.json()
                assert response.status == 200
            assert body["operation"]["error"] == "connection_failed"
            assert not body["operation"]["desired_running"]
            assert not worker.done()
            async with client.post(f"http://127.0.0.1:{unused_tcp_port}/v1/ops/set_bot_mode", json={"mode": "disabled"}) as response:
                assert response.status == 200
    finally:
        stop.set()
        assert await asyncio.wait_for(worker, 5) == 0
    application = shutdown_diagnostics[0]
    assert application.database._retention_task is None
    assert application.services.analytics._connection is None
    assert application.services.analytics._task.done()


def test_private_bind_token_files_and_secret_safe_configuration(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        load_management_token()
    path = tmp_path / "token"
    path.write_text(TOKEN + "\n", encoding="ascii")
    monkeypatch.setenv("HEETKIT_MANAGEMENT_TOKEN_FILE", str(path))
    assert load_management_token() == TOKEN
    assert "HEETKIT_MANAGEMENT_TOKEN" not in __import__("os").environ
    assert TOKEN not in repr(ManagementConfig(TOKEN))
    monkeypatch.setenv("HEETKIT_MANAGEMENT_TOKEN", TOKEN)
    with pytest.raises(ValueError):
        load_management_token()
    monkeypatch.delenv("HEETKIT_MANAGEMENT_TOKEN")
    for raw in (b"short", b"x" * 1025, b"\xff" * 45, TOKEN.encode() + b"\nextra"):
        path.write_bytes(raw)
        with pytest.raises(ValueError) as error:
            load_management_token()
        assert TOKEN not in str(error.value)
    for host in ("8.8.8.8", "example.com", "0.0.0.0", "224.0.0.1"):
        with pytest.raises(ValueError):
            ManagementConfig(TOKEN, host=host)
    assert ManagementConfig(TOKEN, host="0.0.0.0", allowed_host="127.0.0.1:8765").authorities == {"127.0.0.1:8765"}


async def test_browser_session_origin_expiry_revocation_and_capacity(api):
    server, call = api
    origin = f"http://127.0.0.1:{server.config.port}"
    headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin"}
    for change in ({"Origin": "null"}, {"Origin": "https://evil.test"},
                   {"Sec-Fetch-Site": "same-site"},
                   {"Origin": origin + "/"}, {"Authorization": ""}):
        status, body, _ = await call("POST", "/v1/session", json={}, headers=headers | change)
        assert status in (401, 403)
        assert "token" not in body and not server.sessions
    status, body, response_headers = await call("POST", "/v1/session", json={}, headers=headers)
    assert status == 200 and body["expires_in"] == 3600
    token = body["token"]
    assert token != TOKEN and token not in repr(server.sessions)
    assert response_headers["Cache-Control"] == "no-store" and "Set-Cookie" not in response_headers
    browser = headers | {"Authorization": "Bearer " + token}
    assert (await call("GET", "/v1/session", headers=browser))[0] == 200
    assert (await call("POST", "/v1/ops/get_snapshot", headers=browser))[0] == 200
    assert (await call("POST", "/v1/session", json={}, headers=browser))[0] == 401
    assert (await call("POST", "/v1/session/logout", json={}, headers=browser))[0] == 200
    assert (await call("POST", "/v1/ops/get_app_status", headers=browser))[0] == 401
    for _ in range(8):
        _, body, _ = await call("POST", "/v1/session", json={}, headers=headers)
    assert len(server.sessions) == 8
    status, rejected, _ = await call("POST", "/v1/session", json={}, headers=headers)
    assert status == 400 and rejected["error_code"] == "management_api.session_limit_reached_sign_out_first"
    assert len(server.sessions) == 8
    token = body["token"]
    digest = hashlib.sha256(token.encode()).digest()
    server.sessions[digest] = 0
    assert (await call("POST", "/v1/ops/get_app_status", headers=browser | {"Authorization": "Bearer " + token}))[0] == 401
    assert len(server.sessions) == 7
    # Private plaintext browser origins are refused; an exact HTTPS origin works.
    server.config = ManagementConfig(TOKEN, port=server.config.port, allowed_host="192.168.0.5:8765")
    for scheme, expected in (("http", 403), ("https", 200)):
        assert (await call("POST", "/v1/session", json={}, headers={
            "Host": "192.168.0.5:8765", "Origin": scheme + "://192.168.0.5:8765",
            "Sec-Fetch-Site": "same-origin"}))[0] == expected


async def test_remembered_session_survives_restart_slides_and_ends_with_the_token(api):
    server, call = api
    for payload in ({"remember": "yes"}, {"remember": True, "extra": 1}):
        assert (await call("POST", "/v1/session", json=payload))[0] == 400
    _, tab, _ = await call("POST", "/v1/session", json={"remember": False})
    status, remembered, _ = await call("POST", "/v1/session", json={"remember": True})
    assert status == 200 and remembered["expires_in"] == 7 * 86400 and tab["expires_in"] == 3600
    stored = json.loads(server.sessions_file.read_text())
    assert remembered["token"] not in json.dumps(stored) and len(stored["sessions"]) == 1
    assert os.name != "posix" or server.sessions_file.stat().st_mode & 0o077 == 0
    browser = {"Authorization": "Bearer " + remembered["token"]}
    digest = hashlib.sha256(remembered["token"].encode()).digest()
    # Use after more than a day slides the expiry forward and saves it.
    server.sessions[digest] -= 2 * 86400
    assert (await call("GET", "/v1/session", headers=browser))[1]["expires_in"] > 7 * 86400 - 5

    def restarted(token=TOKEN):
        return ManagementAPI(server.runtime, ManagementConfig(token, port=server.config.port), RecentLogBuffer(),
                             policy=server.policy)
    assert set(restarted().sessions) == {digest}
    assert restarted("rotated_management_token_" + "y" * 32).sessions == {}
    server.sessions_file.write_text(json.dumps({"admin": server._administrator_digest(),
        "sessions": {digest.hex(): time.time() + 8 * 86400}}), encoding="utf-8")
    assert restarted().sessions == {}
    assert json.loads(server.sessions_file.read_text())["sessions"] == {}
    server.sessions_file.write_text("{broken", encoding="utf-8")
    assert restarted().sessions == {}
    server._save_remembered()
    other = hashlib.sha256(tab["token"].encode()).digest()
    assert other in server.sessions
    assert (await call("POST", "/v1/session/logout_all", json={}, headers=browser))[0] == 200
    assert (await call("GET", "/v1/session", headers=browser))[0] == 401
    assert not server.sessions and restarted().sessions == {}
    for token in (tab["token"], remembered["token"]):
        assert (await call("GET", "/v1/session", headers={"Authorization": "Bearer " + token}))[0] == 401


async def test_slow_model_discovery_does_not_block_a_read(api, monkeypatch):
    server, call = api
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_discovery(provider=None):
        entered.set()
        await release.wait()
        return {"ok": True, "models": []}

    monkeypatch.setattr(server.operations, "discover_ai_models", slow_discovery)
    discovery = asyncio.create_task(call("POST", "/v1/ops/discover_ai_models", json={}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        status, _, _ = await asyncio.wait_for(call("POST", "/v1/ops/get_snapshot", json={}), timeout=1)
        assert status == 200
    finally:
        release.set()
    assert (await discovery)[0] == 200


async def test_session_queued_before_logout_cannot_mutate(api):
    server, call = api
    _, body, _ = await call("POST", "/v1/session", json={})
    token = body["token"]
    await server.lock.acquire()
    pending = asyncio.create_task(call("POST", "/v1/ops/set_ai_memory_enabled", json={"enabled": False},
        headers={"Authorization": "Bearer " + token}))
    try:
        for _ in range(100):
            if server.active:
                break
            await asyncio.sleep(0.01)
        assert server.active == 1
        server.sessions.clear()
    finally:
        server.lock.release()
    assert (await pending)[0] == 401
    assert server.runtime.application.services.runtime_state.ai_memory_enabled


async def test_built_frontend_delivery_is_allowlisted_and_isolated(api, tmp_path):
    server, call = api
    server.frontend = tmp_path / "ui"
    (server.frontend / "assets").mkdir(parents=True)
    (server.frontend / "index.html").write_text('<html><head></head><body><script src="./assets/index-test.js"></script></body></html>')
    (server.frontend / "assets/index-test.js").write_text('console.log("synthetic");')
    (server.frontend / "assets/index-test.css").write_text('body{color:white}')
    (server.frontend / "assets/inter-test.woff2").write_text('synthetic-font')
    (server.frontend / "assets/private.json").write_text('private-sentinel')
    (server.frontend / "private.txt").write_text('private-sentinel')
    (server.frontend / "assets/index-test.js.map").write_text('private-sentinel')
    url = f"http://127.0.0.1:{server.config.port}"
    async with aiohttp.ClientSession(trust_env=False) as client:
        for path, kind in (("/", "text/html"), ("/index.html", "text/html"),
                           ("/assets/index-test.js", "text/javascript"), ("/assets/index-test.css", "text/css"),
                           ("/assets/inter-test.woff2", "font/woff2")):
            async with client.get(url + path) as response:
                text = await response.text()
                assert response.status == 200 and response.content_type == kind
                compiled = path.startswith("/assets/")
                assert response.headers["Cache-Control"] == (
                    "private, max-age=31536000, immutable" if compiled else "no-store")
                # woff2 is already compressed; only JS and CSS are gzipped.
                assert ("Content-Encoding" in response.headers) == (compiled and kind != "font/woff2")
                assert response.headers["Cross-Origin-Resource-Policy"] == "same-origin"
                csp = response.headers["Content-Security-Policy"]
                assert "script-src 'self';" in csp and "frame-ancestors 'none'" in csp
                assert "private-sentinel" not in text
                if kind == "text/html":
                    assert '<meta name="heetkit-transport" content="http">' in text
        for path in ("/private.txt", "/assets/private.json", "/assets/index-test.js.map",
                     "/auth/tokens.json", "/.env", "/assets/%2e%2e/private.txt"):
            async with client.get(url + path) as response:
                assert response.status in (400, 404)
                assert "private-sentinel" not in await response.text()
        async with client.get(url + "/", headers={"Sec-Fetch-Site": "cross-site"}) as response:
            assert response.status == 403
        async with client.get(url + "/?token=private-sentinel") as response:
            assert response.status == 400
    (server.frontend / "assets/index-test.js").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    async with aiohttp.ClientSession() as client:
        async with client.get(url + "/assets/index-test.js") as response:
            assert response.status == 503
    assert (await call("POST", "/v1/ops/get_app_status", headers={"Authorization": ""}))[0] == 401


async def test_browser_presentation_routes_apply_save_and_log_cursor(api, monkeypatch):
    server, call = api
    for path in ("/v1/ops/get_snapshot", "/v1/ops/get_management_setup", "/v1/ops/get_about_info"):
        status, body, _ = await call("POST", path)
        assert status == 200
        assert "private-client-sentinel" not in json.dumps(body) and TOKEN not in json.dumps(body)
        assert str(RuntimePaths.default().root) not in json.dumps(body)
    _, setup, _ = await call("POST", "/v1/ops/get_management_setup")
    assert setup["credentials"][0]["configured"] and setup["twitch"]["client_id"] == "synthetic-client"
    assert (await call("POST", "/v1/ops/replace_credential", json={"name": "gemini_api_key", "value": "private-provider-sentinel"}))[0] == 200
    _, provider, _ = await call("POST", "/v1/ops/get_ai_provider_settings")
    assert provider["settings"]["credential"]["configured"]
    assert "private-provider-sentinel" not in json.dumps(provider)
    command = {"command_name": "ping", "enabled": False, "per_user_seconds": 7,
               "global_seconds": 3, "permission": "MODERATOR"}
    assert (await call("POST", "/v1/ops/apply_command_settings", json=command))[0] == 200
    ping = next(item for item in server.service.get_commands()["commands"] if item["name"] == "ping")
    assert not ping["enabled"] and not ping["saved"]
    for path, data in (("/v1/ops/apply_filters", {"payload": {"words": ["blocked"], "phrases": [], "patterns": []}}),
                       ("/v1/ops/apply_profile_instructions", {"prompt": "Synthetic instructions"}),
                       ("/v1/ops/apply_personality", {"personality": "neutral", "prompt": "Synthetic prompt"}),
                       ("/v1/ops/reset_all_builtin_commands", {})):
        assert (await call("POST", path, json=data))[0] == 200
    async def discover(provider):
        assert provider == "gemini"
        return ["gemini-synthetic"]
    monkeypatch.setattr(server.runtime.application.services.ai, "discover_models", discover)
    assert (await call("POST", "/v1/ops/discover_ai_models", json={}))[1]["models"] == ["gemini-synthetic"]
    record = logging.LogRecord("test", logging.INFO, "", 0, "private-chat-sentinel", (), None)
    server.log_buffer.append(record, "private-chat-sentinel")
    _, body, _ = await call("POST", "/v1/ops/get_recent_logs", json={"limit": 1})
    assert body["entries"] == [] and body["next_after_id"] > 0
    record.event_kind = "twitch.connected"
    server.log_buffer.append(record, "private-chat-sentinel")
    _, body, _ = await call("POST", "/v1/ops/get_recent_logs", json={"after_id": body["next_after_id"]})
    assert body["entries"][0]["source"] == "lifecycle" and body["entries"][0]["context"] == {}
    assert "private-chat-sentinel" not in json.dumps(body)


async def test_server_logs_snapshot_spans_retained_pages_and_preserves_projected_cursor(api):
    server, call = api
    record = logging.LogRecord("tests.activity", logging.INFO, "", 0, "synthetic", (), None)
    record.event_kind = "twitch.connected"
    for _ in range(450):
        server.log_buffer.append(record, "synthetic")
    record.event_kind = None
    server.log_buffer.append(record, "hidden-private-diagnostic")
    _, initial, _ = await call("POST", "/v1/ops/get_recent_logs", json={"snapshot": True})
    assert [entry["id"] for entry in initial["entries"]] == list(range(1, 451))
    assert initial["next_after_id"] == 451
    assert "hidden-private-diagnostic" not in json.dumps(initial)
    assert (await call("POST", "/v1/ops/get_recent_logs", json={"snapshot": True, "after_id": 1}))[0] == 400
    assert (await call("POST", "/v1/ops/get_recent_logs", json={"snapshot": 1}))[0] == 400


async def test_server_setup_guide_save_failure_retry_and_profile_reload(api, monkeypatch):
    server, call = api
    path = RuntimePaths.default().config_file
    before = AppSettingsStore(ConfigFile(path)).snapshot().ai
    assert server.setup_status()["twitch"]["saved_bot_authorization"] is True
    with monkeypatch.context() as patch:
        def reject(*args, **kwargs):
            raise OSError("private path")
        patch.setattr("app.app_settings.save_app_settings", reject)
        _, failure, _ = await call("POST", "/v1/ops/save_setup_guide", json={"dismissed": False, "ai_skipped": True})
        assert not failure["ok"] and failure["error_code"] == "management.could_not_save_setup_guidance_check"
        assert "error" not in failure
    assert not AppSettingsStore(ConfigFile(path)).snapshot().ai.setup_guide_ai_skipped
    _, saved, _ = await call("POST", "/v1/ops/save_setup_guide", json={"dismissed": False, "ai_skipped": True})
    assert saved == {"ok": True, "dismissed": False, "ai_skipped": True}
    after = AppSettingsStore(ConfigFile(path)).snapshot().ai
    assert after.setup_guide_ai_skipped and after.setup == before.setup and after.provider == before.provider


async def test_server_leaderboard_exclusions_are_scoped_and_month_is_utc(api):
    _, call = api
    endpoint = "/v1/ops/save_leaderboard_settings"
    assert (await call("POST", endpoint, json={"channel_id": "201", "exclusions": ["otherbot"]}))[1]["ok"] is False
    assert (await call("POST", endpoint, json={"channel_id": "200", "exclusions": [" @OtherBot "]}))[1]["ok"] is True
    assert (await call("POST", endpoint, json={"channel_id": "200", "zone": "UTC", "exclusions": []}))[0] == 400
    _, response, _ = await call("POST", "/v1/ops/get_leaderboards", json={})
    board = response["leaderboards"]
    assert board["exclusions"] == ["otherbot"]
    assert board["month"]["started_at"].endswith("01T00:00:00+00:00")
    assert "zone" not in board and "zone" not in board["month"]
    assert board["counting_enabled"] is True
    assert (await call("POST", "/v1/ops/configure_leaderboard_counting", json={"enabled": False}))[0] == 200
    _, paused, _ = await call("POST", "/v1/ops/get_leaderboards", json={})
    assert paused["leaderboards"]["counting_enabled"] is False


@pytest.mark.parametrize("origin", [
    "http://server.example.com", "https://*.example.com", "https://example.com/",
    "https://example.com/path", "https://user@example.com", "https://example.com?x=1",
    "https://example.com#fragment", "https://Example.com", "https://example.com.",
    "https://example..com", "https://-example.com", "https://example-.com",
    "https://localhost", "https://127.0.0.1", "https://example.com:443",
    "https://example.com:00444", "https://example.com:0", "https://example.com:65536",
    "https://\u00e9xample.com", "https://example.com\\evil.test", "https://example.com\n",
])
def test_remote_origin_is_strict_canonical_configuration(origin):
    with pytest.raises(ValueError):
        ManagementConfig(TOKEN, trusted_origin=origin, trusted_proxies=("127.0.0.1",))


def test_remote_proxy_configuration_has_no_implicit_trust():
    for kwargs in ({"trusted_origin": REMOTE_ORIGIN}, {"trusted_proxies": ("127.0.0.1",)},
                   {"twitch_redirect_uri": REMOTE_ORIGIN + "/oauth/callback"},
                   {"trusted_origin": REMOTE_ORIGIN, "trusted_proxies": ("0.0.0.0",)},
                   {"trusted_origin": REMOTE_ORIGIN, "trusted_proxies": ("127.0.0.0/8",)},
                   {"trusted_origin": REMOTE_ORIGIN, "trusted_proxies": ("localhost",)}):
        with pytest.raises(ValueError):
            ManagementConfig(TOKEN, **kwargs)
    common = {"trusted_origin": REMOTE_ORIGIN, "trusted_proxies": ("127.0.0.1",)}
    for redirect in ("http://server.example-tailnet.ts.net/oauth/callback", "https://evil.test/oauth/callback",
                     REMOTE_ORIGIN + "/wrong", REMOTE_ORIGIN + "/oauth/callback?x=1"):
        with pytest.raises(ValueError):
            ManagementConfig(TOKEN, **common, twitch_redirect_uri=redirect)
    with pytest.raises(ValueError):
        ManagementConfig(TOKEN, **common, allowed_host="127.0.0.1:8765")
    assert ManagementConfig(TOKEN, **common).authorities == {"server.example-tailnet.ts.net"}
    assert ManagementConfig(TOKEN, trusted_origin=REMOTE_ORIGIN + ":8443",
        trusted_proxies=("::1",)).authorities == {"server.example-tailnet.ts.net:8443"}


@pytest.mark.parametrize("options,redirect,enabled", [
    ({}, "http://localhost:8765/oauth/callback", True),
    ({"port": 9765}, "http://localhost:9765/oauth/callback", True),
    ({"host": "::1"}, "http://localhost:8765/oauth/callback", True),
    ({"host": "0.0.0.0", "allowed_host": "127.0.0.1:9765"}, "http://localhost:9765/oauth/callback", True),
    ({"host": "127.0.0.2"}, "http://localhost:8765/oauth/callback", False),
    ({"host": "0.0.0.0", "allowed_host": "127.0.0.2:9765"}, "http://localhost:9765/oauth/callback", False),
    ({"host": "192.168.1.2"}, "http://localhost:8765/oauth/callback", False),
    ({"trusted_origin": REMOTE_ORIGIN, "trusted_proxies": ("127.0.0.1",)}, "http://localhost:8765/oauth/callback", False),
    ({"trusted_origin": REMOTE_ORIGIN, "trusted_proxies": ("127.0.0.1",),
      "twitch_redirect_uri": REMOTE_ORIGIN + "/oauth/callback"}, REMOTE_ORIGIN + "/oauth/callback", True),
])
def test_server_callback_configuration_uses_management_port(options, redirect, enabled):
    config = ManagementConfig(TOKEN, **options)
    assert config.oauth_redirect_uri == redirect
    assert config.oauth_callback_enabled is enabled
    # Callback aliases never expand the management/API Host allowlist.
    if config.allowed_host:
        assert config.authorities == {config.allowed_host}


async def test_forwarding_is_rejected_outside_explicit_proxy_mode(api):
    _, call = api
    for header, value in (("Forwarded", "proto=https"), ("X-Forwarded-Host", "evil.test"),
                          ("X-Forwarded-For", "127.0.0.1"), ("X-Forwarded-Proto", "https")):
        assert (await call("POST", "/v1/ops/get_app_status", headers={header: value}))[0] == 403


async def test_remote_host_origin_and_socket_peer_cannot_be_substituted(api):
    server, call = api
    server.config = ManagementConfig(TOKEN, port=server.config.port,
        trusted_origin=REMOTE_ORIGIN, trusted_proxies=("127.0.0.1",))
    headers = {"Host": "server.example-tailnet.ts.net", "Origin": REMOTE_ORIGIN,
               "X-Forwarded-Proto": "https", "X-Forwarded-Host": "server.example-tailnet.ts.net",
               "X-Forwarded-For": "100.100.100.100", "Sec-Fetch-Site": "same-origin"}
    assert (await call("POST", "/v1/session", json={}, headers=headers))[0] == 200
    for changes in ({"Host": "evil.test"}, {"Host": "server.example-tailnet.ts.net:443"},
                    {"Host": "server.example-tailnet.ts.net.evil.test"},
                    {"Origin": "http://server.example-tailnet.ts.net"}, {"Origin": REMOTE_ORIGIN + "/"},
                    {"Origin": "null"}, {"Origin": "https://evil.test"},
                    {"X-Forwarded-Proto": "http"}, {"X-Forwarded-Proto": "https,http"},
                    {"X-Forwarded-Host": "evil.test"}, {"X-Forwarded-For": "1.2.3.4, 127.0.0.1"},
                    {"Forwarded": "proto=https"}, {"X-Forwarded-Port": "443"},
                    {"Sec-Fetch-Site": "cross-site"}):
        assert (await call("POST", "/v1/session", json={}, headers=headers | changes))[0] == 403
    for name in ("Origin", "X-Forwarded-Proto", "X-Forwarded-Host", "X-Forwarded-For"):
        duplicate = list(headers.items()) + [(name, headers[name])]
        assert (await call("POST", "/v1/ops/get_app_status", headers=duplicate))[0] == 403, name
    # aiohttp's client normalizes Host; use the wire to test duplicate authorities.
    reader, writer = await asyncio.open_connection("127.0.0.1", server.config.port)
    writer.write(b"GET /v1/ops/get_app_status HTTP/1.1\r\nHost: server.example-tailnet.ts.net\r\nHost: evil.test\r\n\r\n")
    await writer.drain()
    assert b" 400 " in await reader.readline()  # Rejected by aiohttp's HTTP parser.
    writer.close()
    await writer.wait_closed()
    server.config = ManagementConfig(TOKEN, port=server.config.port,
        trusted_origin=REMOTE_ORIGIN, trusted_proxies=("127.0.0.2",))
    assert (await call("POST", "/v1/session", json={}, headers=headers))[0] == 403


async def test_https_termination_with_isolated_real_proxy(api, tmp_path, unused_tcp_port_factory):
    # One local test certificate and HTTPS proxy, no DNS, Tailscale or live accounts.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    import ipaddress
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "isolated-test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "proxy.pem", tmp_path / "proxy-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    trust = ssl.create_default_context(cafile=str(cert_path))
    server, _ = api
    server.config = ManagementConfig(TOKEN, port=server.config.port,
        trusted_origin=REMOTE_ORIGIN, trusted_proxies=("127.0.0.1",))
    async with aiohttp.ClientSession(trust_env=False) as upstream:
        async def proxy(request):
            # Same boundary as Tailscale Serve: overwrite forwarding information,
            # preserve Host/Origin, and never turn network identity into API auth.
            headers = {k: v for k, v in request.headers.items()
                       if not k.lower().startswith("x-forwarded-") and k.lower() != "forwarded"}
            headers.update({"X-Forwarded-Proto": "https", "X-Forwarded-Host": request.headers["Host"],
                            "X-Forwarded-For": request.remote})
            async with upstream.request(request.method, f"http://127.0.0.1:{server.config.port}" + request.raw_path,
                    data=await request.read(), headers=headers, allow_redirects=False) as response:
                return web.Response(body=await response.read(), status=response.status,
                    headers={k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "connection")})
        application = web.Application()
        application.router.add_route("*", "/{path:.*}", proxy)
        runner = web.AppRunner(application, access_log=None)
        await runner.setup()
        proxy_port = unused_tcp_port_factory()
        await web.TCPSite(runner, "127.0.0.1", proxy_port, ssl_context=tls).start()
        try:
            async with aiohttp.ClientSession(trust_env=False) as browser:
                url = f"https://127.0.0.1:{proxy_port}"
                headers = {"Host": "server.example-tailnet.ts.net", "Origin": REMOTE_ORIGIN,
                           "Authorization": "Bearer " + TOKEN, "X-Forwarded-Host": "evil.test"}
                async with browser.post(url + "/v1/session", json={}, headers=headers, ssl=trust) as response:
                    assert response.status == 200
                    session = (await response.json())["token"]
                    assert "Set-Cookie" not in response.headers
                headers["Authorization"] = "Bearer " + session
                async with browser.post(url + "/v1/ops/get_app_status", json={}, headers=headers, ssl=trust) as response:
                    assert response.status == 200
                headers.pop("Authorization")
                async with browser.post(url + "/v1/ops/get_app_status", json={}, headers=headers, ssl=trust) as response:
                    assert response.status == 401
        finally:
            await runner.cleanup()
