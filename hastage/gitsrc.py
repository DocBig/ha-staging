"""Quelle Git: Branch-Stand holen und einen Unterordner exportieren (nur lesend, nur HTTPS)."""

from __future__ import annotations

import base64
import io
import os
import re
import subprocess
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import Config, Project, valid_branch
from .remote import RemoteError

Emit = Callable[[str], None]
SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
REF = "refs/ha-staging/head"


class GitError(RemoteError):
    pass


@dataclass
class Commit:
    sha: str
    subject: str
    ts: str

    @property
    def label(self) -> str:
        return f"{self.sha[:8]} „{self.subject}“"


class GitSource:
    def __init__(self, cfg: Config, p: Project, branch: str | None = None):
        if not p.repo:
            raise GitError(f"{p.name}: kein 'repo' in der Projektdatei")
        self.cfg = cfg
        self.p = p
        self.branch = branch or p.branch
        if not valid_branch(self.branch):
            raise GitError(f"Unzulässiger Zweig '{self.branch}'")
        self.home = cfg.general.state_dir
        self.dir = cfg.general.state_dir / "git" / f"{p.name}.git"

    def _token(self) -> str:
        """Token nur für Repos unter [git].url, damit er nie an fremde Server geht."""
        g = self.cfg.git
        if not g.url or not g.token_file or not self.p.repo.startswith(g.url + "/"):
            return ""
        try:
            token = g.token_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeDecodeError) as e:
            raise GitError(f"Git-Token {g.token_file} nicht lesbar: {e}") from None
        if token and not re.match(r"^[\x21-\x7e]+$", token):
            raise GitError(f"Git-Token in {g.token_file} enthält unzulässige Zeichen")
        return token

    def _env(self, auth: bool) -> dict[str, str]:
        # Konfiguration per Umgebung: Der Token taucht so nicht in der Prozessliste auf.
        conf = [("http.followRedirects", "false"), ("http.lowSpeedLimit", "1000"),
                ("http.lowSpeedTime", "30"), ("credential.helper", "")]
        token = self._token() if auth else ""
        if token:
            cred = base64.b64encode(f"oauth2:{token}".encode()).decode()
            conf.append((f"http.{self.cfg.git.url}/.extraHeader", f"Authorization: Basic {cred}"))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_SSL_CAINFO"}
        env.update(HOME=str(self.home), LC_ALL="C", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                   GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https", GIT_CONFIG_COUNT=str(len(conf)))
        for i, (k, v) in enumerate(conf):
            env[f"GIT_CONFIG_KEY_{i}"] = k
            env[f"GIT_CONFIG_VALUE_{i}"] = v
        return env

    def _git(self, *args: str, auth: bool = False, timeout: int = 180) -> bytes:
        try:
            r = subprocess.run(["git", *args], capture_output=True, timeout=timeout,
                               cwd=self.home, env=self._env(auth), stdin=subprocess.DEVNULL)
        except FileNotFoundError:
            raise GitError("git fehlt: apt install git ca-certificates") from None
        except subprocess.TimeoutExpired:
            raise GitError(f"git {args[0]}: keine Antwort nach {timeout} s") from None
        if r.returncode != 0:
            raise GitError(self._explain(r.stderr.decode("utf-8", "replace").strip()))
        return r.stdout

    def _explain(self, err: str) -> str:
        low = err.lower()
        if "could not read username" in low or "authentication failed" in low or "error: 403" in low:
            return (f"Zugriff auf {self.p.repo} verweigert – Token in {self.cfg.git.token_file} "
                    "und url unter [git] prüfen")
        if "couldn't find remote ref" in low:
            hint = f" – zurück zum Standard: Zweig '{self.p.branch}' wählen" if self.branch != self.p.branch else ""
            return f"Zweig '{self.branch}' gibt es in {self.p.repo} nicht{hint}"
        if "not found" in low and "repository" in low:
            return f"Repo {self.p.repo} nicht gefunden (oder ohne Token nicht sichtbar)"
        return "git: " + (err.splitlines()[-1] if err else "unbekannter Fehler")

    # ------------------------------------------------------------------ Zugriff
    def remote_head(self) -> str:
        out = self._git("ls-remote", self.p.repo, f"refs/heads/{self.branch}", auth=True, timeout=30)
        if not out:
            raise GitError(self._explain("couldn't find remote ref"))
        return out.decode().split("\t", 1)[0]

    def branches(self) -> list[str]:
        """Zweige im Repo, Standard-Zweig zuerst."""
        out = self._git("ls-remote", "--heads", self.p.repo, auth=True, timeout=30).decode("utf-8", "replace")
        names = [line.split("\trefs/heads/", 1)[1] for line in out.splitlines() if "\trefs/heads/" in line]
        return sorted((n for n in names if valid_branch(n)), key=lambda n: (n != self.p.branch, n.lower()))

    def fetch(self) -> Commit:
        if not (self.dir / "HEAD").is_file():
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            self._git("init", "-q", "--bare", str(self.dir))
        d = f"--git-dir={self.dir}"
        self._git(d, "fetch", "-q", "--depth=1", "--no-tags", self.p.repo,
                  f"+refs/heads/{self.branch}:{REF}", auth=True)
        out = self._git(d, "log", "-1", "--no-show-signature", "--format=%H%x00%s%x00%cI", REF)
        sha, subject, ts = out.decode("utf-8", "replace").strip().split("\0")
        if not SHA_RE.match(sha):
            raise GitError("git: unerwartete Commit-Kennung")
        return Commit(sha, subject, ts)

    def export(self, c: Commit, dest: Path, skip: str, emit: Emit) -> None:
        """Unterordner (oder einzelne Datei) des Commits nach dest schreiben; skip: Marker-Datei."""
        d = f"--git-dir={self.dir}"
        path = self.p.path
        tree = f"{c.sha}^{{tree}}"
        if path != ".":
            entry = self._git(d, "ls-tree", c.sha, "--", path).decode("utf-8", "replace").split()
            if not entry:
                raise GitError(f"Pfad '{path}' fehlt in Commit {c.sha[:8]}")
            mode, kind = entry[0], entry[1]
            if kind == "blob" and mode != "120000":
                name = path.rsplit("/", 1)[-1]
                (dest / name).write_bytes(self._git(d, "cat-file", "blob", f"{c.sha}:{path}"))
                return
            if kind != "tree":
                raise GitError(f"Pfad '{path}' ist weder Ordner noch normale Datei")
            tree = f"{c.sha}:{path}"
        data = self._git(d, "archive", "--format=tar", tree)
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            for m in tar:
                name = m.name.rstrip("/")
                parts = name.split("/")
                if name.startswith("/") or ".." in parts:
                    raise GitError(f"Unzulässiger Dateiname im Repo: {name}")
                if parts[0] == skip:
                    emit(f"  Übersprungen: {name} (Marker aus dem Repo zählt nicht)")
                    continue
                target = dest / name
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif m.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tar.extractfile(m)
                    assert src is not None
                    target.write_bytes(src.read())
                else:
                    emit(f"  Übersprungen: {name} (Symlink oder Sonderdatei)")
