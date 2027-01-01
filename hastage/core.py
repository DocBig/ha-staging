"""Operationen: Status, Dry-Run, Deploy, Rollback, Backups, Neustart, Log, Auto-Deploy.

Alle Funktionen geben Text über emit() aus, damit CLI und Weboberfläche denselben Kern nutzen.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import checks as chk
from .config import Config, Project
from .gitsrc import GitError, GitSource
from .haws import HAApiError, check_token, update_card_resource
from .remote import Remote, RemoteError
from .state import State

Emit = Callable[[str], None]
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
EMPTY_HASH = hashlib.sha256().hexdigest()  # Ordner ohne relevante Dateien, z. B. nur .DS_Store
BACKUP_RE = re.compile(r"^\d{8}-\d{6}$")


class StageError(Exception):
    pass


@dataclass
class SyncResult:
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    new_dirs: list[str] = field(default_factory=list)
    rc: int = 0
    src_hash: str | None = None

    def summary(self) -> str:
        return (f"{len(self.new)} neu, {len(self.changed)} geändert, "
                f"{len(self.deleted)} gelöscht")

    @property
    def empty(self) -> bool:
        return not (self.new or self.changed or self.deleted or self.new_dirs)


class Stage:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.g = cfg.general
        (self.g.state_dir / "locks").mkdir(parents=True, exist_ok=True)
        (self.g.state_dir / "backups").mkdir(parents=True, exist_ok=True)
        self.state = State(self.g.state_dir)

    # ------------------------------------------------------------------ Hilfen
    def project(self, name: str) -> Project:
        try:
            return self.cfg.projects[name]
        except KeyError:
            known = ", ".join(sorted(self.cfg.projects)) or "keine"
            raise StageError(f"Unbekanntes Projekt '{name}' (bekannt: {known})") from None

    def remote(self, p: Project) -> Remote:
        return Remote(self.cfg.targets[p.target])

    def backup_root(self, p: Project) -> Path:
        return self.g.state_dir / "backups" / p.name

    @contextmanager
    def lock(self, name: str) -> Iterator[None]:
        path = self.g.state_dir / "locks" / f"{name}.lock"
        with open(path, "w") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StageError(f"Für '{name}' läuft bereits ein Vorgang") from None
            yield

    def run_checks(self, p: Project, src: Path, emit: Emit) -> bool:
        ok = True
        for c in chk.validate(p, src, self.g.marker):
            emit(f"  [{'OK' if c.ok else 'FEHLER'}] {c.name}" + (f": {c.detail}" if c.detail else ""))
            ok &= c.ok
        return ok

    # ------------------------------------------------------------------ Status
    def status(self, p: Project) -> dict:
        src_ok = p.source.is_dir() and any(p.source.iterdir())
        src_hash = chk.tree_hash(p.source, self.g.marker) if src_ok else None
        last = self.state.last_deploy(p.name)
        last_ev = self.state.last_event(p.name)
        state_ev = self.state.state_event(p.name)
        if not src_ok:
            state = "leer"
        elif state_ev and not state_ev["ok"]:
            state = "fehler"
        elif not last:
            state = "unbekannt"
        elif last["src_hash"] == src_hash:
            state = "synchron"
        else:
            state = "geändert"
        backups = self.backups(p)
        return {
            "name": p.name, "type": p.type, "target": p.target, "state": state,
            "dest": p.dest, "source": str(p.source),
            "src_hash": src_hash, "deployed_hash": last["src_hash"] if last else None,
            "last_deploy": last["ts"] if last else None,
            "last_event": dict(last_ev) if last_ev else None,
            "error": state_ev["summary"] if state == "fehler" else "",
            "git": self._git_info(p, src_hash, last),
            "backups": len(backups), "latest_backup": backups[0] if backups else None,
            "marker": (p.source / self.g.marker).exists(),
        }

    # ------------------------------------------------------------------ Git
    def active_branch(self, p: Project) -> str:
        """Zuletzt gewählter Test-Zweig, sonst der Standard aus der Projektdatei."""
        pull = self.state.last_pull(p.name)
        return (pull["test_branch"] if pull else "") or p.branch

    def branches(self, p: Project) -> list[str]:
        return GitSource(self.cfg, p).branches()

    def _git_info(self, p: Project, src_hash: str | None, last) -> dict | None:
        if not p.repo:
            return None
        pull = self.state.last_pull(p.name)
        known = {EMPTY_HASH, pull["src_hash"] if pull else None, last["src_hash"] if last else None}
        return {
            "repo": p.repo, "branch": self.active_branch(p), "default_branch": p.branch, "path": p.path,
            "test": self.active_branch(p) != p.branch,
            "sha": pull["sha"] if pull else None, "subject": pull["subject"] if pull else "",
            "commit_ts": pull["commit_ts"] if pull else None, "pulled": pull["ts"] if pull else None,
            # Staging entspricht genau dem abgerufenen Commit
            "exact": bool(pull and pull["src_hash"] == src_hash),
            # Inhalt, der weder aus Git kam noch je deployt wurde: ginge beim Abruf verloren
            "modified": src_hash is not None and src_hash not in known,
        }

    def pull(self, p: Project, emit: Emit, force: bool = False, branch: str | None = None) -> bool:
        """Stand eines Zweigs ins Staging holen. HA bleibt unberührt. True, wenn sich das Staging ändert.
        branch: gilt ab jetzt für dieses Projekt; None = zuletzt gewählter Zweig."""
        src = GitSource(self.cfg, p, branch or self.active_branch(p))
        test = src.branch if src.branch != p.branch else ""
        label = f" (Test-Zweig {test})" if test else ""
        with self.lock(p.name):
            emit(f"== Abruf {p.name} <- {p.repo} ({src.branch}, {p.path})")
            if test:
                emit(f"  Test-Zweig, Standard ist {p.branch}")
            tmp = old = None
            try:
                c = src.fetch()
                emit(f"  Commit {c.label} vom {c.ts}")
                p.source.parent.mkdir(parents=True, exist_ok=True)
                # Neben dem Ziel, damit der Wechsel ein reines Umbenennen ist
                tmp = Path(tempfile.mkdtemp(prefix=f".{p.source.name}.pull-", dir=p.source.parent))
                tmp.chmod(0o755)
                src.export(c, tmp, self.g.marker, emit)
                emit("Prüfungen:")
                if not self.run_checks(p, tmp, emit):
                    raise StageError(f"Prüfung von Commit {c.sha[:8]} fehlgeschlagen – Staging unverändert")
                new_hash = chk.tree_hash(tmp, self.g.marker)

                has_src = p.source.is_dir() and any(p.source.iterdir())
                cur_hash = chk.tree_hash(p.source, self.g.marker) if has_src else None
                if cur_hash == new_hash:
                    self.state.set_pull(p.name, c.sha, c.subject, c.ts, new_hash, test)
                    emit("Ergebnis: Staging ist bereits auf diesem Stand")
                    return False
                info = self._git_info(p, cur_hash, self.state.last_deploy(p.name))
                if info["modified"]:
                    if not force:
                        raise StageError("Im Staging liegen Änderungen, die nicht aus Git stammen – "
                                         "Staging unverändert. Überschreiben: stage pull --force "
                                         "oder in der Weboberfläche bestätigen")
                    emit("  Änderungen im Staging, die nicht aus Git stammen, werden überschrieben")
                res = self._compare(p.source if has_src else None, tmp)

                if p.source.exists():
                    old = Path(tempfile.mkdtemp(prefix=f".{p.source.name}.old-", dir=p.source.parent))
                    os.rename(p.source, old / "src")
                try:
                    os.rename(tmp, p.source)
                except OSError:
                    if old:
                        os.rename(old / "src", p.source)
                    raise
                self.state.set_pull(p.name, c.sha, c.subject, c.ts, new_hash, test)
                self.state.add_event(p.name, "pull", True, f"Commit {c.label}{label}: {res.summary()}")
                emit(f"Ergebnis: Staging aktualisiert ({res.summary()}), HA unverändert")
                return True
            except (StageError, GitError, OSError) as e:
                self.state.add_event(p.name, "pull", False, str(e))
                if isinstance(e, OSError):
                    raise StageError(f"Abruf fehlgeschlagen: {e}") from e
                raise
            finally:
                for d in (tmp, old):
                    # Alten Stand nie löschen, falls er nicht ersetzt werden konnte
                    if d and (d is tmp or p.source.exists()):
                        shutil.rmtree(d, ignore_errors=True)

    def _compare(self, before: Path | None, after: Path) -> SyncResult:
        a = {f.as_posix() for f in chk.iter_files(before, self.g.marker)} if before else set()
        b = {f.as_posix() for f in chk.iter_files(after, self.g.marker)}
        return SyncResult(new=sorted(b - a), deleted=sorted(a - b), changed=[
            f for f in sorted(a & b) if (before / f).read_bytes() != (after / f).read_bytes()])

    # ------------------------------------------------------------------ rsync
    def _sync(self, p: Project, src: Path, emit: Emit, dry: bool, delete: bool) -> SyncResult:
        r = self.remote(p)
        args = ["rsync", "-rlt", "--checksum", "--chmod=D755,F644", "--delay-updates",
                "--out-format=%i %n%L", "-e", r.rsh(), "--rsync-path", r.rsync_path]
        if dry:
            args.append("--dry-run")
        if delete:
            args += ["--delete", "--delete-delay", f"--max-delete={p.max_delete}"]
        args += chk.rsync_excludes(self.g.marker)
        args += [f"{src}/", f"{r.login}:{r.path(p.dest)}/"]

        res = SyncResult()

        def parse(line: str) -> None:
            if line.startswith("*deleting"):
                name = line[len("*deleting"):].strip()
                res.deleted.append(name)
                emit(f"  - gelöscht   {name}")
                return
            m = re.match(r"^([<>ch.*][fdLDS][^ ]{9}) (.+)$", line)
            if not m:
                if line.strip():
                    emit(f"  {line}")
                return
            code, name = m.groups()
            if name in ("./", "."):
                return
            if code[1] == "d":
                if code.startswith("cd+"):
                    res.new_dirs.append(name)
                    emit(f"  + Ordner     {name}")
                return
            if code[0] in "<>":
                if code[2:5] == "+++":
                    res.new.append(name)
                    emit(f"  + neu        {name}")
                else:
                    res.changed.append(name)
                    emit(f"  ~ geändert   {name}")

        res.rc = r.stream(args, parse)
        if res.rc == 25:
            raise StageError(f"Abgebrochen: mehr als {p.max_delete} Löschungen. "
                             "Dry-Run prüfen, ggf. max_delete erhöhen.")
        if res.rc not in (0, 24):  # 24: Dateien während der Übertragung verschwunden
            raise StageError(f"rsync Exit-Code {res.rc}")
        return res

    def _dest_missing(self, p: Project) -> bool:
        r = self.remote(p)
        return not r.ok(f"test -d {r.q(r.path(p.dest))}")

    def _ensure_parent(self, p: Project) -> None:
        r = self.remote(p)
        parent = r.path(p.dest).rsplit("/", 1)[0]
        if r.ok(f"test -d {r.q(parent)}"):
            return
        if p.type == "integration" and not parent.endswith("/custom_components"):
            raise StageError(f"Unerwarteter Elternordner {parent}")
        res = r.run(f"mkdir -p {r.q(parent)}")
        if res.returncode != 0:
            raise StageError(f"Konnte {parent} nicht anlegen: {res.stderr.strip()}")

    def _preview_new(self, p: Project, emit: Emit) -> SyncResult:
        """Ziel existiert noch nicht: alles wäre neu (ohne rsync, das bräuchte den Elternordner)."""
        res = SyncResult()
        emit(f"  Ziel {self.remote(p).path(p.dest)} existiert noch nicht – wird angelegt")
        for rel in chk.iter_files(p.source, self.g.marker):
            res.new.append(rel.as_posix())
            emit(f"  + neu        {rel.as_posix()}")
        return res

    # ------------------------------------------------------------------ Backups
    def backups(self, p: Project) -> list[str]:
        root = self.backup_root(p)
        if not root.is_dir():
            return []
        return sorted((d.name for d in root.iterdir()
                       if d.is_dir() and not d.is_symlink() and BACKUP_RE.match(d.name)),
                      reverse=True)

    def _backup(self, p: Project, emit: Emit, set_latest: bool = True) -> str | None:
        r = self.remote(p)
        dest = r.path(p.dest)
        if not r.ok(f"test -d {r.q(dest)}"):
            emit("  Kein bisheriger Stand auf HA – kein Backup nötig")
            return None
        root = self.backup_root(p)
        root.mkdir(parents=True, exist_ok=True)
        # Nie in ein vorhandenes Backup schreiben: Der Name ist nur sekundengenau
        while (bdir := root / (ts := datetime.now().strftime("%Y%m%d-%H%M%S"))).exists():
            time.sleep(0.1)
        args = ["rsync", "-rlt", "--checksum", "-e", r.rsh(), "--rsync-path", r.rsync_path]
        latest = root / "latest"
        if latest.is_dir():
            args.append(f"--link-dest={latest.resolve()}/")
        args += chk.rsync_excludes(self.g.marker)
        args += [f"{r.login}:{dest}/", f"{bdir}/"]
        rc = r.stream(args, lambda line: emit(f"  {line}") if line.strip() else None)
        if rc not in (0, 24):
            shutil.rmtree(bdir, ignore_errors=True)
            raise StageError(f"Backup fehlgeschlagen (rsync {rc}) – kein Deploy")
        if set_latest:
            tmp = root / ".latest.tmp"
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
            tmp.symlink_to(ts)
            os.replace(tmp, latest)
        emit(f"  Backup: {bdir}" + ("" if set_latest else " (vor Rollback, latest bleibt)"))
        return ts

    def _prune(self, p: Project, keep_also: str | None, emit: Emit) -> None:
        link = self.backup_root(p) / "latest"
        latest = os.readlink(link) if link.is_symlink() else None
        for old in self.backups(p)[p.keep_backups:]:
            if old in (keep_also, latest):
                continue
            shutil.rmtree(self.backup_root(p) / old, ignore_errors=True)
            emit(f"  Altes Backup entfernt: {old}")

    def resolve_backup(self, p: Project, which: str) -> Path:
        root = self.backup_root(p)
        if which == "latest":
            link = root / "latest"
            if not link.is_symlink():
                raise StageError(f"Kein Backup für {p.name} vorhanden")
            which = os.readlink(link)
        if not BACKUP_RE.match(which):
            raise StageError(f"Ungültiger Backup-Name '{which}'")
        path = root / which
        if not path.is_dir():
            raise StageError(f"Backup {which} nicht gefunden")
        return path

    # ------------------------------------------------------------------ Aktionen
    def dry_run(self, p: Project, emit: Emit, delete: bool = True) -> SyncResult:
        with self.lock(p.name):
            emit(f"== Dry-Run {p.name} ({p.type}) -> {p.target}:{p.dest}")
            emit("Prüfungen:")
            if not self.run_checks(p, p.source, emit):
                self.state.add_event(p.name, "dry-run", False, "Prüfung fehlgeschlagen")
                raise StageError("Prüfung fehlgeschlagen – siehe oben")
            src_hash = chk.tree_hash(p.source, self.g.marker)
            self.remote(p).preflight()
            emit("Änderungen auf HA:")
            if self._dest_missing(p):
                res = self._preview_new(p, emit)
            else:
                res = self._sync(p, p.source, emit, dry=True, delete=delete)
            if res.empty:
                emit("  keine")
            emit(f"Ergebnis: {res.summary()}")
            # Ohne Änderungen (und mit --delete) ist belegt, dass HA dem Staging entspricht
            res.src_hash = src_hash
            proof = src_hash if (res.empty and delete) else None
            self.state.add_event(p.name, "dry-run", True,
                                 res.summary() + (" – HA entspricht Staging" if proof else ""),
                                 src_hash=proof)
            return res

    def deploy(self, p: Project, emit: Emit, delete: bool = True, backup: bool = True,
               restart: str = "no", rollback_from: str | None = None,
               expect_hash: str | None = None) -> SyncResult:
        """restart: 'no' | 'defer' (nur vormerken) | 'now' (vormerken und ausführen).
        expect_hash: nur deployen, wenn das Staging noch diesem (im Dry-Run gesehenen) Stand entspricht."""
        action = "rollback" if rollback_from else "deploy"
        src = self.resolve_backup(p, rollback_from) if rollback_from else p.source
        with self.lock(p.name):
            emit(f"== {action.capitalize()} {p.name} ({p.type}) -> {p.target}:{p.dest}"
                 + (f" aus Backup {src.name}" if rollback_from else ""))
            emit("Prüfungen:")
            if not self.run_checks(p, src, emit):
                self.state.add_event(p.name, action, False, "Prüfung fehlgeschlagen")
                raise StageError("Prüfung fehlgeschlagen – nichts geändert")
            src_hash = chk.tree_hash(src, self.g.marker)
            if expect_hash and src_hash != expect_hash:
                raise StageError("Das Staging hat sich seit dem Dry-Run geändert – bitte neuen Dry-Run ausführen")
            r = self.remote(p)
            r.preflight()
            self._ensure_parent(p)

            bts = None
            if backup:
                emit("Backup des HA-Stands:")
                bts = self._backup(p, emit, set_latest=not rollback_from)

            emit("Übertragung:")
            try:
                res = self._sync(p, src, emit, dry=False, delete=delete)
            except StageError as e:
                self.state.add_event(p.name, action, False, str(e), bts)
                raise
            if res.empty:
                emit("  keine Änderungen")
            summary = res.summary()
            pull = self.state.last_pull(p.name) if p.repo else None
            if pull and pull["src_hash"] == src_hash:
                summary += f", Commit {pull['sha'][:8]}"
                if self.active_branch(p) != p.branch:
                    summary += f" (Test-Zweig {self.active_branch(p)})"

            if p.type == "card" and p.resource == "update":
                emit("Lovelace-Ressource:")
                try:
                    url = update_card_resource(self.cfg.targets[p.target], p.resource_url,
                                               src_hash[:8], lambda s: emit(f"  {s}"))
                    summary += f", Ressource {url.rsplit('?', 1)[-1]}"
                except HAApiError as e:
                    emit(f"  WARNUNG: {e}")
                    emit("  Dateien sind deployt – Browser-Cache ggf. mit Strg+F5 leeren")
                    summary += ", Ressource NICHT aktualisiert"

            self.state.add_event(p.name, action, True, summary, bts, src_hash)
            if bts:
                self._prune(p, keep_also=src.name if rollback_from else None, emit=emit)
            emit(f"Ergebnis: {summary}" + (f", Backup {bts}" if bts else ""))

        if p.needs_restart and not res.empty and restart in ("defer", "now"):
            self.state.mark_restart(p.name)
            emit("Neustart vorgemerkt")
        if restart == "now" and self.state.pending_restart():
            self.restart(emit)
        elif p.needs_restart and not res.empty and restart == "no":
            emit("Hinweis: Änderungen wirken erst nach einem Neustart (stage restart)")
        return res

    def _core_back(self, t, emit: Emit, wait: int = 240) -> bool:
        """Nach dem Neustart-Befehl warten, bis HA Core wieder antwortet."""
        r = Remote(t)
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                if t.ha_url:
                    v = check_token(t)
                    emit(f"  HA antwortet wieder (Core {v})")
                    return True
                if r.run("ha core info >/dev/null", timeout=30).returncode == 0:
                    emit("  HA antwortet wieder")
                    return True
            except (HAApiError, subprocess.TimeoutExpired, OSError):
                pass
            time.sleep(5)
        return False

    def restart(self, emit: Emit, force: bool = False) -> bool:
        rows = self.state.pending_restart()
        pending = {row["project"]: row["ts"] for row in rows}
        if not pending and not force:
            emit("Kein Neustart vorgemerkt")
            return True
        by_target: dict[str, list[str]] = {}
        for n in pending:
            if n in self.cfg.projects:
                by_target.setdefault(self.cfg.projects[n].target, []).append(n)
        if not by_target:
            by_target = {next(iter(self.cfg.targets)): []}
        done: dict[str, str] = {}
        ok_all = True
        with self.lock("_restart"):
            for tname, names in sorted(by_target.items()):
                t = self.cfg.targets[tname]
                r = Remote(t)
                label = ", ".join(names) or "ohne Vormerkung"

                def fail(msg: str) -> None:
                    emit(f"  {msg}")
                    for n in names or ["_restart"]:
                        self.state.add_event(n, "restart", False, msg)

                emit(f"== Neustart {tname} ({label})")
                emit("  ha core check …")
                try:
                    c = r.run("ha core check", timeout=300)
                except subprocess.TimeoutExpired:
                    fail("ha core check: keine Antwort nach 300 s – KEIN Neustart")
                    ok_all = False
                    continue
                if c.returncode != 0:
                    out = (c.stdout + c.stderr).strip()
                    if out:
                        emit("  " + out.replace("\n", "\n  "))
                    fail("Konfigurationsprüfung fehlgeschlagen – KEIN Neustart")
                    ok_all = False
                    continue
                emit("  ha core restart … (dauert meist 1–2 Minuten)")
                started = time.time()
                try:
                    c = r.run("ha core restart", timeout=900)
                    rc, out = c.returncode, (c.stderr or c.stdout).strip()
                except subprocess.TimeoutExpired:
                    rc, out = -1, "keine Rückmeldung nach 900 s"
                if rc != 0:
                    emit(f"  Neustart-Befehl meldet: {out or rc} – prüfe, ob HA wieder läuft …")
                    if not self._core_back(t, emit):
                        fail(f"Neustart fehlgeschlagen: {out or rc}")
                        ok_all = False
                        continue
                emit(f"  Neustart ausgeführt ({int(time.time() - started)} s)")
                for n in names or ["_restart"]:
                    self.state.add_event(n, "restart", True, "ha core check OK, Neustart")
                done.update({n: pending[n] for n in names})
        self.state.clear_restart(done)
        return ok_all

    def log(self, p: Project, lines: int, emit: Emit) -> None:
        r = self.remote(p)
        needle = r.q(p.log_filter)
        res = r.run(f"ha core logs 2>/dev/null | grep -i -F -- {needle} | tail -n {int(lines)}",
                    timeout=60)
        out = ANSI.sub("", res.stdout).strip()
        emit(out if out else f"Keine Log-Einträge zu '{p.log_filter}'")

    def auto(self, emit: Emit) -> int:
        """Alle Projekte mit Marker-Datei deployen (Timer). Gibt Anzahl Fehler zurück."""
        errors = 0
        for p in self.cfg.projects.values():
            marker = p.source / self.g.marker
            if not marker.exists():
                continue
            try:
                self.deploy(p, emit, restart="defer")
                marker.unlink(missing_ok=True)
            except (StageError, RemoteError) as e:
                emit(f"FEHLER {p.name}: {e}")
                errors += 1
        if self.g.auto_restart and self.state.pending_restart():
            if not self.restart(emit):
                errors += 1
        return errors

    def check(self, emit: Emit) -> bool:
        ok = True
        emit(f"Konfiguration: {self.cfg.path} OK, {len(self.cfg.projects)} Projekte")
        for t in self.cfg.targets.values():
            emit(f"Ziel {t.name} ({t.user}@{t.host}:{t.port}):")
            try:
                Remote(t).preflight()
                emit("  SSH und rsync OK")
            except RemoteError as e:
                emit(f"  FEHLER: {e}")
                ok = False
            if t.ha_url:
                try:
                    emit(f"  HA-API OK, Core {check_token(t)}")
                except HAApiError as e:
                    emit(f"  HA-API: {e}")
                    if any(p.type == "card" and p.resource == "update" and p.target == t.name
                           for p in self.cfg.projects.values()):
                        ok = False
        for p in self.cfg.projects.values():
            if not p.source.is_dir():
                emit(f"Hinweis: Quellordner für {p.name} fehlt: {p.source}")
            if p.repo:
                try:
                    src = GitSource(self.cfg, p, self.active_branch(p))
                    emit(f"Git {p.name}: OK, {src.branch} steht auf {src.remote_head()[:8]}"
                         + ("" if src.branch == p.branch else f" (Test-Zweig, Standard ist {p.branch})"))
                except GitError as e:
                    emit(f"Git {p.name}: FEHLER: {e}")
                    ok = False
        return ok
