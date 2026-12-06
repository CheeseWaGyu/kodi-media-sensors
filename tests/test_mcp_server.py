"""Tests for the MCP server addition (mcp_server.py)."""

import asyncio
import json

import pytest

from custom_components.kodi_media_sensors import mcp_server


def run(coro):
    return asyncio.run(coro)


def call(hass, token, payload):
    return run(mcp_server.handle_mcp_message(hass, payload, f"Bearer {token}"))


def tool_call(hass, token, name, arguments=None, request_id=99):
    status, body = call(
        hass,
        token,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        },
    )
    assert status == 200
    return body["result"]


# (a) initialize -----------------------------------------------------------


def test_initialize_returns_protocol_version_and_server_info(hass, token):
    status, body = call(
        hass,
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        },
    )
    assert status == 200
    result = body["result"]
    assert result["protocolVersion"] == "2025-03-26"
    assert result["serverInfo"] == {"name": "kodi-media-sensors", "version": "6.1.0"}


def test_initialize_echoes_2024_11_05_and_falls_back_for_unknown(hass, token):
    _, body = call(
        hass,
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        },
    )
    assert body["result"]["protocolVersion"] == "2024-11-05"

    _, body = call(
        hass,
        token,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        },
    )
    assert body["result"]["protocolVersion"] == "2025-03-26"


# (b) tools/list ------------------------------------------------------------


def test_tools_list_contains_the_six_tools(hass, token):
    status, body = call(
        hass, token, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )
    assert status == 200
    names = [tool["name"] for tool in body["result"]["tools"]]
    assert names == [
        "kodi_search",
        "kodi_recently_added",
        "kodi_recently_played",
        "kodi_get_playlist",
        "kodi_play_item",
        "kodi_playlist_add_item",
    ]
    for tool in body["result"]["tools"]:
        assert tool["inputSchema"]["type"] == "object"


# (c) authentication ---------------------------------------------------------


class FakeRequest:
    def __init__(self, payload=None, headers=None, json_error=False):
        self._payload = payload
        self.headers = headers or {}
        self._json_error = json_error

    async def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


def test_missing_and_wrong_token_get_401(hass, token):
    view = hass.http.views[0]
    payload = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    response = run(view.post(FakeRequest(payload)))
    assert response.status == 401

    response = run(view.post(FakeRequest(payload, {"Authorization": "Bearer wrong"})))
    assert response.status == 401

    response = run(
        view.post(FakeRequest(payload, {"Authorization": f"Bearer {token}"}))
    )
    assert response.status == 200


def test_malformed_json_body_is_parse_error(hass, token):
    view = hass.http.views[0]
    response = run(view.post(FakeRequest(json_error=True)))
    assert response.status == 400
    body = json.loads(response.text)
    assert body["error"]["code"] == -32700


def test_notification_gets_202(hass, token):
    status, body = call(
        hass, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert status == 202
    assert body is None


def test_unknown_method_is_method_not_found(hass, token):
    status, body = call(
        hass, token, {"jsonrpc": "2.0", "id": 5, "method": "no/such", "params": {}}
    )
    assert status == 200
    assert body["error"]["code"] == -32601


# (d) kodi_search ------------------------------------------------------------


def test_kodi_search_movies_routes_and_strips_media_keys(hass, token, kodi):
    kodi.results["VideoLibrary.GetMovies"] = {
        "movies": [
            {
                "movieid": 7,
                "label": "Dune",
                "title": "Dune",
                "year": 2021,
                "genre": ["Sci-Fi"],
                "thumbnail": "image://poster",
                "art": {"poster": "image://poster"},
            }
        ]
    }

    result = tool_call(hass, token, "kodi_search", {"query": "Dune", "category": "movies"})

    (params,) = kodi.params_for("VideoLibrary.GetMovies")
    assert params["filter"] == {
        "field": "title",
        "operator": "contains",
        "value": "Dune",
    }
    assert result["structuredContent"] == {
        "movies": [
            {
                "movieid": 7,
                "label": "Dune",
                "title": "Dune",
                "year": 2021,
                "genre": ["Sci-Fi"],
            }
        ]
    }
    # The text content carries the same JSON payload.
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_kodi_search_empty_query_is_error(hass, token, kodi):
    result = tool_call(hass, token, "kodi_search", {"query": "  "})
    assert result["isError"] is True
    assert kodi.calls == []


# (e) kodi_play_item -----------------------------------------------------------


def test_kodi_play_item_inserts_then_opens(hass, token, kodi):
    kodi.results["Player.GetActivePlayers"] = []
    kodi.results["Playlist.GetItems"] = {"items": []}
    kodi.results["Playlist.Insert"] = "OK"
    kodi.results["Player.Open"] = "OK"

    result = tool_call(
        hass, token, "kodi_play_item", {"item_id": 42, "item_name": "movieid"}
    )

    assert result["structuredContent"] == {"played": True}
    methods = kodi.methods()
    assert methods.index("Playlist.Insert") < methods.index("Player.Open")

    (insert_params,) = kodi.params_for("Playlist.Insert")
    assert insert_params["playlistid"] == 1  # video playlist default
    assert insert_params["position"] == 0
    assert insert_params["item"] == {"movieid": 42}

    (open_params,) = kodi.params_for("Player.Open")
    assert open_params["item"] == {"playlistid": 1, "position": 0}


def test_kodi_playlist_add_item_appends_to_default_playlist(hass, token, kodi):
    kodi.results["Player.GetActivePlayers"] = []
    kodi.results["Playlist.GetItems"] = {"items": [{"songid": 1}, {"songid": 2}]}
    kodi.results["Playlist.Insert"] = "OK"

    result = tool_call(
        hass, token, "kodi_playlist_add_item", {"item_id": 9, "item_name": "songid"}
    )

    assert result["structuredContent"] == {"added": True}
    (insert_params,) = kodi.params_for("Playlist.Insert")
    assert insert_params["playlistid"] == 0  # audio playlist default for songs
    assert insert_params["position"] == 2  # appended after the 2 existing items
    assert insert_params["item"] == {"songid": 9}


# (f) unknown tool -------------------------------------------------------------


def test_unknown_tool_is_error_result(hass, token):
    result = tool_call(hass, token, "kodi_nope")
    assert result["isError"] is True
    assert "Unknown tool" in result["content"][0]["text"]


def test_kodi_unavailable_is_error_result(hass, token, kodi):
    hass.states._states.clear()
    result = tool_call(hass, token, "kodi_search", {"query": "Dune"})
    assert result["isError"] is True
    assert kodi.calls == []


# (g) security hardening (audit follow-ups) -----------------------------------


def test_token_file_has_owner_only_permissions(hass, token):
    import os
    from pathlib import Path

    token_file = Path(hass.config.config_dir) / mcp_server.MCP_TOKEN_FILENAME
    assert token_file.is_file()
    assert os.stat(token_file).st_mode & 0o777 == 0o600


def test_unconfigured_entity_id_is_refused(hass, token, kodi):
    result = tool_call(
        hass,
        token,
        "kodi_search",
        {"query": "Dune", "category": "movies", "entity_id": "media_player.not_configured"},
    )
    assert result["isError"] is True
    assert kodi.calls == []


def test_tool_exception_detail_is_not_returned_to_client(hass, token, kodi):
    def boom(params):
        raise RuntimeError("internal-detail-10.0.0.99-do-not-leak")

    kodi.results["VideoLibrary.GetMovies"] = boom
    result = tool_call(hass, token, "kodi_search", {"query": "Dune", "category": "movies"})
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert text == "Tool kodi_search failed"
    assert "do-not-leak" not in text


def test_non_dict_params_is_invalid_request(hass, token):
    status, body = call(
        hass,
        token,
        {"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": ["not", "a", "dict"]},
    )
    assert status == 400
    assert body["error"]["code"] == -32600


def test_wrong_jsonrpc_version_is_invalid_request(hass, token):
    status, body = call(
        hass, token, {"jsonrpc": "1.0", "id": 8, "method": "ping", "params": {}}
    )
    assert status == 400
    assert body["error"]["code"] == -32600


def test_non_string_tool_name_is_tool_error_not_500(hass, token):
    result = tool_call(hass, token, ["kodi_search"], {"query": "x"})
    assert result["isError"] is True


def test_missing_jsonrpc_field_is_invalid_request(hass, token):
    status, body = call(hass, token, {"id": 11, "method": "ping", "params": {}})
    assert status == 400
    assert body["error"]["code"] == -32600
