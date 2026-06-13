"""
Username OSINT Adapter
======================
Checks whether a username exists on platforms by making HTTP GET requests
to public profile URLs.

Detection logic:
  - 200 response  → profile likely exists  (FOUND)
  - 404 response  → profile not found      (NOT_FOUND)
  - redirect to login/home page → NOT_FOUND
  - timeout / connection error → UNKNOWN

Platforms excluded intentionally (require JavaScript or block server IPs):
  Instagram, Facebook, Twitter/X, TikTok, Pinterest, Tumblr, Spotify, Patreon
  → shown as MANUAL_CHECK with direct profile links.

German-market platforms added: kununu, VK, computerbase.de, gutefrage.net.
Results are cached in Redis (TTL 24h) to avoid redundant scans.
"""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TypedDict

import requests

logger = logging.getLogger(__name__)

# ── Platforms that work with plain HTTP GET ───────────────────────────────────
PLATFORMS: list[dict] = [
    # ── Business / Professional ───────────────────────────────────────────────
    {
        "name": "LinkedIn",
        "url": "https://www.linkedin.com/in/{username}",
        "category": "Business",
        "not_found_strings": ["authwall", "login", "signup", "join"],
    },
    {
        "name": "XING",
        "url": "https://www.xing.com/profile/{username}",
        "category": "Business",
        "not_found_strings": ["404", "not-found", "Seite nicht gefunden"],
    },
    {
        "name": "kununu",
        "url": "https://www.kununu.com/de/{username}",
        "category": "Business",
        "not_found_strings": ["404", "not found", "Seite nicht gefunden"],
    },
    # ── Tech ─────────────────────────────────────────────────────────────────
    {
        "name": "GitHub",
        "url": "https://github.com/{username}",
        "category": "Tech",
        "not_found_strings": ["Not Found"],
    },
    {
        "name": "GitLab",
        "url": "https://gitlab.com/{username}",
        "category": "Tech",
        "not_found_strings": ["Page Not Found", "not-found"],
    },
    {
        "name": "Bitbucket",
        "url": "https://bitbucket.org/{username}",
        "category": "Tech",
        "not_found_strings": ["Page not found", "not-found"],
    },
    {
        "name": "StackOverflow",
        "url": "https://stackoverflow.com/users/{username}",
        "category": "Tech",
        "not_found_strings": ["Page Not Found"],
    },
    {
        "name": "HackerNews",
        "url": "https://news.ycombinator.com/user?id={username}",
        "category": "Tech",
        "not_found_strings": ["No such user"],
    },
    {
        "name": "Dev.to",
        "url": "https://dev.to/{username}",
        "category": "Tech",
        "not_found_strings": ["page not found", "404"],
    },
    {
        "name": "Medium",
        "url": "https://medium.com/@{username}",
        "category": "Tech",
        "not_found_strings": ["404", "page not found"],
    },
    {
        "name": "computerbase.de",
        "url": "https://www.computerbase.de/profil/{username}",
        "category": "Tech",
        "not_found_strings": ["Seite nicht gefunden", "404", "not found"],
    },
    # ── Social (server-accessible) ────────────────────────────────────────────
    {
        "name": "Reddit",
        "url": "https://www.reddit.com/user/{username}",
        "category": "Social",
        "not_found_strings": ["page not found", "Sorry, nobody on Reddit goes by that name"],
    },
    {
        "name": "VK",
        "url": "https://vk.com/{username}",
        "category": "Social",
        "not_found_strings": ["This page does not exist", "страница не существует", "404"],
    },
    {
        "name": "gutefrage.net",
        "url": "https://www.gutefrage.net/nutzer/{username}",
        "category": "Social",
        "not_found_strings": ["404", "nicht gefunden", "Seite nicht gefunden"],
    },
    # ── Creative ──────────────────────────────────────────────────────────────
    {
        "name": "Behance",
        "url": "https://www.behance.net/{username}",
        "category": "Creative",
        "not_found_strings": ["404", "page not found"],
    },
    {
        "name": "Dribbble",
        "url": "https://dribbble.com/{username}",
        "category": "Creative",
        "not_found_strings": ["404", "Whoops"],
    },
    {
        "name": "SoundCloud",
        "url": "https://soundcloud.com/{username}",
        "category": "Creative",
        "not_found_strings": ["404", "not found"],
    },
    {
        "name": "Vimeo",
        "url": "https://vimeo.com/{username}",
        "category": "Creative",
        "not_found_strings": ["404", "not found"],
    },
    # ── Other (reliable) ──────────────────────────────────────────────────────
    {
        "name": "Telegram",
        "url": "https://t.me/{username}",
        "category": "Messaging",
        "not_found_strings": ["If you have Telegram, you can contact"],
        "found_strings": ["View in Telegram", "t.me/{username}"],
    },
    {
        "name": "Keybase",
        "url": "https://keybase.io/{username}",
        "category": "Messaging",
        "not_found_strings": ["isn't a Keybase user", "404"],
    },
    {
        "name": "YouTube",
        "url": "https://www.youtube.com/@{username}",
        "category": "Social",
        "not_found_strings": ["This page isn't available", "404"],
    },
    {
        "name": "Twitch",
        "url": "https://www.twitch.tv/{username}",
        "category": "Other",
        "not_found_strings": ["Sorry. Unless you've got a time machine"],
    },
    {
        "name": "Steam",
        "url": "https://steamcommunity.com/id/{username}",
        "category": "Other",
        "not_found_strings": ["The specified profile could not be found"],
    },
    {
        "name": "Gravatar",
        "url": "https://en.gravatar.com/{username}",
        "category": "Other",
        "not_found_strings": ["woops", "doesn't exist"],
    },
    {
        "name": "ProductHunt",
        "url": "https://www.producthunt.com/@{username}",
        "category": "Other",
        "not_found_strings": ["page not found", "404"],
    },
]

# Platforms that require JavaScript rendering or block server IPs.
# We show them as manual-check links instead of broken "unknown" results.
MANUAL_CHECK_PLATFORMS: list[dict] = [
    {"name": "Instagram", "url": "https://www.instagram.com/{username}/", "category": "Social"},
    {"name": "Facebook", "url": "https://www.facebook.com/{username}", "category": "Social"},
    {"name": "Twitter / X", "url": "https://x.com/{username}", "category": "Social"},
    {"name": "TikTok", "url": "https://www.tiktok.com/@{username}", "category": "Social"},
    {"name": "Pinterest", "url": "https://www.pinterest.com/{username}/", "category": "Social"},
]

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}
_TIMEOUT = 6  # seconds per request
_CACHE_TTL = 86400  # 24 hours


class PlatformResult(TypedDict):
    platform: str
    category: str
    url: str
    status: str   # "found" | "not_found" | "unknown" | "manual_check"


def _cache_key(username: str) -> str:
    h = hashlib.sha256(username.lower().encode()).hexdigest()[:16]
    return f"osint:username:{h}"


def _get_cached(username: str) -> list[PlatformResult] | None:
    try:
        import redis as _redis
        from flask import current_app
        url = current_app.config.get("REDIS_URL") or current_app.config.get("CELERY_BROKER_URL")
        if not url:
            return None
        r = _redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
        data = r.get(_cache_key(username))
        if data:
            return json.loads(data)
    except Exception as exc:
        logger.debug("Username cache read error: %s", exc)
    return None


def _set_cached(username: str, results: list[PlatformResult]) -> None:
    try:
        import redis as _redis
        from flask import current_app
        url = current_app.config.get("REDIS_URL") or current_app.config.get("CELERY_BROKER_URL")
        if not url:
            return
        r = _redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
        r.setex(_cache_key(username), _CACHE_TTL, json.dumps(results))
    except Exception as exc:
        logger.debug("Username cache write error: %s", exc)


def _check_one(username: str, platform: dict) -> PlatformResult:
    """Check a single platform. Never raises — returns 'unknown' on any error."""
    url = platform["url"].format(username=username)
    result: PlatformResult = {
        "platform": platform["name"],
        "category": platform["category"],
        "url": url,
        "status": "unknown",
    }
    try:
        resp = requests.get(
            url,
            headers=_HEADERS,
            timeout=_TIMEOUT,
            allow_redirects=True,
        )
        final_url = resp.url.lower()
        body_snippet = resp.text[:3000].lower()
        not_found_strings = [s.lower() for s in platform.get("not_found_strings", [])]
        found_strings = [s.lower().format(username=username.lower()) for s in platform.get("found_strings", [])]

        redirected_away = any(s in final_url for s in not_found_strings)
        body_not_found = any(s in body_snippet for s in not_found_strings)
        body_found = any(s in body_snippet for s in found_strings) if found_strings else False

        if redirected_away or body_not_found:
            result["status"] = "not_found"
        elif body_found:
            result["status"] = "found"
        elif resp.status_code == 200:
            result["status"] = "found"
        elif resp.status_code == 404:
            result["status"] = "not_found"
        else:
            result["status"] = "unknown"

    except requests.exceptions.Timeout:
        result["status"] = "unknown"
    except Exception as exc:
        logger.debug("Username check error for %s: %s", platform["name"], exc)

    return result


def check_username(username: str, max_workers: int = 12) -> list[PlatformResult]:
    """
    Check username across all platforms in parallel.

    Returns a list of PlatformResult dicts sorted: found → not_found → unknown → manual_check.
    Results cached in Redis for 24 hours.
    """
    username = username.strip().lstrip("@")
    if not username:
        return []

    cached = _get_cached(username)
    if cached is not None:
        logger.info("Username '%s' served from cache", username)
        return cached

    results: list[PlatformResult] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_check_one, username, p): p for p in PLATFORMS}
        for future in as_completed(futures):
            try:
                results.append(future.result())
            except Exception as exc:
                p = futures[future]
                logger.warning("Future failed for %s: %s", p["name"], exc)

    # Append manual-check entries (JS-protected platforms)
    for p in MANUAL_CHECK_PLATFORMS:
        results.append({
            "platform": p["name"],
            "category": p["category"],
            "url": p["url"].format(username=username),
            "status": "manual_check",
        })

    order = {"found": 0, "not_found": 1, "unknown": 2, "manual_check": 3}
    results.sort(key=lambda r: (order.get(r["status"], 9), r["category"], r["platform"]))

    _set_cached(username, results)
    return results
