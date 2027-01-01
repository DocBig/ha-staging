"""Kommandozeile: stage <befehl> …"""

from __future__ import annotations

import argparse
import os
import pwd
import sys

from . import __version__
from . import config as cfgmod
from .core import Stage, StageError
from .remote import RemoteError

STATE_LABEL = {
    "synchron": "synchron",
    "geändert": "GEÄNDERT",
    "fehler": "FEHLER",
    "unbekannt": "unbekannt (Dry-Run)",
    "leer": "Staging leer",
}


def emit(line: str) -> None:
    print(line, flush=True)


def drop_privileges(user: str) -> None:
    """Als root gestartet: als Sync-Nutzer neu starten (der hat keine Login-Shell)."""
    if os.geteuid() != 0:
        if pwd.getpwuid(os.geteuid()).pw_name != user:
            sys.exit(f"stage muss als {user} oder root laufen")
        return
    try:
        pwd.getpwnam(user)
    except KeyError:
        sys.exit(f"Nutzer {user} existiert nicht")
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = ["env", f"PYTHONPATH={pkg_root}", f"HASTAGE_CONFIG={cfgmod.DEFAULT_CONFIG}"]
    os.execvp("runuser", ["runuser", "-u", user, "--", *env, sys.executable, "-P", "-m", "hastage",
                          *sys.argv[1:]])


def cmd_list(st: Stage, a) -> int:
    if not st.cfg.projects:
        emit(f"Keine Projekte in {st.g.projects_dir}")
        return 0
    rows = [st.status(p) for p in st.cfg.projects.values()]
    w = max(len(r["name"]) for r in rows)
    for r in rows:
        last = r["last_deploy"].replace("T", " ") if r["last_deploy"] else "–"
        flags = " [DEPLOY_READY]" if r["marker"] else ""
        emit(f"{r['name']:<{w}}  {r['type']:<11}  {STATE_LABEL[r['state']]:<19}  "
             f"abgeglichen {last:<19}  Backups {r['backups']}{flags}")
    pend = st.state.pending_restart()
    if pend:
        emit(f"\nNeustart vorgemerkt für: {', '.join(x['project'] for x in pend)} (stage restart)")
    return 0


def cmd_status(st: Stage, a) -> int:
    p = st.project(a.project)
    s = st.status(p)
    emit(f"Projekt:        {s['name']} ({s['type']})")
    emit(f"Quelle:         {s['source']}")
    emit(f"Ziel:           {s['target']}:{st.cfg.targets[p.target].config_dir}/{s['dest']}")
    emit(f"Zustand:        {STATE_LABEL[s['state']]}")
    emit(f"Staging-Hash:   {(s['src_hash'] or '–')[:12]}")
    emit(f"Deploy-Hash:    {(s['deployed_hash'] or '–')[:12]}")
    emit(f"Abgeglichen:    {s['last_deploy'] or '–'} (Deploy, Rollback oder Dry-Run ohne Änderungen)")
    emit(f"Backups:        {s['backups']}" + (f" (latest {s['latest_backup']})" if s['latest_backup'] else ""))
    g = s["git"]
    if g:
        emit(f"Git:            {g['repo']} ({g['branch']}, {g['path']})"
             + (f" – Test-Zweig, Standard ist {g['default_branch']}" if g["test"] else ""))
        emit("Commit:         " + (f"{g['sha'][:8]} „{g['subject']}“, geholt {g['pulled']}" if g["sha"] else "–")
             + (" – Staging weicht davon ab" if g["sha"] and not g["exact"] else ""))
    if p.type == "card":
        emit(f"Ressource:      {p.resource_url} ({p.resource})")
    ev = s["last_event"]
    if ev:
        emit(f"Letzte Aktion:  {ev['ts']} {ev['action']} {'OK' if ev['ok'] else 'FEHLER'} – {ev['summary']}")
    return 0


def _each(st: Stage, names: list[str]):
    return [st.project(n) for n in names]


def cmd_pull(st: Stage, a) -> int:
    for p in _each(st, a.projects):
        st.pull(p, emit, force=a.force, branch=a.branch)
        emit("")
    return 0


def cmd_branches(st: Stage, a) -> int:
    p = st.project(a.project)
    active = st.active_branch(p)
    for b in st.branches(p):
        notes = [t for t, on in (("Standard", b == p.branch), ("gewählt", b == active)) if on]
        emit(b + (f"  ({', '.join(notes)})" if notes else ""))
    return 0


def cmd_dry_run(st: Stage, a) -> int:
    for p in _each(st, a.projects):
        st.dry_run(p, emit, delete=not a.no_delete)
        emit("")
    return 0


def cmd_deploy(st: Stage, a) -> int:
    projects = _each(st, a.projects)
    mode = "defer" if (a.restart or a.defer_restart) else "no"
    for p in projects:
        st.deploy(p, emit, delete=not a.no_delete, backup=not a.no_backup, restart=mode)
        emit("")
    if a.restart and st.state.pending_restart():
        return 0 if st.restart(emit) else 1
    return 0


def cmd_rollback(st: Stage, a) -> int:
    p = st.project(a.project)
    st.deploy(p, emit, rollback_from=a.backup, restart="now" if a.restart else "defer")
    return 0


def cmd_backups(st: Stage, a) -> int:
    p = st.project(a.project)
    items = st.backups(p)
    if not items:
        emit("Keine Backups")
    latest = os.readlink(st.backup_root(p) / "latest") if (st.backup_root(p) / "latest").is_symlink() else None
    for b in items:
        emit(f"{b}{'  (latest)' if b == latest else ''}")
    return 0


def cmd_restart(st: Stage, a) -> int:
    return 0 if st.restart(emit, force=a.force) else 1


def cmd_log(st: Stage, a) -> int:
    st.log(st.project(a.project), a.lines, emit)
    return 0


def cmd_history(st: Stage, a) -> int:
    for ev in st.state.history(a.project, a.limit):
        emit(f"{ev['ts'].replace('T', ' ')}  {ev['project']:<24} {ev['action']:<9} "
             f"{'OK    ' if ev['ok'] else 'FEHLER'} {ev['summary']}")
    return 0


def cmd_auto(st: Stage, a) -> int:
    return 1 if st.auto(emit) else 0


def cmd_check(st: Stage, a) -> int:
    return 0 if st.check(emit) else 1


def cmd_web(st: Stage, a) -> int:
    from .web.server import serve
    return serve(st.cfg)


def cmd_web_passwd(st: Stage, a) -> int:
    import getpass
    from .web.auth import write_password
    try:
        pw = getpass.getpass("Neues Passwort für die Weboberfläche: ")
        if len(pw) < 10:
            emit("Mindestens 10 Zeichen.")
            return 1
        again = getpass.getpass("Wiederholen: ")
    except EOFError:
        emit("Keine Eingabe – bitte in einem Terminal ausführen.")
        return 1
    if again != pw:
        emit("Passwörter stimmen nicht überein.")
        return 1
    write_password(st.cfg.web_dir, pw)
    emit(f"Gespeichert in {st.cfg.web_dir / 'passwd'}. Bestehende Sitzungen bleiben gültig, bis sie ablaufen.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="stage", description="HA-Staging: Integrationen und Cards nach Home Assistant deployen")
    ap.add_argument("--version", action="version", version=f"ha-staging {__version__}")
    ap.add_argument("--config", help="Pfad zu config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="befehl")

    s = sub.add_parser("list", help="alle Projekte mit Zustand")
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("status", help="Details zu einem Projekt")
    s.add_argument("project"); s.set_defaults(fn=cmd_status)

    s = sub.add_parser("pull", help="Stand aus Git ins Staging holen (HA bleibt unberührt)")
    s.add_argument("projects", nargs="+")
    s.add_argument("--force", action="store_true", help="Änderungen im Staging überschreiben")
    s.add_argument("--branch", help="Zweig zum Testen; gilt bis zur nächsten Auswahl")
    s.set_defaults(fn=cmd_pull)

    s = sub.add_parser("branches", help="Zweige im Git-Repo eines Projekts")
    s.add_argument("project")
    s.set_defaults(fn=cmd_branches)

    s = sub.add_parser("dry-run", aliases=["n"], help="zeigen, was sich auf HA ändern würde")
    s.add_argument("projects", nargs="+")
    s.add_argument("--no-delete", action="store_true")
    s.set_defaults(fn=cmd_dry_run)

    s = sub.add_parser("deploy", help="Backup ziehen und deployen")
    s.add_argument("projects", nargs="+")
    s.add_argument("--no-delete", action="store_true", help="auf HA nichts löschen")
    s.add_argument("--no-backup", action="store_true")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--restart", action="store_true", help="danach ein (gebündelter) Neustart")
    g.add_argument("--defer-restart", action="store_true", help="Neustart nur vormerken")
    s.set_defaults(fn=cmd_deploy)

    s = sub.add_parser("rollback", help="Backup zurückspielen")
    s.add_argument("project")
    s.add_argument("backup", nargs="?", default="latest")
    s.add_argument("--restart", action="store_true")
    s.set_defaults(fn=cmd_rollback)

    s = sub.add_parser("backups", help="Backups eines Projekts")
    s.add_argument("project"); s.set_defaults(fn=cmd_backups)

    s = sub.add_parser("restart", help="vorgemerkten Neustart ausführen (ha core check + restart)")
    s.add_argument("--force", action="store_true", help="auch ohne Vormerkung")
    s.set_defaults(fn=cmd_restart)

    s = sub.add_parser("log", help="HA-Log gefiltert auf das Projekt")
    s.add_argument("project"); s.add_argument("-n", "--lines", type=int, default=40)
    s.set_defaults(fn=cmd_log)

    s = sub.add_parser("history", help="Verlauf")
    s.add_argument("project", nargs="?"); s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_history)

    s = sub.add_parser("auto", help="Projekte mit DEPLOY_READY deployen (für den Timer)")
    s.set_defaults(fn=cmd_auto)

    s = sub.add_parser("check", help="Konfiguration, SSH und HA-API prüfen")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("web", help="Weboberfläche starten (für systemd)")
    s.set_defaults(fn=cmd_web)
    s = sub.add_parser("web-passwd", help="Passwort der Weboberfläche setzen")
    s.set_defaults(fn=cmd_web_passwd)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = cfgmod.load(args.config)
    except cfgmod.ConfigError as e:
        print(f"Konfigurationsfehler: {e}", file=sys.stderr)
        return 2
    if os.environ.get("HASTAGE_NO_PRIVDROP") != "1":
        drop_privileges(cfg.general.user)
    try:
        return args.fn(Stage(cfg), args)
    except (StageError, RemoteError) as e:
        print(f"FEHLER: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        sys.stderr.close()
        return 0
