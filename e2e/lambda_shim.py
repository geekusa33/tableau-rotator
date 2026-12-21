"""A local stand-in for the AWS Lambda Invoke API, used with AWS Step Functions Local.

Step Functions Local calls ``POST /2015-03-31/functions/{name}/invocations`` on
its ``--lambda-endpoint``. This shim maps the function name (the last ``:``
segment of the ARN) to a handler in ``tableau_rotator.serverless.handlers``
and runs it in-process. An exception is returned the way Lambda returns it
(HTTP 200, ``X-Amz-Function-Error: Unhandled``, ``errorType`` = class name),
so the state machine's Retry/Catch match on the same error names as in AWS.

Function names are ``<prefix>-<handler>`` with ``-`` or ``_``, e.g.
``tableau-rotator-update-connection``.
"""

from __future__ import annotations

import json
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote

from tableau_rotator.serverless.handlers import HANDLERS


def resolve(function: str) -> Any:
    name = unquote(function)
    if name.startswith("arn:"):
        name = name.split(":")[6]  # arn:aws:lambda:region:account:function:NAME[:qualifier]
    key = name.replace("-", "_")
    for handler_name, fn in HANDLERS.items():
        if key.endswith(handler_name):
            return fn
    raise KeyError(function)


class ShimHandler(BaseHTTPRequestHandler):
    invocations: list[dict[str, Any]]
    lock: threading.Lock

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _read_body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            data = b""
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    return data
                data += self.rfile.read(size)
                self.rfile.readline()
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_POST(self) -> None:
        parts = self.path.split("/")
        # /2015-03-31/functions/{name}/invocations
        if len(parts) < 5 or parts[2] != "functions" or not parts[4].startswith("invocations"):
            self.send_response(404)
            self.end_headers()
            return
        event = json.loads(self._read_body() or b"{}")
        record: dict[str, Any] = {"function": unquote(parts[3]), "event": event}
        headers = {"Content-Type": "application/json"}
        try:
            fn = resolve(parts[3])
            result = fn(event, None)
            body = json.dumps(result).encode()
            record["ok"] = True
        except KeyError:
            self.send_response(404)
            self.end_headers()
            return
        except Exception as exc:
            record["ok"] = False
            record["error"] = type(exc).__name__
            headers["X-Amz-Function-Error"] = "Unhandled"
            body = json.dumps(
                {
                    "errorType": type(exc).__name__,
                    "errorMessage": str(exc),
                    "stackTrace": traceback.format_tb(exc.__traceback__)[-3:],
                }
            ).encode()
        with self.lock:
            self.invocations.append(record)
        self.send_response(200)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("X-Amz-Executed-Version", "$LATEST")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LambdaShim:
    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.invocations: list[dict[str, Any]] = []
        handler = type("BoundShim", (ShimHandler,), {"invocations": self.invocations, "lock": threading.Lock()})
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> LambdaShim:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
