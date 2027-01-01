"""Hintergrund-Jobs mit Live-Ausgabe (SSE) und verzögertem, gebündeltem Neustart."""

from __future__ import annotations

import threading
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from ..core import Stage, StageError
from ..haws import HAApiError
from ..remote import RemoteError

KEEP_JOBS = 60


@dataclass
class Job:
    id: str
    project: str
    kind: str
    lines: list[str] = field(default_factory=list)
    done: bool = False
    ok: bool = False
    error: str = ""
    result: dict = field(default_factory=dict)
    started: float = field(default_factory=time.time)
    finished: float | None = None
    cond: threading.Condition = field(default_factory=threading.Condition, repr=False)

    def emit(self, line: str) -> None:
        with self.cond:
            self.lines.append(line)
            self.cond.notify_all()

    def finish(self, ok: bool, error: str = "") -> None:
        with self.cond:
            self.ok, self.error, self.done = ok, error, True
            self.finished = time.time()
            self.cond.notify_all()

    def public(self) -> dict:
        return {"id": self.id, "project": self.project, "kind": self.kind, "done": self.done,
                "ok": self.ok, "error": self.error, "result": self.result}


class JobManager:
    def __init__(self, stage: Stage, restart_delay: int):
        self.stage = stage
        self.restart_delay = restart_delay
        self.jobs: dict[str, Job] = {}
        self.dryruns: dict[str, dict] = {}   # letzter Dry-Run je Projekt
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._failed_deadline: float | None = None
        threading.Thread(target=self._restart_loop, daemon=True, name="restart-debounce").start()

    # ---------------------------------------------------------------- Verwaltung
    def running(self, project: str | None = None) -> list[Job]:
        with self._lock:
            return [j for j in self.jobs.values()
                    if not j.done and (project is None or j.project == project)]

    def restart_job(self) -> Job | None:
        with self._lock:
            return next((j for j in self.jobs.values() if not j.done and j.kind == "restart"), None)

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self.jobs.get(job_id)

    def start(self, project: str, kind: str, fn: Callable[[Job], None]) -> Job:
        with self._lock:
            busy = [j for j in self.jobs.values() if not j.done and
                    (j.project == project or "_restart" in (j.project, project))]
            if busy:
                raise StageError(f"Es läuft bereits ein Vorgang ({busy[0].kind} {busy[0].project})")
            job = Job(id=uuid.uuid4().hex[:12], project=project, kind=kind)
            self.jobs[job.id] = job
            for old in sorted(self.jobs.values(), key=lambda j: j.started)[:-KEEP_JOBS]:
                if old.done:
                    del self.jobs[old.id]
        threading.Thread(target=self._run, args=(job, fn), daemon=True,
                         name=f"job-{kind}-{project}").start()
        return job

    def _run(self, job: Job, fn: Callable[[Job], None]) -> None:
        try:
            fn(job)
            job.finish(True)
        except (StageError, RemoteError, HAApiError) as e:
            job.emit(f"FEHLER: {e}")
            job.finish(False, str(e))
        except Exception as e:  # noqa: BLE001 – unerwartet, aber nie den Server reißen
            job.emit("FEHLER: unerwarteter Fehler")
            job.emit(traceback.format_exc())
            job.finish(False, f"{type(e).__name__}: {e}")

    # ---------------------------------------------------------------- Aktionen
    def dry_run(self, name: str) -> Job:
        p = self.stage.project(name)

        def fn(job: Job) -> None:
            entry = {"ts": datetime.now().isoformat(timespec="seconds"), "ok": False,
                     "src_hash": None, "new": [], "changed": [], "deleted": [], "new_dirs": [], "error": ""}
            try:
                res = self.stage.dry_run(p, job.emit)
                entry.update(ok=True, src_hash=res.src_hash, new=res.new, changed=res.changed, deleted=res.deleted,
                             new_dirs=res.new_dirs)
            except Exception as e:
                entry["error"] = str(e)
                raise
            finally:
                self.dryruns[name] = entry
                job.result = entry
        return self.start(name, "dry-run", fn)

    def pull(self, name: str, force: bool, branch: str | None = None) -> Job:
        p = self.stage.project(name)

        def fn(job: Job) -> None:
            if self.stage.pull(p, job.emit, force=force, branch=branch):
                self.dryruns.pop(name, None)
        return self.start(name, "pull", fn)

    def deploy(self, name: str, restart: bool) -> Job:
        p = self.stage.project(name)
        expect = None
        if p.repo:  # Git-Projekte: nur ausrollen, was im Dry-Run zu sehen war
            expect = (self.dryruns.get(name) or {}).get("src_hash")
            if not expect:
                raise StageError("Bitte zuerst einen Dry-Run ausführen")

        def fn(job: Job) -> None:
            self.dryruns.pop(name, None)
            res = self.stage.deploy(p, job.emit, restart="defer" if restart else "no", expect_hash=expect)
            job.result = {"summary": res.summary()}
        return self.start(name, "deploy", fn)

    def rollback(self, name: str, backup: str, restart: bool) -> Job:
        p = self.stage.project(name)

        def fn(job: Job) -> None:
            self.dryruns.pop(name, None)
            res = self.stage.deploy(p, job.emit, rollback_from=backup,
                                    restart="defer" if restart else "no")
            job.result = {"summary": res.summary()}
        return self.start(name, "rollback", fn)

    def restart_now(self, auto: bool = False) -> Job:
        deadline = self.restart_deadline()

        def fn(job: Job) -> None:
            if auto:
                job.emit("Automatischer Neustart nach Ablauf der Wartezeit")
            if not self.stage.restart(job.emit):
                self._failed_deadline = deadline  # nicht endlos wiederholen
                raise StageError("Neustart nicht ausgeführt")
        return self.start("_restart", "restart", fn)

    def check(self) -> Job:
        def fn(job: Job) -> None:
            if not self.stage.check(job.emit):
                raise StageError("Prüfung meldet Probleme – siehe oben")
        return self.start("_check", "check", fn)

    # ---------------------------------------------------------------- Neustart-Debounce
    def restart_deadline(self) -> float | None:
        if self.restart_delay <= 0:
            return None
        pend = self.stage.state.pending_restart()
        if not pend:
            return None
        newest = max(datetime.fromisoformat(r["ts"]).timestamp() for r in pend)
        return newest + self.restart_delay

    def _restart_loop(self) -> None:
        while not self._stop.wait(2):
            try:
                deadline = self.restart_deadline()
                if deadline is None or time.time() < deadline:
                    continue
                if deadline == self._failed_deadline:
                    continue  # letzter Versuch scheiterte; erst neue Vormerkung abwarten
                if self.running():
                    continue  # erst wenn kein Deploy mehr läuft
                self.restart_now(auto=True)
            except StageError:
                pass
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            else:
                time.sleep(5)
