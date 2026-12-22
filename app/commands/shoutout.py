"""``!so`` and the automatic shoutout for an incoming raid."""

import logging
import re
from time import monotonic

from app.command_settings import COMMAND_TEMPLATES
from app.commands.registry import CommandRegistry
from app.twitch.permissions import Permission
from app.twitch.sending import ChatSessionClosedError
from app.utils.cooldown import CooldownPolicy
from app.utils.logging import event_metadata, send_outcome
from app.utils.text import render_chat_template

# Raid message repeats go out as a quick burst.
RAID_MESSAGE_INTERVAL_MS = 200
# One raid is handled once even if EventSub delivers it again.
RAID_REPEAT_WINDOW_SECONDS = 600
_LOGIN = re.compile(r"[a-z0-9_]{1,25}")


def register_shoutout_commands(registry: CommandRegistry) -> None:
    @registry.command(
        "so",
        description="Shout out another channel.",
        help_text="!so <channel>",
        required_permission=Permission.MODERATOR,
        cooldown=CooldownPolicy(global_seconds=5),
    )
    async def shoutout(context, arguments: str) -> None:
        login = arguments.strip().lstrip("@").lower()
        if not _LOGIN.fullmatch(login):
            await context.reply(f"Usage: {context.invocation('so')} <channel>")
            return
        twitch = context.services.twitch
        target = await twitch.get_shoutout_target(login) if twitch is not None else None
        if target is None:
            context.skip("so_unknown_channel")
            return
        await twitch.send_shoutout(target.user_id)
        template = context.services.runtime_state.get_command_settings("so").chat_template or COMMAND_TEMPLATES["so"]
        await context.reply(render_chat_template(template, {
            **target.values(), "user": target.display_name, "sender": context.message.author.username}))


async def raid_shoutout(services, raider_id: str, raider_login: str, raider_name: str, viewers: int,
                        *, logger: logging.Logger, clock=monotonic, channel_id: str = "") -> str:
    """Shout out an incoming raid when the !so raid settings ask for it; returns an outcome code."""
    twitch, state = services.twitch, services.runtime_state
    settings = state.get_command_settings("so") if state is not None and "so" in state.runtime_toggleable_commands else None
    raid = settings.raid if settings is not None and not settings.removed else None
    if raid is None or not raid.enabled:
        outcome = "disabled"
    elif viewers < raid.min_viewers:
        outcome = "below_minimum"
    else:
        now = clock()
        recent = twitch.recent_raids
        for key in [key for key, seen in recent.items() if now - seen >= RAID_REPEAT_WINDOW_SECONDS]:
            del recent[key]
        # A raid into another channel of this bot is not a repeat.
        key = (channel_id, raider_id)
        outcome = "repeat" if key in recent else "shoutout"
        recent.setdefault(key, now)
    logger.info("Incoming raid viewers=%d outcome=%s", viewers, outcome,
                extra=event_metadata("twitch.raid", outcome=outcome, viewers=viewers))
    if outcome != "shoutout":
        return outcome
    try:
        sender = twitch.chat_sender()
    except ChatSessionClosedError:
        return "not_connected"
    await twitch.send_shoutout(raider_id)
    game = await twitch.get_channel_game(raider_id)
    text = render_chat_template(raid.message, {"raider": raider_name or raider_login, "viewers": str(viewers),
                                               "game": game, "link": f"https://twitch.tv/{raider_login}"})
    results = await sender.reply_sequence([text] * raid.repeat, RAID_MESSAGE_INTERVAL_MS)
    # Twitch can refuse a message without an exception (dropped: sent=False).
    return "sent" if all(result is not None and not isinstance(result, BaseException) and send_outcome(result) != "failed_send"
                         for result in results) else "send_failed"
