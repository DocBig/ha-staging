"""Weboberfläche: server-gerenderte Seiten (Jinja2) plus JSON-API und SSE für Live-Ausgabe."""

from __future__ import annotations

import difflib
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .. import __version__
from .. import checks as chk
from ..config import SAFE_REL, Config, valid_branch
from ..core import Stage, StageError
from ..haws import HAApiError, check_token
from ..remote import Remote, RemoteError
from .auth import COOKIE, Auth
from .jobs import JobManager

HERE = Path(__file__).parent
STATIC = {"app.css": "text/css; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
          "icon.svg": "image/svg+xml"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
MAX_DIFF_BYTES = 512 * 1024
MAX_DIFF_LINES = 600

STATE_INFO = {
    "synchron": ("Synchron", "ok"),
    "geändert": ("Geändert", "warn"),
    "fehler": ("Fehler", "err"),
    "unbekannt": ("Abgleich offen", "info"),
    "leer": ("Staging leer", "info"),
}
ACTION_LABEL = {"deploy": "Deploy", "dry-run": "Dry-Run", "rollback": "Rollback", "pull": "Git-Abruf",
                "restart": "Neustart"}


def fmt_ts(ts: str | None, with_year: bool = False) -> str:
    if not ts:
        return "–"
    try:
        d = datetime.fromisoformat(ts)
    except ValueError:
        return ts
    return d.strftime("%d.%m.%Y %H:%M" if with_year else "%d.%m. %H:%M")


def fmt_backup(name: str) -> str:
    try:
        return datetime.strptime(name, "%Y%m%d-%H%M%S").strftime("%d.%m. %H:%M:%S")
    except ValueError:
        return name


class HAStatus:
    """Erreichbarkeit und Core-Version der Ziele, alle 60 s im Hintergrund aktualisiert."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.data: dict[str, dict] = {}
        threading.Thread(target=self._loop, daemon=True, name="ha-status").start()

    def _loop(self) -> None:
        while True:
            for t in self.cfg.targets.values():
                info = {"host": t.host, "ssh": False, "version": None, "ts": time.time()}
                try:
                    Remote(t).preflight()
                    info["ssh"] = True
                except (RemoteError, OSError):
                    pass
                if t.ha_url:
                    try:
                        info["version"] = check_token(t)
                    except (HAApiError, OSError):
                        pass
                self.data[t.name] = info
            time.sleep(60)


def create_app(cfg: Config) -> FastAPI:
    stage = Stage(cfg)
    auth = Auth(cfg.web_dir, cfg.web.session_hours)
    jobs = JobManager(stage, cfg.web.restart_delay)
    ha = HAStatus(cfg)
    env = Environment(loader=FileSystemLoader(HERE / "templates"),
                      autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
    env.filters["ts"] = fmt_ts
    env.filters["backup_ts"] = fmt_backup

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    # ------------------------------------------------------------------ Middleware
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Cache-Control"] = "no-store" if not request.url.path.startswith("/static/") else "max-age=300"
        return resp

    def session(request: Request) -> dict | None:
        return auth.read_session(request.cookies.get(COOKIE))

    def page_guard(request: Request) -> dict | Response:
        s = session(request)
        if s is None:
            return RedirectResponse("/login", status_code=303)
        return s

    def api_guard(request: Request, write: bool = False) -> dict:
        s = session(request)
        if s is None:
            raise HTTPException(401, "Nicht angemeldet")
        if write:
            if request.headers.get("x-csrf-token", "") != s["csrf"]:
                raise HTTPException(403, "CSRF-Token fehlt oder ist falsch")
            origin = request.headers.get("origin")
            if origin and origin.split("://", 1)[-1] != request.headers.get("host", ""):
                raise HTTPException(403, "Fremder Ursprung")
        return s

    def render(name: str, request: Request, sess: dict | None, **ctx) -> HTMLResponse:
        tpl = env.get_template(name)
        rj = jobs.restart_job()
        fail = stage.state.last_restart_failure()
        html = tpl.render(
            restart_job=rj.id if rj else "",
            restart_error=fail["summary"] if fail else "",
            request=request, csrf=(sess or {}).get("csrf", ""), version=__version__,
            ha=[{"name": n, **d} for n, d in ha.data.items()], targets=cfg.targets,
            pending=[r["project"] for r in stage.state.pending_restart()],
            deadline=jobs.restart_deadline(), restart_delay=cfg.web.restart_delay,
            nav=ctx.pop("nav", ""), **ctx)
        return HTMLResponse(html)

    def project_or_404(name: str):
        if name not in cfg.projects:
            raise HTTPException(404, "Unbekanntes Projekt")
        return cfg.projects[name]

    def card_info(name: str) -> dict:
        p = cfg.projects[name]
        st = stage.status(p)
        label, tone = STATE_INFO[st["state"]]
        changes = None
        dr = jobs.dryruns.get(name)
        seen = bool(dr and dr["ok"] and dr["src_hash"] == st["src_hash"])
        if seen and st["state"] == "geändert":
            n = len(dr["new"]) + len(dr["changed"]) + len(dr["deleted"])
            changes = f"{n} Datei{'en' if n != 1 else ''} geändert"
        return {**st, "label": changes or label, "tone": tone,
                "seen": seen, "deployable": seen or not p.repo,
                "resource_url": p.resource_url if p.type == "card" else None,
                "pending": name in [r["project"] for r in stage.state.pending_restart()],
                "busy": bool(jobs.running(name))}

    # ------------------------------------------------------------------ Seiten
    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if session(request):
            return RedirectResponse("/", status_code=303)
        return render("login.html", request, None, configured=auth.configured)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        s = page_guard(request)
        if isinstance(s, Response):
            return s
        cards = [card_info(n) for n in cfg.projects]
        counts = {"all": len(cards), "integration": sum(c["type"] == "integration" for c in cards),
                  "card": sum(c["type"] == "card" for c in cards)}
        return render("index.html", request, s, nav="projects", cards=cards, counts=counts,
                      history=stage.state.history(limit=8), labels=ACTION_LABEL)

    @app.get("/p/{name}", response_class=HTMLResponse)
    def project_page(request: Request, name: str):
        s = page_guard(request)
        if isinstance(s, Response):
            return s
        p = project_or_404(name)
        info = card_info(name)
        checks = chk.validate(p, p.source, cfg.general.marker)
        backups = stage.backups(p)
        link = stage.backup_root(p) / "latest"
        latest = link.readlink().name if link.is_symlink() else None
        t = cfg.targets[p.target]
        return render("project.html", request, s, nav="projects", p=p, info=info, checks=checks,
                      backups=backups, latest=latest, dryrun=jobs.dryruns.get(name),
                      target=t, remote_path=f"{t.user}@{t.host}:{t.config_dir}/{p.dest}",
                      history=stage.state.history(name, limit=10), labels=ACTION_LABEL)

    @app.get("/history", response_class=HTMLResponse)
    def history_page(request: Request):
        s = page_guard(request)
        if isinstance(s, Response):
            return s
        return render("history.html", request, s, nav="history",
                      history=stage.state.history(limit=200), labels=ACTION_LABEL)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        s = page_guard(request)
        if isinstance(s, Response):
            return s
        tokens = {n: bool(t.token_file and t.token_file.is_file() and t.token_file.stat().st_size)
                  for n, t in cfg.targets.items()}
        return render("settings.html", request, s, nav="settings", cfg=cfg, tokens=tokens,
                      projects=list(cfg.projects.values()))

    @app.get("/static/{name}")
    def static(name: str):
        if name not in STATIC:
            raise HTTPException(404)
        return Response((HERE / "static" / name).read_bytes(), media_type=STATIC[name])

    # ------------------------------------------------------------------ Login
    @app.post("/api/login")
    async def login(request: Request):
        ip = request.client.host if request.client else "?"
        wait = auth.locked(ip)
        if wait:
            return JSONResponse({"error": f"Zu viele Fehlversuche. Bitte {wait} s warten."}, 429)
        try:
            body = await request.json()
            pw = str(body.get("password", ""))
        except (ValueError, AttributeError):
            pw = ""
        if not auth.configured:
            return JSONResponse({"error": "Kein Passwort gesetzt: stage web-passwd"}, 503)
        if not pw or not auth.check_password(pw):
            auth.fail(ip)
            return JSONResponse({"error": "Passwort falsch"}, 401)
        cookie, _ = auth.new_session()
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE, cookie, max_age=auth.ttl, httponly=True,
                        secure=cfg.web.tls, samesite="strict", path="/")
        return resp

    @app.post("/api/logout")
    def logout(request: Request):
        api_guard(request, write=True)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # ------------------------------------------------------------------ Aktionen
    def job_response(fn):
        try:
            job = fn()
        except StageError as e:
            return JSONResponse({"error": str(e)}, 409)
        return JSONResponse({"job": job.id})

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    @app.post("/api/projects/{name}/pull")
    async def api_pull(request: Request, name: str):
        api_guard(request, write=True)
        if not project_or_404(name).repo:
            return JSONResponse({"error": "Projekt hat kein Git-Repo"}, 400)
        data = await body(request)
        branch = data.get("branch") or None
        if branch is not None and not (isinstance(branch, str) and valid_branch(branch)):
            return JSONResponse({"error": "Ungültiger Zweig"}, 400)
        return job_response(lambda: jobs.pull(name, data.get("force") is True, branch))

    @app.get("/api/projects/{name}/branches")
    def api_branches(request: Request, name: str):
        api_guard(request)
        p = project_or_404(name)
        if not p.repo:
            return JSONResponse({"error": "Projekt hat kein Git-Repo"}, 400)
        try:
            return {"branches": stage.branches(p), "active": stage.active_branch(p), "default": p.branch}
        except RemoteError as e:
            return JSONResponse({"error": str(e)}, 502)

    @app.post("/api/projects/{name}/dryrun")
    def api_dryrun(request: Request, name: str):
        api_guard(request, write=True)
        project_or_404(name)
        return job_response(lambda: jobs.dry_run(name))

    @app.post("/api/projects/{name}/deploy")
    async def api_deploy(request: Request, name: str):
        api_guard(request, write=True)
        project_or_404(name)
        data = await body(request)
        return job_response(lambda: jobs.deploy(name, bool(data.get("restart"))))

    @app.post("/api/projects/{name}/rollback")
    async def api_rollback(request: Request, name: str):
        api_guard(request, write=True)
        project_or_404(name)
        data = await body(request)
        backup = str(data.get("backup", "latest"))
        if backup != "latest" and not re.match(r"^\d{8}-\d{6}$", backup):
            return JSONResponse({"error": "Ungültiges Backup"}, 400)
        return job_response(lambda: jobs.rollback(name, backup, bool(data.get("restart", True))))

    @app.post("/api/restart")
    def api_restart(request: Request):
        api_guard(request, write=True)
        return job_response(jobs.restart_now)

    @app.post("/api/restart/discard")
    def api_restart_discard(request: Request):
        api_guard(request, write=True)
        stage.state.clear_restart()
        return JSONResponse({"ok": True})

    @app.post("/api/check")
    def api_check(request: Request):
        api_guard(request, write=True)
        return job_response(jobs.check)

    # ------------------------------------------------------------------ Lesen
    @app.get("/api/status")
    def api_status(request: Request):
        api_guard(request)
        return {"projects": [card_info(n) for n in cfg.projects],
                "pending": [r["project"] for r in stage.state.pending_restart()],
                "deadline": jobs.restart_deadline(),
                "restart_job": (jobs.restart_job().id if jobs.restart_job() else None),
                "running": [j.public() for j in jobs.running()], "ha": ha.data}

    @app.get("/api/jobs/{job_id}")
    def api_job(request: Request, job_id: str):
        api_guard(request)
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(404)
        return job.public()

    @app.get("/api/jobs/{job_id}/stream")
    def api_job_stream(request: Request, job_id: str):
        api_guard(request)
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(404)

        def gen():
            i = 0
            yield "retry: 3000\n\n"
            while True:
                with job.cond:
                    if i >= len(job.lines) and not job.done:
                        job.cond.wait(timeout=10)
                    lines, done = job.lines[i:], job.done
                for line in lines:
                    yield "data: " + json.dumps(line) + "\n\n"
                i += len(lines)
                if done and i >= len(job.lines):
                    yield "event: done\ndata: " + json.dumps(job.public()) + "\n\n"
                    return
                if not lines:
                    yield ": ping\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})

    @app.get("/api/projects/{name}/log")
    def api_log(request: Request, name: str, lines: int = 40):
        api_guard(request)
        p = project_or_404(name)
        out: list[str] = []
        try:
            stage.log(p, max(5, min(lines, 500)), out.append)
        except (RemoteError, OSError) as e:
            return JSONResponse({"error": str(e)}, 502)
        entries = []
        for raw in "\n".join(out).splitlines():
            m = re.match(r"^(\S+ \S+) (DEBUG|INFO|WARNING|ERROR|CRITICAL) \(([^)]*)\) \[([^\]]+)\] (.*)$", raw)
            if m:
                entries.append({"ts": m[1], "level": m[2], "source": m[4], "text": m[5]})
            else:
                entries.append({"ts": "", "level": "", "source": "", "text": raw})
        return {"entries": entries, "filter": p.log_filter}

    def _udiff(a: bytes | None, b: bytes | None, name: str, left: str = "HA", right: str = "Staging") -> list[str]:
        if (a and b"\0" in a) or (b and b"\0" in b):
            return ["Binärdatei – kein Text-Diff"]
        al = (a or b"").decode("utf-8", "replace").splitlines()
        bl = (b or b"").decode("utf-8", "replace").splitlines()
        d = list(difflib.unified_diff(al, bl, f"{left}/{name}", f"{right}/{name}", n=3, lineterm=""))
        if len(d) > MAX_DIFF_LINES:
            d = d[:MAX_DIFF_LINES] + [f"… gekürzt ({len(d) - MAX_DIFF_LINES} weitere Zeilen)"]
        return d or ["Keine inhaltlichen Unterschiede"]

    @app.get("/api/projects/{name}/diff")
    def api_diff(request: Request, name: str, file: str):
        api_guard(request)
        p = project_or_404(name)
        if not SAFE_REL.match(file) or ".." in file.split("/"):
            raise HTTPException(400, "Ungültiger Dateiname")
        local = p.source / file
        b = local.read_bytes()[:MAX_DIFF_BYTES] if local.is_file() else None
        r = Remote(cfg.targets[p.target])
        res = r.run(f"head -c {MAX_DIFF_BYTES} {r.q(r.path(p.dest) + '/' + file)}", timeout=30)
        if res.returncode != 0:
            a = None
        else:
            # run() liefert Text; für Diffs genügt das (Binärdateien werden oben abgefangen)
            a = res.stdout.encode()
        return {"file": file, "lines": _udiff(a, b, file)}

    @app.get("/api/projects/{name}/backupdiff")
    def api_backupdiff(request: Request, name: str, backup: str):
        api_guard(request)
        p = project_or_404(name)
        try:
            bdir = stage.resolve_backup(p, backup)
        except StageError as e:
            raise HTTPException(404, str(e)) from None
        marker = cfg.general.marker
        old = {f.as_posix() for f in chk.iter_files(bdir, marker)}
        new = {f.as_posix() for f in chk.iter_files(p.source, marker)} if p.source.is_dir() else set()
        files = []
        for f in sorted(old | new):
            a = (bdir / f).read_bytes() if f in old else None
            b = (p.source / f).read_bytes() if f in new else None
            if a == b:
                continue
            kind = "neu" if a is None else "gelöscht" if b is None else "geändert"
            files.append({"file": f, "kind": kind,
                          "lines": _udiff(a, b, f, f"Backup {bdir.name}", "Staging") if kind == "geändert" else []})
        return {"backup": bdir.name, "files": files[:200], "total": len(files)}

    return app
