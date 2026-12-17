"""A local stand-in for the part of GitHub's REST API the comment step speaks: a pull request's
issue comments and `GET /user`. A real server on a real socket, so the step's own HTTP code is
what gets tested, not a patch of it.

Standard library only, as the action is.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self
from urllib.parse import parse_qs, urlsplit

_LIST = re.compile(r"^/repos/([^/]+/[^/]+)/issues/(\d+)/comments$")
_ONE = re.compile(r"^/repos/([^/]+/[^/]+)/issues/comments/(\d+)$")


@dataclass
class Request:
    method: str
    path: str
    authorization: str
    body: Any


@dataclass
class State:
    """What the fake holds and how it answers. Tests change these fields before the step runs."""

    comments: list[dict[str, Any]] = field(default_factory=list)
    #: The login `GET /user` returns; None makes it fail, with 401.
    user: str | None = "someone"
    #: Status for every create, update and delete; None performs them.
    write_status: int | None = None
    #: Status for listing; None lists.
    list_status: int | None = None
    #: Status for deletes only, checked before `write_status`; None leaves it to `write_status`.
    delete_status: int | None = None
    #: Where `Link: rel="next"` points; None points at the fake itself.
    link_base: str | None = None
    #: Comments per page when the request names none.
    per_page: int = 30
    requests: list[Request] = field(default_factory=list)
    next_id: int = 1000

    def add(self, body: str, login: str) -> dict[str, Any]:
        self.next_id += 1
        comment = {"id": self.next_id, "body": body, "user": {"login": login}}
        self.comments.append(comment)
        return comment

    def writes(self) -> list[Request]:
        return [r for r in self.requests if r.method in {"POST", "PATCH", "DELETE"}]


class FakeGitHub:
    """`with FakeGitHub() as api:` serves at `api.url` until the block ends."""

    def __init__(self, login: str = "someone") -> None:
        self.state = State(user=login)
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # keep the test output clean
                pass

            def _answer(self, status: int, payload: Any = None, headers: dict[str, str] | None = None) -> None:
                data = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def _record(self) -> tuple[str, dict[str, list[str]]]:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                parts = urlsplit(self.path)
                state.requests.append(
                    Request(self.command, parts.path, self.headers.get("Authorization", ""), body)
                )
                return parts.path, parse_qs(parts.query)

            def do_GET(self) -> None:
                path, query = self._record()
                if path == "/user":
                    if state.user is None:
                        self._answer(401, {"message": "Bad credentials"})
                    else:
                        self._answer(200, {"login": state.user})
                    return
                if not _LIST.match(path):
                    self._answer(404, {"message": "Not Found"})
                    return
                if state.list_status is not None:
                    self._answer(state.list_status, {"message": "refused"})
                    return
                size = int(query.get("per_page", [state.per_page])[0])
                page = int(query.get("page", ["1"])[0])
                rows = state.comments[(page - 1) * size : page * size]
                headers = {}
                if page * size < len(state.comments):
                    base = state.link_base or f"http://{self.headers['Host']}"
                    headers["Link"] = f'<{base}{path}?per_page={size}&page={page + 1}>; rel="next"'
                self._answer(200, rows, headers)

            def do_POST(self) -> None:
                path, _ = self._record()
                if not _LIST.match(path):
                    self._answer(404, {"message": "Not Found"})
                elif state.write_status is not None:
                    self._answer(state.write_status, {"message": "refused"})
                else:
                    login = state.user or "github-actions[bot]"
                    self._answer(201, state.add(state.requests[-1].body["body"], login))

            def do_PATCH(self) -> None:
                path, _ = self._record()
                found = _ONE.match(path)
                comment = found and next(
                    (c for c in state.comments if c["id"] == int(found[2])), None
                )
                if not comment:
                    self._answer(404, {"message": "Not Found"})
                elif state.write_status is not None:
                    self._answer(state.write_status, {"message": "refused"})
                else:
                    comment["body"] = state.requests[-1].body["body"]
                    self._answer(200, comment)

            def do_DELETE(self) -> None:
                path, _ = self._record()
                found = _ONE.match(path)
                comment = found and next(
                    (c for c in state.comments if c["id"] == int(found[2])), None
                )
                status = state.delete_status if state.delete_status is not None else state.write_status
                if not comment:
                    self._answer(404, {"message": "Not Found"})
                elif status is not None:
                    self._answer(status, {"message": "refused"})
                else:
                    state.comments.remove(comment)
                    self._answer(204)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
