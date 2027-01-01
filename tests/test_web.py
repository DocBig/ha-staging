import re
import time

import pytest
from conftest import COMP
from fastapi.testclient import TestClient

from hastage.web.app import create_app
from hastage.web.auth import write_password


class Web:
    def __init__(self, env):
        cfg = env.load()
        cfg.web_dir.mkdir(parents=True, exist_ok=True)
        write_password(cfg.web_dir, "passwort1234")
        self.c = TestClient(create_app(cfg), base_url="https://testserver")
        assert self.c.post("/api/login", json={"password": "passwort1234"}).status_code == 200
        self.headers = {"X-CSRF-Token": re.search(r'csrf" content="([^"]+)', self.page("/"))[1]}

    def page(self, url):
        r = self.c.get(url)
        assert r.status_code == 200
        return r.text

    def act(self, path, body=None):
        r = self.c.post("/api/projects/" + path, json=body or {}, headers=self.headers)
        if r.status_code != 200:
            return r.status_code
        for _ in range(400):
            job = self.c.get("/api/jobs/" + r.json()["job"]).json()
            if job["done"]:
                return job["ok"]
            time.sleep(0.05)
        raise AssertionError("Vorgang wird nicht fertig")

    def deploy_locked(self, name):
        return "disabled" in re.search(r'<button[^>]*data-action="deploy"[^>]*>', self.page(f"/p/{name}"))[0]


@pytest.fixture
def web(env):
    return Web(env)


def test_git_project_needs_matching_dry_run(env, web):
    assert web.act("demo/pull") is True
    assert web.deploy_locked("demo") and web.act("demo/deploy") == 409
    assert web.act("demo/dryrun") is True and not web.deploy_locked("demo")
    (env.staging / "integrations/demo/__init__.py").write_text("HAND = 1\n")
    assert web.deploy_locked("demo") and web.act("demo/deploy") is False
    assert not (env.ha / "custom_components/demo").exists()
    assert web.act("demo/pull") is True or web.act("demo/pull", {"force": True}) is True
    assert web.act("demo/dryrun") is True and web.act("demo/deploy") is True
    assert (env.ha / "custom_components/demo/__init__.py").read_text() == "A = 1\n"


def test_pull_asks_before_overwriting(env, web):
    web.act("demo/pull")
    (env.staging / "integrations/demo/__init__.py").write_text("HAND = 1\n")
    env.push("Zwei", {COMP + "__init__.py": "A = 2\n"})
    assert 'data-modified="1"' in web.page("/")
    assert web.act("demo/pull") is False
    assert web.act("demo/pull", {"force": True}) is True


def test_branch_selection(env, web):
    web.act("demo/pull")
    env.push("Test", {COMP + "__init__.py": "A = 9\n"}, "feature/x")
    d = web.c.get("/api/projects/demo/branches").json()
    assert d == {"branches": ["main", "feature/x"], "active": "main", "default": "main"}
    assert web.act("demo/dryrun") is True
    assert web.act("demo/pull", {"branch": "--x"}) == 400 and web.act("demo/pull", {"branch": ["a"]}) == 400
    assert web.act("demo/pull", {"branch": "feature/x"}) is True
    assert web.deploy_locked("demo")  # anderer Zweig: neuer Dry-Run nötig
    assert "Test-Zweig feature/x" in web.page("/p/demo") and "feature/x" in web.page("/")
    assert web.c.get("/api/projects/smb_only/branches").status_code == 400


def test_smb_project_deploys_without_dry_run(env, web):
    s = env.staging / "integrations/smb_only"
    s.mkdir(parents=True)
    (s / "manifest.json").write_text('{"domain": "smb_only", "version": "1"}')
    (s / "__init__.py").write_text("")
    assert web.act("smb_only/pull") == 400
    assert not web.deploy_locked("smb_only") and web.act("smb_only/deploy") is True


def test_access_control(web):
    assert web.c.post("/api/projects/demo/pull").status_code == 403
    fresh = TestClient(web.c.app, base_url="https://testserver")
    assert fresh.get("/api/status").status_code == 401
    assert fresh.post("/api/projects/demo/deploy").status_code == 401


def test_pages_render(web):
    for url in ("/", "/p/demo", "/p/my-card", "/history", "/settings"):
        web.page(url)
