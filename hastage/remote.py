"""SSH/rsync zur HA-OS-VM (Advanced SSH & Web Terminal)."""

from __future__ import annotations

import posixpath
import shlex
import subprocess
from collections.abc import Callable

from .config import Target

Emit = Callable[[str], None]


class RemoteError(Exception):
    pass


class Remote:
    def __init__(self, t: Target):
        self.t = t

    @property
    def login(self) -> str:
        return f"{self.t.user}@{self.t.host}"

    def ssh_args(self) -> list[str]:
        return [
            "ssh", "-p", str(self.t.port), "-i", str(self.t.ssh_key),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.t.known_hosts}",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
        ]

    def rsh(self) -> str:
        return " ".join(shlex.quote(a) for a in self.ssh_args())

    @property
    def rsync_path(self) -> str:
        return f"{self.t.remote_sudo} rsync".strip()

    def path(self, rel: str) -> str:
        return posixpath.join(self.t.config_dir, rel)

    def run(self, command: str, timeout: int = 120) -> subprocess.CompletedProcess:
        cmd = f"{self.t.remote_sudo} {command}".strip()
        return subprocess.run(self.ssh_args() + [self.login, cmd], capture_output=True,
                              text=True, errors="replace", timeout=timeout)

    def ok(self, command: str) -> bool:
        return self.run(command).returncode == 0

    def preflight(self) -> None:
        r = self.run("command -v rsync >/dev/null && echo ok")
        if r.returncode != 0 or "ok" not in r.stdout:
            msg = (r.stderr or r.stdout).strip().splitlines()
            raise RemoteError(
                "SSH zu HA fehlgeschlagen oder rsync fehlt (Advanced SSH: packages: [rsync])"
                + (f": {msg[-1]}" if msg else ""))

    def stream(self, args: list[str], emit: Emit) -> int:
        """Prozess starten und Ausgabe zeilenweise weiterreichen."""
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", bufsize=1) as p:
            assert p.stdout is not None
            for line in p.stdout:
                emit(line.rstrip("\n"))
        return p.returncode

    def q(self, path: str) -> str:
        return shlex.quote(path)
