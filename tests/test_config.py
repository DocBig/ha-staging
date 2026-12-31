import pytest

from hastage.config import ConfigError


@pytest.mark.parametrize("extra", [
    'repo = "http://a/b"', 'repo = "https://u:p@a/b"', 'repo = "https://a/../b"',
    'repo = "https://a/b"\nbranch = "--upload-pack=x"', 'repo = "https://a/b"\nbranch = "a..b"',
    'repo = "https://a/b"\npath = "../x"', 'branch = "main"', 'dest = "custom_components/other"',
])
def test_rejects_unsafe_integration(env, extra):
    env.add_project("bad", "integration", extra)
    with pytest.raises(ConfigError):
        env.load()


@pytest.mark.parametrize("extra", ['repo = "https://a/b"', 'dest = "www/community/x"', 'dest = "../x"'])
def test_rejects_unsafe_card(env, extra):
    env.add_project("bad", "card", extra)
    with pytest.raises(ConfigError):
        env.load()


def test_git_defaults(env):
    p = env.load().projects["demo"]
    assert (p.branch, p.path) == ("main", "custom_components/demo")
