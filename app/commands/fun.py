"""Lightweight fun commands."""

from app.config.commands import PING_COOLDOWN_SECONDS
from app.commands.registry import CommandRegistry
from app.utils.cooldown import CooldownPolicy
from app.twitch.permissions import Permission


def register_fun_commands(registry: CommandRegistry) -> None:
    @registry.command(
        "ping",
        description="Check that HeetKit responds.",
        help_text="!ping",
        cooldown=CooldownPolicy(global_seconds=PING_COOLDOWN_SECONDS),
        required_permission=Permission.MODERATOR,
    )
    async def ping(context, arguments: str) -> None:
        await context.reply("pong")
