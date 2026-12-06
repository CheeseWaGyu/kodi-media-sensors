# Tests

Tests for the MCP server addition (`custom_components/kodi_media_sensors/mcp_server.py`).

They run against a stubbed `homeassistant` package (see `conftest.py` —
only the HA surface the integration actually imports is stubbed) and a
fake `kodi_client.async_call_method`, so no Home Assistant or Kodi
instance is needed.

Setup and run:

```bash
python3 -m venv /tmp/kodi-venv
/tmp/kodi-venv/bin/pip install pytest voluptuous aiohttp pytest-cov
/tmp/kodi-venv/bin/python -m pytest tests
```

Tests are synchronous and drive coroutines with `asyncio.run`
(no pytest-asyncio dependency).
