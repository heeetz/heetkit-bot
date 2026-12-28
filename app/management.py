"""Shared application operations; no desktop host or HTTP transport ownership."""

from __future__ import annotations

import asyncio
import math
from datetime import timedelta, timezone
from dataclasses import asdict
from types import SimpleNamespace

from app.errors import UserError, UserRuntimeError, error_result
from app.ai_user_blocks import normalize_ai_username, verified_user_id
from app.app_settings import AppSettingsStore
from app.auto_replies import AutoReplySettings
from app.settings_models import parse
from app.command_settings import CommandNameConflict, CommandSettings
from app.commands.registry import command_unavailable_reason
from app.config.ai_language import RESPONSE_LANGUAGES, build_response_language_instruction
from app.config.ai_models import (GEMINI_MODEL_PRESETS, AI_PROVIDERS, DEFAULT_DEEPSEEK_MODEL,
    DEFAULT_DEEPSEEK_FALLBACK_MODEL, DEFAULT_OPENAI_MODEL, DEFAULT_OPENAI_FALLBACK_MODEL, MAX_AI_CONNECTIONS,
    validate_ai_provider, provider_type, custom_base_url_origin)
from app.config.personalities import AI_PERSONALITY_PROMPTS, build_protected_shared_instructions
from app.channel_sets import ChannelLimits, channel_key, channel_set_keys, copy_channel_set, parse_limits, save_auto_replies, save_limits
from app.container import Application
from app.custom_commands import OPTION_VARIABLES, VARIABLES
from app.message_triggers import trigger_revision
from app.priority_viewers import ViewerNames
from app.filter_settings import (get_filter_settings, validate_filter_input,
    save_filter_settings, apply_filter_settings, evaluate_filter_settings)
from app.twitch.permissions import Permission
from app.utils.cooldown import CooldownPolicy
from app.utils.logging import RecentLogBuffer, get_logger
from app.services.custom_ai_network import effective_policy, private_networks_allowed, validate_custom_url_for_host
from app.services.updates import RELEASE_PAGE_URL
from app.version import VERSION
from app.operations import operation
from app.configuration_transfer import MAX_TRANSFER_BODY as TRANSFER_BODY

# Per-operation JSON body limits for the Server transport.
AI_SETUP_BODY = 256 * 1024  # 20k Unicode instructions, including JSON escaping.
TRIGGERS_BODY = 3 * 1024 * 1024  # 100 rules with up to ten 450-byte lines and JSON escaping.
ANNOUNCEMENTS_BODY = 768 * 1024
_UNCHANGED = object()  # A limits save that keeps the other limit.

APPLICATION_NAME = "HeetKit"
APPLICATION_SUBTITLE = "Desktop control center for Twitch chat"
EXTERNAL_LINKS = {
    "repository": "https://github.com/heeetz/heetkit-bot",
    "license": "https://github.com/heeetz/heetkit-bot/blob/main/LICENSE",
    "third_party_notices": "https://github.com/heeetz/heetkit-bot/blob/main/THIRD_PARTY_NOTICES.md",
    "author_twitch": "https://www.twitch.tv/heet_ok",
    "twitch_developer_console": "https://dev.twitch.tv/console/apps",
    "releases": RELEASE_PAGE_URL,
}


class ApplicationManagement:
    """Domain operations shared by the desktop adapter and private server.

    Server calls run on the application's asyncio loop. Existing store locks and
    atomic replacements remain authoritative for publication and persistence.
    """

    def __init__(self, application: Application, app_settings: AppSettingsStore,
                 log_buffer: RecentLogBuffer | None = None) -> None:
        self._backend = SimpleNamespace(application=application)
        self._app_settings = app_settings
        self._credential_manager = None
        self._log_buffer = log_buffer
        self._logger = get_logger("app.management")

    async def _start_ai_playground(self, prompt: object, *, owner: bytes | None = None,
                                   expires_at: float | None = None) -> dict[str, object]:
        return self._backend.application.ai_playground.start(prompt, owner=owner, expires_at=expires_at)

    async def _get_ai_playground_result(self, request_id: object, *, owner: bytes | None = None) -> dict[str, object]:
        return self._backend.application.ai_playground.get(request_id, owner=owner)

    async def _cancel_ai_playground(self, request_id: object, *, owner: bytes | None = None) -> dict[str, object]:
        return self._backend.application.ai_playground.cancel(request_id, owner=owner)

    async def _configuration_action(self, action: str, *arguments) -> dict[str, object]:
        from app.configuration_transfer import ConfigurationTransfer

        if self._app_settings is None:
            return {"ok": False, "error_code": "management.profile_settings_unavailable", "error_params": {}}
        if not hasattr(self, "_configuration_transfer"):
            self._configuration_transfer = ConfigurationTransfer(self._backend.application, self._app_settings)
        try:
            return getattr(self._configuration_transfer, action)(*arguments)
        # A coded UserError keeps its own message; only unexpected errors get the generic one.
        except OSError as error:
            return error_result(error, fallback="management.configuration_storage_failed_inspect_private_profile")
        except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError) as error:
            return error_result(error, fallback="management.configuration_rejected_check_zip_format_limits")

    @operation(access="read",
               failure="webview_host.configuration_transfer_failed_inspect_current_settings",
               validation_failure="webview_host.configuration_transfer_failed_inspect_current_settings")
    async def export_configuration(self, channel: object = None, sections: object = None) -> dict[str, object]:
        return await self._configuration_action("export", channel, sections)

    @operation(access="read", max_body=TRANSFER_BODY,
               failure="webview_host.configuration_transfer_failed_inspect_current_settings",
               validation_failure="webview_host.configuration_transfer_failed_inspect_current_settings")
    async def preview_configuration_import(self, archive_base64: object) -> dict[str, object]:
        return await self._configuration_action("preview", archive_base64)

    @operation(access="admin", max_body=TRANSFER_BODY,
               failure="webview_host.configuration_transfer_failed_inspect_current_settings",
               validation_failure="webview_host.configuration_transfer_failed_inspect_current_settings")
    async def apply_configuration_import(
        self, archive_base64: object, preview_token: object, confirmed: object, sections: object = None,
    ) -> dict[str, object]:
        return await self._configuration_action("apply", archive_base64, preview_token, confirmed, sections)

    @operation("set_ai_memory_enabled", access="write")
    async def _save_ai_memory_enabled(self, enabled: bool) -> None:
        """Persist and apply AI memory as one backend-loop transaction."""
        if self._app_settings is not None:
            self._app_settings.update_ai_memory(enabled=enabled)
        self._backend.application.services.runtime_state.set_ai_memory_enabled(enabled)

    @operation(access="write",
               failure="webview_host.management_operation_unavailable_check_profile_storage",
               validation_failure="webview_host.check_selected_window_confirmation_memory_limits")
    async def _save_ai_memory_limits(self, stored: object, context: object) -> dict[str, object]:
        """Persist and prune count settings on the shared backend loop."""
        if self._app_settings is None:
            raise UserRuntimeError("management.profile_settings_not_configured")
        app = self._backend.application
        committed = False

        def persist():
            nonlocal committed
            saved = self._app_settings.update_ai_memory_limits(stored=stored, context=context).ai
            app.settings.ai_history_max_entries = saved.history_max_entries
            app.settings.ai_context_max_entries = saved.context_max_entries
            committed = True

        try:
            await app.database.configure_memory_limits(stored, context, persist=persist)
        except (Exception, asyncio.CancelledError):
            if not committed:
                raise
            # Retention will retry pruning under the already committed policy.
            return {**self.get_ai_memory_limits(), "pruning_pending": True}
        return {**self.get_ai_memory_limits(), "pruning_pending": False}

    @operation(access="read")
    def get_ai_memory_limits(self) -> dict[str, object]:
        settings = self._backend.application.settings
        return {"ok": True, "stored": settings.ai_history_max_entries,
                "context": settings.ai_context_max_entries}

    @operation(access="read",
               failure="webview_host.management_operation_unavailable_check_profile_storage",
               validation_failure="webview_host.check_selected_window_confirmation_memory_limits")
    async def _get_analytics(self, days: int = 7) -> dict[str, object]:
        if type(days) is not int or days not in (1, 7, 30, 60):
            raise UserError("management.select_today_7_30_60_utc")
        app = self._backend.application
        collector = app.services.analytics
        channel = verified_user_id(app.settings.twitch_channel_user_id)
        now = collector.clock().astimezone(timezone.utc)
        snapshot = await collector.snapshot(channel or "", days, as_of=now)
        coverage = await collector.snapshot("profile", days, as_of=now)
        start = now.date() - timedelta(days=days - 1)
        resolution = "hour" if days == 1 else "day"
        buckets = [(now.replace(hour=i, minute=0, second=0, microsecond=0)).isoformat() for i in range(24)] if days == 1 else [(start + timedelta(days=i)).isoformat() for i in range(days)]
        series = {bucket: {"metrics": {}, "coverage_seconds": 0, "new_users_coverage_seconds": 0} for bucket in buckets}
        totals, commands, providers = {}, {}, {}
        # Totals always use daily rows, including preserved pre-upgrade data.
        for row in snapshot["rows"]:
            metric, value = row["metric"], row["value"]
            totals[metric] = totals.get(metric, 0) + value
            target = commands if metric.startswith("command.") else providers if metric.startswith("ai.") and row["dimension"] else None
            if target is not None:
                item = target.setdefault(row["dimension"], {})
                item[metric] = item.get(metric, 0) + value
        for row in snapshot.get("hourly_rows", []) if days == 1 else snapshot["rows"]:
            if row["day"] in series:
                metrics = series[row["day"]]["metrics"]
                metrics[row["metric"]] = metrics.get(row["metric"], 0) + row["value"]
        for row in coverage.get("hourly_rows", []) if days == 1 else coverage["rows"]:
            if row["day"] in series:
                field = {"coverage.seconds": "coverage_seconds", "users.coverage_seconds": "new_users_coverage_seconds"}.get(row["metric"])
                if field:
                    series[row["day"]][field] += row["value"]
        names = {row["id"]: row["label"] for row in self._restriction_commands()}
        for command_id in names:
            commands.setdefault(command_id, {})
        names.setdefault("other", "Other commands (collection limit)")
        command_rows = [{"name": name, "label": names.get(name, f"Deleted or unavailable command ({name})"),
                         "metrics": values} for name, values in commands.items()
                        if not name.startswith("custom:") or name in names]
        command_rows.sort(key=lambda row: (-row["metrics"].get("command.attempts", 0), row["label"], row["name"]))
        retained = None
        if channel:
            try:
                retained = await app.services.users.retained_count(channel_id=channel)
            except Exception:
                pass  # Missing personal-store coverage must never become a false zero.
        return {"ok": True, "days": days, "resolution": resolution, "start": start.isoformat(), "end": now.date().isoformat(),
                "as_of": now.isoformat(), "channel_id": channel,
                "connected": bool(app.services.twitch.chat_connected),
                "retained_users": retained, "totals": totals,
                "count_chat_messages": bool(app.services.twitch.leaderboards.counting_enabled),
                "series": [{"day": day, **values} for day, values in series.items()],
                "commands": command_rows,
                "providers": [{"name": name, "metrics": values} for name, values in sorted(providers.items())],
                **{key: snapshot[key] for key in ("metadata", "enabled", "available", "pending", "dropped", "write_failures")}}

    @operation(access="write",
               failure="webview_host.management_operation_unavailable_check_profile_storage",
               validation_failure="webview_host.check_selected_window_confirmation_memory_limits")
    async def _configure_analytics(self, enabled: bool) -> dict[str, object]:
        await self._backend.application.services.analytics.configure(enabled)
        return {"ok": True}

    @operation(access="write",
               failure="webview_host.management_operation_unavailable_check_profile_storage",
               validation_failure="webview_host.check_selected_window_confirmation_memory_limits")
    async def _configure_leaderboard_counting(self, enabled: bool) -> dict[str, object]:
        await self._backend.application.services.twitch.leaderboards.configure_counting(enabled)
        return {"ok": True}

    def _leaderboard_channel(self):
        app = self._backend.application
        twitch = getattr(app.services, "twitch", None)
        active, _ = twitch.leaderboard_connection() if getattr(twitch, "leaderboards", None) else (None, None)
        return active or verified_user_id(getattr(app.settings, "twitch_channel_user_id", None))

    @operation(access="read",
               failure="webview_host.management_operation_unavailable_check_profile_storage",
               validation_failure="webview_host.check_selected_window_confirmation_memory_limits")
    async def _get_leaderboards(self):
        leaderboards = self._backend.application.services.twitch.leaderboards
        channel = self._leaderboard_channel()
        try:
            snapshot = await leaderboards.snapshot(channel)
        except Exception as error:
            self._logger.warning("Could not read leaderboard snapshot: %s", type(error).__name__)
            return {"ok": False, "error_code": "management.leaderboard_data_temporarily_unavailable", "error_params": {}}
        if channel != self._leaderboard_channel():
            return {"ok": False, "error_code": "management.twitch_channel_changed_refresh_leaderboards", "error_params": {}}
        return {"ok": True, "leaderboards": snapshot}

    @operation(access="write", passthrough_errors=True,
               failure="webview_host.management_operation_unavailable_check_profile_storage",
               validation_failure="webview_host.check_selected_window_confirmation_memory_limits")
    async def _save_leaderboard_settings(self, channel_id, exclusions):
        if channel_id != self._leaderboard_channel():
            return {"ok": False, "error_code": "management.twitch_channel_changed_reload_leaderboard_settings", "error_params": {}}
        try:
            await self._backend.application.services.twitch.leaderboards.configure(channel_id, exclusions)
        except ValueError as error:
            return error_result(error)
        return {"ok": True}

    @operation(access="write",
               failure="webview_host.management_operation_unavailable_check_profile_storage",
               validation_failure="webview_host.check_selected_window_confirmation_memory_limits")
    async def _reset_analytics(self, confirmed: bool) -> dict[str, object]:
        if confirmed is not True:
            raise UserError("management.confirm_clearing_all_profile_analytics")
        await self._backend.application.services.analytics.reset()
        return {"ok": True}

    @operation(access="read")
    def get_blocked_ai_users(self) -> dict[str, object]:
        services = self._backend.application.services
        if getattr(services, "command_restrictions", None) is not None:
            result = self.get_command_restrictions()
            if not result["ok"]:
                return result
            return {"ok": True, "users": [{"username": row["username"],
                "has_user_id": row["twitch_user_id"] is not None}
                for row in result["restrictions"] if row["legacy_ai"]]}
        store = self._backend.application.services.ai_user_blocks
        return {"ok": True, "users": [
            {"username": user.username, "has_user_id": user.twitch_user_id is not None}
            for user in store.list()
        ]}

    def _restriction_commands(self) -> list[dict[str, str]]:
        app = self._backend.application
        prefix = app.settings.command_prefix
        with app.services.runtime_state.command_namespace_lock:
            return [{"id": definition.name,
                     "label": prefix + app.services.runtime_state.get_command_settings(definition.name).primary_name}
                    for definition in app.registry.definitions()] + [
                {"id": f"custom:{command.id}", "label": prefix + command.name}
                for command in app.custom_commands.list()]

    def _restriction_channel(self) -> str | None:
        """New channel rules belong to the channel whose command set is loaded."""
        application = self._backend.application
        config = getattr(application, "channel_config", None)
        return verified_user_id(config.key if config is not None else None) or verified_user_id(
            application.services.settings.twitch_channel_user_id)

    @operation(access="read", passthrough_errors=True)
    def get_command_restrictions(self) -> dict[str, object]:
        try:
            services = self._backend.application.services
            if getattr(services, "ai_user_blocks", None) is not None:
                services.command_restrictions.migrate_ai_blocks(services.ai_user_blocks, services.settings.twitch_channel_user_id)
            channel_id = self._restriction_channel()
            # The list shows this channel's rules and rules for all channels.
            return {"ok": True,
                "channel_id": channel_id,
                "commands": self._restriction_commands(),
                "restrictions": [{**asdict(rule), "command_ids": list(rule.command_ids),
                                  "identity_state": "verified" if rule.twitch_user_id else "unresolved"}
                                 for rule in services.command_restrictions.list()
                                 if rule.scope == "global_ai" or rule.channel_id in (None, channel_id)]}
        except (OSError, ValueError):
            return {"ok": False, "error_code": "management.could_not_load_private_restrictions_check", "error_params": {}}

    @operation(access="write", passthrough_errors=True,
               failure="webview_host.could_not_save_private_restriction_check",
               validation_failure="webview_host.could_not_save_private_restriction_check",
               timeout_failure="webview_host.saving_restriction_timed_out_cancelled_refresh",
               cancelled_failure="webview_host.saving_restriction_timed_out_cancelled_refresh")
    async def _save_command_restriction(self, data: object) -> dict[str, object]:
        try:
            fields = {"username", "command_ids", "expires_at", "note"}
            if not isinstance(data, dict) or not fields <= set(data) or set(data) - fields - {"id", "scope"}:
                raise UserError("command_restrictions.unexpected_or_missing_restriction_fields")
            username = normalize_ai_username(data["username"])
            services = self._backend.application.services
            channel_id = self._restriction_channel()
            config = getattr(self._backend.application, "channel_config", None)
            original_set = config.key if config is not None else None
            store = services.command_restrictions
            scope = data.get("scope", "channel")
            if scope not in ("channel", "global_ai"):
                raise UserError("command_restrictions.select_channel_scope_global_ai_questions")
            if "id" in data:
                old = store.get(data["id"])
                channel_id, user_id = old.channel_id, old.twitch_user_id
                scope = data.get("scope", old.scope)
                if old.twitch_user_id is None:
                    user_id = await self._resolve_management_user(username, channel_id)
            else:
                if channel_id is None and scope == "channel":
                    raise UserError("management.configure_verified_numeric_twitch_channel_id")
                configured_channel = channel_id
                user_id = await self._resolve_management_user(username, channel_id)
                if config is None and configured_channel != self._restriction_channel():
                    raise UserError("management.configured_channel_changed_during_lookup_refresh")
                if scope == "global_ai":
                    channel_id = None
            if config is not None and config.key != original_set:
                raise UserError("management.command_set_changed")
            store.save({**data, "username": username, "scope": scope}, channel_id=channel_id, user_id=user_id,
                       valid_command_ids={command["id"] for command in self._restriction_commands()})
        except ValueError as error:
            return error_result(error)
        except Exception as error:
            self._logger.warning("Could not save command restriction error_type=%s", type(error).__name__)
            return {"ok": False, "error_code": "management.could_not_save_private_restriction_check", "error_params": {}}
        return self.get_command_restrictions()

    async def _resolve_management_user(self, username, channel_id):
        services = self._backend.application.services
        user_id = None
        if services.twitch is not None:
            user_id = verified_user_id(await services.twitch.resolve_user_id(username))
        if user_id is None and channel_id is not None:
            observed = await services.users.get_by_username(username, channel_id=channel_id)
            user_id = verified_user_id(getattr(observed, "twitch_user_id", None))
        if user_id is None:
            raise UserError("management.could_not_resolve_login_verified_twitch")
        return user_id

    @operation(access="read", passthrough_errors=True,
               failure="webview_host.privacy_management_could_not_complete_refresh",
               validation_failure="webview_host.privacy_management_could_not_complete_refresh")
    async def _get_opt_outs(self, query="", offset=0, limit=50) -> dict[str, object]:
        try:
            users, total = await self._backend.application.services.users.list_opt_outs(query, offset, limit)
            return {"ok": True, "users": [{"twitch_user_id": row.twitch_user_id,
                "username": row.username, "opted_out_at": row.opted_out_at.isoformat() if row.opted_out_at else None}
                for row in users], "total": total, "offset": offset, "limit": limit}
        except ValueError as error:
            return error_result(error)
        except Exception:
            return {"ok": False, "error_code": "management.could_not_load_opt_outs_check", "error_params": {}}

    @operation(access="write", passthrough_errors=True,
               failure="webview_host.privacy_management_could_not_complete_refresh",
               validation_failure="webview_host.privacy_management_could_not_complete_refresh")
    async def _add_opt_out(self, username: object) -> dict[str, object]:
        try:
            username = normalize_ai_username(username)
            services = self._backend.application.services
            channel = verified_user_id(services.settings.twitch_channel_user_id)
            user_id = await self._resolve_management_user(username, channel)
            await services.users.opt_out(user_id, username=username)
        except ValueError as error:
            return error_result(error)
        except Exception:
            return {"ok": False, "error_code": "management.opt_out_could_not_complete_refresh", "error_params": {}}
        return await self._get_opt_outs()

    @operation(access="write", passthrough_errors=True,
               failure="webview_host.privacy_management_could_not_complete_refresh",
               validation_failure="webview_host.privacy_management_could_not_complete_refresh")
    async def _withdraw_opt_out(self, twitch_user_id: object, confirmed: object) -> dict[str, object]:
        try:
            if confirmed is not True or verified_user_id(twitch_user_id) is None:
                raise UserError("management.confirm_future_data_storage_becomes_allowed")
            await self._backend.application.services.users.withdraw_opt_out(twitch_user_id)
        except ValueError as error:
            return error_result(error)
        except Exception:
            return {"ok": False, "error_code": "management.withdrawal_could_not_complete_refresh_retry", "error_params": {}}
        return await self._get_opt_outs()

    @operation(access="write", passthrough_errors=True)
    def remove_command_restriction(self, restriction_id: object) -> dict[str, object]:
        try:
            self._backend.application.services.command_restrictions.remove(restriction_id)
        except OSError:
            return {"ok": False, "error_code": "management.could_not_remove_private_restriction_check", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        return self.get_command_restrictions()

    @operation(access="write")
    async def _block_ai_user(self, username: object) -> None:
        username = normalize_ai_username(username)
        services = self._backend.application.services
        user_id = None
        if services.twitch is not None:
            user_id = await services.twitch.resolve_user_id(username)
        if user_id is None:
            try:
                observed = await services.users.get_by_username(username, channel_id=services.settings.twitch_channel_user_id)
                user_id = verified_user_id(getattr(observed, "twitch_user_id", None))
            except Exception as error:
                self._logger.warning("Could not look up observed AI block user error_type=%s", type(error).__name__)
        services.ai_user_blocks.block(username, user_id)
        if getattr(services, "command_restrictions", None) is not None:
            services.command_restrictions.migrate_ai_blocks(services.ai_user_blocks, services.settings.twitch_channel_user_id)

    @operation(access="write")
    def unblock_ai_user(self, username: object) -> dict[str, object]:
        try:
            username = normalize_ai_username(username)
            services = self._backend.application.services
            if getattr(services, "command_restrictions", None) is not None:
                self.get_command_restrictions()
                found = [rule for rule in services.command_restrictions.list() if rule.legacy_ai and rule.username == username]
                if not found:
                    raise UserError("ai_user_blocks.twitch_user_not_blocked")
                for rule in found:
                    services.command_restrictions.remove(rule.id)
            else:
                services.ai_user_blocks.unblock(username)
        except OSError:
            self._logger.exception("Could not remove AI user block")
            return {"ok": False, "error_code": "management.could_not_remove_ai_user_block", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        return self.get_blocked_ai_users()

    @operation("update_ai_language_settings", access="write")
    async def _save_ai_response_language(
        self, mode: object, allowed_languages: object, fallback_language: object,
    ) -> None:
        """Persist before publishing one immutable policy on the backend loop."""
        if self._app_settings is None:
            raise UserRuntimeError("management.desktop_settings_not_configured")
        updated = self._app_settings.update_ai_response_language(
            mode=mode, allowed_languages=allowed_languages, fallback_language=fallback_language,
        )
        self._backend.application.settings.ai_response_language = updated.ai.response_language

    @operation(access="read")
    def get_app_status(self) -> dict[str, object]:
        application = self._backend.application
        runtime_state = application.services.runtime_state
        running, uptime = runtime_state.status()
        return {
            "running": running,
            "twitch_connected": runtime_state.twitch_connected,
            "twitch_connection_state": runtime_state.twitch_connection_state,
            "raid_subscription_degraded": runtime_state.raid_subscription_degraded,
            "twitch_recovery": runtime_state.twitch_recovery,
            "uptime_seconds": uptime,
            "channel": application.settings.twitch_channel,
            "command_set": application.channel_config.key,
            "leaderboard_channel_id": self._leaderboard_channel(),
            "account": application.settings.twitch_bot_username,
        }

    @operation(access="read")
    def get_about_info(self) -> dict[str, str]:
        return {
            "application_name": APPLICATION_NAME, "application_subtitle": APPLICATION_SUBTITLE,
            "version": VERSION, "author": "heeetz", "author_twitch": "@heet_ok",
            "repository_url": EXTERNAL_LINKS["repository"], "discord_contact": "de.tected",
            "license_name": "Apache-2.0", "license_url": EXTERNAL_LINKS["license"],
            "third_party_notices_url": EXTERNAL_LINKS["third_party_notices"],
        }

    @operation(access="read")
    def get_commands(self) -> dict[str, object]:
        application = self._backend.application
        runtime_state = application.services.runtime_state
        server = getattr(runtime_state, "server_runtime", False)
        commands = []
        for definition in application.registry.definitions():
            settings = runtime_state.get_command_settings(definition.name)
            defaults = runtime_state.get_command_default_settings(definition.name)
            unavailable_reason = command_unavailable_reason(definition, application.services)
            commands.append(
                {
                    "name": definition.name,
                    "primary_name": settings.primary_name,
                    "aliases": list(settings.aliases),
                    "display_name": settings.display_name,
                    "removed": settings.removed,
                    **({"entry_limit": settings.entry_limit} if settings.entry_limit is not None else {}),
                    **({"chat_template": settings.chat_template} if settings.chat_template is not None else {}),
                    **({"raid": settings.raid.to_json()} if settings.raid is not None else {}),
                    "minimum_permission": definition.minimum_permission.name,
                    "identity_editable": definition.identity_editable,
                    "supports_send_as": definition.supports_send_as,
                    "send_as": settings.send_as,
                    "default_send_as": definition.default_send_as,
                    "description": definition.description,
                    "help_text": f"{application.settings.command_prefix}{settings.primary_name}"
                    + (" " + definition.help_text.partition(" ")[2] if definition.help_text and " " in definition.help_text else ""),
                    "enabled": settings.enabled,
                    **({"stream_availability": settings.stream_availability} if server else {}),
                    "available": unavailable_reason is None,
                    "unavailable_reason": unavailable_reason,
                    "permission": settings.permission.name,
                    "cooldown": {
                        "per_user_seconds": settings.cooldown.per_user_seconds,
                        "global_seconds": settings.cooldown.global_seconds,
                    },
                    "hidden": definition.hidden,
                    "default_settings": self._serialize_command_settings(defaults, include_stream=server),
                    "saved": runtime_state.command_settings_are_saved(definition.name),
                    "has_saved_override": runtime_state.has_saved_command_override(
                        definition.name
                    ),
                }
            )
        return {
            "command_prefix": application.settings.command_prefix,
            "permissions": [permission.name for permission in Permission],
            "commands": commands,
        }

    @operation(access="read")
    def get_custom_commands(self) -> dict[str, object]:
        application = self._backend.application
        server = getattr(getattr(getattr(application, "services", None), "runtime_state", None), "server_runtime", False)
        return {
            "command_prefix": application.settings.command_prefix,
            "permissions": [permission.name for permission in Permission],
            "variables": [*VARIABLES, *OPTION_VARIABLES],
            "commands": [
                {**{key: value for key, value in command.to_json().items() if key != "stream_availability"},
                 **({"stream_availability": command.stream_availability} if server else {}),
                 "response_mode": command.response_mode, "send_as": command.send_as, "count": command.count,
                 **({"burst_interval_ms": command.burst_interval_ms} if command.response_mode == "burst" else {})}
                for command in application.custom_commands.list()
            ],
        }

    @staticmethod
    def _trigger_snapshot(triggers) -> dict[str, object]:
        return {"ok": True, "triggers": [trigger.to_json() for trigger in triggers],
                "revision": trigger_revision(triggers)}

    @operation(access="read")
    def get_message_triggers(self) -> dict[str, object]:
        return self._trigger_snapshot(self._backend.application.dispatcher._message_triggers.list())

    @operation(access="write", passthrough_errors=True, max_body=TRIGGERS_BODY)
    def save_message_triggers(self, triggers: object, revision: str | None = None) -> dict[str, object]:
        try:
            saved = self._backend.application.dispatcher._message_triggers.save(triggers, revision=revision)
        except OSError:
            return {"ok": False, "error_code": "management.could_not_save_chat_reactions_check", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        return self._trigger_snapshot(saved)

    @operation(access="read", failure="webview_host.could_not_read_announcement_status")
    async def _get_announcements(self) -> dict[str, object]:
        scheduler = self._backend.application.announcement_scheduler
        return {"ok": True, "announcements": scheduler.snapshot(),
                "revision": self._backend.application.announcements.revision()}

    @operation(access="write", max_body=ANNOUNCEMENTS_BODY,
               failure="webview_host.could_not_save_announcements_reopen_commands")
    async def _save_announcements(self, announcements: object, revision: str) -> dict[str, object]:
        application = self._backend.application
        try:
            application.announcements.save(announcements, revision=revision)
        except OSError:
            return {"ok": False, "error_code": "management.could_not_save_announcements_check_profile", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        application.announcement_scheduler.reset()
        self._logger.info("Announcement settings saved", extra={"event_kind": "settings.announcements"})
        return {"ok": True}

    @operation(access="read")
    def get_filters(self) -> dict[str, object]:
        application = self._backend.application
        return get_filter_settings(application.services.filter_manager, application.filters_directory)

    async def _change_filters(self, payload: object, *, save: bool) -> None:
        parsed = validate_filter_input(payload)
        manager = self._backend.application.services.filter_manager
        if save:
            save_filter_settings(manager, parsed, self._backend.application.filters_directory)
        else:
            apply_filter_settings(manager, parsed)

    async def _test_filters(
        self, text: object, source: object, payload: object
    ) -> dict[str, object]:
        # Serialize with Apply/Save and live filtering on the owning backend loop.
        return evaluate_filter_settings(
            self._backend.application.services.filter_manager, text, source, payload
        )

    @operation(access="write")
    def save_custom_command(self, command: object) -> dict[str, object]:
        try:
            if isinstance(command, dict) and "stream_availability" in command and not self._backend.application.services.runtime_state.server_runtime:
                raise UserError("management.stream_availability_only_editable_server")
            saved = self._backend.application.custom_commands.save(command)
        except OSError:
            self._logger.exception("Could not save custom command")
            return {"ok": False, "error_code": "management.could_not_save_custom_command", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        self._logger.info("Custom command saved name=%s", saved.name)
        return {"ok": True}

    @operation(access="write")
    def delete_custom_command(self, identifier: str) -> dict[str, object]:
        try:
            self._backend.application.custom_commands.delete(identifier)
        except OSError:
            self._logger.exception("Could not delete custom command")
            return {"ok": False, "error_code": "management.could_not_delete_custom_command", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        self._logger.info("Custom command deleted id=%s", identifier)
        return {"ok": True}

    @staticmethod
    def _serialize_command_settings(settings: CommandSettings, *, include_stream: bool = False) -> dict[str, object]:
        return {
            "enabled": settings.enabled,
            **({"stream_availability": settings.stream_availability} if include_stream else {}),
            "permission": settings.permission.name,
            "aliases": list(settings.aliases),
            "display_name": settings.display_name,
            "primary_name": settings.primary_name,
            "removed": settings.removed,
            **({"entry_limit": settings.entry_limit} if settings.entry_limit is not None else {}),
            **({"chat_template": settings.chat_template} if settings.chat_template is not None else {}),
            **({"raid": settings.raid.to_json()} if settings.raid is not None else {}),
            "cooldown": {
                "per_user_seconds": settings.cooldown.per_user_seconds,
                "global_seconds": settings.cooldown.global_seconds,
            },
        }

    @staticmethod
    def _parse_command_settings(
        enabled: object,
        per_user_seconds: object,
        global_seconds: object,
        permission: object,
    ) -> tuple[bool, CooldownPolicy, Permission]:
        if type(enabled) is not bool:
            raise UserError("announcements.enabled_must_be_a_boolean")
        values = (per_user_seconds, global_seconds)
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) < 0
            for value in values
        ):
            raise UserError("management.cooldown_values_non_negative_numbers")
        if not isinstance(permission, str):
            raise UserError("management.permission_valid_permission_name")
        try:
            parsed_permission = Permission[permission]
        except KeyError as error:
            raise UserError("management.permission_valid_permission_name") from error
        return (
            enabled,
            CooldownPolicy(
                per_user_seconds=float(per_user_seconds),
                global_seconds=float(global_seconds),
            ),
            parsed_permission,
        )

    @operation(access="write")
    def apply_command_settings(
        self,
        command_name: str,
        enabled: object,
        per_user_seconds: object,
        global_seconds: object,
        permission: object,
        options: object = None,
    ) -> dict[str, object]:
        try:
            parsed_enabled, cooldown, parsed_permission = self._parse_command_settings(
                enabled,
                per_user_seconds,
                global_seconds,
                permission,
            )
            self._backend.application.services.runtime_state.apply_command_settings(
                command_name,
                enabled=parsed_enabled,
                cooldown=cooldown,
                permission=parsed_permission,
                **self._parse_command_options(options),
            )
        except KeyError:
            return {"ok": False, "error_code": "management.unknown_command", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        self._logger.info(
            "Command runtime settings applied command=%s",
            command_name,
            extra={
                "event_kind": "settings.command",
                "event_command": command_name,
                "event_action": "apply",
            },
        )
        return {"ok": True}

    @operation(access="write")
    def save_command_settings(
        self,
        command_name: str,
        enabled: object,
        per_user_seconds: object,
        global_seconds: object,
        permission: object,
        options: object = None,
    ) -> dict[str, object]:
        try:
            parsed_enabled, cooldown, parsed_permission = self._parse_command_settings(
                enabled,
                per_user_seconds,
                global_seconds,
                permission,
            )
            self._backend.application.services.runtime_state.save_command_settings(
                command_name,
                enabled=parsed_enabled,
                cooldown=cooldown,
                permission=parsed_permission,
                **self._parse_command_options(options, saving=True),
            )
        except KeyError:
            return {"ok": False, "error_code": "management.unknown_command", "error_params": {}}
        except CommandNameConflict as error:
            return {**error_result(error), "code": "command_name_conflict"}
        except (OSError, RuntimeError):
            self._logger.exception("Could not save command settings command=%s", command_name)
            return {"ok": False, "error_code": "management.could_not_save_command_settings", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        self._logger.info(
            "Command settings saved command=%s",
            command_name,
            extra={
                "event_kind": "settings.command",
                "event_command": command_name,
                "event_action": "save",
            },
        )
        return {"ok": True}

    @operation(access="admin")
    def reset_command_settings(self, command_name: str, preserve_enabled: bool = False) -> dict[str, object]:
        if type(preserve_enabled) is not bool:
            return {"ok": False, "error_code": "management.preserve_enabled_must_be_a_boolean", "error_params": {}}
        try:
            self._backend.application.services.runtime_state.reset_command_settings(
                command_name, preserve_enabled=preserve_enabled,
            )
        except (KeyError, TypeError):
            return {"ok": False, "error_code": "management.unknown_command", "error_params": {}}
        except (OSError, RuntimeError):
            self._logger.exception("Could not reset command settings command=%s", command_name)
            return {"ok": False, "error_code": "management.could_not_reset_command_settings", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        self._logger.info(
            "Command settings reset command=%s",
            command_name,
            extra={
                "event_kind": "settings.command",
                "event_command": command_name,
                "event_action": "reset",
            },
        )
        return {"ok": True}

    def _parse_command_options(self, options: object, *, saving: bool = False) -> dict[str, object]:
        if options is None:
            return {}
        allowed = ("primary_name", "aliases", "display_name", "send_as", "entry_limit", "chat_template", "raid")
        if saving:
            allowed += ("reactivate_removed",)
        if self._backend.application.services.runtime_state.server_runtime:
            allowed += ("stream_availability",)
        if not isinstance(options, dict) or any(key not in allowed for key in options):
            raise UserError("management.unknown_command_editor_settings")
        if any(value is None for value in options.values()):
            raise UserError("management.command_editor_settings_cannot_be_null")
        if "reactivate_removed" in options and type(options["reactivate_removed"]) is not bool:
            raise UserError("management.reactivate_removed_must_be_a_boolean")
        return options

    @operation(access="write")
    def remove_builtin_command(self, command_name: str) -> dict[str, object]:
        try:
            self._backend.application.services.runtime_state.remove_builtin_command(command_name)
        except (KeyError, TypeError):
            return {"ok": False, "error_code": "management.unknown_command", "error_params": {}}
        except (OSError, RuntimeError):
            self._logger.exception("Could not remove built-in command")
            return {"ok": False, "error_code": "management.could_not_remove_command", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        return {"ok": True}

    @operation(access="admin")
    def restore_builtin_command(self, command_name: str) -> dict[str, object]:
        return self.reset_command_settings(command_name)

    @operation(access="write")
    def save_builtin_enabled(self, command_name: str, enabled: object) -> dict[str, object]:
        if type(enabled) is not bool:
            return {"ok": False, "error_code": "announcements.enabled_must_be_a_boolean", "error_params": {}}
        try:
            self._backend.application.services.runtime_state.save_builtin_enabled(command_name, enabled)
        except (KeyError, TypeError):
            return {"ok": False, "error_code": "management.unknown_command", "error_params": {}}
        except CommandNameConflict as error:
            return {**error_result(error), "code": "command_name_conflict"}
        except (OSError, RuntimeError):
            self._logger.exception("Could not save built-in command status")
            return {"ok": False, "error_code": "management.could_not_save_command_status", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        return {"ok": True}

    @operation(access="admin")
    def reset_all_builtin_commands(self, preserve_enabled: bool = False) -> dict[str, object]:
        if type(preserve_enabled) is not bool:
            return {"ok": False, "error_code": "management.preserve_enabled_must_be_a_boolean", "error_params": {}}
        application = self._backend.application
        try:
            application.services.runtime_state.reset_all_command_settings(preserve_enabled=preserve_enabled)
        except (ValueError, TypeError, OSError, RuntimeError) as error:
            self._logger.warning("Could not restore factory command settings error_type=%s", type(error).__name__)
            return {"ok": False, "error_code": "management.could_not_restore_factory_command_settings", "error_params": {}}
        return {"ok": True}

    @operation(access="read")
    def get_ai_status(self) -> dict[str, object]:
        application = self._backend.application
        runtime_state = application.services.runtime_state
        return {
            "enabled": runtime_state.ai_enabled,
            "available": bool(getattr(getattr(application.services, "ai", None), "is_available", False)),
            "memory_enabled": runtime_state.ai_memory_enabled,
            "provider": AI_PROVIDERS[provider_type(application.settings.ai_setup.primary.provider if getattr(application.settings, "ai_setup", None) is not None else application.settings.ai_provider)],
            "active_personality": runtime_state.active_ai_personality,
            "available_personalities": list(runtime_state.available_personalities),
            "model": (application.settings.ai_setup.primary.model if getattr(application.settings, "ai_setup", None) is not None
                      else getattr(application.settings, provider_type(application.settings.ai_provider) + "_model")),
        }

    @operation(access="read")
    def get_personalities(self) -> dict[str, object]:
        runtime_state = self._backend.application.services.runtime_state
        current, saved = runtime_state.get_personality_settings_snapshot()
        return {
            "active_personality": current.active_personality,
            "active_personality_saved": current.active_personality == saved.active_personality,
            "profile_instructions": current.profile_instructions,
            "profile_instructions_saved": current.profile_instructions == saved.profile_instructions,
            "protected_shared_instructions": build_protected_shared_instructions(
                self._backend.application.settings.ai_response_language,
            ),
            "personalities": [
                {
                    "name": name,
                    "is_builtin": name in AI_PERSONALITY_PROMPTS,
                    "prompt": prompt,
                    "built_in_prompt": AI_PERSONALITY_PROMPTS.get(name, ""),
                    "prompt_saved": prompt == saved.overrides.get(name, AI_PERSONALITY_PROMPTS.get(name, "")),
                    "has_saved_override": name in saved.overrides,
                }
                for name, prompt in current.overrides.items()
            ],
        }

    @operation(access="write")
    def apply_profile_instructions(self, prompt: object) -> dict[str, object]:
        try:
            self._backend.application.services.runtime_state.apply_profile_instructions(prompt)
        except (TypeError, ValueError) as error:
            return error_result(error)
        self._log_profile_instructions_action("apply")
        return {"ok": True}

    @operation(access="write")
    def save_profile_instructions(self, prompt: object) -> dict[str, object]:
        try:
            self._backend.application.services.runtime_state.save_profile_instructions(prompt)
        except (OSError, RuntimeError):
            self._logger.exception("Could not save AI profile instructions")
            return {"ok": False, "error_code": "management.could_not_save_ai_profile_instructions", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        self._log_profile_instructions_action("save")
        return {"ok": True}

    @operation(access="write")
    def reset_profile_instructions(self) -> dict[str, object]:
        try:
            self._backend.application.services.runtime_state.reset_profile_instructions()
        except (OSError, RuntimeError):
            self._logger.exception("Could not reset AI profile instructions")
            return {"ok": False, "error_code": "management.could_not_reset_ai_profile_instructions", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        self._log_profile_instructions_action("reset")
        return {"ok": True}

    def _log_profile_instructions_action(self, action: str) -> None:
        self._logger.info(
            "AI profile instructions updated action=%s", action,
            extra={
                "event_kind": "settings.ai",
                "event_setting": "profile_instructions",
                "event_action": action,
            },
        )

    @staticmethod
    def _validate_toggle(enabled: object) -> bool:
        if type(enabled) is not bool:
            raise UserError("announcements.enabled_must_be_a_boolean")
        return enabled

    @operation(access="write")
    def set_ai_enabled(self, enabled: object) -> dict[str, object]:
        try:
            parsed_enabled = self._validate_toggle(enabled)
            self._backend.application.services.runtime_state.set_ai_enabled(
                parsed_enabled
            )
        except (OSError, RuntimeError):
            self._logger.exception("Could not save AI command enabled setting")
            return {"ok": False, "error_code": "management.could_not_save_ai_command_enabled", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        self._logger.info(
            "AI command enabled setting saved enabled=%s",
            parsed_enabled,
            extra={
                "event_kind": "settings.ai",
                "event_setting": "enabled",
                "event_action": "save",
            },
        )
        return {"ok": True}

    @operation(access="write")
    def apply_personality(self, personality: object, prompt: object) -> dict[str, object]:
        try:
            if not isinstance(personality, str):
                raise UserError("management.unknown_ai_personality")
            self._backend.application.services.runtime_state.apply_ai_personality(
                personality,
                prompt,
            )
        except (TypeError, ValueError) as error:
            return error_result(error)
        self._logger.info(
            "AI personality applied name=%s",
            personality,
            extra={
                "event_kind": "settings.personality",
                "event_setting": str(personality),
                "event_action": "apply",
            },
        )
        return {"ok": True}

    @operation(access="write")
    def create_personality(self, name: object, prompt: object) -> dict[str, object]:
        try:
            name = self._backend.application.services.runtime_state.create_ai_personality(name, prompt)
        except (OSError, RuntimeError):
            self._logger.exception("Could not create AI personality")
            return {"ok": False, "error_code": "management.could_not_create_ai_personality", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        return {"ok": True, "name": name}

    @operation(access="write")
    def rename_personality(self, personality: object, name: object) -> dict[str, object]:
        try:
            if not isinstance(personality, str):
                raise UserError("management.unknown_ai_personality")
            name = self._backend.application.services.runtime_state.rename_ai_personality(personality, name)
        except (OSError, RuntimeError):
            self._logger.exception("Could not rename AI personality")
            return {"ok": False, "error_code": "management.could_not_rename_ai_personality", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        return {"ok": True, "name": name}

    @operation(access="write")
    def delete_personality(self, personality: object) -> dict[str, object]:
        try:
            if not isinstance(personality, str):
                raise UserError("management.unknown_ai_personality")
            self._backend.application.services.runtime_state.delete_ai_personality(personality)
        except (OSError, RuntimeError):
            self._logger.exception("Could not delete AI personality")
            return {"ok": False, "error_code": "management.could_not_delete_ai_personality", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        return {"ok": True}

    @operation(access="write")
    def set_active_personality(self, personality: object) -> dict[str, object]:
        try:
            if not isinstance(personality, str):
                raise UserError("management.unknown_ai_personality")
            self._backend.application.services.runtime_state.save_active_ai_personality(personality)
        except (OSError, RuntimeError):
            self._logger.exception("Could not set active AI personality")
            return {"ok": False, "error_code": "management.could_not_set_active_ai_personality", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        return {"ok": True}

    @operation(access="write")
    def save_personality(self, personality: object, prompt: object) -> dict[str, object]:
        try:
            if not isinstance(personality, str):
                raise UserError("management.unknown_ai_personality")
            self._backend.application.services.runtime_state.save_ai_personality(
                personality,
                prompt,
            )
        except (OSError, RuntimeError):
            self._logger.exception("Could not save AI personality name=%s", personality)
            return {"ok": False, "error_code": "management.could_not_save_ai_personality", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        self._logger.info(
            "AI personality override saved name=%s",
            personality,
            extra={
                "event_kind": "settings.personality",
                "event_setting": str(personality),
                "event_action": "save",
            },
        )
        return {"ok": True}

    @operation(access="write")
    def reset_personality(self, personality: object) -> dict[str, object]:
        try:
            if not isinstance(personality, str):
                raise UserError("management.unknown_ai_personality")
            self._backend.application.services.runtime_state.reset_ai_personality(
                personality
            )
        except (OSError, RuntimeError):
            self._logger.exception("Could not reset AI personality name=%s", personality)
            return {"ok": False, "error_code": "management.could_not_reset_ai_personality", "error_params": {}}
        except (TypeError, ValueError) as error:
            return error_result(error)
        self._logger.info(
            "AI personality override reset name=%s",
            personality,
            extra={
                "event_kind": "settings.personality",
                "event_setting": str(personality),
                "event_action": "reset",
            },
        )
        return {"ok": True}

    @operation(access="read")
    def get_ai_language_settings(self) -> dict[str, object]:
        language = self._backend.application.settings.ai_response_language
        return {
            "ok": True,
            "settings": {
                **asdict(language), "allowed_languages": list(language.allowed_languages),
            },
            "languages": [{"code": code, "label": label} for code, label in RESPONSE_LANGUAGES.items()],
            "active_policy": build_response_language_instruction(language),
        }

    @operation(access="read")
    def get_ai_provider_settings(self, provider: object = None) -> dict[str, object]:
        if self._app_settings is None:
            return {"ok": False, "error_code": "management.desktop_settings_not_configured", "error_params": {}}
        application = self._backend.application
        setup = getattr(application.settings, "ai_setup", None)
        selected = (setup.primary.provider if setup else application.settings.ai_provider) if provider is None else validate_ai_provider(provider)
        kind = provider_type(selected)
        return {
            "ok": True,
            "settings": {
                "provider": AI_PROVIDERS[kind],
                "provider_id": selected,
                "selected_model": setup.primary.model if setup and provider is None else getattr(application.settings, kind + "_model", ""),
                "fallback_model": (setup.fallback.model if setup.fallback else "") if setup and provider is None else getattr(application.settings, kind + "_fallback_model", ""),
                "fallback_provider_id": setup.fallback.provider if setup and setup.fallback and provider is None else selected,
                "presets": ([preset.serialize() for preset in GEMINI_MODEL_PRESETS] if kind == "gemini" else [] if kind == "custom" else [
                    {"id": model, "label": model, "description": AI_PROVIDERS[kind] + " direct API; configure thinking/search in AI setup"}
                    for model in ((DEFAULT_OPENAI_MODEL, DEFAULT_OPENAI_FALLBACK_MODEL) if kind == "openai"
                                  else (DEFAULT_DEEPSEEK_MODEL, DEFAULT_DEEPSEEK_FALLBACK_MODEL))]),
                "credential": self._credential_manager.ai_key_status(selected) if self._credential_manager is not None else None,
                # Any added provider can answer (a key, or a custom address).
                "connected": any(self._connection_ready(item) for item in self._ai_connections()),
                "discovery_proves_generation_access": False,
            },
            "providers": [{"id": key, "label": label} for key, label in AI_PROVIDERS.items()],
        }

    @staticmethod
    def _connection_ready(item: dict) -> bool:
        return bool(item["base_url"]) if item["type"] == "custom" else bool(item["credential"] and item["credential"]["configured"])

    def _ai_connections(self) -> list[dict[str, object]]:
        """Saved connections plus a key-only first connection per type (older profiles, environment keys)."""
        credentials = self._credential_manager
        saved = {item.id: item for item in self._app_settings.snapshot().ai.connections}
        key_only = [kind for kind in ("gemini", "deepseek", "openai") if kind not in saved
                    and credentials is not None and credentials.ai_key_status(kind)["configured"]]
        items = []
        for connection_id in (*key_only, *saved):
            connection = saved.get(connection_id)
            kind = provider_type(connection_id)
            items.append({"id": connection_id, "type": kind, "label": connection.label if connection else "",
                          "credential": credentials.ai_key_status(connection_id) if credentials is not None else None,
                          "base_url": connection.base_url if connection else None,
                          "private_network": bool(connection and connection.private_network)})
        order = list(AI_PROVIDERS)
        return sorted(items, key=lambda item: order.index(item["type"]))

    @operation(access="read", passthrough_errors=True)
    def get_ai_setup(self) -> dict[str, object]:
        from app.config.ai_setup import effective_ai_setup
        from app.config.ai_capabilities import KNOWN_MODELS, model_capabilities
        from app.config.personalities import SHARED_AI_INSTRUCTIONS
        settings = self._backend.application.settings
        setup = effective_ai_setup(settings)
        providers = [{**item, "models": list(KNOWN_MODELS[item["type"]]),
                      "selected_model": getattr(settings, item["type"] + "_model", ""),
                      "fallback_model": getattr(settings, item["type"] + "_fallback_model", "")}
                     for item in self._ai_connections()]
        return {"ok": True, "settings": asdict(setup), "providers": providers,
                "private_networks_allowed": private_networks_allowed(settings.custom_ai_network),
                "max_providers": MAX_AI_CONNECTIONS,
                "capabilities": {provider: {model: model_capabilities(provider, model)
                                            for model in KNOWN_MODELS[provider]} for provider in AI_PROVIDERS},
                "default_shared_instructions": SHARED_AI_INSTRUCTIONS,
                "retained_restrictions": "Local request and full-output checks remain enabled: prompt/secret extraction, sexual or fetish content, abuse of minors or protected traits, self-harm, threats/harassment/private data, restricted real-world political/violent events and illegal-substance instructions may be blocked. Profile filters, language policy, transport limits and provider policies also apply. Editing the shared text does not disable these checks."}

    @operation(access="write", passthrough_errors=True, max_body=AI_SETUP_BODY, failure="webview_host.could_not_save_ai_setup_reload")
    async def _save_ai_setup(self, settings: object) -> dict[str, object]:
        try:
            updated = self._app_settings.update_ai_setup(settings)
        except ValueError as error:
            # Setup validators emit application-owned messages, never provider bodies.
            return error_result(error)
        application = self._backend.application
        application.settings.ai_setup = updated.ai.setup
        application.settings.ai_provider = updated.ai.setup.primary.provider
        self._logger.info("AI setup saved", extra={"event_kind": "settings.ai", "event_action": "save"})
        return {"ok": True}

    @operation(access="write", passthrough_errors=True, max_body=AI_SETUP_BODY, failure="webview_host.could_not_save_ai_setup_reload")
    async def _save_ai_shared_instructions(self, text: object) -> dict[str, object]:
        """Change only the shared instructions; a provider or model saved meanwhile stays."""
        from app.config.ai_setup import effective_ai_setup
        current = asdict(effective_ai_setup(self._backend.application.settings))
        result = await self._save_ai_setup({**current, "shared_instructions": text})
        return self.get_ai_setup() if result["ok"] else result

    @operation(access="admin", passthrough_errors=True)
    async def save_ai_connection(self, connection_id: object = None, provider: object = None, label: object = "",
                                 api_key: object = None, base_url: object = None,
                                 private_network: object = False) -> dict[str, object]:
        """Add a provider (``provider`` set) or edit one (``connection_id`` set). Keys must differ."""
        import secrets
        from app.app_settings import parse_ai_connection
        credentials = self._credential_manager
        if credentials is None:
            return {"ok": False, "error_code": "webview_host.credential_storage_not_configured", "error_params": {}}
        host_policy = self._backend.application.settings.custom_ai_network
        key_removed = False
        try:
            listed = {item["id"]: item for item in self._ai_connections()}
            if connection_id is None:
                kind = validate_ai_provider(provider)
                if kind != provider_type(kind):
                    raise UserError("ai_models.unknown_ai_provider")
                # The first connection of a type keeps the type's own id and credential name.
                connection_id = kind if kind not in listed else f"{kind}-{secrets.token_hex(3)}"
                existing = None
            else:
                existing = listed.get(validate_ai_provider(connection_id))
                if existing is None:
                    raise UserError("ai_connections.unknown")
            kind = provider_type(connection_id)
            connection = parse_ai_connection({"id": connection_id, "label": label, "base_url": base_url,
                                              "private_network": private_network})
            if kind == "custom":
                if connection.private_network and not private_networks_allowed(host_policy):
                    raise UserError("ai_connections.private_networks_disabled")
                validate_custom_url_for_host(connection.base_url, effective_policy(host_policy, connection.private_network))
            entered = api_key.strip() if isinstance(api_key, str) else ""
            if not entered and existing is None and kind != "custom":
                raise UserError("ai_connections.key_required")
            name = credentials.ai_key_name(connection_id)
            if entered:
                if not credentials.ai_key_status(connection_id)["managed"]:
                    raise UserError("server_credentials.credential_externally_managed_rotate_remove_environment")
                if any(other != connection_id and credentials.effective_value(credentials.ai_key_name(other)) == entered
                       for other in listed):
                    raise UserError("ai_connections.duplicate_key")
                previous_key = credentials.effective_value(name)
                credentials.replace(name, entered)
                try:
                    self._app_settings.save_ai_connection(connection)
                except BaseException:
                    # The new key must never be published with the old address (or the reverse).
                    if previous_key:
                        credentials.replace(name, previous_key)
                    else:
                        credentials.remove(name)
                    raise
            else:
                if existing is None or (kind == "custom" and existing["base_url"]
                        and custom_base_url_origin(existing["base_url"]) != custom_base_url_origin(connection.base_url)):
                    # A new connection never inherits a leftover key; a new custom origin drops the old one.
                    key_removed = credentials.remove(name) and existing is not None
                self._app_settings.save_ai_connection(connection)
        except ValueError as error:
            return error_result(error)
        finally:
            self._apply_ai_connections()
        self._logger.info("AI provider saved", extra={"event_kind": "settings.ai", "event_action": "save"})
        return {"ok": True, "id": connection_id, "key_removed": key_removed}

    @operation(access="admin", passthrough_errors=True)
    async def remove_ai_connection(self, connection_id: object) -> dict[str, object]:
        credentials = self._credential_manager
        if credentials is None:
            return {"ok": False, "error_code": "webview_host.credential_storage_not_configured", "error_params": {}}
        try:
            connection_id = validate_ai_provider(connection_id)
            if connection_id not in {item["id"] for item in self._ai_connections()}:
                raise UserError("ai_connections.unknown")
            if not credentials.ai_key_status(connection_id)["managed"]:
                raise UserError("server_credentials.credential_externally_managed_rotate_remove_environment")
            credentials.remove(credentials.ai_key_name(connection_id))
            self._app_settings.remove_ai_connection(connection_id)
        except ValueError as error:
            return error_result(error)
        finally:
            self._apply_ai_connections()
        self._logger.info("AI provider removed", extra={"event_kind": "settings.ai", "event_action": "remove"})
        return {"ok": True}

    def _apply_ai_connections(self) -> None:
        """Publish saved connections and their keys to the running settings."""
        from pydantic import SecretStr
        from app.config.profile_settings import load_ai_connection_keys
        settings = self._backend.application.settings
        credentials = self._credential_manager
        settings.ai_connections = self._app_settings.snapshot().ai.connections
        for kind in AI_PROVIDERS:
            value = credentials.effective_value(credentials.ai_key_name(kind))
            setattr(settings, kind + "_api_key", SecretStr(value) if value else None)
        load_ai_connection_keys(settings, credentials)

    def _command_set_names(self) -> dict[str, str]:
        """Saved and connected channels by channel user ID, for the command set picker."""
        settings = self._backend.application.settings
        names = {preset.channel_user_id: preset.display_name for preset in self._app_settings.snapshot().twitch.presets}
        if settings.twitch_channel_user_id and settings.twitch_channel:
            names.setdefault(settings.twitch_channel_user_id, settings.twitch_channel)
        return names

    @operation(access="read", passthrough_errors=True)
    def get_command_sets(self) -> dict[str, object]:
        config = self._backend.application.channel_config
        names = self._command_set_names()
        keys = dict.fromkeys([*channel_set_keys(config.root), *names, config.key, config.connected])
        return {"ok": True, "active": config.key, "connected": config.connected, "sets": [
            {"key": key, "name": names.get(key, ""), "saved": (config.root / key).is_dir()} for key in keys]}

    def _command_set_key(self, key: object) -> str:
        if not isinstance(key, str) or channel_key(key) != key:
            raise UserError("management.unknown_command_set")
        return key

    @operation(access="write", passthrough_errors=True)
    def select_command_set(self, key: object) -> dict[str, object]:
        try:
            self._backend.application.load_command_set(self._command_set_key(key))
        except OSError:
            return {"ok": False, "error_code": "management.could_not_load_command_set", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        return self.get_command_sets()

    @operation(access="write", passthrough_errors=True)
    def copy_command_set(self, target: object, confirmed: object, source: str) -> dict[str, object]:
        """Replace another channel's set with the loaded one; the replaced set is backed up.

        ``source`` is the set the user confirmed; a switch since then refuses the copy.
        """
        config = self._backend.application.channel_config
        try:
            target = self._command_set_key(target)
            if target == config.key:
                raise UserError("management.unknown_command_set")
            if confirmed is not True:
                raise UserError("management.confirm_command_set_copy")
            with config.lock:
                if source != config.key:
                    raise UserError("management.command_set_changed_review_copy")
                def copy_set():
                    return copy_channel_set(config.root.parent, config.key, target)
                # Blocked users travel with the set; rules for all channels need no copy.
                # The new rules are validated first and the set comes back if they cannot be saved.
                if verified_user_id(config.key) and verified_user_id(target):
                    self._backend.application.services.command_restrictions.copy_channel(
                        config.key, target, publish=copy_set)
                else:
                    copy_set()
        except OSError:
            return {"ok": False, "error_code": "management.could_not_copy_command_set", "error_params": {}}
        except ValueError as error:
            return error_result(error)
        return self.get_command_sets()

    @operation(access="read", passthrough_errors=True)
    def get_auto_replies(self) -> dict[str, object]:
        app = self._backend.application
        with app.channel_config.lock:
            key = app.channel_config.key
            settings = app.dispatcher.auto_replies.settings.model_dump()
        return {"ok": True, "command_set": key, "name": self._command_set_names().get(key, ""), "settings": settings}

    @operation(access="write", passthrough_errors=True)
    def save_auto_replies(self, settings: object) -> dict[str, object]:
        app = self._backend.application
        controller = app.dispatcher.auto_replies
        try:
            with app.channel_config.lock:
                parsed = parse(AutoReplySettings, settings)
                save_auto_replies(app.channel_config, parsed, controller.settings)
                controller.configure(parsed)
        except OSError:
            return error_result("management.could_not_save_auto_replies")
        except ValueError as error:
            return error_result(error)
        return self.get_auto_replies()

    @operation(access="read", passthrough_errors=True)
    def get_reply_interval(self) -> dict[str, object]:
        return {"ok": True, "seconds": self._backend.application.limits.reply_interval_seconds}

    @operation(access="write", passthrough_errors=True)
    def set_reply_interval(self, seconds: object) -> dict[str, object]:
        """Save to the loaded channel set, then apply to the limiter that spaces every bot message."""
        limits = self._save_limits(seconds, _UNCHANGED, "management.could_not_save_reply_interval")
        return limits if isinstance(limits, dict) else {"ok": True, "seconds": limits.reply_interval_seconds}

    @operation(access="read", passthrough_errors=True)
    def get_cooldown_priority(self) -> dict[str, object]:
        app = self._backend.application
        try:
            viewers = app.services.priority_viewers.by_name(app.channel_config.key)
        except UserError as error:
            return error_result(error)
        return {"ok": True, "roles": asdict(app.limits.cooldown_priority), "viewers": list(viewers)}

    @operation(access="write", passthrough_errors=True)
    async def set_priority_viewers(self, viewers: ViewerNames, expected_viewers: ViewerNames) -> dict[str, object]:
        app = self._backend.application
        channel = verified_user_id(app.channel_config.key)
        if channel is None:
            return error_result("management.configure_verified_numeric_twitch_channel_id")
        store = app.services.priority_viewers
        try:
            current = store.by_name(channel)
            if list(current) != expected_viewers:
                raise UserError("priority_viewers.changed")
            names = list(dict.fromkeys(viewers))
            added = [name for name in names if name not in current]
            if added:
                resolved = await app.services.twitch.resolve_user_ids(added)
                if channel != app.channel_config.key:
                    raise UserError("management.command_set_changed")
                if current != store.by_name(channel):
                    raise UserError("priority_viewers.changed")
                for name in added:
                    if name not in resolved:
                        raise UserError("priority_viewers.unverified", username=name)
                    current[name] = resolved[name]
            # An account added under its new login replaces its old display label.
            accounts = {current[name]: name for name in names}
            store.save(channel, accounts)
        except OSError:
            return error_result("priority_viewers.storage")
        except ValueError as error:
            return error_result(error)
        return {"ok": True, "viewers": list(accounts.values())}

    @operation(access="write", passthrough_errors=True)
    def set_cooldown_priority(self, roles: object) -> dict[str, object]:
        """Save to the loaded channel set, then apply to the dispatcher's live settings."""
        limits = self._save_limits(_UNCHANGED, roles, "management.could_not_save_cooldown_priority")
        return limits if isinstance(limits, dict) else {"ok": True, "roles": asdict(limits.cooldown_priority)}

    def _save_limits(self, seconds: object, roles: object, failure: str) -> ChannelLimits | dict[str, object]:
        application = self._backend.application
        config = application.channel_config
        try:
            with config.lock:
                loaded = application.limits
                limits = parse_limits(loaded.reply_interval_seconds if seconds is _UNCHANGED else seconds,
                                      asdict(loaded.cooldown_priority) if roles is _UNCHANGED else roles)
                save_limits(config, limits, loaded)
                application.apply_limits(limits)
        except OSError:
            return {"ok": False, "error_code": failure, "error_params": {}}
        except ValueError as error:
            return error_result(error)
        return limits

    @operation(access="read", passthrough_errors=True)
    def get_setup_guide(self) -> dict[str, object]:
        ai = self._app_settings.snapshot().ai
        return {"ok": True, "dismissed": ai.setup_guide_dismissed, "ai_skipped": ai.setup_guide_ai_skipped}

    @operation(access="write", passthrough_errors=True)
    def save_setup_guide(self, dismissed: object, ai_skipped: object) -> dict[str, object]:
        try:
            self._app_settings.update_setup_guide(dismissed, ai_skipped)
        except OSError:
            return {"ok": False, "error_code": "management.could_not_save_setup_guidance_check", "error_params": {}}
        except ValueError:
            return {"ok": False, "error_code": "app_settings.setup_guide_preferences_must_be_boolean", "error_params": {}}
        return self.get_setup_guide()
