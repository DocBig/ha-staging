import os
import subprocess
from pathlib import Path

import pytest
from gitserver import GitServer

from hastage import config
from hastage.core import Stage

COMP = "custom_components/demo/"
TOKEN = "geheim123"


@pytest.fixture(scope="session")
def cert(tmp_path_factory):
    d = tmp_path_factory.mktemp("tls")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-days", "2", "-nodes", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", str(d / "k.pem"), "-out", str(d / "c.pem")], check=True, capture_output=True)
    return d


class Env:
    """Git-Server, Staging und HA-Ziel in einem Temp-Ordner; ssh ist eine Attrappe."""

    def __init__(self, root: Path, srv: GitServer):
        self.root, self.srv = root, srv
        self.work, self.ha, self.staging = root / "work", root / "ha", root / "staging"
        self.projects = root / "etc/projects.d"
        self.token = root / "token"
        self.out: list[str] = []
        for d in (self.projects, self.staging, root / "state", self.ha / "custom_components", self.ha / "www"):
            d.mkdir(parents=True)
        self.token.write_text(TOKEN + "\n")
        self.bare = root / "srv/me/demo.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.bare)], check=True)
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        (root / "etc/config.toml").write_text(f'''
[general]
user = "x"
staging_root = "{self.staging}"
state_dir = "{root}/state"
[targets.prod]
host = "ha"
ssh_key = "/x"
known_hosts = "/x"
config_dir = "{self.ha}"
[git]
url = "{srv.url}"
token_file = "{self.token}"
[web]
restart_delay = 0
''')
        self.add_project("demo", "integration", f'repo = "{self.repo}"')
        self.add_project("my-card", "card", f'repo = "{self.repo}"\npath = "my-card.js"\nresource = "off"')
        self.add_project("smb_only", "integration")
        self.push("Erster Stand", {COMP + "manifest.json": '{"domain": "demo", "version": "1"}',
                                   COMP + "__init__.py": "A = 1\n", COMP + "sub/ä b.py": "x = 1\n",
                                   COMP + "DEPLOY_READY": "", "my-card.js": "js", "README.md": "nicht deployen"})

    @property
    def repo(self) -> str:
        return f"{self.srv.url}/me/demo.git"

    def add_project(self, name, typ, extra=""):
        (self.projects / f"{name}.toml").write_text(f'name = "{name}"\ntype = "{typ}"\n{extra}\n')

    def load(self):
        return config.load(self.root / "etc/config.toml")

    def stage(self) -> Stage:
        return Stage(self.load())

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", "-C", str(self.work), *args],
                       check=True, capture_output=True)

    def push(self, msg, files, branch="main"):
        for name, text in files.items():
            f = self.work / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", msg)
        self.git("push", "-qf", str(self.bare), f"HEAD:refs/heads/{branch}")


@pytest.fixture
def env(tmp_path, cert, monkeypatch):
    monkeypatch.setenv("PATH", f"{Path(__file__).parent / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GIT_SSL_CAINFO", str(cert / "c.pem"))
    srv = GitServer(tmp_path / "srv", cert / "c.pem", cert / "k.pem", TOKEN)
    yield Env(tmp_path, srv)
    srv.stop()
