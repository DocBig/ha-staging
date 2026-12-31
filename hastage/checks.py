"""Prüfungen eines Quellstands (Staging oder Backup) je Projekttyp, plus Baum-Hash."""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from .config import Project

# Dateien, die nie nach HA gehen (rsync-Excludes und Hash-Basis)
EXCLUDE_DIRS = {"__pycache__", ".git", ".AppleDouble", ".Trashes", ".Spotlight-V100",
                ".fseventsd", ".TemporaryItems"}
EXCLUDE_FILES = ["*.pyc", ".DS_Store", "._*", "Thumbs.db", "desktop.ini"]


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


def rsync_excludes(marker: str) -> list[str]:
    out = [f"--exclude={d}/" for d in sorted(EXCLUDE_DIRS)]
    out += [f"--exclude={f}" for f in EXCLUDE_FILES]
    out.append(f"--exclude=/{marker}")
    return out


def iter_files(root: Path, marker: str):
    """Relevante Dateien relativ zu root, sortiert."""
    files = []
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if any(part in EXCLUDE_DIRS for part in rel.parts):
            continue
        if p.is_symlink() or not p.is_file():
            continue
        if any(fnmatch.fnmatch(p.name, pat) for pat in EXCLUDE_FILES):
            continue
        if rel.as_posix() == marker:
            continue
        files.append(rel)
    return sorted(files, key=lambda r: r.as_posix())


def tree_hash(root: Path, marker: str) -> str:
    h = hashlib.sha256()
    for rel in iter_files(root, marker):
        h.update(rel.as_posix().encode() + b"\0")
        h.update(hashlib.sha256((root / rel).read_bytes()).digest())
    return h.hexdigest()


def validate(project: Project, src: Path, marker: str) -> list[Check]:
    checks: list[Check] = []
    if not src.is_dir():
        return [Check("Quellordner", False, f"{src} fehlt")]
    files = iter_files(src, marker)
    if not files:
        return [Check("Quellordner", False, f"{src} ist leer")]
    checks.append(Check("Quellordner", True, f"{len(files)} Datei{'' if len(files) == 1 else 'en'}"))

    if project.type == "integration":
        checks += _validate_integration(project, src, files)
    else:
        checks += _validate_card(project, src)
    return checks


def _validate_integration(project: Project, src: Path, files: list[Path]) -> list[Check]:
    out: list[Check] = []
    mf = src / "manifest.json"
    if not mf.is_file():
        out.append(Check("manifest.json", False, "fehlt – Ordner statt Inhalt kopiert?"))
        return out
    try:
        manifest = json.loads(mf.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        out.append(Check("manifest.json", False, f"kein gültiges JSON: {e}"))
        return out
    dom = manifest.get("domain")
    out.append(Check("manifest: domain", dom == project.domain,
                     f"{dom!r}" + ("" if dom == project.domain else f", erwartet {project.domain!r}")))
    ver = manifest.get("version")
    out.append(Check("manifest: version", bool(ver), str(ver) if ver else "fehlt (Pflicht)"))
    out.append(Check("__init__.py", (src / "__init__.py").is_file(),
                     "" if (src / "__init__.py").is_file() else "fehlt"))
    bad = []
    py = [f for f in files if f.suffix == ".py"]
    for rel in py:
        try:
            ast.parse((src / rel).read_bytes(), filename=rel.as_posix())
        except SyntaxError as e:
            bad.append(f"{rel}:{e.lineno}: {e.msg}")
    out.append(Check("Python-Syntax", not bad,
                     f"{len(py)} Datei{'' if len(py) == 1 else 'en'} OK" if not bad else "; ".join(bad[:5])))
    for jf in [f for f in files if f.suffix == ".json" and f.name != "manifest.json"]:
        try:
            json.loads((src / jf).read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            out.append(Check(f"JSON {jf}", False, str(e)))
    return out


def _validate_card(project: Project, src: Path) -> list[Check]:
    entry = src / project.entry
    if not entry.is_file():
        return [Check(project.entry, False, "fehlt im Staging-Ordner")]
    size = entry.stat().st_size
    return [Check(project.entry, size > 0, f"{size} Bytes" if size else "ist leer")]
