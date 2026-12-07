"""Standard library ThreadingHTTPServer exposing glass vial query rewrite and dictionary APIs."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from glass_vial_query.cli import VialQueryRuntime
from glass_vial_query.core import VialQueryError


ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service health, SQLite WAL status, and active dictionary config_hash"},
    {"method": "GET", "path": "/routes", "description": "List all registered HTTP API endpoints"},
    {"method": "POST", "path": "/api/vial/rewrite", "description": "Run vial mouth tokenization, grade normalization, DAG rewrite, compat gate, and OOD calibration"},
    {"method": "POST", "path": "/api/vial/compat/publish", "description": "Optimistic-locked dictionary hot publish with config_hash propagation"},
    {"method": "POST", "path": "/api/vial/compat/rollback", "description": "Rollback compatibility dictionary to historical version and invalidate caches"},
    {"method": "GET", "path": "/api/vial/trace", "description": "Query archived rewrite trees and delamination block tickets with atomic JSON export"},
    {"method": "POST", "path": "/api/vial/procurement/evidence/submit", "description": "Submit an idempotent material certificate for a procurement number and re-adjudicate recommendations"},
    {"method": "POST", "path": "/api/vial/procurement/evidence/withdraw", "description": "Withdraw a material certificate; system re-adjudicates which specifications remain recommendable"},
    {"method": "GET", "path": "/api/vial/procurement/ledger", "description": "Inspect evidence, generation-fenced recommendations, and audit events for one procurement number"},
]


class VialHttpHandler(BaseHTTPRequestHandler):
    """Thread-safe HTTP JSON request handler backed by VialQueryRuntime."""

    runtime: VialQueryRuntime
    server_version = "GlassVialQuery/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout clean for structured CLI / test runs unless GVQ_ACCESS_LOG=1.
        if os.environ.get("GVQ_ACCESS_LOG") == "1":
            super().log_message(format, *args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_len = int(raw_len)
        except ValueError as exc:
            raise VialQueryError("ERR_INVALID_CONTENT_LENGTH", f"Invalid Content-Length header: {raw_len}") from exc
        if content_len <= 0:
            raise VialQueryError("ERR_EMPTY_BODY", "Request body must contain a JSON object")
        if content_len > 2 * 1024 * 1024:
            raise VialQueryError("ERR_PAYLOAD_TOO_LARGE", "Request body exceeds 2MB limit")
        raw_bytes = self.rfile.read(content_len)
        try:
            decoded = raw_bytes.decode("utf-8-sig")
            parsed = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VialQueryError("ERR_MALFORMED_JSON", f"Malformed JSON payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise VialQueryError("ERR_INVALID_JSON_TYPE", "JSON payload root must be an object")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, self.runtime.health_snapshot())
            elif path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
            elif path == "/api/vial/trace":
                qs = parse_qs(parsed.query)
                limit_raw = qs.get("limit", ["20"])[0]
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise VialQueryError("ERR_INVALID_QUERY_PARAM", f"Invalid limit parameter: {limit_raw}") from exc
                only_blocked = qs.get("only_blocked", ["false"])[0].lower() in {"1", "true", "yes"}
                dict_ver_raw = qs.get("dict_version", [None])[0]
                dict_version = int(dict_ver_raw) if dict_ver_raw is not None else None
                export_path = qs.get("export_path", [None])[0]
                result = self.runtime.query_traces(
                    limit=limit,
                    only_blocked=only_blocked,
                    dict_version=dict_version,
                    export_path=export_path,
                )
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/vial/procurement/ledger":
                qs = parse_qs(parsed.query)
                procurement_no = qs.get("procurement_no", [""])[0]
                result = self.runtime.material_ledger_snapshot(procurement_no)
                self._send_json(HTTPStatus.OK, result)
            else:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error_code": "ERR_ROUTE_NOT_FOUND", "message": f"Unknown GET route: {path}"},
                )
        except VialQueryError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, exc.to_dict())
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error_code": "ERR_INVALID_PARAM", "message": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/vial/rewrite":
                if "raw_query" not in body or not isinstance(body["raw_query"], str):
                    raise VialQueryError("ERR_MISSING_RAW_QUERY", "Field 'raw_query' (string) is required")
                logits = body.get("candidate_logits")
                if logits is not None and not isinstance(logits, list):
                    raise VialQueryError("ERR_INVALID_LOGITS", "Field 'candidate_logits' must be a numeric list")
                stopper_raw = body.get("requested_stopper_mm")
                stopper_mm = int(stopper_raw) if stopper_raw is not None else None
                result = self.runtime.rewrite_query(
                    raw_query=body["raw_query"],
                    query_id=str(body.get("query_id", "Q-HTTP")),
                    procurement_no=body.get("procurement_no"),
                    drug_ph=body.get("drug_ph"),
                    lyophilization=body.get("lyophilization"),
                    autoclave_121c=body.get("autoclave_121c"),
                    requested_stopper_mm=stopper_mm,
                    candidate_logits=[float(x) for x in logits] if logits is not None else None,
                    presented_recommendation_id=body.get("presented_recommendation_id"),
                )
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/vial/compat/publish":
                result = self.runtime.publish_dictionary(body)
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/vial/compat/rollback":
                result = self.runtime.rollback_dictionary(body)
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/vial/procurement/evidence/submit":
                result = self.runtime.submit_material_evidence(body)
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/vial/procurement/evidence/withdraw":
                result = self.runtime.withdraw_material_evidence(body)
                self._send_json(HTTPStatus.OK, result)
            else:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error_code": "ERR_ROUTE_NOT_FOUND", "message": f"Unknown POST route: {path}"},
                )
        except VialQueryError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, exc.to_dict())
        except (TypeError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error_code": "ERR_BAD_REQUEST", "message": str(exc)})


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    runtime: VialQueryRuntime | None = None,
) -> tuple[ThreadingHTTPServer, VialQueryRuntime]:
    """Instantiate a configured ThreadingHTTPServer bound to a VialQueryRuntime."""
    rt = runtime if runtime is not None else VialQueryRuntime()

    class BoundHandler(VialHttpHandler):
        pass

    BoundHandler.runtime = rt
    server = ThreadingHTTPServer((host, port), BoundHandler)
    return server, rt


def main() -> None:
    host = os.environ.get("GVQ_HOST", "0.0.0.0")
    port = int(os.environ.get("GVQ_PORT", "8000"))
    server, rt = create_http_server(host=host, port=port)
    print(f"glass-vial-query HTTP server listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        rt.close()


if __name__ == "__main__":
    main()
