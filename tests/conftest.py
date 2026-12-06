"""Test scaffolding: a stubbed `homeassistant` package + fake hass/Kodi.

The integration's HA surface used by mcp_server.py (and the websocket
modules it reuses) is small, so instead of installing Home Assistant we
register minimal stub modules in sys.modules before the integration is
imported. Only what the imported modules actually touch is stubbed:

- homeassistant.core: HomeAssistant, callback, Event
- homeassistant.const: STATE_UNAVAILABLE
- homeassistant.config_entries: ConfigEntry
- homeassistant.components.http: HomeAssistantView
- homeassistant.components.websocket_api: websocket_command,
  async_response, async_register_command, ActiveConnection,
  event_message, const.ERR_UNKNOWN_ERROR
- homeassistant.helpers.config_validation: config_entry_only_config_schema
- homeassistant.helpers.entity_registry: async_get
- homeassistant.helpers.event: async_track_state_change_event
- homeassistant.helpers.storage: Store (in-memory)

Run with: pip install pytest voluptuous aiohttp, then `pytest tests`.
"""

import copy
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


def _install_homeassistant_stubs():
    if "homeassistant" in sys.modules:
        return

    ha = _module("homeassistant")

    class HomeAssistant:
        pass

    class Event:
        pass

    def callback(func):
        return func

    core = _module(
        "homeassistant.core", HomeAssistant=HomeAssistant, callback=callback, Event=Event
    )
    ha.core = core

    const = _module("homeassistant.const", STATE_UNAVAILABLE="unavailable")
    ha.const = const

    class ConfigEntry:
        pass

    config_entries = _module("homeassistant.config_entries", ConfigEntry=ConfigEntry)
    ha.config_entries = config_entries

    components = _module("homeassistant.components")
    ha.components = components

    class HomeAssistantView:
        url = None
        name = None
        requires_auth = True

    http = _module("homeassistant.components.http", HomeAssistantView=HomeAssistantView)
    components.http = http

    def websocket_command(schema):
        def decorator(func):
            return func

        return decorator

    def async_response(func):
        return func

    def async_register_command(hass, func):
        return None

    class ActiveConnection:
        pass

    ws_const = types.SimpleNamespace(ERR_UNKNOWN_ERROR="unknown_error")
    websocket_api = _module(
        "homeassistant.components.websocket_api",
        websocket_command=websocket_command,
        async_response=async_response,
        async_register_command=async_register_command,
        ActiveConnection=ActiveConnection,
        const=ws_const,
        event_message=lambda iden, payload: {
            "id": iden,
            "type": "event",
            "event": payload,
        },
    )
    components.websocket_api = websocket_api

    helpers = _module("homeassistant.helpers")
    ha.helpers = helpers

    config_validation = _module(
        "homeassistant.helpers.config_validation",
        config_entry_only_config_schema=lambda domain: {},
    )
    helpers.config_validation = config_validation

    class _EntityRegistry:
        def async_get(self, entity_id):
            return None

    entity_registry = _module(
        "homeassistant.helpers.entity_registry",
        async_get=lambda hass: _EntityRegistry(),
    )
    helpers.entity_registry = entity_registry

    def async_track_state_change_event(hass, entity_ids, action):
        return lambda: None

    helpers_event = _module(
        "homeassistant.helpers.event",
        async_track_state_change_event=async_track_state_change_event,
    )
    helpers.event = helpers_event

    class Store:
        """In-memory stand-in for homeassistant.helpers.storage.Store."""

        _data = {}

        def __init__(self, hass, version, key):
            self._key = key

        async def async_load(self):
            return copy.deepcopy(self._data.get(self._key))

        async def async_save(self, data):
            self._data[self._key] = copy.deepcopy(data)

    storage = _module("homeassistant.helpers.storage", Store=Store)
    helpers.storage = storage


_install_homeassistant_stubs()

import pytest  # noqa: E402

from custom_components.kodi_media_sensors import mcp_server  # noqa: E402
from custom_components.kodi_media_sensors.const import CONF_KODI_ENTITY, DOMAIN  # noqa: E402
from custom_components.kodi_media_sensors.websocket import playlist, search  # noqa: E402
from homeassistant.helpers.storage import Store  # noqa: E402

KODI_ENTITY = "media_player.kodi"


class FakeState:
    def __init__(self, state):
        self.state = state


class FakeStates:
    def __init__(self):
        self._states = {KODI_ENTITY: FakeState("idle")}

    def get(self, entity_id):
        return self._states.get(entity_id)


class FakeConfigEntry:
    def __init__(self):
        self.entry_id = "test-entry"
        self.domain = DOMAIN
        self.data = {CONF_KODI_ENTITY: KODI_ENTITY}
        self.options = {}


class FakeConfigEntries:
    def __init__(self, entries):
        self._entries = entries

    def async_get_entry(self, entry_id):
        for entry in self._entries:
            if entry.entry_id == entry_id:
                return entry
        return None

    def async_entries(self, domain=None):
        return list(self._entries)


class FakeBus:
    def __init__(self):
        self.fired = []

    def async_fire(self, event_type, event_data=None):
        self.fired.append((event_type, event_data))

    def async_listen(self, event_type, listener):
        return lambda: None


class FakeHttp:
    def __init__(self):
        self.views = []

    def register_view(self, view):
        self.views.append(view)


class FakeConfig:
    def __init__(self, config_dir):
        self.config_dir = str(config_dir)


class FakeHass:
    def __init__(self, config_dir):
        self.data = {}
        self.states = FakeStates()
        self.config_entries = FakeConfigEntries([FakeConfigEntry()])
        self.bus = FakeBus()
        self.http = FakeHttp()
        self.config = FakeConfig(config_dir)


class FakeKodi:
    """Replacement for kodi_client.async_call_method recording all calls."""

    def __init__(self):
        self.calls = []  # list of (method, params)
        self.results = {}  # method -> result value or callable(params)

    async def __call__(self, hass, entity_id, method, **params):
        self.calls.append((method, params))
        result = self.results.get(method)
        if callable(result):
            return result(params)
        return result

    def methods(self):
        return [method for method, _ in self.calls]

    def params_for(self, method):
        return [params for called, params in self.calls if called == method]


@pytest.fixture()
def kodi(monkeypatch):
    fake = FakeKodi()
    monkeypatch.setattr(search, "async_call_method", fake)
    monkeypatch.setattr(playlist, "async_call_method", fake)
    monkeypatch.setattr(mcp_server, "async_call_method", fake)
    return fake


@pytest.fixture()
def hass(tmp_path):
    Store._data = {}
    return FakeHass(tmp_path)


@pytest.fixture()
def token(hass):
    """Register the MCP view (generates the token) and return the token."""
    import asyncio

    asyncio.run(mcp_server.async_register_mcp(hass))
    token_file = Path(hass.config.config_dir) / mcp_server.MCP_TOKEN_FILENAME
    return token_file.read_text(encoding="utf-8").strip()
