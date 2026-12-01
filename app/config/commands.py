"""Application-owned command starters and operational timing.

Effective cooldowns and fun responses are overlaid by their profile stores.
"""

# Built-ins added after 1.7.1. A custom command that already owns one of these names
# keeps it; the built-in starts removed and can be restored under another name.
YIELDING_BUILTINS = frozenset({"title", "game"})


BURST_HARD_MAX_COUNT = 20
BURST_DEFAULT_MAX_COUNT = 10
PING_COOLDOWN_SECONDS = 10.0
HELP_COOLDOWN_SECONDS = 10.0
UPTIME_COOLDOWN_SECONDS = 15.0
FATE_COOLDOWN_SECONDS = 15.0
STREAM_INFO_COOLDOWN_SECONDS = 15.0
WEATHER_COOLDOWN_SECONDS = 15.0
FOLLOWAGE_COOLDOWN_SECONDS = 10.0
SEEN_COOLDOWN_SECONDS = 15.0
ASK_COOLDOWN_SECONDS = 25.0
