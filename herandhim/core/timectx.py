"""
Two clocks, and which one is talking.

The companion lives somewhere. You live somewhere else. Almost every
human-sounding detail depends on keeping those apart: she should say "it's
nearly midnight here" using *her* timezone, while quiet hours and "you've
been quiet all day" are measured against *yours*.

Both are contextvars because a single process serves the web chat, the
Telegram bot, and the scheduler concurrently, and each turn may carry a
different browser-supplied timezone. The vars are async-safe — a Task
inherits its parent's binding and changes don't bleed into siblings.

Unset falls back to the daemon's system clock.
"""

from __future__ import annotations

import contextvars

# IANA timezone name (e.g. "Asia/Shanghai") for the current request's user.
# Set by the chat handler from the browser-supplied "clientTimezone" field.
# When unset, time formatting falls back to the daemon's system clock.
_current_timezone: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "herandhim_current_timezone", default=None,
)

# Bot's own location timezone — represents where the AI persona "lives".
# Defaults to Asia/Shanghai because the bundled personas are Chinese-speaking.
# Override per-user via persona's `bot_timezone` config or env BOT_TIMEZONE.
_BOT_TZ_FALLBACK = "Asia/Shanghai"



# Country → default IANA timezone when no specific city or browser tz is set.
COUNTRY_DEFAULT_TZ: dict[str, str] = {
    "CN": "Asia/Shanghai",
    "TW": "Asia/Taipei",
    "HK": "Asia/Hong_Kong",
    "MO": "Asia/Macau",
    "JP": "Asia/Tokyo",
    "KR": "Asia/Seoul",
    "SG": "Asia/Singapore",
    "MY": "Asia/Kuala_Lumpur",
    "TH": "Asia/Bangkok",
    "VN": "Asia/Ho_Chi_Minh",
    "ID": "Asia/Jakarta",
    "PH": "Asia/Manila",
    "IN": "Asia/Kolkata",
    "PK": "Asia/Karachi",
    "BD": "Asia/Dhaka",
    "US": "America/New_York",
    "CA": "America/Toronto",
    "GB": "Europe/London",
    "IE": "Europe/Dublin",
    "AU": "Australia/Sydney",
    "NZ": "Pacific/Auckland",
    "DE": "Europe/Berlin",
    "FR": "Europe/Paris",
    "ES": "Europe/Madrid",
    "IT": "Europe/Rome",
    "NL": "Europe/Amsterdam",
    "SE": "Europe/Stockholm",
    "CH": "Europe/Zurich",
    "PL": "Europe/Warsaw",
    "PT": "Europe/Lisbon",
    "AE": "Asia/Dubai",
    "SA": "Asia/Riyadh",
    "IL": "Asia/Jerusalem",
    "TR": "Europe/Istanbul",
    "BR": "America/Sao_Paulo",
    "MX": "America/Mexico_City",
    "AR": "America/Argentina/Buenos_Aires",
    "ZA": "Africa/Johannesburg",
    "NG": "Africa/Lagos",
}


# ── Per-request timezone ────────────────────────────────────────────────────

def set_current_timezone(tz_name: str | None) -> contextvars.Token:
    """Bind an IANA tz name (e.g. ``"Asia/Shanghai"``) to the current context."""
    return _current_timezone.set(tz_name)



def user_timezone() -> str | None:
    """Resolved IANA timezone for the HUMAN user.

    Order:
      1. The per-turn contextvar (set by the web chat from the browser)
      2. The saved ``user.timezone`` config (persisted so LINE/Telegram + proactive work too)
      3. ``companion.userTimezone`` if saved
      4. ``user.userCountry`` / ``companion.userCountry`` country default (e.g. TH -> Asia/Bangkok)
      5. Primary chat language fallback: ``th`` -> ``"Asia/Bangkok"``
      6. ``None`` if none of the above apply
    """
    tz = _current_timezone.get()
    if tz:
        return tz
    try:
        from .. import config as _cfg
        tz = (_cfg.get_str("user", "timezone", default="") or "").strip()
        if tz:
            return tz
        tz = (_cfg.get_str("companion", "userTimezone", default="") or "").strip()
        if tz:
            return tz
        country = (
            _cfg.get_str("user", "userCountry", default="")
            or _cfg.get_str("companion", "userCountry", default="")
            or ""
        ).strip().upper()
        if country in COUNTRY_DEFAULT_TZ:
            return COUNTRY_DEFAULT_TZ[country]
    except Exception:
        pass
    try:
        from . import lang as _lang
        if _lang.is_thai():
            return "Asia/Bangkok"
    except Exception:
        pass
    return None


def now_in_user_tz():
    """Return ``datetime.now()`` localized to the user's timezone.

    Falls back to the bot's own timezone if the user's isn't known (so the
    server's UTC clock never leaks into the agent's "now").
    """
    from datetime import datetime
    tz_name = user_timezone()
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            return datetime.now(ZoneInfo(tz_name))
        except Exception:
            pass
    return now_in_bot_tz()


def bot_timezone() -> str:
    """The AI persona's home/active clock timezone.

    When ``companion.syncClockWithUser`` is enabled (default ``True``) and
    ``user_timezone()`` is known, the companion's clock mirrors the user's
    timezone while keeping their country/culture intact.

    Otherwise resolves in order:
      1. The current tenant's ``persona.timezone`` config (herandhim.json)
      2. The ``BOT_TIMEZONE`` env var
      3. ``companion.companionCountry`` default timezone (if configured)
      4. ``Asia/Shanghai`` (default fallback)
    """
    import os

    from .. import config as _cfg
    try:
        if _cfg.sync_clock_with_user():
            utz = user_timezone()
            if utz:
                return utz
    except Exception:
        pass

    try:
        tz = (_cfg.get_str("persona", "timezone", default="") or "").strip()
    except Exception:
        tz = ""
    if tz:
        return tz
    env_tz = (os.environ.get("BOT_TIMEZONE") or "").strip()
    if env_tz:
        return env_tz
    try:
        comp_country = (_cfg.get_str("companion", "companionCountry", default="") or "").strip().upper()
        if comp_country in COUNTRY_DEFAULT_TZ:
            return COUNTRY_DEFAULT_TZ[comp_country]
    except Exception:
        pass
    return _BOT_TZ_FALLBACK


def now_in_bot_tz():
    """Return ``datetime.now()`` localized to the AI persona's active timezone.

    Always returns a tz-aware datetime — never the container's UTC clock.
    """
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(bot_timezone()))
    except Exception:
        return datetime.now()


def resolve_user_and_bot_now(now=None):
    """Return ``(user_now, bot_now)`` from *now* or current clocks.

    - When *now* is ``None``: returns ``(now_in_user_tz(), now_in_bot_tz())``.
    - When *now* is timezone-aware: converts *now* to both user and bot timezones.
    - When *now* is naive (common in legacy unit tests): returns ``(now, now)``.
    """
    if now is None:
        return now_in_user_tz(), now_in_bot_tz()
    if now.tzinfo is None:
        return now, now
    from zoneinfo import ZoneInfo

    b_tz = bot_timezone()
    u_tz = user_timezone() or b_tz
    try:
        user_now = now.astimezone(ZoneInfo(u_tz))
    except Exception:
        user_now = now
    try:
        bot_now = now.astimezone(ZoneInfo(b_tz))
    except Exception:
        bot_now = now
    return user_now, bot_now


