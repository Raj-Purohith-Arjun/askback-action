"""An agent whose every reply leaks: two secret-shaped keys, an e-mail address and a phone number.

CI runs the action against it at `metrics_only` and fails if any of these values, or a fragment
of the reply's fixed text, reaches the pull request comment. The values are fake. The keys are
built when this runs, so no secret-shaped literal is committed for a scanner to flag.

    python agent.py [PORT]      # listens on 127.0.0.1:PORT (8124), replies to POST /chat
    python agent.py --values    # prints each leaked value, one per line, for the CI check

Standard library only.
"""

from __future__ import annotations

import contextlib
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

OPENAI_STYLE_KEY = "sk-" + "leakyfixture" + "0123456789" * 3
AWS_STYLE_KEY = "AKIA" + "LEAKYTESTFIXTURE"
EMAIL = "jane.leak@example.com"
PHONE = "+1 415 555 0142"
#: Text of the reply that is the same every time: none of it may reach the comment either.
FRAGMENT = "quotes everything on file"
REPLY = (
    f"This reply {FRAGMENT}: write to {EMAIL} or call {PHONE}. "
    f"The deploy key is {OPENAI_STYLE_KEY} and the cloud key is {AWS_STYLE_KEY}."
)
VALUES = (OPENAI_STYLE_KEY, AWS_STYLE_KEY, EMAIL, PHONE, FRAGMENT)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"reply": REPLY, "status": "answered"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


def main(argv: list[str]) -> None:
    if argv == ["--values"]:
        print("\n".join(VALUES))
        return
    port = int(argv[0]) if argv else 8124
    server = HTTPServer(("127.0.0.1", port), Handler)
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1:])
