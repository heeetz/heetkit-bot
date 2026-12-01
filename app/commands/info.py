"""Informational commands."""

from app.commands.registry import CommandRegistry
from app.config.commands import (
    HELP_COOLDOWN_SECONDS,
    STREAM_INFO_COOLDOWN_SECONDS,
    UPTIME_COOLDOWN_SECONDS,
    WEATHER_COOLDOWN_SECONDS,
)
from app.utils.cooldown import CooldownPolicy
from app.utils.logging import operator_event
from app.utils.text import format_duration
from app.services.weather import WeatherLocationError, WeatherServiceError, format_weather_response
from app.twitch.sending import ChatSessionClosedError


HELP_MESSAGE_BYTES = 450


def command_help_page(entries: tuple[str, ...], invocation: str, arguments: str) -> str:
    """Return one bounded page so ordinary output limiting still applies."""
    page_text = arguments.strip() or "1"
    if not page_text.isascii() or not page_text.isdecimal() or len(page_text) > 9:
        return f"Usage: {invocation} [page]"
    page = int(page_text)
    if not entries:
        return "No public commands are enabled."
    # Every page contains at least one entry; this reserves enough space for
    # the largest possible page numbers before packing UTF-8 command names.
    digits = "9" * len(str(len(entries)))
    overhead = len(f"Commands ({digits}/{digits}):  | Next: {invocation} {digits}".encode("utf-8"))
    pages: list[str] = []
    current = ""
    for entry in entries:
        candidate = f"{current} {entry}" if current else entry
        if current and len(candidate.encode("utf-8")) + overhead > HELP_MESSAGE_BYTES:
            pages.append(current)
            current = entry
        else:
            current = candidate
    pages.append(current)
    if not 1 <= page <= len(pages):
        return f"Choose a page from 1 to {len(pages)}: {invocation} [page]"
    response = f"Commands ({page}/{len(pages)}): {pages[page - 1]}"
    if page < len(pages):
        response += f" | Next: {invocation} {page + 1}"
    return response


def register_weather_commands(registry: CommandRegistry) -> None:
    @registry.command(
        "weather",
        description="Show current weather for a city.",
        default_send_as="mention",
        help_text="!weather <city>",
        cooldown=CooldownPolicy(global_seconds=WEATHER_COOLDOWN_SECONDS),
    )
    async def weather(context, arguments: str) -> None:
        if not arguments:
            context.skip("weather_empty_query")
            return
        try:
            report = await context.services.weather.get_current_weather(arguments)
        except WeatherLocationError as error:
            reason = error.reason if error.reason in {"empty_query", "invalid_query", "qualifier_mismatch"} else "invalid_query"
            context.skip(f"weather_{reason}")
            return
        except WeatherServiceError as error:
            reasons = {"timeout", "rate_limited", "invalid_response", "provider_failure"}
            reason = error.reason if error.reason in reasons else "provider_failure"
            context.fail(f"weather_{reason}")
            return
        if report is None:
            context.skip("city_not_found")
            return
        forecast = format_weather_response(report, arguments)
        match = context.services.filter_manager.evaluate_message(forecast)
        if not match.allowed:
            reason = "weather_output_filter_timeout" if match.timed_out else "weather_output_blocked"
            context.skip(reason, stage="output_filter")
            operator_event(context.logger, "command.outcome", "filters", reason=reason)
            return
        try:
            await context.reply(forecast, legacy_mention=True, separator=", ")
        except ChatSessionClosedError:
            context.skip("weather_send_session_closed")
        except Exception:
            context.fail("weather_send_failed")


def register_info_commands(registry: CommandRegistry) -> None:
    @registry.command(
        "help",
        aliases=("commands",),
        description="List public command help.",
        help_text="!help [page]",
        cooldown=CooldownPolicy(global_seconds=HELP_COOLDOWN_SECONDS),
    )
    async def help_command(context, arguments: str) -> None:
        prefix = getattr(getattr(context.services, "settings", None), "command_prefix", "!")
        entries = registry.help_entries(
            getattr(context.services, "runtime_state", None),
            getattr(context.services, "custom_commands", None),
            prefix,
        )
        await context.reply(command_help_page(entries, context.invocation("help"), arguments))

    async def stream_info(context, command: str, arguments: str):
        if arguments.strip():
            await context.reply(f"Usage: {context.invocation(command)}")
            return None
        twitch = getattr(context.services, "twitch", None)
        info = await twitch.get_stream_info() if twitch is not None else None
        if info is None:
            context.fail("stream_info_unavailable")
        return info

    @registry.command(
        "title",
        description="Show the stream title.",
        help_text="!title",
        cooldown=CooldownPolicy(global_seconds=STREAM_INFO_COOLDOWN_SECONDS),
        argument_validator=lambda arguments: not arguments,
    )
    async def title(context, arguments: str) -> None:
        if info := await stream_info(context, "title", arguments):
            await context.reply(f"Title: {info.title}" if info.title else "No stream title is set.")

    @registry.command(
        "game",
        description="Show the stream category.",
        help_text="!game",
        cooldown=CooldownPolicy(global_seconds=STREAM_INFO_COOLDOWN_SECONDS),
        argument_validator=lambda arguments: not arguments,
    )
    async def game(context, arguments: str) -> None:
        if info := await stream_info(context, "game", arguments):
            await context.reply(f"Category: {info.game}" if info.game else "No stream category is set.")

    @registry.command(
        "uptime",
        description="Show how long the stream has been live.",
        help_text="!uptime",
        cooldown=CooldownPolicy(global_seconds=UPTIME_COOLDOWN_SECONDS),
        argument_validator=lambda arguments: not arguments,
    )
    async def uptime(context, arguments: str) -> None:
        if info := await stream_info(context, "uptime", arguments):
            seconds = info.uptime_seconds()
            await context.reply("The stream is offline." if seconds is None else f"Live for {format_duration(seconds)}")
