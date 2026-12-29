"""A small GitLab: canned API answers, real git-http-backend, and a log of every request.

It serves FOLDER/api.json (answers by API path), the bare repositories below FOLDER/repositories, and
writes FOLDER/log. Used in-process by test_gitlab.py, and in a container behind the real gateway.
"""

import base64
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


class Handler(BaseHTTPRequestHandler):
    folder: Path
    token: str
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        pass

    def answer(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", **(headers or {})}.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        api = self.path.startswith("/api/v4/")
        entry = {
            "request": f"{self.command} {self.path}",
            "headers": {name.lower(): value for name, value in self.headers.items()},
            "body": body.decode(errors="replace") if api else "",
        }
        with (self.folder / "log").open("a") as log:
            log.write(json.dumps(entry) + "\n")
        basic = base64.b64encode(f"oauth2:{self.token}".encode()).decode()
        name, expected = (
            ("PRIVATE-TOKEN", self.token) if api else ("Authorization", f"Basic {basic}")
        )
        if self.token and self.headers.get(name) != expected:
            self.answer(401, b'{"message":"401 Unauthorized"}', {"WWW-Authenticate": "Basic"})
        elif api:
            self.api(body)
        else:
            self.git(body)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any

    def api(self, body: bytes) -> None:
        path = unquote(urlsplit(self.path).path).removeprefix("/api/v4/")
        if self.command == "POST" and path.endswith("/discussions"):
            sent = json.loads(body)
            note = {"id": 9, "body": sent["body"], "type": "DiffNote", "resolvable": True}
            self.answer(201, json.dumps({"id": "a" * 40, "notes": [note]}).encode())
            return
        answers = json.loads((self.folder / "api.json").read_text())
        if self.command != "GET" or path not in answers:
            self.answer(404, b'{"message":"404 Not Found"}')
            return
        self.answer(200, json.dumps(answers[path]).encode())

    def git(self, body: bytes) -> None:
        backend = subprocess.check_output(["git", "--exec-path"], text=True).strip()
        url = urlsplit(self.path)
        environment = {
            **os.environ,
            "GIT_PROJECT_ROOT": str(self.folder / "repositories"),
            "GIT_HTTP_EXPORT_ALL": "1",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
            "PATH_INFO": url.path,
            "QUERY_STRING": url.query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
            "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
        }
        command = [f"{backend}/git-http-backend"]
        output = subprocess.run(command, input=body, env=environment, capture_output=True).stdout
        head, _, content = output.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n"))
        self.answer(int(headers.pop("Status", "200").split()[0]), content, headers)


def server(folder: Path, token: str = "", port: int = 0) -> ThreadingHTTPServer:
    """A server that accepts only the token, or any client without one."""
    handler = type("Bound", (Handler,), {"folder": folder, "token": token})
    return ThreadingHTTPServer(("0.0.0.0" if port else "127.0.0.1", port), handler)


if __name__ == "__main__":
    server(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])).serve_forever()
