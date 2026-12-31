"""Lovelace-Ressourcen über die HA-WebSocket-API aktualisieren (für Cards)."""

from __future__ import annotations

import json
import ssl
from collections.abc import Callable

from .config import Target


class HAApiError(Exception):
    pass


def _token(t: Target) -> str:
    if not t.ha_url or not t.token_file:
        raise HAApiError(f"Ziel '{t.name}': ha_url und token_file fehlen in config.toml")
    try:
        tok = t.token_file.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise HAApiError(f"Token nicht lesbar: {e}") from None
    if not tok:
        raise HAApiError(f"Token-Datei {t.token_file} ist leer")
    return tok


class HAWebSocket:
    def __init__(self, t: Target):
        self.t = t
        self.token = _token(t)
        self._id = 0
        self.ws = None

    def __enter__(self):
        try:
            from websockets.sync.client import connect
        except ImportError:
            raise HAApiError("Python-Paket websockets fehlt (apt install python3-websockets)") from None
        url = self.t.ha_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        kwargs = {"open_timeout": 10, "close_timeout": 5}
        if url.startswith("wss://"):
            ctx = ssl.create_default_context()
            if not self.t.verify_tls:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            kwargs["ssl"] = ctx
        try:
            self.ws = connect(f"{url}/api/websocket", **kwargs)
        except Exception as e:  # noqa: BLE001 – Netzwerkfehler aller Art
            raise HAApiError(f"Keine Verbindung zu {url}: {e}") from None
        first = json.loads(self.ws.recv(timeout=10))
        if first.get("type") != "auth_required":
            raise HAApiError(f"Unerwartete Begrüßung: {first}")
        self.ws.send(json.dumps({"type": "auth", "access_token": self.token}))
        auth = json.loads(self.ws.recv(timeout=10))
        if auth.get("type") != "auth_ok":
            raise HAApiError("Token abgelehnt (auth_invalid)")
        return self

    def __exit__(self, *exc):
        if self.ws:
            self.ws.close()

    def call(self, msg_type: str, **payload):
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "type": msg_type, **payload}))
        while True:
            msg = json.loads(self.ws.recv(timeout=15))
            if msg.get("id") == self._id and msg.get("type") == "result":
                if not msg.get("success"):
                    err = msg.get("error", {})
                    raise HAApiError(f"{msg_type}: {err.get('code')} {err.get('message')}")
                return msg.get("result")


def update_card_resource(t: Target, url_path: str, version: str,
                         emit: Callable[[str], None]) -> str:
    """Ressource auf url_path?v=version setzen, bei Bedarf anlegen. Gibt die neue URL zurück."""
    new_url = f"{url_path}?v={version}"
    with HAWebSocket(t) as ha:
        try:
            resources = ha.call("lovelace/resources")
        except HAApiError as e:
            raise HAApiError(f"{e} – Dashboards im YAML-Modus? Dann Ressource manuell pflegen") from None
        match = next((r for r in resources if r.get("url", "").split("?", 1)[0] == url_path), None)
        if match is None:
            ha.call("lovelace/resources/create", res_type="module", url=new_url)
            emit(f"Ressource angelegt: {new_url}")
        elif match.get("url") == new_url:
            emit(f"Ressource bereits aktuell: {new_url}")
        else:
            ha.call("lovelace/resources/update", resource_id=match["id"],
                    res_type=match.get("type") or "module", url=new_url)
            emit(f"Ressource aktualisiert: {match.get('url')} -> {new_url}")
    return new_url


def check_token(t: Target) -> str:
    with HAWebSocket(t) as ha:
        cfg = ha.call("get_config")
    return str(cfg.get("version", "?"))
