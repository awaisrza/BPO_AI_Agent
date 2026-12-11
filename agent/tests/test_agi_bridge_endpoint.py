"""agi_bridge follows the GPU address published by the dashboard scheduler."""
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[1] / "scripts" / "vicidial" / "agi_bridge.py"


@pytest.fixture()
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FRONTER_LOG", str(tmp_path / "bridge.log"))
    monkeypatch.setenv("AI_FRONTER_ENDPOINT_CACHE", str(tmp_path / "ep.json"))
    cfg = tmp_path / "map.json"
    cfg.write_text(json.dumps({
        "gpu_host": "9.9.9.9", "supervisor_port": 10100,
        "dashboard_url": "https://dash.example", "dashboard_token": "t", "vercel_bypass": "vb",
    }))
    monkeypatch.setenv("AI_FRONTER_CONFIG", str(cfg))
    for var in ("AI_FRONTER_MEDIA_PORT", "AI_FRONTER_GPU_HOST", "AI_FRONTER_DASHBOARD_URL", "AI_FRONTER_DASHBOARD_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    # The bridge needs websocket-client/audioop at import; stub them if this box lacks them.
    for name in ("websocket", "audioop"):
        try:
            __import__(name)
        except ImportError:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    spec = importlib.util.spec_from_file_location("agi_bridge_under_test", BRIDGE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_uses_dashboard_address_and_public_ports(bridge, monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=0):
        url = req.full_url
        seen.append(url)
        if url.endswith("/api/gpu/endpoint"):
            assert req.get_header("Authorization") == "Bearer t"
            assert req.get_header("X-vercel-protection-bypass") == "vb"
            return _Resp({"ok": True, "gpu_host": "1.2.3.4", "supervisor_port": 40100,
                          "port_map": {"10100": 40100, "10200": 40200}, "status": "running"})
        if "/route?" in url:
            assert url.startswith("http://1.2.3.4:40100/")
            return _Resp({"ok": True, "media_port": 10200, "gpu_host": "100.65.0.7"})
        raise AssertionError(url)

    monkeypatch.setattr(bridge, "urlopen", fake_urlopen)
    assert bridge.resolve_media_port("6666") == ("1.2.3.4", 40200)
    # Second call within TTL uses the cache (no second dashboard request).
    assert bridge.resolve_media_port("6666") == ("1.2.3.4", 40200)
    assert sum(u.endswith("/api/gpu/endpoint") for u in seen) == 1


def test_falls_back_to_config_when_dashboard_down(bridge, monkeypatch):
    def fake_urlopen(req, timeout=0):
        url = req.full_url
        if url.endswith("/api/gpu/endpoint"):
            raise OSError("down")
        if "/route?" in url:
            assert url.startswith("http://9.9.9.9:10100/")
            return _Resp({"ok": True, "media_port": 10201})
        raise AssertionError(url)

    monkeypatch.setattr(bridge, "urlopen", fake_urlopen)
    assert bridge.resolve_media_port("7777") == ("9.9.9.9", 10201)
