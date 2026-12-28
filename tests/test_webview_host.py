"""Tests for the desktop host bridge without opening a native window."""

import asyncio
import logging
import subprocess
import sys
import threading
from pathlib import Path
from concurrent.futures import CancelledError as FutureCancelledError, Future
from types import SimpleNamespace
from typing import cast

import pytest

from app.commands.registry import CommandRegistry
from app.app_settings import (
    AIModelPair,
    AISettings,
    AppSettings,
    AppSettingsStore,
    StartupSettings,
    TwitchSettings,
)
from app.config.settings import Settings
from app.container import Application
from app.credentials import CredentialError, CredentialName
from app.runtime_paths import DATA_DIR_ENV
from app.runtime_state import RuntimeState
from app.services.updates import RELEASE_PAGE_URL, UpdateCheckError
from app.twitch.client import OAUTH_REDIRECT_URI
from app.twitch.permissions import Permission
from app.utils.cooldown import CooldownPolicy
from app.utils.logging import RecentLogBuffer, RecentLogHandler
from app.webview_host import (
    AsyncioBackendHost,
    BridgeOperationTimedOut,
    DesktopAlreadyRunningError,
    DesktopController,
    DESKTOP_OPERATIONS,
    WebUIBridge,
    apply_ai_app_settings,
    apply_twitch_app_settings,
    desktop_instance_guard,
    expose_frontend_operations,
    main,
    resolve_auto_start,
    resolve_frontend_url,
)
from app.config_file import ConfigFile


def complete_bridge_coroutine(coroutine) -> Future:
    future: Future = Future()
    try:
        future.set_result(asyncio.run(coroutine))
    except BaseException as error:
        future.set_exception(error)
    return future


@pytest.mark.parametrize("name,payload,outcome,expected", [
    ("get_announcements", {}, {"ok": True, "announcements": []}, {"ok": True, "announcements": [], "command_set": "200"}),
    ("save_announcements", {"announcements": [], "revision": "abc", "expected_command_set": "200"}, {"ok": True}, {"ok": True, "command_set": "200"}),
    ("save_ai_memory_limits", {"stored": 3, "context": 2}, None, {"ok": True}),
    ("get_profile_info", {}, {"path": "synthetic"}, {"path": "synthetic"}),
    ("update_twitch_settings", {"target_channel": "channel", "target_channel_user_id": "200"}, {"ok": True}, {"ok": True}),
    ("save_twitch_preset", {"preset_id": None, "display_name": "Test", "target_channel": "channel", "target_channel_user_id": "200"}, {"ok": True}, {"ok": True}),
    ("start_ai_playground", {"prompt": "Hello"}, {"ok": True, "request_id": "test"}, {"ok": True, "request_id": "test"}),
    ("get_announcements", {}, OSError(), {"ok": False, "error_code": "webview_host.could_not_read_announcement_status", "error_params": {}}),
    ("save_ai_setup", {"settings": {"primary": {"provider": "gemini", "model": "gemini-synthetic", "thinking": "default", "search": False}}}, RuntimeError(), {"ok": False, "error_code": "webview_host.could_not_save_ai_setup_reload", "error_params": {}}),
    ("get_analytics", {"days": 2}, ValueError(), {"ok": False, "error_code": "webview_host.check_selected_window_confirmation_memory_limits", "error_params": {}}),
    ("start_ai_playground", {"prompt": "Hello"}, BridgeOperationTimedOut(), {"ok": False, "error_code": "webview_host.playground_control_timed_out_try_again", "error_params": {}}),
    ("save_command_restriction", {"expected_command_set": "200", "data": {"username": "viewer", "command_ids": ["ask"], "expires_at": None, "note": ""}}, FutureCancelledError(), {"ok": False, "error_code": "webview_host.saving_restriction_timed_out_cancelled_refresh", "error_params": {}}),
    ("get_opt_outs", {}, OSError(), {"ok": False, "error_code": "webview_host.privacy_management_could_not_complete_refresh", "error_params": {}}),
    ("get_profile_info", {"path": "injected"}, None, {"ok": False, "error_code": "validation.unknown_field", "error_params": {"field": "path"}}),
    ("save_announcements", {}, None, {"ok": False, "error_code": "validation.required", "error_params": {"field": "announcements"}}),
    ("get_profile_info", [], None, {"ok": False, "error_code": "operations.operation_arguments_must_be_a_json_object", "error_params": {}}),
    ("_backend.application", {}, None, {"ok": False, "error_code": "webview_host.unknown_operation", "error_params": {}}),
    ("set_bot_mode", {"mode": "manual"}, None, {"ok": False, "error_code": "webview_host.unknown_operation", "error_params": {}}),
])
def test_desktop_registry_call(name, payload, outcome, expected, monkeypatch):
    import inspect

    application = SimpleNamespace(channel_config=SimpleNamespace(key="200"))
    bridge = WebUIBridge(SimpleNamespace(application=application, submit=complete_bridge_coroutine))
    operation = DESKTOP_OPERATIONS.get(name)
    calls = []
    if operation is not None:
        def execute(**arguments):
            calls.append(arguments)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        async def execute_async(**arguments):
            return execute(**arguments)

        asynchronous = inspect.iscoroutinefunction(getattr(bridge, operation.attribute))
        monkeypatch.setattr(bridge, operation.attribute, execute_async if asynchronous else execute)
    assert bridge.call(name, payload) == expected
    if expected.get("error_code") in {"validation.unknown_field", "validation.required", "operations.operation_arguments_must_be_a_json_object"}:
        assert calls == []
    elif operation is not None:
        assert calls == [{key: value for key, value in payload.items() if key != "expected_command_set"}]


def test_registry_timeout_uses_operation_deadline_and_observes_late_results(monkeypatch, caplog):
    from dataclasses import replace

    operation = replace(DESKTOP_OPERATIONS["get_announcements"], timeout=0.001)
    monkeypatch.setitem(DESKTOP_OPERATIONS, "get_announcements", operation)
    for failure in (False, True):
        future = Future()
        future.set_running_or_notify_cancel()

        def submit(coroutine):
            coroutine.close()
            return future

        bridge = WebUIBridge(SimpleNamespace(submit=submit))
        with caplog.at_level(logging.WARNING, logger="app.webview.bridge"):
            assert bridge.call("get_announcements", {}) == {
                "ok": False, "error_code": "webview_host.could_not_read_announcement_status", "error_params": {},
            }
            if failure:
                future.set_exception(RuntimeError("synthetic late failure"))
            else:
                future.set_result({"ok": True})
        message = "failed" if failure else "completed"
        assert f"{message} after its UI deadline operation=get_announcements" in caplog.text


def test_analytics_and_memory_desktop_adapters_share_backend_operations(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from app.analytics import Analytics
    from app.config.profile_settings import apply_ai_app_settings
    from app.database.database import Database
    from app.database.repository import UserRepository
    from app.leaderboards import Leaderboards
    store = AppSettingsStore(ConfigFile(tmp_path / "settings.json"))
    settings = Settings()
    settings = apply_ai_app_settings(settings, store.snapshot())
    collector = Analytics(None)

    database = Database("sqlite+aiosqlite:///:memory:")
    twitch = SimpleNamespace(chat_connected=False, leaderboard_connection=lambda: (None, None))
    twitch.leaderboards = Leaderboards(UserRepository(database.session_factory), twitch, settings)

    app = SimpleNamespace(settings=settings,
        registry=SimpleNamespace(definitions=lambda: [SimpleNamespace(name="ping")]),
        custom_commands=SimpleNamespace(list=lambda: []),
        database=database, services=SimpleNamespace(
            runtime_state=SimpleNamespace(command_namespace_lock=threading.RLock(),
                get_command_settings=lambda name: SimpleNamespace(primary_name=name)),
            analytics=collector, users=SimpleNamespace(retained_count=AsyncMock(return_value=9)),
            twitch=twitch))
    bridge = WebUIBridge(SimpleNamespace(application=app, submit=complete_bridge_coroutine), app_settings=store)
    assert {"get_analytics", "configure_analytics", "configure_leaderboard_counting", "reset_analytics", "get_ai_memory_limits", "save_ai_memory_limits"} <= set(DESKTOP_OPERATIONS)
    asyncio.run(asyncio.to_thread(collector._initialize))
    asyncio.run(database.initialize())
    try:
        assert bridge.get_ai_memory_limits() == {"ok": True, "stored": 100, "context": 5}
        assert bridge.call("save_ai_memory_limits", {"stored": 3, "context": 2})["ok"]
        assert bridge.get_ai_memory_limits() == {"ok": True, "stored": 3, "context": 2}
        assert store.snapshot().ai.history_max_entries == 3
        from app.database.repository import AIMemoryRepository
        for stored, failure in [(2, RuntimeError()), (4, asyncio.CancelledError())]:
            with monkeypatch.context() as patch:
                patch.setattr(AIMemoryRepository, "_prune", AsyncMock(side_effect=failure))
                result = bridge.call("save_ai_memory_limits", {"stored": stored, "context": 1})
            assert result == {"ok": True, "stored": stored, "context": 1, "pruning_pending": True}
            assert bridge.get_ai_memory_limits() == {"ok": True, "stored": stored, "context": 1}
            assert store.snapshot().ai.history_max_entries == database.memory_policy.stored == stored
        assert not bridge.call("save_ai_memory_limits", {"stored": 1, "context": 2})["ok"]
        assert not bridge.call("save_ai_memory_limits", {"stored": True, "context": 1})["ok"]
        assert not bridge.call("get_analytics", {"days": 2})["ok"]
        result = bridge.call("get_analytics", {"days": 7})
        assert result["ok"] and len(result["series"]) == 7
        assert result["retained_users"] is None and result["channel_id"] is None
        assert result["commands"] == [{"name": "ping", "label": settings.command_prefix + "ping", "metrics": {}}]
        assert result["count_chat_messages"] is True
        hourly = bridge.call("get_analytics", {"days": 1})
        assert hourly["resolution"] == "hour" and len(hourly["series"]) == 24
        assert bridge.call("configure_analytics", {"enabled": False})["ok"]
        assert not bridge.call("configure_analytics", {"enabled": "false"})["ok"]
        assert bridge.call("configure_leaderboard_counting", {"enabled": False})["ok"]
        assert bridge.call("get_analytics", {"days": 7})["count_chat_messages"] is False
        assert bridge.call("configure_leaderboard_counting", {"enabled": "false"})["ok"] is False
        assert not bridge.call("reset_analytics", {"confirmed": False})["ok"]
        assert bridge.call("reset_analytics", {"confirmed": True})["ok"]
    finally:
        asyncio.run(database.close())
        asyncio.run(collector.close())


def test_desktop_announcements_use_shared_saved_settings_and_backend_status(tmp_path):
    from app.announcements import AnnouncementScheduler, AnnouncementStore
    from app.services.twitch import TwitchAPIService
    from uuid import uuid4
    store = AnnouncementStore(ConfigFile(tmp_path / "announcements.json"))
    twitch = TwitchAPIService()
    state = RuntimeState()
    scheduler = AnnouncementScheduler(store, twitch, Settings(), state)
    application = SimpleNamespace(announcements=store, announcement_scheduler=scheduler, channel_config=SimpleNamespace(key="200"))
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace(
        application=application, submit=complete_bridge_coroutine)))
    assert {"get_announcements", "save_announcements"} <= set(DESKTOP_OPERATIONS)
    loaded = bridge.call("get_announcements", {})
    assert loaded["ok"] and loaded["announcements"] == [] and len(loaded["revision"]) == 64
    raw = {"id": str(uuid4()), "name": "Community", "enabled": True, "messages": ["Join us"],
        "message_mode": "single", "interval_seconds": 900, "min_messages": 2,
        "stream_availability": "live_only", "delivery_mode": "highlighted"}
    for payload in ({"announcements": [raw]}, {"announcements": [raw], "revision": None}):
        assert not bridge.call("save_announcements", {**payload, "expected_command_set": loaded["command_set"]})["ok"]
        assert not store.list()
    assert bridge.call("save_announcements", {"expected_command_set": loaded["command_set"], "announcements": [raw], "revision": loaded["revision"]}) == {"ok": True, "command_set": "200"}
    result = bridge.call("get_announcements", {})["announcements"][0]
    assert {key: value for key, value in result.items() if key != "status"} == raw
    assert result["status"]["next_run_at"] is None
    assert AnnouncementStore(store._section.file).list() == store.list()
    assert not bridge.call("save_announcements", {"expected_command_set": loaded["command_set"], "announcements": [{**raw, "interval_seconds": 1}], "revision": store.revision()})["ok"]
    assert bridge.call("get_announcements", {})["announcements"][0] == result


def test_desktop_priority_viewers_persist_only_verified_accounts(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from app.priority_viewers import PriorityViewers
    from app.services.twitch import TwitchAPIService

    path = tmp_path / "priority_viewers.json"
    services = SimpleNamespace(priority_viewers=PriorityViewers(path), twitch=TwitchAPIService())
    application = SimpleNamespace(services=services, limits=Settings(), channel_config=SimpleNamespace(key="200"))
    bridge = WebUIBridge(SimpleNamespace(application=application, submit=complete_bridge_coroutine),
                         app_settings=AppSettingsStore(ConfigFile(tmp_path / "config.json")))
    request = {"expected_command_set": "200", "viewers": ["alice"], "expected_viewers": []}
    assert not bridge.call("set_priority_viewers", request)["ok"] and not path.exists()
    services.twitch.resolve_user_ids = AsyncMock(return_value={"alice": "123"})
    assert bridge.call("set_priority_viewers", request)["ok"]
    services.priority_viewers = PriorityViewers(path)
    assert bridge.call("get_cooldown_priority", {})["viewers"] == ["alice"]
    assert services.priority_viewers.allows("200", "123")
    monkeypatch.setattr("app.priority_viewers.write_atomic", Mock(side_effect=OSError))
    assert not bridge.call("set_priority_viewers", {**request, "viewers": [], "expected_viewers": ["alice"]})["ok"]
    assert services.priority_viewers.allows("200", "123")
    assert PriorityViewers(path).allows("200", "123")


def test_ambiguous_priority_logins_never_grant_invisible_exemptions(tmp_path):
    from app.priority_viewers import PriorityViewers

    path = tmp_path / "priority_viewers.json"
    original = b'{"version":1,"channels":{"200":{"123":"alice","456":"Alice"}}}'
    path.write_bytes(original)
    store = PriorityViewers(path)
    assert not store.allows("200", "123") and not store.allows("200", "456")
    with pytest.raises(ValueError):
        store.save("200", {})
    assert path.read_bytes() == original


def test_desktop_auto_replies_save_before_activation(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from app.auto_replies import AutoReplies
    from app.channel_sets import ChannelConfigFile, read_auto_replies
    from app.utils.cooldown import CooldownManager

    config = ChannelConfigFile(tmp_path / "channels", "300", "200")
    application = SimpleNamespace(settings=Settings(), channel_config=config,
                                  dispatcher=SimpleNamespace(auto_replies=AutoReplies(CooldownManager())))
    store = AppSettingsStore(ConfigFile(tmp_path / "config.json"))
    bridge = WebUIBridge(SimpleNamespace(application=application, submit=complete_bridge_coroutine), app_settings=store)
    for guard in ({}, {"expected_command_set": None}, {"expected_command_set": "200"}):
        rejected = bridge.call("save_auto_replies", {"settings": {"replies": True}, **guard})
        assert not rejected["ok"] and not read_auto_replies(config).replies
    assert rejected["error_code"] == "management.command_set_changed"
    result = bridge.call("save_auto_replies", {"settings": {"replies": True}, "expected_command_set": "300"})
    assert result["ok"] and result["command_set"] == "300" and read_auto_replies(config).replies
    assert not bridge.call("save_auto_replies", {"expected_command_set": "300", "settings": {"max_replies": 31}})["ok"]
    monkeypatch.setattr("app.config_file.write_atomic", Mock(side_effect=OSError))
    assert not bridge.call("save_auto_replies", {"expected_command_set": "300", "settings": {"replies": False}})["ok"]
    assert bridge.call("get_auto_replies", {}) == result


def test_desktop_ai_setup_and_guidance_share_atomic_profile_operations(tmp_path):
    from dataclasses import asdict
    from app.config.ai_setup import AISetup, AIModelSelection
    from app.config.settings import Settings
    application = SimpleNamespace(settings=Settings(), services=SimpleNamespace())
    store = AppSettingsStore(ConfigFile(tmp_path / "app_settings.json"))
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace(
        application=application, submit=complete_bridge_coroutine)), app_settings=store)
    setup = AISetup(AIModelSelection("deepseek", "deepseek-flash", "off"), shared_instructions="", max_answer_length=70)
    assert {"get_ai_setup", "save_ai_setup", "get_setup_guide", "save_setup_guide"} <= set(DESKTOP_OPERATIONS)
    assert bridge.call("save_ai_setup", {"settings": asdict(setup)}) == {"ok": True}
    assert bridge.get_ai_setup()["settings"] == asdict(setup)
    assert application.settings.ai_setup == setup
    assert bridge.get_ai_provider_settings()["settings"]["selected_model"] == "deepseek-flash"
    assert bridge.save_setup_guide(True, True) == {"ok": True, "dismissed": True, "ai_skipped": True}
    assert AppSettingsStore(store._section.file).snapshot().ai.setup_guide_ai_skipped
    bad = {**asdict(setup), "max_answer_length": 0}
    assert not bridge.call("save_ai_setup", {"settings": bad})["ok"]
    assert bridge.get_ai_setup()["settings"] == asdict(setup)
    result = bridge.call("save_ai_shared_instructions", {"text": "Updated"})
    assert result["ok"] and result["settings"] == {**asdict(setup), "shared_instructions": "Updated"}


def test_desktop_adds_several_providers_with_distinct_keys(tmp_path):
    from app.config.settings import Settings
    from app.credentials import CredentialManager, CredentialName, CredentialStore

    class MemoryKeyring:
        values: dict = {}
        def get_password(self, service, name): return self.values.get((service, name))
        def set_password(self, service, name, value): self.values[(service, name)] = value
        def delete_password(self, service, name): self.values.pop((service, name))

    credentials = CredentialManager({CredentialName.GEMINI_API_KEY: "ENV-GEMINI"}, CredentialStore(backend=MemoryKeyring()))
    application = SimpleNamespace(settings=Settings(), services=SimpleNamespace())
    store = AppSettingsStore(ConfigFile(tmp_path / "config.json"))
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace(
        application=application, submit=complete_bridge_coroutine)), app_settings=store, credential_manager=credentials)
    listed = lambda: [(item["id"], item["label"], item["credential"]["source"]) for item in bridge.get_ai_setup()["providers"]]
    add = lambda **body: bridge.call("save_ai_connection", body)

    # An environment key shows as a provider that cannot be removed here.
    assert listed() == [("gemini", "", "environment")]
    assert bridge.call("remove_ai_connection", {"connection_id": "gemini"})["error_code"] \
        == "server_credentials.credential_externally_managed_rotate_remove_environment"
    assert add(provider="deepseek")["error_code"] == "ai_connections.key_required"
    first = add(provider="deepseek", api_key="KEY-ONE")
    second = add(provider="deepseek", api_key="KEY-TWO", label="Backup")
    # The first of a type keeps the old credential name; further ones get their own.
    assert first["id"] == "deepseek" and second["id"].startswith("deepseek-") and second["id"] != "deepseek"
    for key in ("KEY-ONE", " KEY-TWO ", "ENV-GEMINI"):
        assert add(provider="deepseek", api_key=key)["error_code"] == "ai_connections.duplicate_key"
    assert add(connection_id=second["id"], api_key="KEY-ONE")["error_code"] == "ai_connections.duplicate_key"
    assert listed() == [("gemini", "", "environment"), ("deepseek", "", "credential_store"),
                        (second["id"], "Backup", "credential_store")]
    assert application.settings.deepseek_api_key.get_secret_value() == "KEY-ONE"
    assert application.settings.ai_keys[second["id"]].get_secret_value() == "KEY-TWO"
    # Renaming keeps the key; removing drops the key and the entry.
    assert add(connection_id=second["id"], label="Spare")["ok"] is True
    assert application.settings.ai_keys[second["id"]].get_secret_value() == "KEY-TWO"
    assert bridge.call("remove_ai_connection", {"connection_id": second["id"]}) == {"ok": True}
    assert credentials.effective_value(second["id"] + "_api_key") is None and second["id"] not in application.settings.ai_keys
    assert bridge.call("remove_ai_connection", {"connection_id": second["id"]})["error_code"] == "ai_connections.unknown"

    # Custom: Desktop allows HTTP on other computers only with Private networks.
    assert add(provider="custom", base_url="http://192.168.1.5:1234/v1")["error_code"] \
        == "ai_models.custom_base_url_http_local_only"
    assert add(provider="custom", base_url="http://192.168.1.5:1234/v1", private_network=True)["ok"] is True
    assert add(connection_id="custom", base_url="https://llm.example.com/v1", api_key="synthetic") \
        == {"ok": True, "id": "custom", "key_removed": False}
    assert application.settings.custom_api_key.get_secret_value() == "synthetic"
    # The same origin keeps the key; another origin drops it unless a key is entered with it.
    assert add(connection_id="custom", base_url="https://LLM.example.com:443/v2")["key_removed"] is False
    assert add(connection_id="custom", base_url="https://other.example.com/v1")["key_removed"] is True
    assert application.settings.custom_api_key is None
    assert application.settings.ai_connections[-1].base_url == "https://other.example.com/v1"
    # A failed save keeps the old key with the old address: a new key never goes to the old endpoint.
    assert add(connection_id="custom", base_url="https://other.example.com/v1", api_key="KEY-A")["ok"] is True
    save = store.save_ai_connection
    store.save_ai_connection = lambda connection: (_ for _ in ()).throw(OSError())
    assert add(connection_id="custom", base_url="https://third.example.com/v1", api_key="KEY-B")["ok"] is False
    store.save_ai_connection = save
    assert application.settings.custom_api_key.get_secret_value() == "KEY-A"
    assert application.settings.ai_connections[-1].base_url == "https://other.example.com/v1"
    assert bridge.call("remove_ai_connection", {"connection_id": "custom"}) == {"ok": True}
    assert [item.id for item in AppSettingsStore(store._section.file).snapshot().ai.connections] == ["deepseek"]


def test_desktop_instance_guard_blocks_other_process_and_releases(tmp_path) -> None:
    settings_path = tmp_path / "data" / "app_settings.json"
    probe = (
        "import sys; from pathlib import Path; "
        "from app.webview_host import DesktopAlreadyRunningError, desktop_instance_guard; "
        "path = Path(sys.argv[1]); "
        "\ntry:\n"
        "    with desktop_instance_guard(path): pass\n"
        "except DesktopAlreadyRunningError:\n"
        "    sys.exit(2)\n"
    )

    with desktop_instance_guard(settings_path):
        blocked = subprocess.run(
            [sys.executable, "-c", probe, str(settings_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert blocked.returncode == 2, blocked.stderr
        assert not settings_path.exists()
        if sys.platform == "win32":
            assert not settings_path.parent.exists()
        else:
            assert (settings_path.parent / ".desktop-instance.lock").exists()

    permitted = subprocess.run(
        [sys.executable, "-c", probe, str(settings_path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert permitted.returncode == 0, permitted.stderr


def test_duplicate_desktop_launch_fails_before_loading_local_state(
    monkeypatch, tmp_path, capsys,
) -> None:
    settings_path = tmp_path / "config" / "app_settings.json"
    notices: list[str] = []
    monkeypatch.setenv("HEETKIT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("app.webview_host.notify_existing_desktop", notices.append)
    monkeypatch.setattr(
        "app.webview_host.load_settings_with_credentials",
        lambda: pytest.fail("duplicate launch loaded local settings"),
    )
    monkeypatch.setattr(sys, "argv", ["heetkit", "--dev-url", "http://localhost:5173"])

    with desktop_instance_guard(settings_path):
        with pytest.raises(SystemExit) as exit_info:
            main()

    assert exit_info.value.code == 1
    assert len(notices) == 1
    assert "already running" in notices[0]
    assert "already running" in capsys.readouterr().err


def test_configuration_check_does_not_acquire_desktop_instance_guard(monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["heetkit", "--check", "--dev-url", "http://localhost:5173"])
    monkeypatch.setattr(
        "app.webview_host.desktop_instance_guard",
        lambda path: pytest.fail("--check acquired the desktop instance guard"),
    )
    monkeypatch.setattr(
        "app.webview_host.load_settings_with_credentials",
        lambda *args: (SimpleNamespace(log_level="INFO"), None),
    )
    monkeypatch.setattr(
        "app.webview_host.prepare_runtime_data",
        lambda *args: pytest.fail("--check migrated local state"),
    )
    monkeypatch.setattr("app.webview_host.configure_logging", lambda level: None)

    main()


class FakeHostApplication:
    def __init__(self, *, startup_error: Exception | None = None) -> None:
        self.services = SimpleNamespace(
            runtime_state=SimpleNamespace(set_bot_running=lambda running: None)
        )
        self.startup_error = startup_error
        self.startup_calls = 0
        self.shutdown_calls = 0

    async def startup(self) -> None:
        self.startup_calls += 1
        if self.startup_error is not None:
            raise self.startup_error

    async def shutdown(self) -> None:
        self.shutdown_calls += 1


class BlockingShutdownApplication(FakeHostApplication):
    def __init__(self) -> None:
        super().__init__()
        self.shutdown_started = threading.Event()
        self.release_shutdown = threading.Event()

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.shutdown_started.set()
        self.release_shutdown.wait()


def build_backend_host(monkeypatch, application) -> AsyncioBackendHost:
    monkeypatch.setattr(
        "app.webview_host.build_application",
        lambda settings: cast(Application, application),
    )
    return AsyncioBackendHost(cast(Settings, SimpleNamespace()))


def test_backend_host_closes_orderly_once(monkeypatch) -> None:
    application = FakeHostApplication()
    backend = build_backend_host(monkeypatch, application)

    backend.start(timeout=1)
    thread = backend._thread
    assert thread is not None
    assert thread.daemon is True

    backend.close(timeout=1, force_timeout=0.2)
    backend.close(timeout=1, force_timeout=0.2)

    assert application.startup_calls == 1
    assert application.shutdown_calls == 1
    assert not thread.is_alive()


def test_backend_host_cleans_up_after_startup_failure(monkeypatch) -> None:
    application = FakeHostApplication(startup_error=RuntimeError("startup failed"))
    backend = build_backend_host(monkeypatch, application)

    with pytest.raises(RuntimeError, match="Desktop backend startup failed"):
        backend.start(timeout=1)

    thread = backend._thread
    assert thread is not None
    thread.join(timeout=1)
    backend.close(timeout=0.1, force_timeout=0.1)

    assert application.startup_calls == 1
    assert application.shutdown_calls == 1
    assert not thread.is_alive()


def test_backend_host_timeout_uses_bounded_degraded_shutdown(
    monkeypatch,
    caplog,
) -> None:
    application = BlockingShutdownApplication()
    backend = build_backend_host(monkeypatch, application)
    backend.start(timeout=1)
    thread = backend._thread
    assert thread is not None

    with caplog.at_level(logging.ERROR, logger="app.webview"):
        with pytest.raises(TimeoutError, match="forced cleanup"):
            backend.close(timeout=0.05, force_timeout=0.05)

    assert application.shutdown_started.is_set()
    assert application.shutdown_calls == 1
    assert thread.is_alive()
    assert thread.daemon is True
    assert "cancelling pending asyncio work" in caplog.text
    assert "daemon thread will not block process exit" in caplog.text

    application.release_shutdown.set()
    thread.join(timeout=1)
    backend.close(timeout=0.1, force_timeout=0.1)

    assert not thread.is_alive()
    assert application.shutdown_calls == 1


def test_bridge_reads_shared_runtime_status() -> None:
    runtime_state = SimpleNamespace(
        status=lambda: (True, 42), twitch_connected=True, twitch_connection_state="connected", twitch_recovery=None,
        raid_subscription_degraded=True,
    )
    application = SimpleNamespace(
        services=SimpleNamespace(runtime_state=runtime_state),
        settings=SimpleNamespace(twitch_channel="channel", twitch_bot_username="bot", twitch_channel_user_id="200"),
        channel_config=SimpleNamespace(key="300"),
    )
    backend = SimpleNamespace(application=application)

    result = WebUIBridge(cast(AsyncioBackendHost, backend)).get_app_status()

    assert result == {
        "running": True,
        "twitch_connected": True,
        "twitch_connection_state": "connected",
        "twitch_recovery": None,
        "raid_subscription_degraded": True,
        "uptime_seconds": 42,
        "channel": "channel",
        "command_set": "300",
        "leaderboard_channel_id": "200",
        "account": "bot",
    }


def test_bridge_exposes_about_metadata_and_fixed_external_destinations(monkeypatch) -> None:
    opened: list[tuple[str, int]] = []

    def fake_open(url: str, *, new: int) -> bool:
        opened.append((url, new))
        return True

    monkeypatch.setattr("app.webview_host.webbrowser.open", fake_open)
    monkeypatch.setattr("app.management.VERSION", "9.8.7")
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace()))

    about = bridge.get_about_info()

    assert about["application_name"] == "HeetKit"
    assert about["application_subtitle"] == "Desktop control center for Twitch chat"
    assert about["author_twitch"] == "@heet_ok"
    assert about["version"] == "9.8.7"
    assert about["author"] == "heeetz"
    assert about["discord_contact"] == "de.tected"
    assert about["license_name"] == "Apache-2.0"
    for destination in ("repository", "license", "third_party_notices", "twitch_developer_console", "author_twitch", "releases"):
        assert bridge.open_external_link(destination) == {"ok": True}
    assert opened == [
        ("https://github.com/heeetz/heetkit-bot", 2),
        ("https://github.com/heeetz/heetkit-bot/blob/main/LICENSE", 2),
        ("https://github.com/heeetz/heetkit-bot/blob/main/THIRD_PARTY_NOTICES.md", 2),
        ("https://dev.twitch.tv/console/apps", 2),
        ("https://www.twitch.tv/heet_ok", 2),
        (RELEASE_PAGE_URL, 2),
    ]
    assert bridge.open_external_link("https://example.com") == {
        "ok": False,
        "error_code": "webview_host.external_link_not_available", "error_params": {},
    }


def test_bridge_checks_canonical_version_on_existing_backend_loop(monkeypatch) -> None:
    client = object()
    calls = []

    async def fake_check(http_client, current_version):
        calls.append((http_client, current_version))
        return {"latest_version": "1.10.0", "update_available": True,
                "release_name": "HeetKit 1.10.0", "release_notes": "Changes.",
                "published_at": "2026-10-09T12:00:00Z"}

    monkeypatch.setattr("app.webview_host.check_for_updates", fake_check)
    monkeypatch.setattr("app.webview_host.VERSION", "1.9.0")
    backend = SimpleNamespace(application=SimpleNamespace(http_client=client), submit=complete_bridge_coroutine)
    result = WebUIBridge(cast(AsyncioBackendHost, backend)).check_for_updates()
    assert calls == [(client, "1.9.0")]
    assert result == {"ok": True, "current_version": "1.9.0", "latest_version": "1.10.0",
                      "update_available": True, "release_name": "HeetKit 1.10.0",
                      "release_notes": "Changes.", "published_at": "2026-10-09T12:00:00Z"}


@pytest.mark.parametrize("unexpected", [False, True])
def test_bridge_update_failure_keeps_current_version_and_safe_error(monkeypatch, unexpected) -> None:
    async def fake_check(*args):
        if unexpected:
            raise RuntimeError("private failure details")
        raise UpdateCheckError("updates.could_not_reach_github_check_internet")

    monkeypatch.setattr("app.webview_host.check_for_updates", fake_check)
    backend = SimpleNamespace(application=SimpleNamespace(http_client=object()), submit=complete_bridge_coroutine)
    bridge = WebUIBridge(cast(AsyncioBackendHost, backend))
    result = bridge.check_for_updates()
    assert result["ok"] is False
    assert result["current_version"] == bridge.get_about_info()["version"]
    assert "latest_version" not in result
    assert "error" not in result
    assert result["error_code"] == ("webview_host.could_not_check_updates_try_again" if unexpected else "updates.could_not_reach_github_check_internet")


def test_bridge_update_timeout_cancels_pending_check(monkeypatch) -> None:
    future = Future()

    def submit(coroutine):
        coroutine.close()
        return future

    backend = SimpleNamespace(application=SimpleNamespace(http_client=object()), submit=submit)
    monkeypatch.setattr("app.webview_host.BRIDGE_UPDATE_CHECK_TIMEOUT_SECONDS", 0.01)
    result = WebUIBridge(cast(AsyncioBackendHost, backend)).check_for_updates()
    assert result["ok"] is False
    assert result["error_code"] == "updates.update_check_timed_out_try_again"
    assert future.cancelled()


@pytest.mark.parametrize("failure", [False, True])
def test_release_browser_action_reports_failure(monkeypatch, failure) -> None:
    def fake_open(url, *, new):
        assert url == RELEASE_PAGE_URL
        if failure:
            raise OSError("synthetic browser failure")
        return False

    monkeypatch.setattr("app.webview_host.webbrowser.open", fake_open)
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace()))
    assert bridge.open_external_link("releases") == {"ok": False, "error_code": "webview_host.could_not_open_external_link", "error_params": {}}


def test_bridge_profile_location_uses_default_runtime_owner(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    root = tmp_path / "default profile"
    monkeypatch.setattr("app.runtime_paths.user_data_path", lambda *args, **kwargs: root)
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace()))

    assert bridge.get_profile_info() == {"path": str(root.resolve())}
    assert not root.exists()  # Reading diagnostics must not create or migrate data.


def test_desktop_cli_profile_location_uses_data_dir_over_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "environment profile"))
    root = tmp_path / "CLI profile"
    settings = Settings()
    monkeypatch.setattr(sys, "argv", [
        "heetkit", "--data-dir", root.name, "--stopped", "--dev-url", "http://localhost:5173",
    ])
    monkeypatch.setattr("app.webview_host.load_settings_with_credentials", lambda: (settings, None))
    monkeypatch.setattr("app.webview_host.configure_logging", lambda level: None)
    opened = []
    monkeypatch.setattr("app.webview_host.os.startfile", lambda *args: opened.append(args), raising=False)
    monkeypatch.setattr("app.webview_host.subprocess.run", lambda command, **kwargs: opened.append(tuple(command)))

    def capture_desktop(settings, frontend_url, **kwargs):
        bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace()))
        assert bridge.get_profile_info() == {"path": str(root.resolve())}
        assert bridge.open_profile_folder() == {"ok": True}
        assert settings.twitch_token_file == str(root / "auth" / "twitchio_tokens.json")
        assert kwargs["auto_start"] is False

    monkeypatch.setattr("app.webview_host.run_desktop_host", capture_desktop)
    main()
    assert len(opened) == 1
    assert str(root.resolve()) in opened[0]
    assert not (tmp_path / "environment profile").exists()


@pytest.mark.parametrize("platform,launcher", [("win32", None), ("darwin", "open"), ("linux", "xdg-open")])
def test_bridge_opens_captured_selected_profile(tmp_path, monkeypatch, platform, launcher) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "Selected profile & 日本語"
    root.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, root.name)
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace()))
    # An environment/cwd change after startup must not select another profile.
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "other"))
    monkeypatch.chdir(root)
    assert bridge.get_profile_info() == {"path": str(root.resolve())}
    monkeypatch.setattr("app.webview_host.sys.platform", platform)
    calls = []
    monkeypatch.setattr("app.webview_host.os.startfile", lambda *args: calls.append(args), raising=False)
    monkeypatch.setattr("app.webview_host.subprocess.run", lambda *args, **kwargs: calls.append((args, kwargs)))

    assert bridge.open_profile_folder() == {"ok": True}
    if launcher is None:
        assert calls == [(str(root.resolve()), "explore")]
    else:
        assert calls == [(([launcher, str(root.resolve())],), {
            "check": True, "timeout": 5, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
        })]
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("as_file", [False, True])
def test_bridge_refuses_to_open_missing_or_replaced_profile(tmp_path, monkeypatch, as_file) -> None:
    root = tmp_path / "missing profile"
    if as_file:
        root.write_text("synthetic data", encoding="utf-8")
    monkeypatch.setenv(DATA_DIR_ENV, str(root))
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace()))
    monkeypatch.setattr("app.webview_host.os.startfile", lambda *args: pytest.fail("opened a non-directory"), raising=False)
    monkeypatch.setattr("app.webview_host.subprocess.run", lambda *args, **kwargs: pytest.fail("opened a non-directory"))

    assert bridge.open_profile_folder() == {
        "ok": False, "error_code": "webview_host.profile_folder_no_longer_available", "error_params": {},
    }


@pytest.mark.parametrize("platform,error", [
    ("win32", OSError("synthetic private path")),
    ("linux", FileNotFoundError("xdg-open")),
    ("linux", subprocess.CalledProcessError(1, "xdg-open")),
    ("darwin", subprocess.TimeoutExpired("open", 5)),
])
def test_bridge_reports_file_manager_failure_without_private_details(tmp_path, monkeypatch, caplog, platform, error) -> None:
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path))
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace()))
    monkeypatch.setattr("app.webview_host.sys.platform", platform)

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr("app.webview_host.os.startfile", fail, raising=False)
    monkeypatch.setattr("app.webview_host.subprocess.run", fail)
    assert bridge.open_profile_folder() == {
        "ok": False, "error_code": "webview_host.could_not_open_profile_folder_system", "error_params": {},
    }
    assert "synthetic private path" not in caplog.text
    assert str(tmp_path) not in caplog.text


def twitch_authorization_bridge(tmp_path, *, running=True, state="auth_required", **overrides):
    settings = Settings(
        twitch_client_id="synthetic-client",
        twitch_client_secret="synthetic-secret",
        twitch_bot_user_id="100",
        twitch_bot_username="testbot",
        twitch_channel_user_id="200",
        twitch_channel="testchannel",
        twitch_token_file=str(tmp_path / "tokens.json"),
    )
    for name, value in overrides.items():
        setattr(settings, name, value)
    runtime_state = RuntimeState()
    runtime_state.set_bot_running(running)
    runtime_state.set_twitch_connection_state(state)
    async def begin_authorization():
        return "https://id.twitch.tv/oauth2/authorize?state=synthetic-desktop-attempt"

    application = SimpleNamespace(
        services=SimpleNamespace(runtime_state=runtime_state, twitch=SimpleNamespace(begin_authorization=begin_authorization)), settings=settings,
        channel_config=SimpleNamespace(key="200"),
    )
    return WebUIBridge(
        cast(AsyncioBackendHost, SimpleNamespace(application=application, submit=complete_bridge_coroutine)),
        app_settings=AppSettingsStore(ConfigFile(tmp_path / "app_settings.json")),
    )


@pytest.mark.parametrize("state", ["auth_required", "connected"])
def test_twitch_authorization_opens_only_on_explicit_action(monkeypatch, tmp_path, state) -> None:
    opened = []
    monkeypatch.setattr(
        "app.webview_host.webbrowser.open",
        lambda url, *, new: opened.append((url, new)) or True,
    )
    bridge = twitch_authorization_bridge(tmp_path, state=state)

    assert bridge.get_app_status()["twitch_connection_state"] == state
    assert bridge.get_twitch_settings()["settings"]["oauth_callback_url"] == OAUTH_REDIRECT_URI
    assert opened == []
    assert bridge.open_external_link("twitch_authorization") == {"ok": True}
    assert opened == [("https://id.twitch.tv/oauth2/authorize?state=synthetic-desktop-attempt", 2)]


@pytest.mark.parametrize("running,state", [
    (False, "stopped"), (False, "auth_required"), (True, "connecting"),
    (True, "reconnecting"), (True, "failed"),
])
def test_twitch_authorization_requires_a_running_auth_required_session(
    monkeypatch, tmp_path, running, state,
) -> None:
    monkeypatch.setattr(
        "app.webview_host.webbrowser.open", lambda *args, **kwargs: pytest.fail("opened browser"),
    )
    bridge = twitch_authorization_bridge(tmp_path, running=running, state=state)
    assert bridge.open_external_link("twitch_authorization")["ok"] is False


@pytest.mark.parametrize("missing", ["twitch_client_id", "twitch_bot_user_id", "twitch_client_secret"])
def test_twitch_authorization_requires_configured_identity_and_secret(
    monkeypatch, tmp_path, missing,
) -> None:
    monkeypatch.setattr(
        "app.webview_host.webbrowser.open", lambda *args, **kwargs: pytest.fail("opened browser"),
    )
    bridge = twitch_authorization_bridge(tmp_path, **{missing: None if missing.endswith("secret") else ""})
    result = bridge.open_external_link("twitch_authorization")
    assert result["ok"] is False
    assert missing.upper() in result["error_params"]["fields"]


def test_twitch_authorization_rejects_pending_identity_changes(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "app.webview_host.webbrowser.open", lambda *args, **kwargs: pytest.fail("opened browser"),
    )
    bridge = twitch_authorization_bridge(tmp_path)
    saved = bridge.update_twitch_settings(
        "testchannel", "200", client_id="different-client", bot_username="testbot", bot_user_id="100",
    )
    assert saved["ok"] is True
    assert saved["requires_restart"] is True
    result = bridge.open_external_link("twitch_authorization")
    assert result["ok"] is False
    assert result["error_code"] == "webview_host.restart_application_apply_saved_twitch_client"


@pytest.mark.parametrize("action", ["replace", "remove"])
def test_twitch_secret_changes_report_restart_and_prevent_using_stale_setup(
    monkeypatch, tmp_path, action,
) -> None:
    bridge = twitch_authorization_bridge(tmp_path)
    secret = "synthetic-secret"

    def replace_secret(name, value):
        nonlocal secret
        secret = value

    def remove_secret(name):
        replace_secret(name, None)
        return True

    bridge._twitch_setup.credentials = bridge._credential_manager = SimpleNamespace(
        parse_name=lambda name: CredentialName(name),
        replace=replace_secret,
        remove=remove_secret,
        effective_value=lambda name: secret,
    )
    monkeypatch.setattr(
        "app.webview_host.webbrowser.open", lambda *args, **kwargs: pytest.fail("opened browser"),
    )
    assert bridge.get_twitch_settings()["settings"]["requires_restart"] is False
    result = (bridge.replace_credential("twitch_client_secret", "synthetic-new-secret")
              if action == "replace" else bridge.remove_credential("twitch_client_secret"))
    assert result == {"ok": True, "changed": True, "requires_restart": True}
    assert bridge.get_twitch_settings()["settings"]["requires_restart"] is True
    assert bridge._backend.application.settings.twitch_client_secret.get_secret_value() == "synthetic-secret"
    for operation in (bridge.start_bot, bridge.reconnect_twitch,
                      lambda: bridge.open_external_link("twitch_authorization")):
        result = operation()
        assert result["ok"] is False
        assert result["error_code"] == "webview_host.restart_application_apply_saved_twitch_client"


@pytest.mark.parametrize("action", ["failed_replace", "unchanged_replace", "unchanged_remove", "gemini"])
def test_unchanged_twitch_secret_and_gemini_edits_do_not_require_restart(tmp_path, action) -> None:
    bridge = twitch_authorization_bridge(tmp_path)
    def fail_replace(name, value):
        raise CredentialError("credentials.could_not_store_credential_securely")
    bridge._twitch_setup.credentials = bridge._credential_manager = SimpleNamespace(
        parse_name=lambda name: CredentialName(name),
        replace=fail_replace if action == "failed_replace" else lambda name, value: None,
        remove=lambda name: action == "gemini",
        effective_value=lambda name: "synthetic-secret" if name is CredentialName.TWITCH_CLIENT_SECRET else "synthetic-gemini",
    )
    if action == "failed_replace":
        assert bridge.replace_credential("twitch_client_secret", "synthetic-new-secret")["ok"] is False
    elif action == "unchanged_replace":
        assert bridge.replace_credential("twitch_client_secret", "synthetic-secret") == {
            "ok": True, "changed": False, "requires_restart": False,
        }
    elif action == "unchanged_remove":
        assert bridge.remove_credential("twitch_client_secret") == {"ok": True, "changed": False}
    else:
        assert bridge.replace_credential("gemini_api_key", "synthetic-gemini")["ok"] is True
        assert bridge.remove_credential("gemini_api_key")["ok"] is True
    assert bridge.get_twitch_settings()["settings"]["requires_restart"] is False


@pytest.mark.parametrize("destination", ["twitch_developer_console", "twitch_authorization"])
@pytest.mark.parametrize("raises", [False, True])
def test_twitch_external_actions_report_browser_failure(
    monkeypatch, tmp_path, destination, raises,
) -> None:
    def failed_open(*args, **kwargs):
        if raises:
            raise OSError("synthetic browser failure")
        return False

    monkeypatch.setattr("app.webview_host.webbrowser.open", failed_open)
    bridge = twitch_authorization_bridge(tmp_path)
    assert bridge.open_external_link(destination) == {
        "ok": False, "error_code": "webview_host.could_not_open_external_link", "error_params": {},
    }


def test_twitch_app_settings_override_environment_defaults() -> None:
    settings = Settings(
        _env_file=None,
        twitch_client_id="client-id",
        twitch_client_secret="client-secret",
        twitch_bot_user_id="100",
        twitch_bot_username="testbot",
        twitch_channel_user_id="200",
        twitch_channel="environment-channel",
    )

    effective = apply_twitch_app_settings(
        settings,
        AppSettings(
            twitch=TwitchSettings(
                channel="local-channel",
                channel_user_id="300",
            )
        ),
    )

    assert effective.twitch_channel == "local-channel"
    assert effective.twitch_channel_user_id == "300"
    assert settings.twitch_channel == "environment-channel"


def test_ai_app_settings_override_environment_model_defaults() -> None:
    settings = Settings(
        _env_file=None,
        twitch_client_id="client-id",
        twitch_client_secret="client-secret",
        twitch_bot_user_id="100",
        twitch_bot_username="testbot",
        twitch_channel_user_id="200",
        twitch_channel="channel",
        gemini_model="gemini-environment",
        gemini_fallback_model="gemini-environment-fallback",
    )

    effective = apply_ai_app_settings(
        settings,
        AppSettings(
            ai=AISettings(providers={"gemini": AIModelPair("gemini-local", "gemini-local-fallback")})
        ),
    )

    assert effective.gemini_model == "gemini-local"
    assert effective.gemini_fallback_model == "gemini-local-fallback"
    assert settings.gemini_model == "gemini-environment"


def test_saved_auto_start_defaults_off_and_accepts_explicit_override() -> None:
    defaults = AppSettings()
    enabled = AppSettings(startup=StartupSettings(auto_start_bot=True))

    assert resolve_auto_start(defaults, None) is False
    assert resolve_auto_start(enabled, None) is True
    # A manual Stop keeps auto-start off until Start.
    assert resolve_auto_start(AppSettings(startup=StartupSettings(auto_start_bot=True, paused=True)), None) is False
    assert resolve_auto_start(enabled, False) is False
    assert resolve_auto_start(defaults, True) is True


def test_bridge_exposes_ai_provider_settings(tmp_path) -> None:
    from app.config.settings import Settings
    settings = Settings(
        gemini_model="gemini-selected",
        gemini_fallback_model="gemini-fallback",
    )
    application = SimpleNamespace(
        settings=settings,
        services=SimpleNamespace(ai=SimpleNamespace()),
    )
    from app.credentials import CredentialManager, CredentialName
    credential_manager = CredentialManager({CredentialName.GEMINI_API_KEY: "ENV-GEMINI"},
                                           SimpleNamespace(get=lambda name: None))
    store = AppSettingsStore(ConfigFile(tmp_path / "app_settings.json"))
    bridge = WebUIBridge(
        cast(
            AsyncioBackendHost,
            SimpleNamespace(
                application=application,
                submit=complete_bridge_coroutine,
            ),
        ),
        app_settings=store,
        credential_manager=credential_manager,
    )

    result = bridge.get_ai_provider_settings()
    assert result["ok"] is True
    assert result["settings"]["provider"] == "Google Gemini"
    assert result["settings"]["selected_model"] == "gemini-selected"
    assert result["settings"]["credential"]["configured"] is True
    assert "value" not in result["settings"]["credential"]


def test_bridge_timeout_cancels_pending_backend_operation(
    monkeypatch,
    caplog,
) -> None:
    class FakeBotRuntime:
        async def start_bot(self) -> bool:
            return True

    class PendingBackend:
        def __init__(self) -> None:
            self.bot_runtime = FakeBotRuntime()
            self.future: Future[bool] = Future()

        def submit(self, coroutine):
            coroutine.close()
            return self.future

    backend = PendingBackend()
    bridge = WebUIBridge(cast(AsyncioBackendHost, backend))
    monkeypatch.setattr("app.webview_host.BRIDGE_BOT_START_TIMEOUT_SECONDS", 0.01)

    with caplog.at_level(logging.ERROR, logger="app.webview.bridge"):
        result = bridge.start_bot()

    assert result == {
        "ok": False,
        "changed": False,
        "error_code": "webview_host.starting_bot_timed_out_check_logs", "error_params": {},
    }
    assert backend.future.cancelled()
    assert "operation=start_bot" in caplog.text
    assert "cancellation_requested=True" in caplog.text


def test_bridge_observes_backend_completion_after_timeout(
    monkeypatch,
    caplog,
) -> None:
    class UncancellableFuture(Future[bool]):
        def cancel(self) -> bool:
            return False

    class FakeBotRuntime:
        async def start_bot(self) -> bool:
            return True

    class LateBackend:
        def __init__(self) -> None:
            self.bot_runtime = FakeBotRuntime()
            self.future = UncancellableFuture()

        def submit(self, coroutine):
            coroutine.close()
            return self.future

    backend = LateBackend()
    bridge = WebUIBridge(cast(AsyncioBackendHost, backend))
    monkeypatch.setattr("app.webview_host.BRIDGE_BOT_START_TIMEOUT_SECONDS", 0.01)

    with caplog.at_level(logging.WARNING, logger="app.webview.bridge"):
        result = bridge.start_bot()
        backend.future.set_result(True)

    assert result["ok"] is False
    assert "completed after its UI deadline operation=start_bot" in caplog.text



def test_desktop_stop_and_start_save_the_manual_pause(tmp_path) -> None:
    class Runtime:
        async def start_bot(self) -> bool:
            return True

        async def stop_bot(self) -> bool:
            return True

    class Backend:
        bot_runtime = Runtime()
        application = SimpleNamespace(settings=SimpleNamespace(twitch_channel="testchannel"))
        run_intent = False

        def submit(self, coroutine):
            future: Future[bool] = Future()
            future.set_result(asyncio.run(coroutine))
            return future

    store = AppSettingsStore(ConfigFile(tmp_path / "app_settings.json"))
    bridge = WebUIBridge(cast(AsyncioBackendHost, Backend()), app_settings=store)
    assert bridge.stop_bot()["ok"]
    assert AppSettingsStore(ConfigFile(tmp_path / "app_settings.json")).snapshot().startup.paused
    assert bridge.start_bot()["ok"]
    assert not AppSettingsStore(ConfigFile(tmp_path / "app_settings.json")).snapshot().startup.paused


def twitch_settings_bridge(tmp_path, bot_username="testbot", **backend):
    application = SimpleNamespace(
        services=SimpleNamespace(runtime_state=SimpleNamespace(status=lambda: (True, 12), twitch_connected=True)),
        settings=SimpleNamespace(twitch_channel="environment-channel", twitch_channel_user_id="200",
                                 twitch_bot_username=bot_username, twitch_bot_user_id="100",
                                 twitch_token_file=str(tmp_path / "tokens.json")),
    )
    store = AppSettingsStore(ConfigFile(tmp_path / "app_settings.json"))
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace(application=application, **backend)),
                         app_settings=store)
    return bridge, store, application


def test_bridge_exposes_and_saves_non_secret_twitch_settings(tmp_path) -> None:
    (tmp_path / "tokens.json").write_text("{}", encoding="utf-8")
    bridge, store, _ = twitch_settings_bridge(tmp_path)

    assert bridge.get_twitch_settings()["settings"] == {
        "target_channel": "environment-channel", "target_channel_user_id": "200",
        "active_channel": "environment-channel", "active_channel_user_id": "200",
        "presets": [], "selected_preset_id": None, "active_preset_id": None, "requires_reconnect": False,
        "bot_username": "testbot", "bot_user_id": "100", "client_id": "", "active_client_id": "",
        "active_bot_username": "testbot", "active_bot_user_id": "100",
        "requires_secret_restart": False, "requires_cleanup_restart": False, "requires_restart": False,
        "running": True, "connected": True, "oauth_token_available": True, "saved_bot_authorization": False,
        "oauth_callback_url": OAUTH_REDIRECT_URI, "has_local_override": False,
    }
    assert bridge.update_twitch_settings("NewChannel", "300") == {
        "ok": True, "requires_reconnect": True, "requires_restart": False,
    }
    assert store.snapshot().twitch == TwitchSettings(channel="newchannel", channel_user_id="300")


def test_bridge_manages_twitch_presets_without_changing_bot_identity(tmp_path) -> None:
    bridge, store, application = twitch_settings_bridge(tmp_path, "fixedbot")

    created = bridge.save_twitch_preset(None, "Personal test", "TestChannel", "300")

    assert created["ok"] is True and created["requires_reconnect"] is True
    preset_id = created["preset_id"]
    settings = bridge.get_twitch_settings()["settings"]
    assert settings["selected_preset_id"] == preset_id
    assert settings["active_preset_id"] is None
    assert settings["requires_reconnect"] is True
    assert settings["bot_username"] == "fixedbot"
    assert settings["presets"] == [{"id": preset_id, "display_name": "Personal test",
                                    "target_channel": "testchannel", "target_channel_user_id": "300"}]
    assert bridge.update_twitch_settings("testchannel", "300", preset_id) == {
        "ok": True, "requires_reconnect": True, "requires_restart": False,
    }
    assert bridge.delete_twitch_preset(preset_id) == {"ok": True}
    assert store.snapshot().twitch.presets == ()
    assert application.settings.twitch_bot_username == "fixedbot"


def test_bridge_reconnects_through_existing_bot_runtime(tmp_path) -> None:
    calls: list[tuple[str, str]] = []

    async def reconnect_twitch(*, channel: str, channel_user_id: str) -> bool:
        calls.append((channel, channel_user_id))
        return True

    bridge, store, _ = twitch_settings_bridge(tmp_path, bot_runtime=SimpleNamespace(reconnect_twitch=reconnect_twitch),
                                              submit=complete_bridge_coroutine)
    store.update_twitch(channel="newchannel", channel_user_id="300")

    assert bridge.reconnect_twitch() == {"ok": True, "changed": True}
    assert calls == [("newchannel", "300")]


def test_bridge_gets_commands_from_registry_and_effective_runtime_settings() -> None:
    definition = SimpleNamespace(
        name="erase",
        aliases=("forget",),
        hidden=True,
        requires_ai=False,
        minimum_permission=Permission.BROADCASTER,
        identity_editable=False,
        supports_send_as=False, default_send_as="chat",
            description="Delete a viewer’s AI memory for this channel.",
        help_text=None,
    )
    settings = SimpleNamespace(
        enabled=False,
        primary_name="erase",
        permission=SimpleNamespace(name="BROADCASTER"),
        cooldown=SimpleNamespace(per_user_seconds=3.0, global_seconds=5.0),
        aliases=("forget",), display_name="", removed=False, burst_interval_ms=0, burst_max_count=10, send_as=None,
        entry_limit=None, chat_template=None, raid=None,
    )
    runtime_state = SimpleNamespace(
        get_command_settings=lambda name: settings,
        get_command_default_settings=lambda name: settings,
        command_settings_are_saved=lambda name: True,
        has_saved_command_override=lambda name: False,
    )
    application = SimpleNamespace(
        services=SimpleNamespace(runtime_state=runtime_state),
        registry=SimpleNamespace(definitions=lambda: (definition,)),
        settings=SimpleNamespace(command_prefix="!"),
    )
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace(application=application)))

    result = bridge.get_commands()

    assert result == {
        "command_prefix": "!",
        "permissions": [
            "USER",
            "SUBSCRIBER",
            "VIP",
            "MODERATOR",
            "BROADCASTER",
        ],
        "commands": [
            {
                "name": "erase",
                "primary_name": "erase",
                "aliases": ["forget"],
                "display_name": "", "removed": False,
                "minimum_permission": "BROADCASTER", "identity_editable": False,
                "supports_send_as": False, "default_send_as": "chat", "send_as": None,
                "description": "Delete a viewer’s AI memory for this channel.",
                "help_text": "!erase",
                "enabled": False,
                "available": True,
                "unavailable_reason": None,
                "permission": "BROADCASTER",
                "cooldown": {
                    "per_user_seconds": 3.0,
                    "global_seconds": 5.0,
                },
                "hidden": True,
                "default_settings": {
                    "enabled": False,
                    "primary_name": "erase",
                    "permission": "BROADCASTER",
                    "aliases": ["forget"], "display_name": "", "removed": False,
                    "cooldown": {
                        "per_user_seconds": 3.0,
                        "global_seconds": 5.0,
                    },
                },
                "saved": True,
                "has_saved_override": False,
            }
        ],
    }


def build_command_bridge(tmp_path) -> tuple[WebUIBridge, RuntimeState]:
    registry = CommandRegistry()

    @registry.command(
        "ping",
        required_permission=Permission.MODERATOR,
        cooldown=CooldownPolicy(global_seconds=10.0),
    )
    async def ping(context, arguments: str) -> None:
        return None

    runtime_state = RuntimeState(ConfigFile(tmp_path / "command_settings.json"))
    runtime_state.configure_commands(registry.definitions())
    application = SimpleNamespace(
        services=SimpleNamespace(runtime_state=runtime_state),
        registry=registry,
        settings=SimpleNamespace(command_prefix="!"),
    )
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace(application=application)))
    return bridge, runtime_state


def test_bridge_applies_command_settings_for_current_runtime(tmp_path) -> None:
    bridge, runtime_state = build_command_bridge(tmp_path)

    result = bridge.apply_command_settings("ping", False, 2, 3.5, "VIP")

    assert result == {"ok": True}
    settings = runtime_state.get_command_settings("ping")
    assert settings.enabled is False
    assert settings.cooldown == CooldownPolicy(2.0, 3.5)
    assert settings.permission is Permission.VIP
    assert runtime_state.command_settings_are_saved("ping") is False


@pytest.mark.parametrize(
    ("enabled", "per_user", "global_value", "permission", "expected_error"),
    [
        ("false", 0, 0, "USER", "announcements.enabled_must_be_a_boolean"),
        (True, -1, 0, "USER", "management.cooldown_values_non_negative_numbers"),
        (True, float("nan"), 0, "USER", "management.cooldown_values_non_negative_numbers"),
        (True, 0, 0, "OWNER", "management.permission_valid_permission_name"),
    ],
)
def test_bridge_rejects_invalid_command_settings(
    tmp_path,
    enabled,
    per_user,
    global_value,
    permission,
    expected_error: str,
) -> None:
    bridge, runtime_state = build_command_bridge(tmp_path)
    original = runtime_state.get_command_settings("ping")

    result = bridge.apply_command_settings(
        "ping",
        enabled,
        per_user,
        global_value,
        permission,
    )

    assert result == {"ok": False, "error_code": expected_error, "error_params": {}}
    assert runtime_state.get_command_settings("ping") == original


def test_bridge_saves_and_resets_command_settings(tmp_path) -> None:
    bridge, runtime_state = build_command_bridge(tmp_path)

    assert bridge.save_command_settings("ping", False, 1, 2, "BROADCASTER") == {
        "ok": True
    }
    assert runtime_state.has_saved_command_override("ping") is True
    assert bridge.reset_command_settings("ping") == {"ok": True}
    assert runtime_state.get_command_settings("ping").permission is Permission.MODERATOR
    assert runtime_state.has_saved_command_override("ping") is False


def test_bridge_gets_ai_state_without_exposing_personality_prompts() -> None:
    runtime_state = SimpleNamespace(
        ai_enabled=True,
        ai_memory_enabled=False,
        active_ai_personality="neutral",
        available_personalities=("neutral", "vas"),
    )
    application = SimpleNamespace(
        services=SimpleNamespace(runtime_state=runtime_state),
        settings=SimpleNamespace(ai_provider="gemini", gemini_model="gemini-test"),
    )
    bridge = WebUIBridge(cast(AsyncioBackendHost, SimpleNamespace(application=application)))

    assert bridge.get_ai_status() == {
        "enabled": True,
        "available": False,
        "memory_enabled": False,
        "active_personality": "neutral",
        "available_personalities": ["neutral", "vas"],
        "model": "gemini-test",
        "provider": "Google Gemini",
    }


def build_ai_bridge(tmp_path) -> tuple[WebUIBridge, RuntimeState]:
    registry = CommandRegistry()

    @registry.command("ask")
    async def ask(context, arguments: str) -> None:
        return None

    runtime_state = RuntimeState(ConfigFile(tmp_path / "personality_settings.json"))
    runtime_state.configure_commands(registry.definitions())
    application = SimpleNamespace(
        services=SimpleNamespace(runtime_state=runtime_state),
        registry=registry,
        settings=Settings(gemini_model="gemini-test"),
    )
    bridge = WebUIBridge(
        cast(
            AsyncioBackendHost,
            SimpleNamespace(
                application=application,
                submit=complete_bridge_coroutine,
            ),
        )
    )
    return bridge, runtime_state


def test_bridge_exposes_only_personality_specific_editable_prompts(tmp_path) -> None:
    bridge, runtime_state = build_ai_bridge(tmp_path)

    result = bridge.get_personalities()

    assert result["active_personality"] == runtime_state.active_ai_personality
    neutral = next(
        item for item in result["personalities"] if item["name"] == "neutral"
    )
    assert "You are a Twitch chat assistant." not in neutral["prompt"]
    assert neutral["prompt"] == neutral["built_in_prompt"]
    assert neutral["is_builtin"] is True
    assert result["profile_instructions"] == ""
    assert result["profile_instructions_saved"] is True
    from app.config.personalities import build_protected_shared_instructions
    assert result["protected_shared_instructions"] == build_protected_shared_instructions()
    assert not hasattr(bridge, "save_protected_shared_instructions")


def test_bridge_applies_saves_resets_profile_instructions_without_saving_personality(tmp_path, caplog) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    state.create_ai_personality("custom", "Saved style")
    state.save_active_ai_personality("custom")
    state.apply_ai_personality("neutral", "Session style")
    with caplog.at_level(logging.INFO):
        assert bridge.apply_profile_instructions("PRIVATE SAMPLE INSTRUCTIONS") == {"ok": True}
        assert bridge.get_personalities()["profile_instructions"] == "PRIVATE SAMPLE INSTRUCTIONS"
        assert bridge.get_personalities()["profile_instructions_saved"] is False
        assert bridge.save_profile_instructions("Saved profile instructions") == {"ok": True}
        assert bridge.get_personalities()["profile_instructions_saved"] is True
        assert bridge.reset_profile_instructions() == {"ok": True}
    assert "PRIVATE SAMPLE INSTRUCTIONS" not in caplog.text
    assert "Saved profile instructions" not in caplog.text
    restored = RuntimeState(ConfigFile(tmp_path / "personality_settings.json"))
    assert restored.active_ai_personality == "custom"
    assert restored.get_ai_personality_prompt("custom") == "Saved style"
    assert restored.profile_instructions == ""
    assert state.active_ai_personality == "neutral"
    assert state.get_ai_personality_prompt("neutral") == "Session style"


def test_bridge_profile_instructions_failure_retains_state_and_explains_repair(tmp_path) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    state.save_profile_instructions("Saved text")
    assert bridge.apply_profile_instructions(123)["ok"] is False
    assert bridge.save_profile_instructions("x" * 50001)["ok"] is False
    path = tmp_path / "personality_settings.json"
    path.write_bytes(b"{broken")
    for result in (bridge.save_profile_instructions("New text"), bridge.reset_profile_instructions()):
        assert result["ok"] is False
        assert result["error_code"] == "settings_recovery.cannot_save_profile"
        assert state.profile_instructions == "Saved text"
        assert path.read_bytes() == b"{broken"


def test_bridge_applies_saves_and_resets_personality(tmp_path) -> None:
    bridge, runtime_state = build_ai_bridge(tmp_path)

    assert bridge.apply_personality("neutral", "temporary") == {"ok": True}
    assert runtime_state.get_ai_personality_prompt("neutral") == "temporary"
    assert runtime_state.active_ai_personality_is_saved is True
    assert runtime_state.personality_prompt_is_saved("neutral") is False

    assert bridge.save_personality("neutral", "saved") == {"ok": True}
    assert runtime_state.get_ai_personality_prompt("neutral") == "saved"
    assert runtime_state.has_saved_personality_override("neutral") is True

    assert bridge.reset_personality("neutral") == {"ok": True}
    assert runtime_state.has_saved_personality_override("neutral") is False
    assert runtime_state.get_ai_personality_prompt("neutral") == (
        runtime_state.get_builtin_ai_personality_prompt("neutral")
    )


def test_bridge_manages_custom_personalities_and_activation_independently(tmp_path) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    state.save_profile_instructions("Kept instructions")
    assert bridge.create_personality(" Custom ", "Exact\n prompt ") == {"ok": True, "name": "Custom"}
    assert state.active_ai_personality == "neutral"
    custom = next(p for p in bridge.get_personalities()["personalities"] if p["name"] == "Custom")
    assert custom["is_builtin"] is False
    assert custom["prompt_saved"] is True
    assert bridge.save_personality("Custom", "Edited") == {"ok": True}
    assert state.active_ai_personality == "neutral"
    assert bridge.set_active_personality("Custom") == {"ok": True}
    assert bridge.rename_personality("Custom", " Renamed ") == {"ok": True, "name": "Renamed"}
    assert state.active_ai_personality == "Renamed"
    assert state.get_ai_personality_prompt("Renamed") == "Edited"
    assert bridge.delete_personality("Renamed") == {"ok": True}
    assert state.active_ai_personality == "neutral"
    restored = RuntimeState(ConfigFile(tmp_path / "personality_settings.json"))
    assert restored.active_ai_personality == "neutral"
    assert restored.profile_instructions == "Kept instructions"
    assert restored.available_personalities == ("neutral",)


def test_bridge_rejects_invalid_collection_operations(tmp_path) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    assert bridge.create_personality("local", "Keep")["ok"]
    before = state.get_personality_settings_snapshot()
    operations = [
        lambda: bridge.create_personality(" local ", "Replace"),
        lambda: bridge.create_personality("neutral", "Replace"),
        lambda: bridge.create_personality(7, "Prompt"),
        lambda: bridge.create_personality("new", None),
        lambda: bridge.rename_personality("local", "neutral"),
        lambda: bridge.rename_personality("neutral", "new"),
        lambda: bridge.rename_personality([], "new"),
        lambda: bridge.delete_personality("neutral"),
        lambda: bridge.delete_personality([]),
        lambda: bridge.delete_personality("missing"),
        lambda: bridge.set_active_personality(None),
        lambda: bridge.set_active_personality("missing"),
        lambda: bridge.save_personality("missing", "No implicit creation"),
    ]
    for action in operations:
        result = action()
        assert result["ok"] is False
        assert result["error_code"]
        assert state.get_personality_settings_snapshot() == before


def test_bridge_crud_errors_preserve_malformed_profile_and_explain_repair(tmp_path) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    bridge.create_personality("local", "Keep")
    before = state.get_personality_settings_snapshot()
    path = tmp_path / "personality_settings.json"
    path.write_bytes(b"{broken")
    for result in (
        bridge.create_personality("new", "New"),
        bridge.rename_personality("local", "renamed"),
        bridge.delete_personality("local"),
        bridge.set_active_personality("local"),
    ):
        assert result["ok"] is False
        assert result["error_code"] == "settings_recovery.cannot_save_profile"
        assert path.read_bytes() == b"{broken"
        assert state.get_personality_settings_snapshot() == before


def test_bridge_updates_ai_runtime_toggles_with_validation(tmp_path) -> None:
    bridge, runtime_state = build_ai_bridge(tmp_path)

    assert bridge.set_ai_enabled(False) == {"ok": True}
    assert runtime_state.ai_enabled is False
    assert bridge.set_ai_memory_enabled(False) == {"ok": True}
    assert runtime_state.ai_memory_enabled is False
    assert bridge.set_ai_enabled("false") == {
        "ok": False,
        "error_code": "announcements.enabled_must_be_a_boolean", "error_params": {},
    }


@pytest.mark.parametrize("enabled", [False, True])
def test_bridge_ai_toggle_persists_and_matches_command_state(tmp_path, enabled) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    assert bridge.set_ai_enabled(not enabled) == {"ok": True}
    assert bridge.set_ai_enabled(enabled) == {"ok": True}

    assert bridge.get_ai_status()["enabled"] is enabled
    assert bridge.get_commands()["commands"][0]["enabled"] is enabled
    assert state.command_settings_are_saved("ask")
    _, restarted = build_ai_bridge(tmp_path)
    assert restarted.ai_enabled is enabled


def test_bridge_ai_toggle_keeps_saved_and_applied_settings_separate(tmp_path) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    state.save_command_settings(
        "ask", enabled=True, permission=Permission.VIP,
        cooldown=CooldownPolicy(per_user_seconds=7, global_seconds=11),
    )
    state.apply_command_settings(
        "ask", permission=Permission.MODERATOR,
        cooldown=CooldownPolicy(per_user_seconds=21, global_seconds=35),
    )

    assert bridge.set_ai_enabled(False) == {"ok": True}
    assert state.ai_enabled is False
    assert state.get_command_settings("ask").permission is Permission.MODERATOR
    assert state.get_command_settings("ask").cooldown.global_seconds == 35
    assert not state.command_settings_are_saved("ask")
    _, restarted = build_ai_bridge(tmp_path)
    assert restarted.ai_enabled is False
    assert restarted.get_command_settings("ask").permission is Permission.VIP
    assert restarted.get_command_settings("ask").cooldown == CooldownPolicy(
        per_user_seconds=7, global_seconds=11,
    )


@pytest.mark.parametrize("failure", ["replace", "unconfigured"])
def test_bridge_ai_toggle_save_failure_keeps_previous_state(tmp_path, monkeypatch, failure) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    assert bridge.set_ai_enabled(False) == {"ok": True}
    path = tmp_path / "personality_settings.json"
    original = path.read_bytes()
    if failure == "replace":
        def fail_replace(*args):
            raise OSError("Synthetic replacement failure")
        monkeypatch.setattr("app.config_file.os.replace", fail_replace)
    else:
        state._command_section = None

    assert bridge.set_ai_enabled(True) == {
        "ok": False, "error_code": "management.could_not_save_ai_command_enabled", "error_params": {},
    }
    assert bridge.get_ai_status()["enabled"] is False
    assert bridge.get_commands()["commands"][0]["enabled"] is False
    assert state.command_settings_are_saved("ask")
    assert path.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []
    _, restarted = build_ai_bridge(tmp_path)
    assert restarted.ai_enabled is False


def test_bridge_ai_toggle_does_not_reenable_removed_ask(tmp_path) -> None:
    bridge, state = build_ai_bridge(tmp_path)
    state.remove_builtin_command("ask")
    assert bridge.set_ai_enabled(True) == {
        "ok": False, "error_code": "runtime_state.find_ai_command_under_disabled_commands", "error_params": {},
    }
    _, restarted = build_ai_bridge(tmp_path)
    assert restarted.get_command_settings("ask").removed
    assert restarted.ai_enabled is False


def test_bridge_reads_bounded_logs_with_validated_cursor_arguments() -> None:
    log_buffer = RecentLogBuffer(max_entries=2)
    handler = RecentLogHandler(log_buffer)
    for message in ("first", "second", "third"):
        record = logging.LogRecord(
            name="tests.webview",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=message,
            args=(),
            exc_info=None,
        )
        record.event_kind = "command.input"
        record.event_text = message
        handler.emit(record)
    bridge = WebUIBridge(
        cast(AsyncioBackendHost, SimpleNamespace()),
        log_buffer=log_buffer,
    )

    result = bridge.get_recent_logs(after_id=2, limit=5000)

    assert [entry["text"] for entry in result["entries"]] == ["third"]


def test_bridge_opens_full_activity_snapshot_and_advances_past_hidden_tail():
    log_buffer = RecentLogBuffer()
    bridge = WebUIBridge(SimpleNamespace(), log_buffer=log_buffer)
    assert bridge.get_recent_logs(snapshot=True) == {"entries": [], "next_after_id": 0}
    record = logging.LogRecord("tests.activity", logging.INFO, "", 0, "synthetic", (), None)
    record.event_kind = "twitch.connected"
    for _ in range(499):
        log_buffer.append(record, "synthetic")
    record.event_kind = None
    log_buffer.append(record, "private hidden diagnostic")
    assert bridge.get_recent_logs()["next_after_id"] == 200
    initial = bridge.get_recent_logs(snapshot=True)
    assert [entry["id"] for entry in initial["entries"]] == list(range(1, 500))
    assert initial["next_after_id"] == 500
    record.event_kind = "twitch.disconnected"
    log_buffer.append(record, "synthetic new event")
    assert [entry["id"] for entry in bridge.get_recent_logs(after_id=initial["next_after_id"])["entries"]] == [501]


@pytest.mark.parametrize("case", ["saved", "cancelled", "missing_window", "extension", "write_failure", "expired", "invalid"])
def test_native_activity_export_is_bounded_explicit_and_atomic(tmp_path, monkeypatch, case):
    import json
    import webview
    from app.configuration_transfer import ConfigurationTransfer
    from app.utils.logging import OperatorActivityHandler, event_metadata
    buffer = RecentLogBuffer()
    record = logging.LogRecord("tests.activity", logging.INFO, "", 0, "RAW PRIVATE SENTINEL", (), None)
    for key, value in event_metadata("command.input", outcome="received").items():
        setattr(record, key, value)
    record.event_text = "!ping <literal>"
    OperatorActivityHandler(buffer).emit(record)
    bridge = WebUIBridge(SimpleNamespace(), log_buffer=buffer)
    destination = tmp_path / "activity.json"
    destination.write_text("existing destination", encoding="utf-8")
    dialogs = []
    def dialog(*args, **kwargs):
        dialogs.append((args, kwargs))
        return None if case == "cancelled" else (str(destination.with_suffix('.txt') if case == "extension" else destination),)
    if case != "missing_window":
        bridge._window = SimpleNamespace(create_file_dialog=dialog)
    if case == "write_failure":
        monkeypatch.setattr(ConfigurationTransfer, "stage", lambda *args: (_ for _ in ()).throw(OSError("PRIVATE PATH SENTINEL")))
    result = bridge.export_activity([True] if case == "invalid" else [999] if case == "expired" else [1])
    if case == "saved":
        exported = json.loads(destination.read_text(encoding="utf-8"))
        assert result == {"ok": True, "saved": True}
        assert [entry["text"] for entry in exported["entries"]] == ["!ping <literal>"]
        assert "RAW PRIVATE SENTINEL" not in str(exported)
    else:
        assert destination.read_text(encoding="utf-8") == "existing destination"
        assert result.get("cancelled") is True if case == "cancelled" else result["ok"] is False
    assert "PRIVATE PATH SENTINEL" not in str(result)
    if case in {"expired", "invalid", "missing_window"}:
        assert dialogs == []
    if dialogs:
        assert dialogs[0][0] == (webview.FileDialog.SAVE,)
        assert dialogs[0][1]["file_types"] == ("Activity JSON (*.json)",)
    assert webview.settings["ALLOW_DOWNLOADS"] is False


def test_production_frontend_requires_a_built_entrypoint(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.webview_host.PACKAGED_FRONTEND",
        SimpleNamespace(is_file=lambda: False),
    )
    monkeypatch.setattr(
        "app.webview_host.FRONTEND_ENTRYPOINT",
        SimpleNamespace(is_file=lambda: False),
    )

    with pytest.raises(FileNotFoundError, match="npm run build"):
        resolve_frontend_url(None)


def test_development_frontend_url_does_not_require_build() -> None:
    assert resolve_frontend_url("http://localhost:5173") == "http://localhost:5173"


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:5173", "http://[::1]:5173", "https://localhost:5173",
])
def test_development_frontend_accepts_only_loopback_servers(url) -> None:
    assert resolve_frontend_url(url) == url


@pytest.mark.parametrize("url", [
    "https://example.com", "http://localhost.attacker.test:5173",
    "http://localhost@attacker.test", "http://attacker@localhost:5173",
    "file:///tmp/frontend.html", "javascript:alert(1)", "http://localhost:invalid",
])
def test_remote_or_unsafe_development_frontend_is_rejected(url) -> None:
    with pytest.raises(ValueError, match="loopback"):
        resolve_frontend_url(url)


@pytest.mark.parametrize("frozen", [False, True])
def test_installed_frontend_rejects_development_override(monkeypatch, frozen) -> None:
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    if not frozen:
        monkeypatch.setattr("app.webview_host.SOURCE_ROOT", None)
    with pytest.raises(ValueError) as error:
        resolve_frontend_url("http://localhost:5173")
    assert error.value.code == "webview_host.dev_url_is_available_only_in_a_source_checkout"


def test_remote_development_url_is_rejected_before_loading_credentials(monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["heetkit", "--dev-url", "https://attacker.test"])
    monkeypatch.setattr("app.webview_host.load_settings_with_credentials", lambda: pytest.fail("loaded credentials"))
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2


def test_frontend_allowlist_matches_the_typed_operations() -> None:
    import re

    source = (Path(__file__).parents[1] / "frontend/src/bridge.ts").read_text(encoding="utf-8")
    interface = source.split("interface PythonApi {", 1)[1].split("\n}", 1)[0]
    typed_operations = set(re.findall(r"^  (\w+)\(", interface, re.MULTILINE))
    # Browser management has HTTP-only operations that are intentionally
    # absent from the pywebview desktop bridge.
    browser_only_operations = {
        "update_server_twitch_settings", "begin_twitch_authorization",
        "complete_twitch_authorization", "cancel_twitch_authorization",
        "switch_server_twitch_preset",
    }
    assert set(DESKTOP_OPERATIONS) == typed_operations - browser_only_operations
    assert all("desktop" in op.hosts for op in DESKTOP_OPERATIONS.values())


def test_pywebview_dispatch_cannot_traverse_to_credentials(tmp_path, monkeypatch) -> None:
    from webview.util import js_bridge_call
    from webview.window import Window

    bridge = twitch_authorization_bridge(tmp_path)
    bridge._twitch_setup.credentials = bridge._credential_manager = SimpleNamespace(settings_overrides=lambda: pytest.fail("exposed credentials"))
    bridge.unlisted_secret = lambda: pytest.fail("exposed an unlisted method")
    window = Window("security-test", "Security test", "http://127.0.0.1:54321/index.html")
    returned = []
    monkeypatch.setattr(window, "evaluate_js", returned.append)
    expose_frontend_operations(window, bridge)

    assert window._js_api is None
    assert set(window._functions) == {"call"}
    for path in (
        "_credential_manager.settings_overrides", "_credential_manager.effective_value",
        "_backend.application.settings.gemini_api_key.get_secret_value",
        "get_credentials.__self__._credential_manager.settings_overrides", "unlisted_secret",
        "call.__closure__", "call.__globals__",
        "call.__self__._credential_manager.settings_overrides",
    ):
        js_bridge_call(window, path, [], "security-probe")
    assert returned == []


def test_exposed_operations_require_the_initial_frontend_origin(tmp_path, monkeypatch) -> None:
    from webview.window import Window

    bridge = twitch_authorization_bridge(tmp_path)
    calls = []
    monkeypatch.setattr(bridge, "get_credentials", lambda: calls.append("status") or {"ok": True})
    window = Window("origin-test", "Origin test", "http://127.0.0.1:54321/index.html")
    window.real_url = window.original_url
    current_url = window.real_url
    monkeypatch.setattr(window, "get_current_url", lambda: current_url)
    expose_frontend_operations(window, bridge)
    assert window._functions["call"]("get_credentials", {})["ok"] is False
    window.events.initialized.set("edgechromium")
    assert window._functions["call"]("get_credentials", {}) == {"ok": True}
    for current_url in ("https://attacker.test", "http://127.0.0.1:54322/index.html", "file:///tmp/page.html"):
        assert window._functions["call"]("get_credentials", {})["ok"] is False
    assert calls == ["status"]


class FakeEvent:
    def __init__(self) -> None:
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self


class FakeWindow:
    def __init__(self) -> None:
        self.events = SimpleNamespace(
            closing=FakeEvent(),
            closed=FakeEvent(),
            minimized=FakeEvent(),
        )
        self.hide_calls = 0
        self.show_calls = 0
        self.restore_calls = 0
        self.destroy_calls = 0

    def hide(self) -> None:
        self.hide_calls += 1

    def show(self) -> None:
        self.show_calls += 1

    def restore(self) -> None:
        self.restore_calls += 1

    def destroy(self) -> None:
        self.destroy_calls += 1


class FakeTray:
    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0
        self.update_calls = 0

    def start(self) -> None:
        self.start_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1

    def update_menu(self) -> None:
        self.update_calls += 1


class FakeDesktopRuntimeState:
    def __init__(self) -> None:
        self.running = False

    def status(self) -> tuple[bool, int]:
        return self.running, 0


class FakeDesktopBackend:
    def __init__(self) -> None:
        self.runtime_state = FakeDesktopRuntimeState()
        self.application = SimpleNamespace(
            services=SimpleNamespace(runtime_state=self.runtime_state)
        )
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


class FakeDesktopBridge:
    def __init__(self, runtime_state: FakeDesktopRuntimeState) -> None:
        self.runtime_state = runtime_state
        self.start_calls = 0
        self.stop_calls = 0

    def start_bot(self) -> dict[str, object]:
        self.start_calls += 1
        self.runtime_state.running = True
        return {"ok": True}

    def stop_bot(self) -> dict[str, object]:
        self.stop_calls += 1
        self.runtime_state.running = False
        return {"ok": True}


def build_desktop_controller(tmp_path):
    backend = FakeDesktopBackend()
    bridge = FakeDesktopBridge(backend.runtime_state)
    tray = FakeTray()
    store = AppSettingsStore(ConfigFile(tmp_path / "app_settings.json"))
    controller = DesktopController(
        cast(AsyncioBackendHost, backend),
        cast(WebUIBridge, bridge),
        store,
        tray=tray,
    )
    window = FakeWindow()
    controller.bind_window(window)
    return controller, backend, bridge, tray, store, window


def test_desktop_controller_hides_window_for_saved_tray_settings(tmp_path) -> None:
    controller, backend, bridge, tray, store, window = build_desktop_controller(
        tmp_path
    )
    store.update_desktop(
        start_minimized=True,
        minimize_to_tray=True,
        close_to_tray=True,
        auto_start_bot=False,
    )

    controller.start_tray()
    controller.start_tray()
    assert window.events.closing.handlers[0]() is False
    window.events.minimized.handlers[0]()
    controller.open_window()

    assert tray.start_calls == 1
    assert window.hide_calls == 2
    assert window.show_calls == 1
    assert window.restore_calls == 1
    assert backend.close_calls == 0


def test_desktop_controller_keeps_window_reachable_when_tray_fails(tmp_path) -> None:
    controller, backend, bridge, tray, store, window = build_desktop_controller(tmp_path)
    store.update_desktop(
        start_minimized=True,
        minimize_to_tray=True,
        close_to_tray=True,
        auto_start_bot=False,
    )

    def fail_start() -> None:
        raise RuntimeError("tray backend unavailable")

    tray.start = fail_start
    controller.start_tray()

    assert window.show_calls == 1
    assert window.events.closing.handlers[0]() is None
    window.events.minimized.handlers[0]()
    assert window.hide_calls == 0


def test_desktop_controller_tray_toggles_bot_and_exits_orderly(tmp_path) -> None:
    controller, backend, bridge, tray, store, window = build_desktop_controller(
        tmp_path
    )

    controller.toggle_bot()
    controller.toggle_bot()
    controller.exit_application()
    controller.exit_application()
    controller.shutdown()

    assert bridge.start_calls == 1
    assert bridge.stop_calls == 1
    assert tray.update_calls == 2
    assert backend.close_calls == 1
    assert tray.stop_calls == 1
    assert window.destroy_calls == 1


def test_system_tray_toggle_refreshes_menu_once(tmp_path) -> None:
    backend = FakeDesktopBackend()
    bridge = FakeDesktopBridge(backend.runtime_state)
    store = AppSettingsStore(ConfigFile(tmp_path / "app_settings.json"))
    controller = DesktopController(
        cast(AsyncioBackendHost, backend),
        cast(WebUIBridge, bridge),
        store,
    )
    icon = FakeTray()
    controller._tray._icon = icon

    controller._tray._handle_toggle(None, None)

    assert bridge.start_calls == 1
    assert icon.update_calls == 1


def test_desktop_controller_allows_normal_close_when_setting_is_disabled(
    tmp_path,
) -> None:
    controller, backend, bridge, tray, store, window = build_desktop_controller(
        tmp_path
    )

    assert window.events.closing.handlers[0]() is None
    assert window.hide_calls == 0
    window.events.closed.handlers[0]()

    assert backend.close_calls == 1
    assert tray.stop_calls == 1
    assert window.destroy_calls == 0


def test_desktop_controller_allows_normal_minimize_when_setting_is_disabled(
    tmp_path,
) -> None:
    controller, backend, bridge, tray, store, window = build_desktop_controller(
        tmp_path
    )

    window.events.minimized.handlers[0]()

    assert window.hide_calls == 0
    assert backend.close_calls == 0
