"""uvicorn-Start für "stage web"."""

from __future__ import annotations

import sys

from ..config import Config


def serve(cfg: Config) -> int:
    try:
        import uvicorn
    except ImportError:
        print("uvicorn fehlt: apt install python3-uvicorn python3-fastapi python3-jinja2", file=sys.stderr)
        return 1
    from .app import create_app

    kwargs = {}
    if cfg.web.tls:
        cert, key = cfg.web_dir / "cert.pem", cfg.web_dir / "key.pem"
        if not (cert.is_file() and key.is_file()):
            print(f"Zertifikat fehlt: {cert} / {key} (setup_ha_staging.sh erzeugt es)", file=sys.stderr)
            return 1
        kwargs = {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}
    uvicorn.run(create_app(cfg), host=cfg.web.listen, port=cfg.web.port, log_level="warning",
                proxy_headers=False, server_header=False, access_log=False, **kwargs)
    return 0
