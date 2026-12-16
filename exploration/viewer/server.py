"""Live localhost server and static HTML exporter for exploration/memory.md."""

from __future__ import annotations

import argparse
import json
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

VIEWER_DIR = Path(__file__).resolve().parent
if str(VIEWER_DIR) not in sys.path:
    sys.path.insert(0, str(VIEWER_DIR))

from parse_memory import (  # noqa: E402
    collect_cited_steps,
    parse_exploration,
    parse_trajectory_step,
)

STATIC_PLACEHOLDER = "<!--__STATIC_DATA_PLACEHOLDER__-->"


def _json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def render_static_html(exploration_dir: Path) -> str:
    """Render a standalone self-contained HTML artifact with embedded data and cited steps."""
    template = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    data = parse_exploration(exploration_dir)
    steps = collect_cited_steps(data, exploration_dir)
    inject = (
        "<script>\n"
        f"window.__STATIC_DATA__ = {_json_for_script(data)};\n"
        f"window.__STATIC_STEPS__ = {_json_for_script(steps)};\n"
        "</script>"
    )
    if STATIC_PLACEHOLDER not in template:
        raise RuntimeError("index.html is missing the static data placeholder")
    return template.replace(STATIC_PLACEHOLDER, inject, 1)


def build_static_html(exploration_dir: Path, output_path: Path) -> Path:
    """Write a standalone self-contained HTML artifact to output_path."""
    rendered = render_static_html(exploration_dir)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(rendered, encoding="utf-8")
    return output_path


def _make_handler(exploration_dir: Path) -> type[BaseHTTPRequestHandler]:
    html_path = VIEWER_DIR / "index.html"

    class Handler(BaseHTTPRequestHandler):
        def _send_bytes(
            self,
            payload: bytes,
            content_type: str,
            status: HTTPStatus = HTTPStatus.OK,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _send_json(self, obj: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(raw, "application/json; charset=utf-8", status)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                body = html_path.read_bytes()
                self._send_bytes(body, "text/html; charset=utf-8")
                return

            if parsed.path == "/api/data":
                try:
                    data = parse_exploration(exploration_dir)
                    self._send_json(data)
                except Exception as exc:
                    self._send_json(
                        {"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR
                    )
                return

            if parsed.path == "/api/export":
                try:
                    raw = render_static_html(exploration_dir).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header(
                        "Content-Disposition",
                        'attachment; filename="memory-inspector-snapshot.html"',
                    )
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)
                except Exception as exc:
                    self._send_json(
                        {"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR
                    )
                return

            if parsed.path == "/api/step":
                qs = parse_qs(parsed.query)
                traj_rel = (qs.get("path") or [""])[0]
                step_raw = (qs.get("step") or [""])[0]
                if not traj_rel or not step_raw.isdigit():
                    self._send_json(
                        {
                            "error": "Query params 'path' and integer 'step' are required"
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                try:
                    step_data = parse_trajectory_step(
                        exploration_dir, traj_rel, int(step_raw)
                    )
                    self._send_json(step_data)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_json(
                        {"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR
                    )
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def log_message(self, format: str, *args: Any) -> None:
            sys.stderr.write(f"[memory-viewer] {format % args}\n")

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--exploration-dir",
        type=Path,
        default=VIEWER_DIR.parent,
        help="Path to the exploration/ directory (default: parent of viewer/)",
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)"
    )
    parser.add_argument(
        "--port", type=int, default=8765, help="Port to bind (default: 8765)"
    )
    parser.add_argument(
        "--build",
        type=Path,
        default=None,
        help="Export a standalone self-contained HTML artifact to this path instead of serving",
    )
    args = parser.parse_args(argv)

    if args.build is not None:
        out = build_static_html(args.exploration_dir, args.build)
        print(f"Built static artifact: {out}")
        return 0

    server = ThreadingHTTPServer(
        (args.host, args.port), _make_handler(args.exploration_dir)
    )
    print(f"Serving exploration memory viewer at http://{args.host}:{args.port}")
    print(f"Reading live from: {args.exploration_dir.resolve() / 'memory.md'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
