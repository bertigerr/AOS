"""Write-only bug inbox. Expose only POST /bugs through a rate-limited TLS proxy."""

import argparse
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import uuid4


def inbox(directory: Path, port: int) -> HTTPServer:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def do_POST(self) -> None:
            if self.path != "/bugs":
                self.send_error(404)
                return
            if self.headers.get_content_type() != "text/markdown":
                self.send_error(415)
                return
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or "Transfer-Encoding" in self.headers:
                self.send_error(400)
                return
            try:
                size = int(lengths[0])
            except ValueError:
                self.send_error(400)
                return
            if not 0 < size <= 65536:
                self.send_error(413)
                return
            data = self.rfile.read(size)
            if len(data) != size or not data.startswith(b"## What happened\n"):
                self.send_error(400)
                return
            receipt = uuid4().hex
            try:
                data.decode("utf-8")
                with tempfile.TemporaryDirectory(dir=directory) as tmp:
                    draft = Path(tmp) / "report"
                    draft.touch(mode=0o600)
                    draft.write_bytes(data)
                    draft.replace(directory / f"{receipt}.txt")
            except UnicodeDecodeError:
                self.send_error(400)
                return
            except OSError:
                self.send_error(503)
                return
            self.send_response(201)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(receipt)))
            self.end_headers()
            self.wfile.write(receipt.encode("ascii"))

    return HTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with inbox(args.directory, args.port) as server:
        server.serve_forever()
