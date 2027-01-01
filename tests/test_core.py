import os
import sqlite3

import pytest
from conftest import COMP

from hastage.core import StageError
from hastage.gitsrc import GitError


def test_pull_exports_only_subfolder_and_leaves_ha_alone(env):
    os.symlink("/etc/passwd", env.work / COMP / "link")
    env.push("Symlink", {})
    st = env.stage()
    p = st.project("demo")
    assert st.pull(p, env.out.append)
    files = sorted(str(f.relative_to(p.source)) for f in p.source.rglob("*") if not f.is_dir() or f.is_symlink())
    assert files == ["__init__.py", "manifest.json", "sub/ä b.py"]  # ohne Marker und Symlink
    assert not (env.ha / "custom_components/demo").exists()
    assert not st.pull(p, env.out.append)
    assert [x for x in os.listdir(p.source.parent) if x.startswith(".")] == []


def test_pull_single_file(env):
    st = env.stage()
    p = st.project("my-card")
    st.pull(p, env.out.append)
    assert os.listdir(p.source) == ["my-card.js"]


def test_deploy_and_rollback(env):
    st = env.stage()
    p = st.project("demo")
    live = env.ha / "custom_components/demo/__init__.py"
    st.pull(p, env.out.append)
    st.deploy(p, env.out.append)
    assert "Commit" in st.state.last_event("demo")["summary"]
    assert st.status(p)["state"] == "synchron"
    env.push("Zwei", {COMP + "__init__.py": "A = 2\n"})
    st.pull(p, env.out.append)
    assert st.status(p)["state"] == "geändert"
    st.deploy(p, env.out.append)
    assert live.read_text() == "A = 2\n"
    st.deploy(p, env.out.append, rollback_from="latest")
    assert live.read_text() == "A = 1\n"


def test_backups_in_same_second_stay_separate(env):
    st = env.stage()
    p = st.project("demo")
    st.pull(p, env.out.append)
    st.deploy(p, env.out.append)
    live = env.ha / "custom_components/demo/__init__.py"
    names = []
    for i in range(3):
        live.write_text(f"A = {i}\n")
        names.append(st._backup(p, env.out.append))
    texts = [(st.backup_root(p) / n / "__init__.py").read_text() for n in names]
    assert texts == ["A = 0\n", "A = 1\n", "A = 2\n"]


def test_broken_commit_keeps_staging(env):
    st = env.stage()
    p = st.project("demo")
    st.pull(p, env.out.append)
    st.deploy(p, env.out.append)
    env.push("Kaputt", {COMP + "__init__.py": "def (\n"})
    with pytest.raises(StageError, match="Prüfung"):
        st.pull(p, env.out.append)
    assert (p.source / "__init__.py").read_text() == "A = 1\n"
    assert st.status(p)["state"] == "synchron"


def test_manual_changes_are_protected(env):
    st = env.stage()
    p = st.project("demo")
    st.pull(p, env.out.append)
    f = p.source / "__init__.py"
    f.write_text("HAND = 1\n")
    env.push("Zwei", {COMP + "__init__.py": "A = 2\n"})
    with pytest.raises(StageError, match="nicht aus Git"):
        st.pull(p, env.out.append)
    assert f.read_text() == "HAND = 1\n"
    assert st.pull(p, env.out.append, force=True)
    assert f.read_text() == "A = 2\n"


def test_rewritten_history(env):
    st = env.stage()
    p = st.project("demo")
    st.pull(p, env.out.append)
    env.git("commit", "--amend", "-qm", "Neu")
    env.push("Danach", {COMP + "__init__.py": "A = 3\n"})
    assert st.pull(p, env.out.append)


def test_errors_are_explained(env):
    st = env.stage()
    p = st.project("demo")
    p.branch = "nix"
    with pytest.raises(GitError, match="Zweig 'nix'"):
        st.pull(p, env.out.append)
    p.branch, p.path = "main", "weg"
    with pytest.raises(GitError, match="Pfad 'weg'"):
        st.pull(p, env.out.append)


def test_branch_selection(env):
    st = env.stage()
    p = st.project("demo")
    f = p.source / "__init__.py"
    st.pull(p, env.out.append)
    env.git("checkout", "-qb", "feature/x")
    env.push("Test", {COMP + "__init__.py": "A = 9\n"}, "feature/x")
    assert st.branches(p) == ["main", "feature/x"]
    assert st.pull(p, env.out.append, branch="feature/x") and f.read_text() == "A = 9\n"
    assert st.status(p)["git"]["test"] and st.active_branch(p) == "feature/x"
    st.deploy(p, env.out.append)
    assert "Test-Zweig feature/x" in st.state.last_event("demo")["summary"]
    assert not st.pull(p, env.out.append)  # ohne Angabe: Auswahl bleibt
    with pytest.raises(GitError, match="nix"):
        st.pull(p, env.out.append, branch="nix")
    assert st.active_branch(p) == "feature/x"  # Fehlversuch ändert die Auswahl nicht
    with pytest.raises(GitError, match="Unzulässig"):
        st.pull(p, env.out.append, branch="--upload-pack=x")
    assert st.pull(p, env.out.append, branch="main") and f.read_text() == "A = 1\n"
    assert not st.status(p)["git"]["test"]


def test_deleted_test_branch_is_explained(env):
    st = env.stage()
    p = st.project("demo")
    env.push("Test", {COMP + "__init__.py": "A = 9\n"}, "weg")
    st.pull(p, env.out.append, branch="weg")
    env.git("push", "-q", str(env.bare), ":weg")
    with pytest.raises(GitError, match="'weg'.*'main' wählen"):
        st.pull(p, env.out.append)


def test_database_from_2_2_is_migrated(env):
    st = env.stage()
    p = st.project("demo")
    st.pull(p, env.out.append)
    with sqlite3.connect(st.state.path) as c:
        c.execute("ALTER TABLE git_pull DROP COLUMN test_branch")
    st = env.stage()
    assert st.active_branch(p) == "main" and st.status(p)["git"]["exact"]


def test_token_is_not_leaked(env):
    st = env.stage()
    p = st.project("demo")
    env.token.write_text("falsch123")
    with pytest.raises(GitError, match="verweigert"):
        st.pull(p, env.out.append)
    text = "\n".join(env.out) + "".join(e["summary"] for e in st.state.history())
    assert "falsch123" not in text
    env.srv.auth_seen.clear()
    st.cfg.git.url = "https://git.example.org"  # Token gehört zu einem anderen Server
    with pytest.raises(GitError):
        st.pull(p, env.out.append)
    assert env.srv.auth_seen and not any(env.srv.auth_seen)
