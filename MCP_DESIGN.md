# MCP server design (fork addition)

Goal: expose the Kodi library/playlist capabilities that today only the
Lovelace cards can reach (via `kodi_media_sensors/*` WebSocket commands)
as MCP tools, so an external MCP client (Muse) can search the library
and start playback by title. The cards keep working unchanged.

## Where the logic already lives (upstream v6.0.3)

- `kodi_client.async_call_method(hass, entity_id, method, **params)` —
  calls the core Kodi integration's `pykodi` client directly
  (`config_entry.runtime_data.kodi`) and returns the JSON-RPC result.
  Single choke point for all Kodi calls; reused as-is.
- `websocket/search.py` — `_async_search(hass, entity_id, query, category,
  search_limits)` plus per-category `_search_*` helpers built on
  `VideoLibrary.GetMovies` / `GetEpisodes` / `AudioLibrary.GetSongs` …
  with `filter title contains`. Recently-added / recently-played logic
  lives inside the WS handlers (direct `async_call_method` calls).
- `websocket/playlist.py` — `_async_get_full_playlist_data`,
  `_async_fetch_playlist`, and the play/add logic inside
  `websocket_playlist_play_item` / `websocket_playlist_add_item`
  (`Playlist.Insert` + `Player.Open`).

## Addition: `mcp_server.py` in the integration

- Registers one `HomeAssistantView`:
  `POST /api/kodi_media_sensors/mcp`, `requires_auth = False`
  (the view does its own bearer-token check; callers are not HA users).
  Registered once from `async_setup_entry` (guard via `hass.data`).
- Minimal MCP Streamable HTTP, dependency-free (manifest
  `requirements` stays empty): JSON-RPC 2.0 methods `initialize`,
  `ping`, `tools/list`, `tools/call`; notifications get HTTP 202.
  Protocol versions answered: `2025-03-26`, accept `2024-11-05`.
  Stateless: no session bookkeeping beyond an optional
  `Mcp-Session-Id` header echo.
- Tools (v1). Common optional arg `entity_id` (defaults to the Kodi
  entity of the first config entry of this domain):
  1. `kodi_search` — `{query, category?}` → `search._async_search`
     with the entry's configured limits. Categories: all, movies,
     episodes, tvshows, songs, albums, artists, musicvideos, channels.
  2. `kodi_recently_added` — `{category?}` → `*.GetRecentlyAdded*`
     calls mirroring the WS handler (songs/albums/movies/episodes/
     musicvideos), entry option limits.
  3. `kodi_recently_played` — `AudioLibrary.GetSongs` sorted by
     lastplayed + `AudioLibrary.GetRecentlyPlayedAlbums`.
  4. `kodi_get_playlist` — `playlist._async_get_full_playlist_data`.
  5. `kodi_play_item` — `{item_id, item_name}` → the play logic of
     `websocket_playlist_play_item`, extracted into
     `playlist._async_play_item(...)` shared by both callers.
  6. `kodi_playlist_add_item` — `{item_id, item_name}` → same
     extraction from `websocket_playlist_add_item`
     (`playlist._async_add_item(...)`).
- Result shaping for MCP: drop `thumbnail` / `art` keys (Kodi
  `image://` URLs are unusable and bulky for an LLM client); keep ids
  (`movieid`, `episodeid`, …), `title`/`label`, `year`, `duration`,
  `showtitle`, `season`, `episode`, `artist`, `album`, `file`.
  Tool results are returned as MCP `content: [{type: "text", text:
  <json>}]` plus `structuredContent`.

## Token handling

Exactly the ha-muse-automation-mcp pattern:

- On first setup the integration generates `secrets.token_urlsafe(32)`,
  persists it with `homeassistant.helpers.storage.Store`
  (key `kodi_media_sensors_mcp`), and writes it to
  `<config_dir>/kodi_media_sensors_mcp_token.txt` so the owner can read
  it on the home side. The token is never logged.
- The owner registers it once with the MCP client through the client's
  secure credential flow (never via chat). Requests carry
  `Authorization: Bearer <token>`; the view compares with
  `hmac.compare_digest` and answers 401 otherwise.
- No HA user token and no Kodi credential are involved on the client
  side: inside HA, Kodi calls reuse the core Kodi integration's own
  connection via `kodi_client.async_call_method`.
- Rotation: delete the token file / storage entry and restart, or set
  a new value in the file before start (file wins on first load of a
  fresh storage). (v1 keeps this simple; a config-flow rotation UI is
  future work.)

## Reachability

The view rides on HA's own HTTP server. From outside the LAN the
client reaches it through the existing tailnet hostname for HA
(`<ha-host>:8123`), same as the HA UI. No new port and no new
Tailscale Service are required. (If the owner later wants a dedicated
service name, that is a deployment choice, not a code change.)

## manifest changes

- `dependencies`: add `"http"`.
- `version`: bump to `6.1.0`.

## Tests

`tests/` with a stubbed `homeassistant` package (the integration's HA
surface used by `mcp_server.py` is small): JSON-RPC dispatch
(initialize/tools-list/tools-call), 401 on missing/wrong token,
search tool routing with a mocked `async_call_method`, play-item tool
issuing `Playlist.Insert` + `Player.Open` in order.
