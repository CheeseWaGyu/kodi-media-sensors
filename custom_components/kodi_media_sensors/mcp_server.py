"""Minimal MCP (Model Context Protocol) server for Kodi Media Sensors.

Exposes the library search / recently-added / recently-played / playlist
capabilities that were previously only reachable through the Lovelace
cards' WebSocket commands as MCP tools, over a single HTTP endpoint on
Home Assistant's own HTTP server:

    POST /api/kodi_media_sensors/mcp

Transport: MCP Streamable HTTP, stateless, dependency-free (plain
JSON-RPC 2.0). Supported methods: initialize, ping, tools/list,
tools/call. Notifications are acknowledged with HTTP 202.

Authentication: the view does its own Bearer-token check
(requires_auth = False; callers are not HA users). The token is
generated once, persisted via the storage helper, and also written to
<config_dir>/kodi_media_sensors_mcp_token.txt so the owner can read it
on the home side and register it with the MCP client through the
client's secure credential flow. The token is never logged.
"""

import asyncio
import hmac
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import (
    CONF_KODI_ENTITY,
    DOMAIN,
    OPTION_SEARCH_ALBUMS_LIMIT,
    DEFAULT_OPTION_SEARCH_ALBUMS_LIMIT,
    OPTION_SEARCH_ARTISTS_LIMIT,
    DEFAULT_OPTION_SEARCH_ARTISTS_LIMIT,
    OPTION_SEARCH_CHANNELS_LIMIT,
    DEFAULT_OPTION_SEARCH_CHANNELS_LIMIT,
    OPTION_SEARCH_EPISODES_LIMIT,
    DEFAULT_OPTION_SEARCH_EPISODES_LIMIT,
    OPTION_SEARCH_MOVIES_LIMIT,
    DEFAULT_OPTION_SEARCH_MOVIES_LIMIT,
    OPTION_SEARCH_MUSIC_PLAYLISTS_LIMIT,
    DEFAULT_OPTION_SEARCH_MUSIC_PLAYLISTS_LIMIT,
    OPTION_SEARCH_MUSICVIDEOS_LIMIT,
    DEFAULT_OPTION_SEARCH_MUSICVIDEOS_LIMIT,
    OPTION_SEARCH_SONGS_LIMIT,
    DEFAULT_OPTION_SEARCH_SONGS_LIMIT,
    OPTION_SEARCH_TVSHOWS_LIMIT,
    DEFAULT_OPTION_SEARCH_TVSHOWS_LIMIT,
    OPTION_SEARCH_RECENTLY_ADDED_ALBUMS_LIMIT,
    DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_ALBUMS_LIMIT,
    OPTION_SEARCH_RECENTLY_ADDED_EPISODES_LIMIT,
    DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_EPISODES_LIMIT,
    OPTION_SEARCH_RECENTLY_ADDED_MOVIES_LIMIT,
    DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_MOVIES_LIMIT,
    OPTION_SEARCH_RECENTLY_ADDED_MUSICVIDEOS_LIMIT,
    DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_MUSICVIDEOS_LIMIT,
    OPTION_SEARCH_RECENTLY_ADDED_SONGS_LIMIT,
    DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_SONGS_LIMIT,
    OPTION_SEARCH_RECENTLY_PLAYED_ALBUMS_LIMIT,
    DEFAULT_OPTION_SEARCH_RECENTLY_PLAYED_ALBUMS_LIMIT,
    OPTION_SEARCH_RECENTLY_PLAYED_SONGS_LIMIT,
    DEFAULT_OPTION_SEARCH_RECENTLY_PLAYED_SONGS_LIMIT,
)
from .kodi_client import async_call_method
from .websocket import playlist as playlist_ws
from .websocket import search as search_ws

_LOGGER = logging.getLogger(__name__)

MCP_URL = "/api/kodi_media_sensors/mcp"
MCP_STORAGE_KEY = "kodi_media_sensors_mcp"
MCP_STORAGE_VERSION = 1
MCP_TOKEN_FILENAME = "kodi_media_sensors_mcp_token.txt"

SERVER_NAME = "kodi-media-sensors"
SERVER_VERSION = "6.1.0"
PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

# Keys dropped from tool results: Kodi image:// URLs (and HA browse
# image URLs derived from them) are unusable for an MCP client and bulky.
_STRIPPED_KEYS = ("thumbnail", "art")

_ITEM_NAMES = [
    "songid",
    "movieid",
    "albumid",
    "musicvideoid",
    "episodeid",
    "channelid",
    "filemusicplaylist",
]

_RECENTLY_ADDED_CATEGORIES = ("songs", "albums", "movies", "episodes", "musicvideos")


class _ToolError(Exception):
    """A tool-level failure, reported to the client as isError."""


# ---------------------------------------------------------------------------
# Token handling
# ---------------------------------------------------------------------------


def _write_token_file(token_file: Path, token: str) -> None:
    """Write the token file with owner-only permissions (0600).

    The file must never be group/world-readable: anyone who can read
    it can call every MCP tool, including playback control. The mode
    is set explicitly at creation instead of relying on the process
    umask, and re-asserted for pre-existing files by the caller.
    """
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _restrict_token_file(token_file: Path) -> None:
    """Best-effort tightening of an existing token file to 0600."""
    try:
        if token_file.is_file() and (token_file.stat().st_mode & 0o777) != 0o600:
            os.chmod(token_file, 0o600)
    except OSError as err:
        _LOGGER.warning("Could not restrict MCP token file permissions: %s", err)


async def _async_get_token(hass: HomeAssistant) -> str:
    """Return the MCP bearer token, generating and persisting it once.

    The token lives in the integration's storage entry. On first load
    of a fresh storage, a value already present in the token file wins
    (owner-provided rotation); otherwise a new token is generated,
    saved to storage, and written to the token file so the owner can
    read it on the home side. The token is never logged.

    Rotation: the storage entry wins over the file once both exist.
    To rotate, delete BOTH the storage entry and the token file (or
    edit the file and delete the storage entry), then restart HA.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    token = domain_data.get("mcp_token")
    if token:
        return token

    token_file = Path(hass.config.config_dir) / MCP_TOKEN_FILENAME
    store = Store(hass, MCP_STORAGE_VERSION, MCP_STORAGE_KEY)
    stored = await store.async_load()
    if stored and stored.get("token"):
        token = stored["token"]
        # Surface a silent divergence: an owner who edited only the
        # file would otherwise believe the token had rotated.
        try:
            if token_file.is_file() and token_file.read_text(encoding="utf-8").strip() not in ("", token):
                _LOGGER.warning(
                    "MCP token file differs from the stored token; the stored "
                    "token wins. To rotate, delete both the storage entry and "
                    "the token file, then restart."
                )
        except OSError:
            pass
    else:
        file_token = None
        if token_file.is_file():
            try:
                file_token = token_file.read_text(encoding="utf-8").strip() or None
            except OSError as err:
                _LOGGER.warning("Could not read MCP token file: %s", err)
        if file_token:
            token = file_token
        else:
            token = secrets.token_urlsafe(32)
            try:
                _write_token_file(token_file, token)
            except OSError as err:
                _LOGGER.warning("Could not write MCP token file: %s", err)
        await store.async_save({"token": token})

    _restrict_token_file(token_file)
    domain_data["mcp_token"] = token
    return token


def _is_authorized(authorization: str | None, token: str) -> bool:
    """Constant-time check of an Authorization header against the token."""
    if not authorization or not authorization.startswith("Bearer "):
        return False
    presented = authorization[len("Bearer ") :].strip()
    return hmac.compare_digest(presented, token)


# ---------------------------------------------------------------------------
# Entry / entity resolution and shared helpers
# ---------------------------------------------------------------------------


def _resolve_entry_and_entity(hass: HomeAssistant, entity_id_arg: str | None):
    """Resolve (config_entry, kodi_entity_id) for a tool call.

    Defaults to the Kodi entity of the first config entry of this
    domain. An explicit entity_id is an allowlist check, not a
    suggestion: it must be the Kodi entity of one of this
    integration's config entries, otherwise the call is refused.
    (Falling back to an arbitrary id would let the token holder drive
    any Kodi client reachable through the HA entity registry, not
    just the ones this integration was set up for.)
    """
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        raise _ToolError("No kodi_media_sensors config entry found")

    if entity_id_arg:
        for entry in entries:
            if entry.data.get(CONF_KODI_ENTITY) == entity_id_arg:
                return entry, entity_id_arg
        raise _ToolError(
            f"Entity {entity_id_arg} is not a Kodi entity configured in this integration"
        )

    entry = entries[0]
    entity_id = entry.data.get(CONF_KODI_ENTITY)
    if not entity_id:
        raise _ToolError("No Kodi entity configured on the config entry")
    return entry, entity_id


def _build_search_limits(config_entry) -> dict:
    """Mirror the search WebSocket handler's limit resolution."""
    options = config_entry.options
    return {
        search_ws.CATEGORY_SONGS: options.get(
            OPTION_SEARCH_SONGS_LIMIT, DEFAULT_OPTION_SEARCH_SONGS_LIMIT
        ),
        search_ws.CATEGORY_ALBUMS: options.get(
            OPTION_SEARCH_ALBUMS_LIMIT, DEFAULT_OPTION_SEARCH_ALBUMS_LIMIT
        ),
        search_ws.CATEGORY_MOVIES: options.get(
            OPTION_SEARCH_MOVIES_LIMIT, DEFAULT_OPTION_SEARCH_MOVIES_LIMIT
        ),
        search_ws.CATEGORY_TVSHOWS: options.get(
            OPTION_SEARCH_TVSHOWS_LIMIT, DEFAULT_OPTION_SEARCH_TVSHOWS_LIMIT
        ),
        search_ws.CATEGORY_ARTISTS: options.get(
            OPTION_SEARCH_ARTISTS_LIMIT, DEFAULT_OPTION_SEARCH_ARTISTS_LIMIT
        ),
        search_ws.CATEGORY_MUSIC_VIDEOS: options.get(
            OPTION_SEARCH_MUSICVIDEOS_LIMIT, DEFAULT_OPTION_SEARCH_MUSICVIDEOS_LIMIT
        ),
        search_ws.CATEGORY_EPISODES: options.get(
            OPTION_SEARCH_EPISODES_LIMIT, DEFAULT_OPTION_SEARCH_EPISODES_LIMIT
        ),
        search_ws.CATEGORY_CHANNELS: options.get(
            OPTION_SEARCH_CHANNELS_LIMIT, DEFAULT_OPTION_SEARCH_CHANNELS_LIMIT
        ),
        search_ws.CATEGORY_MUSICPLAYLIST: options.get(
            OPTION_SEARCH_MUSIC_PLAYLISTS_LIMIT,
            DEFAULT_OPTION_SEARCH_MUSIC_PLAYLISTS_LIMIT,
        ),
    }


async def _require_kodi_connected(hass: HomeAssistant, entity_id: str) -> None:
    if not await search_ws._is_kodi_connected(hass, entity_id):
        raise _ToolError("Kodi is currently unreachable")


def _strip_media_keys(value: Any) -> Any:
    """Recursively drop thumbnail/art keys from a tool result."""
    if isinstance(value, dict):
        return {
            key: _strip_media_keys(item)
            for key, item in value.items()
            if key not in _STRIPPED_KEYS
        }
    if isinstance(value, list):
        return [_strip_media_keys(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


async def _tool_search(hass: HomeAssistant, arguments: dict) -> dict:
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise _ToolError("Query cannot be empty")
    category = arguments.get("category") or search_ws.CATEGORY_ALL
    if category not in search_ws.VALID_CATEGORIES:
        raise _ToolError(f"Invalid category: {category}")

    entry, entity_id = _resolve_entry_and_entity(hass, arguments.get("entity_id"))
    await _require_kodi_connected(hass, entity_id)
    search_limits = _build_search_limits(entry)
    return await search_ws._async_search(hass, entity_id, query, category, search_limits)


async def _tool_recently_added(hass: HomeAssistant, arguments: dict) -> dict:
    category = arguments.get("category") or "all"
    if category != "all" and category not in _RECENTLY_ADDED_CATEGORIES:
        raise _ToolError(f"Invalid category: {category}")
    wanted = list(_RECENTLY_ADDED_CATEGORIES) if category == "all" else [category]

    entry, entity_id = _resolve_entry_and_entity(hass, arguments.get("entity_id"))
    await _require_kodi_connected(hass, entity_id)
    options = entry.options

    calls = {}
    if "songs" in wanted:
        calls["songs"] = async_call_method(
            hass,
            entity_id,
            "AudioLibrary.GetRecentlyAddedSongs",
            properties=[
                "title",
                "artist",
                "album",
                "duration",
                "thumbnail",
                "file",
                "albumid",
            ],
            limits={
                "start": 0,
                "end": int(
                    options.get(
                        OPTION_SEARCH_RECENTLY_ADDED_SONGS_LIMIT,
                        DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_SONGS_LIMIT,
                    )
                ),
            },
        )
    if "albums" in wanted:
        calls["albums"] = async_call_method(
            hass,
            entity_id,
            "AudioLibrary.GetRecentlyAddedAlbums",
            properties=[
                "thumbnail",
                "title",
                "year",
                "art",
                "genre",
                "artist",
                "artistid",
            ],
            limits={
                "start": 0,
                "end": int(
                    options.get(
                        OPTION_SEARCH_RECENTLY_ADDED_ALBUMS_LIMIT,
                        DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_ALBUMS_LIMIT,
                    )
                ),
            },
        )
    if "movies" in wanted:
        calls["movies"] = async_call_method(
            hass,
            entity_id,
            "VideoLibrary.GetRecentlyAddedMovies",
            properties=["title", "year", "thumbnail", "file", "rating"],
            limits={
                "start": 0,
                "end": int(
                    options.get(
                        OPTION_SEARCH_RECENTLY_ADDED_MOVIES_LIMIT,
                        DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_MOVIES_LIMIT,
                    )
                ),
            },
        )
    if "episodes" in wanted:
        calls["episodes"] = async_call_method(
            hass,
            entity_id,
            "VideoLibrary.GetRecentlyAddedEpisodes",
            properties=[
                "title",
                "episode",
                "season",
                "seasonid",
                "tvshowid",
                "thumbnail",
                "showtitle",
                "art",
            ],
            limits={
                "start": 0,
                "end": int(
                    options.get(
                        OPTION_SEARCH_RECENTLY_ADDED_EPISODES_LIMIT,
                        DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_EPISODES_LIMIT,
                    )
                ),
            },
        )
    if "musicvideos" in wanted:
        calls["musicvideos"] = async_call_method(
            hass,
            entity_id,
            "VideoLibrary.GetRecentlyAddedMusicVideos",
            properties=[
                "thumbnail",
                "title",
                "year",
                "artist",
                "album",
                "art",
                "genre",
            ],
            limits={
                "start": 0,
                "end": int(
                    options.get(
                        OPTION_SEARCH_RECENTLY_ADDED_MUSICVIDEOS_LIMIT,
                        DEFAULT_OPTION_SEARCH_RECENTLY_ADDED_MUSICVIDEOS_LIMIT,
                    )
                ),
            },
        )

    raw = {}
    if calls:
        values = await asyncio.gather(*calls.values())
        raw = dict(zip(calls.keys(), values))

    results = {}
    if "songs" in wanted:
        results["songs"] = raw["songs"].get("songs", []) if raw.get("songs") else []
    if "albums" in wanted:
        results["albums"] = raw["albums"].get("albums", []) if raw.get("albums") else []
    if "movies" in wanted:
        results["movies"] = raw["movies"].get("movies", []) if raw.get("movies") else []
    if "musicvideos" in wanted:
        results["musicvideos"] = (
            raw["musicvideos"].get("musicvideos", []) if raw.get("musicvideos") else []
        )
    if "episodes" in wanted:
        results["episodes"] = [
            {
                **ep,
                "artist": ep.get("showtitle"),
                "label": f"S{ep.get('season', 0):02d}E{ep.get('episode', 0):02d} - {ep.get('title')}",
            }
            for ep in (raw["episodes"].get("episodes", []) if raw.get("episodes") else [])
        ]
    return results


async def _tool_recently_played(hass: HomeAssistant, arguments: dict) -> dict:
    entry, entity_id = _resolve_entry_and_entity(hass, arguments.get("entity_id"))
    await _require_kodi_connected(hass, entity_id)
    options = entry.options

    songs_limits = int(
        options.get(
            OPTION_SEARCH_RECENTLY_PLAYED_SONGS_LIMIT,
            DEFAULT_OPTION_SEARCH_RECENTLY_PLAYED_SONGS_LIMIT,
        )
    )
    albums_limits = int(
        options.get(
            OPTION_SEARCH_RECENTLY_PLAYED_ALBUMS_LIMIT,
            DEFAULT_OPTION_SEARCH_RECENTLY_PLAYED_ALBUMS_LIMIT,
        )
    )

    raw_songs, raw_albums = await asyncio.gather(
        async_call_method(
            hass,
            entity_id,
            "AudioLibrary.GetSongs",
            properties=[
                "title",
                "album",
                "albumid",
                "artist",
                "artistid",
                "track",
                "year",
                "duration",
                "genre",
                "thumbnail",
            ],
            sort={
                "method": "lastplayed",
                "order": "descending",
            },
            limits={"start": 0, "end": songs_limits},
        ),
        async_call_method(
            hass,
            entity_id,
            "AudioLibrary.GetRecentlyPlayedAlbums",
            properties=[
                "thumbnail",
                "title",
                "year",
                "art",
                "genre",
                "artist",
                "artistid",
            ],
            limits={"start": 0, "end": albums_limits},
        ),
    )

    return {
        "songs": raw_songs.get("songs", []) if raw_songs else [],
        "albums": raw_albums.get("albums", []) if raw_albums else [],
    }


async def _tool_get_playlist(hass: HomeAssistant, arguments: dict) -> dict:
    _, entity_id = _resolve_entry_and_entity(hass, arguments.get("entity_id"))
    return await playlist_ws._async_get_full_playlist_data(hass, entity_id)


def _validate_item_arguments(arguments: dict) -> tuple[int, str]:
    item_name = arguments.get("item_name")
    if item_name not in _ITEM_NAMES:
        raise _ToolError(f"Invalid item_name: {item_name}")
    item_id = arguments.get("item_id")
    if isinstance(item_id, bool) or not isinstance(item_id, int):
        raise _ToolError("item_id must be an integer")
    return item_id, item_name


async def _tool_play_item(hass: HomeAssistant, arguments: dict) -> dict:
    item_id, item_name = _validate_item_arguments(arguments)
    _, entity_id = _resolve_entry_and_entity(hass, arguments.get("entity_id"))
    await _require_kodi_connected(hass, entity_id)
    if not await playlist_ws._async_play_item(hass, entity_id, item_id, item_name):
        raise _ToolError(f"Failed to play {item_name} {item_id}")
    return {"played": True}


async def _tool_playlist_add_item(hass: HomeAssistant, arguments: dict) -> dict:
    item_id, item_name = _validate_item_arguments(arguments)
    _, entity_id = _resolve_entry_and_entity(hass, arguments.get("entity_id"))
    await _require_kodi_connected(hass, entity_id)
    if not await playlist_ws._async_add_item(hass, entity_id, item_id, item_name):
        raise _ToolError(f"Failed to add {item_name} {item_id} to the playlist")
    return {"added": True}


_ENTITY_ID_PROPERTY = {
    "type": "string",
    "description": "Optional Kodi media_player entity id; defaults to the first configured Kodi entity.",
}

_ITEM_ARGUMENTS_SCHEMA = {
    "type": "object",
    "properties": {
        "item_id": {"type": "integer"},
        "item_name": {"type": "string", "enum": _ITEM_NAMES},
        "entity_id": _ENTITY_ID_PROPERTY,
    },
    "required": ["item_id", "item_name"],
}

TOOLS = [
    {
        "name": "kodi_search",
        "description": "Search the Kodi libraries (movies, episodes, tvshows, songs, albums, artists, musicvideos, channels) for a title/artist query.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "category": {
                    "type": "string",
                    "enum": list(search_ws.VALID_CATEGORIES),
                    "default": "all",
                },
                "entity_id": _ENTITY_ID_PROPERTY,
            },
            "required": ["query"],
        },
        "handler": _tool_search,
    },
    {
        "name": "kodi_recently_added",
        "description": "List recently added songs, albums, movies, episodes and music videos in the Kodi libraries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": ["all", *_RECENTLY_ADDED_CATEGORIES],
                    "default": "all",
                },
                "entity_id": _ENTITY_ID_PROPERTY,
            },
        },
        "handler": _tool_recently_added,
    },
    {
        "name": "kodi_recently_played",
        "description": "List recently played songs and albums from the Kodi audio library.",
        "inputSchema": {
            "type": "object",
            "properties": {"entity_id": _ENTITY_ID_PROPERTY},
        },
        "handler": _tool_recently_played,
    },
    {
        "name": "kodi_get_playlist",
        "description": "Get the current Kodi playlist (items, playlist id, current index).",
        "inputSchema": {
            "type": "object",
            "properties": {"entity_id": _ENTITY_ID_PROPERTY},
        },
        "handler": _tool_get_playlist,
    },
    {
        "name": "kodi_play_item",
        "description": "Play a library item now: it is inserted after the currently playing item and playback jumps to it. Channels open directly.",
        "inputSchema": _ITEM_ARGUMENTS_SCHEMA,
        "handler": _tool_play_item,
    },
    {
        "name": "kodi_playlist_add_item",
        "description": "Append a library item to the end of the current playlist without interrupting playback.",
        "inputSchema": _ITEM_ARGUMENTS_SCHEMA,
        "handler": _tool_playlist_add_item,
    },
]

_TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


def _public_tools() -> list[dict]:
    return [
        {
            "name": tool["name"],
            "description": tool["description"],
            "inputSchema": tool["inputSchema"],
        }
        for tool in TOOLS
    ]


# ---------------------------------------------------------------------------
# JSON-RPC / MCP dispatch
# ---------------------------------------------------------------------------


def _tool_result(payload: Any) -> dict:
    shaped = _strip_media_keys(payload)
    if not isinstance(shaped, dict):
        shaped = {"result": shaped}
    return {
        "content": [
            {"type": "text", "text": json.dumps(shaped, ensure_ascii=False)}
        ],
        "structuredContent": shaped,
    }


def _tool_error_result(message: str) -> dict:
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }


async def _async_call_tool(hass: HomeAssistant, params: dict) -> dict:
    name = params.get("name")
    if not isinstance(name, str):
        # A non-string name (list/dict/…) would raise TypeError as an
        # unhashable dict key below — outside the try — and surface as
        # an HTTP 500 instead of a tool error.
        return _tool_error_result("Tool name must be a string")
    tool = _TOOLS_BY_NAME.get(name)
    if tool is None:
        return _tool_error_result(f"Unknown tool: {name}")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        return _tool_error_result("Tool arguments must be an object")
    try:
        result = await tool["handler"](hass, arguments)
    except _ToolError as err:
        return _tool_error_result(str(err))
    except Exception as err:  # noqa: BLE001 - report any tool failure as isError
        # Generalized message to the client: exception text can carry
        # internal details (hosts, paths, connection internals). The
        # detail stays in the server log only.
        _LOGGER.error("MCP tool %s failed: %s", name, err)
        return _tool_error_result(f"Tool {name} failed")
    return _tool_result(result)


async def handle_mcp_message(
    hass: HomeAssistant, payload: Any, authorization: str | None
) -> tuple[int, dict | None]:
    """Handle one MCP JSON-RPC message.

    Returns (http_status, response_body). response_body is None for
    notifications, which are answered with HTTP 202 and no body.
    Kept separate from the HTTP view so it can be tested without aiohttp.
    """
    token = await _async_get_token(hass)
    if not _is_authorized(authorization, token):
        _LOGGER.warning("MCP request rejected: missing or invalid bearer token")
        return 401, {"error": "unauthorized"}

    if not isinstance(payload, dict):
        return 400, {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request"},
        }

    method = payload.get("method")
    is_notification = "id" not in payload
    request_id = payload.get("id")
    params = payload.get("params") or {}

    # Structural validation before dispatch: a malformed request gets a
    # JSON-RPC error, never an unhandled exception (HTTP 500). The
    # jsonrpc field is required and must be exactly "2.0".
    if (
        payload.get("jsonrpc") != "2.0"
        or not isinstance(method, str)
        or not method
        or not isinstance(params, dict)
    ):
        if is_notification:
            return 202, None
        return 400, {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32600, "message": "Invalid Request"},
        }

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = (
            requested if requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        )
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": _public_tools()}
    elif method == "tools/call":
        result = await _async_call_tool(hass, params)
    elif is_notification:
        return 202, None
    else:
        return 200, {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    if is_notification:
        return 202, None
    return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}


# ---------------------------------------------------------------------------
# HTTP view + registration
# ---------------------------------------------------------------------------


class KodiMediaSensorsMcpView(HomeAssistantView):
    """HTTP view for the MCP endpoint. Thin adapter over handle_mcp_message."""

    url = MCP_URL
    name = "api:kodi_media_sensors:mcp"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 - any body that is not valid JSON
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                },
                status=400,
            )

        status, body = await handle_mcp_message(
            self._hass, payload, request.headers.get("Authorization")
        )
        if body is None:
            return web.Response(status=status)

        response = web.json_response(body, status=status)
        session_id = request.headers.get("Mcp-Session-Id")
        if session_id:
            response.headers["Mcp-Session-Id"] = session_id
        return response


async def async_register_mcp(hass: HomeAssistant) -> None:
    """Register the MCP view once per Home Assistant instance."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("mcp_registered"):
        return
    domain_data["mcp_registered"] = True

    # Make sure the token exists (and the token file is written) already
    # at setup time, not only on the first request.
    await _async_get_token(hass)

    hass.http.register_view(KodiMediaSensorsMcpView(hass))
    _LOGGER.info(
        "Kodi Media Sensors MCP endpoint registered at %s. It is "
        "authenticated by its bearer token only: reach it exclusively "
        "over a trusted, encrypted network path (e.g. Tailscale or "
        "TLS termination) and never expose Home Assistant's plain "
        "HTTP port to the internet with this endpoint enabled.",
        MCP_URL,
    )
