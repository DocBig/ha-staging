"""Kleiner HTTPS-Git-Server (git http-backend) mit Token-Prüfung, nur für Tests."""

import base64
import http.server
import os
import ssl
import subprocess
import threading


class GitServer:
    def __init__(self, root, cert, key, token):
        self.root, self.token = root, token
        self.auth_seen: list[bool] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def go(self):
                want = "Basic " + base64.b64encode(f"oauth2:{outer.token}".encode()).decode()
                outer.auth_seen.append("Authorization" in self.headers)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.headers.get("Authorization") != want:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", "Basic")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                path, _, query = self.path.partition("?")
                env = dict(os.environ, GIT_PROJECT_ROOT=str(outer.root), GIT_HTTP_EXPORT_ALL="1",
                           PATH_INFO=path, QUERY_STRING=query, REQUEST_METHOD=self.command,
                           CONTENT_TYPE=self.headers.get("Content-Type", ""), CONTENT_LENGTH=str(len(body)),
                           HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding", ""),
                           GIT_PROTOCOL=self.headers.get("Git-Protocol", ""), REMOTE_USER="test")
                out = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env=env).stdout
                head, _, data = out.partition(b"\r\n\r\n")
                headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n"))
                self.send_response(int(headers.pop("Status", "200")[:3]))
                headers["Content-Length"] = str(len(data))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = go

        class Server(http.server.ThreadingHTTPServer):
            def shutdown_request(self, request):
                # TLS sauber beenden, sonst bricht git mit GnuTLS (Debian, Ubuntu) ab
                try:
                    request.settimeout(0.2)
                    request.unwrap()
                except (OSError, ValueError):
                    pass
                super().shutdown_request(request)

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        self.srv = Server(("127.0.0.1", 0), Handler)
        self.srv.socket = ctx.wrap_socket(self.srv.socket, server_side=True)
        self.url = f"https://localhost:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
