"""Konfiguration: /etc/ha-staging/config.toml und projects.d/*.toml (nur stdlib, tomllib)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG = Path(os.environ.get("HASTAGE_CONFIG", "/etc/ha-staging/config.toml"))

PROJECT_TYPES = ("integration", "card")
SAFE_REL = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
REPO_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:\d+)?(/[A-Za-z0-9._~-]+)+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/+#@=-]*$")
SAFE_ABS = re.compile(r"^/[A-Za-z0-9._/-]*$")
NAME_RE = {
    # HA-Domains: Kleinbuchstaben, Ziffern, Unterstrich
    "integration": re.compile(r"^[a-z0-9_]+$"),
    "card": re.compile(r"^[a-z0-9][a-z0-9._-]*$"),
}


class ConfigError(Exception):
    pass


@dataclass
class Target:
    name: str
    host: str
    port: int
    user: str
    ssh_key: Path
    known_hosts: Path
    config_dir: str = "/config"
    remote_sudo: str = ""
    ha_url: str = ""
    token_file: Path | None = None
    verify_tls: bool = True


@dataclass
class General:
    user: str
    staging_root: Path
    state_dir: Path
    projects_dir: Path
    keep_backups: int = 10
    max_delete: int = 50
    marker: str = "DEPLOY_READY"
    auto_restart: bool = False


@dataclass
class Project:
    name: str
    type: str
    target: str
    source: Path
    dest: str
    domain: str | None = None
    entry: str | None = None
    resource: str = "update"
    max_delete: int = 50
    keep_backups: int = 10
    file: Path | None = None
    repo: str = ""               # leer: Quelle ist der SMB-Share
    branch: str = "main"
    path: str = ""               # Ordner (oder Datei) im Repo, "." = Wurzel

    @property
    def needs_restart(self) -> bool:
        return self.type == "integration"

    @property
    def log_filter(self) -> str:
        return self.domain or self.name

    @property
    def resource_url(self) -> str:
        # www/dev/x  ->  /local/dev/x/<entry>
        rel = self.dest[len("www/"):]
        return f"/local/{rel}/{self.entry}"


@dataclass
class Web:
    listen: str = "0.0.0.0"
    port: int = 8443
    restart_delay: int = 30      # Sekunden Ruhe nach dem letzten Deploy bis zum Neustart; 0 = nie automatisch
    session_hours: int = 12
    tls: bool = True


@dataclass
class Git:
    url: str = ""                # Basis-URL, für die der Token gilt
    token_file: Path | None = None


@dataclass
class Config:
    general: General
    targets: dict[str, Target]
    projects: dict[str, Project] = field(default_factory=dict)
    path: Path = DEFAULT_CONFIG
    web: Web = field(default_factory=Web)
    git: Git = field(default_factory=Git)

    @property
    def web_dir(self) -> Path:
        return self.general.state_dir / "web"


def _req(d: dict, key: str, where: str):
    if key not in d:
        raise ConfigError(f"{where}: Schlüssel '{key}' fehlt")
    return d[key]


def _check_abs(value: str, where: str) -> str:
    if not SAFE_ABS.match(value) or "/../" in f"{value}/":
        raise ConfigError(f"{where}: unzulässiger Pfad '{value}'")
    return value


def _check_rel(value: str, where: str) -> str:
    if not SAFE_REL.match(value) or ".." in value.split("/"):
        raise ConfigError(f"{where}: unzulässiger relativer Pfad '{value}'")
    return value


def _load_target(name: str, d: dict) -> Target:
    w = f"[targets.{name}]"
    host = str(_req(d, "host", w))
    if not re.match(r"^[A-Za-z0-9.:-]+$", host) or "<" in host:
        raise ConfigError(f"{w}: host ungültig oder Platzhalter: '{host}'")
    port = int(d.get("port", 22))
    user = str(d.get("user", "root"))
    if not re.match(r"^[a-z_][a-z0-9_-]*$", user):
        raise ConfigError(f"{w}: user ungültig: '{user}'")
    sudo = str(d.get("remote_sudo", ""))
    if sudo not in ("", "sudo"):
        raise ConfigError(f"{w}: remote_sudo darf nur \"\" oder \"sudo\" sein")
    token = d.get("token_file")
    return Target(
        name=name,
        host=host,
        port=port,
        user=user,
        ssh_key=Path(_req(d, "ssh_key", w)),
        known_hosts=Path(_req(d, "known_hosts", w)),
        config_dir=_check_abs(str(d.get("config_dir", "/config")), w),
        remote_sudo=sudo,
        ha_url=str(d.get("ha_url", "")).rstrip("/"),
        token_file=Path(token) if token else None,
        verify_tls=bool(d.get("verify_tls", True)),
    )


def _check_url(value: str, where: str) -> str:
    if not REPO_RE.match(value) or ".." in value.split("/"):
        raise ConfigError(f"{where}: '{value}' muss eine https-Adresse ohne Zugangsdaten sein")
    return value


def _load_git(d: dict) -> Git:
    url = str(d.get("url", "")).rstrip("/")
    # Auch ohne Pfad gültig: https://gitea.example.lan
    if url and not re.match(r"^https://[A-Za-z0-9.-]+(:\d+)?(/[A-Za-z0-9._~-]+)*$", url):
        raise ConfigError(f"[git]: url '{url}' muss eine https-Adresse ohne Zugangsdaten sein")
    return Git(url=url, token_file=Path(_check_abs(
        str(d.get("token_file", "/etc/ha-staging/git_token")), "[git]")))


def valid_branch(name: str) -> bool:
    return bool(BRANCH_RE.match(name)) and len(name) <= 200 and ".." not in name and "//" not in name \
        and not name.endswith(("/", ".", ".lock"))


def _load_repo(d: dict, ptype: str, domain: str | None, w: str) -> tuple[str, str, str]:
    if "repo" not in d:
        for key in ("branch", "path"):
            if key in d:
                raise ConfigError(f"{w}: '{key}' gilt nur zusammen mit 'repo'")
        return "", "main", ""
    repo = _check_url(str(d["repo"]), w)
    branch = str(d.get("branch", "main"))
    if not valid_branch(branch):
        raise ConfigError(f"{w}: branch '{branch}' unzulässig")
    if "path" not in d and ptype == "card":
        raise ConfigError(f"{w}: path fehlt – Ordner oder Datei der Card im Repo, z. B. \"dist\"")
    path = str(d.get("path", f"custom_components/{domain}"))
    if path != "." and "." in path.split("/"):
        raise ConfigError(f"{w}: path '{path}' unzulässig")
    return repo, branch, _check_rel(path, w)


def _load_project(path: Path, d: dict, g: General, targets: dict[str, Target]) -> Project:
    w = path.name
    name = str(_req(d, "name", w))
    ptype = str(_req(d, "type", w))
    if ptype not in PROJECT_TYPES:
        raise ConfigError(f"{w}: type muss {' oder '.join(PROJECT_TYPES)} sein")
    if not NAME_RE[ptype].match(name):
        raise ConfigError(f"{w}: Name '{name}' ist für Typ {ptype} unzulässig")
    target = str(d.get("target", "prod"))
    if target not in targets:
        raise ConfigError(f"{w}: Ziel '{target}' ist in config.toml nicht definiert")

    sub = "integrations" if ptype == "integration" else "cards"
    source_rel = _check_rel(str(d.get("source", f"{sub}/{name}")), w)
    source = g.staging_root / source_rel

    if ptype == "integration":
        domain = str(d.get("domain", name))
        if not NAME_RE["integration"].match(domain):
            raise ConfigError(f"{w}: domain '{domain}' unzulässig")
        dest = _check_rel(str(d.get("dest", f"custom_components/{domain}")), w)
        if dest != f"custom_components/{domain}":
            raise ConfigError(f"{w}: dest muss custom_components/{domain} sein")
        entry, resource = None, "off"
    else:
        domain = None
        dest = _check_rel(str(d.get("dest", f"www/dev/{name}")), w)
        if not dest.startswith("www/") or dest == "www":
            raise ConfigError(f"{w}: dest einer Card muss unter www/ liegen")
        if dest.startswith("www/community/") and not d.get("allow_hacs_path", False):
            raise ConfigError(
                f"{w}: www/community/ wird von HACS verwaltet – anderen Pfad wählen "
                "oder allow_hacs_path = true setzen"
            )
        entry = str(d.get("entry", f"{name}.js"))
        if "/" in entry or not SAFE_REL.match(entry):
            raise ConfigError(f"{w}: entry '{entry}' unzulässig")
        resource = str(d.get("resource", "update"))
        if resource not in ("update", "off"):
            raise ConfigError(f"{w}: resource muss update oder off sein")

    repo, branch, git_path = _load_repo(d, ptype, domain, w)

    return Project(
        name=name,
        type=ptype,
        target=target,
        source=source,
        dest=dest,
        domain=domain,
        entry=entry,
        resource=resource,
        max_delete=int(d.get("max_delete", g.max_delete)),
        keep_backups=int(d.get("keep_backups", g.keep_backups)),
        file=path,
        repo=repo,
        branch=branch,
        path=git_path,
    )


def load(path: Path | None = None) -> Config:
    path = Path(path or DEFAULT_CONFIG)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"Konfiguration fehlt: {path}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None

    gd = raw.get("general", {})
    g = General(
        user=str(gd.get("user", "ha_stage")),
        staging_root=Path(_check_abs(str(gd.get("staging_root", "/srv/staging")), "[general]")),
        state_dir=Path(_check_abs(str(gd.get("state_dir", "/var/lib/ha-staging")), "[general]")),
        projects_dir=Path(str(gd.get("projects_dir", path.parent / "projects.d"))),
        keep_backups=int(gd.get("keep_backups", 10)),
        max_delete=int(gd.get("max_delete", 50)),
        marker=str(gd.get("marker", "DEPLOY_READY")),
        auto_restart=bool(gd.get("auto_restart", False)),
    )
    if not re.match(r"^[A-Za-z0-9._-]+$", g.marker):
        raise ConfigError("[general]: marker unzulässig")

    targets = {n: _load_target(n, d) for n, d in raw.get("targets", {}).items()}
    if not targets:
        raise ConfigError(f"{path}: kein [targets.*]-Abschnitt")

    wd = raw.get("web", {})
    web = Web(
        listen=str(wd.get("listen", "0.0.0.0")),
        port=int(wd.get("port", 8443)),
        restart_delay=int(wd.get("restart_delay", 30)),
        session_hours=int(wd.get("session_hours", 12)),
        tls=bool(wd.get("tls", True)),
    )
    if not re.match(r"^[0-9A-Fa-f:.]+$", web.listen):
        raise ConfigError("[web]: listen muss eine IP-Adresse sein")
    if not 1 <= web.port <= 65535 or web.restart_delay < 0 or web.session_hours < 1:
        raise ConfigError("[web]: port, restart_delay oder session_hours ungültig")

    cfg = Config(general=g, targets=targets, path=path, web=web, git=_load_git(raw.get("git", {})))
    if g.projects_dir.is_dir():
        for pf in sorted(g.projects_dir.glob("*.toml")):
            try:
                pd = tomllib.loads(pf.read_text(encoding="utf-8"))
            except tomllib.TOMLDecodeError as e:
                raise ConfigError(f"{pf}: {e}") from None
            p = _load_project(pf, pd, g, targets)
            if p.name in cfg.projects:
                raise ConfigError(f"{pf}: Projektname '{p.name}' doppelt")
            cfg.projects[p.name] = p

    # Zwei Projekte dürfen nicht auf dasselbe Ziel schreiben
    seen: dict[tuple[str, str], str] = {}
    for p in cfg.projects.values():
        key = (p.target, p.dest)
        if key in seen:
            raise ConfigError(f"Projekte '{seen[key]}' und '{p.name}' haben dasselbe Ziel {p.dest}")
        seen[key] = p.name
    return cfg
