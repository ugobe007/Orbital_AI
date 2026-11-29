import importlib
import sys
import types

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_no_plugins_by_default(monkeypatch):
    monkeypatch.delenv("ORBITAL_PLUGINS", raising=False)
    from orbital_cloud import plugins
    importlib.reload(plugins)
    app = FastAPI()
    plugins.load(app)
    r = TestClient(app).get("/api/plugins")
    assert r.json() == {"plugins": [], "scripts": []}


def test_plugin_loads_and_bad_plugin_is_skipped(monkeypatch):
    mod = types.ModuleType("demo_addon")

    def setup(app):
        @app.get("/api/demo-addon")
        async def hi():
            return {"hi": True}
        return {"scripts": ["/plugins/demo/x.js"]}

    mod.setup = setup
    monkeypatch.setitem(sys.modules, "demo_addon", mod)
    monkeypatch.setenv("ORBITAL_PLUGINS", "demo_addon, does_not_exist")
    from orbital_cloud import plugins
    importlib.reload(plugins)
    app = FastAPI()
    plugins.load(app)
    c = TestClient(app)
    assert c.get("/api/demo-addon").json() == {"hi": True}
    assert c.get("/api/plugins").json() == {"plugins": ["demo_addon"], "scripts": ["/plugins/demo/x.js"]}
