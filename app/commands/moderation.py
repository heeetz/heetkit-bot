"""``!del N``: a moderator deletes the bot's own last chat messages."""

from app.commands.registry import CommandRegistry
from app.twitch.message_correlation import RECENT_SENT_LIMIT
from app.twitch.permissions import Permission
from app.utils.cooldown import CooldownPolicy

_FAILURES = {
    "broadcaster_account": "Twitch does not let the bot delete messages when it runs on the streamer's account.",
    "permission_denied": "The bot must be a moderator to delete its messages.",
    "authorization_required": "Renew the bot's Twitch authorization to delete its messages.",
    "failed": "Twitch did not delete the message. Try again later.",
}


def register_moderation_commands(registry: CommandRegistry) -> None:
    @registry.command(
        "del",
        description="Delete the bot's last messages from chat.",
        help_text=f"!del [1-{RECENT_SENT_LIMIT}]",
        required_permission=Permission.MODERATOR,
        minimum_permission=Permission.MODERATOR,
        supports_send_as=False,
        cooldown=CooldownPolicy(global_seconds=3),
    )
    async def delete_messages(context, arguments: str) -> None:
        value = arguments.strip() or "1"
        if not value.isdecimal() or not 1 <= int(value) <= RECENT_SENT_LIMIT:
            await context.reply(f"Usage: {context.invocation('del')} [1-{RECENT_SENT_LIMIT}]")
            return
        twitch = context.services.twitch
        deleted, outcome = await twitch.delete_recent_messages(int(value)) if twitch is not None else (0, "not_connected")
        if outcome in _FAILURES:
            await context.reply(_FAILURES[outcome])
        elif deleted:
            context.complete()
        else:
            context.skip(outcome)
