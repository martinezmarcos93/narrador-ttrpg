"""Flask application factory.

HTTP is an adapter: validation, session ownership and error translation happen
here; game-state mutations remain behind NarratorService.
"""
from __future__ import annotations

import hmac
import json
import os
import queue
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import PurePath
from uuid import uuid4

from flask import Flask, Response, jsonify, request, stream_with_context
from werkzeug.exceptions import HTTPException

from narrator import PROJECT_ROOT
from narrator.core.campaign_library import CampaignLibrary
from narrator.core.narrator_service import NarratorService
from narrator.web.schemas import (
    CampaignRequest,
    CreateSessionRequest,
    IdeaRequest,
    ModelsRequest,
    RollRequest,
    SchemaError,
    TurnRequest,
    error_payload,
)
from narrator.web.service import WebApplicationService
from narrator.web.session_store import ADMIN

# Rutas que reciben un PDF: tienen su propio límite de tamaño.
UPLOADS = frozenset({"upload_manual", "upload_sheet"})


@contextmanager
def _invalid_as_400():
    """Los ValueError del servicio describen un pedido inválido, no una falla."""
    try:
        yield
    except ValueError as exc:
        raise SchemaError(str(exc)) from exc


def _uploaded() -> tuple[str, bytes]:
    file = request.files.get("file")
    if file is None or not file.filename:
        raise SchemaError("a PDF file is required")
    return PurePath(file.filename.replace("\\", "/")).name[:120], file.read()


class RateLimiter:
    """Ventana deslizante en memoria por identidad (clave o IP)."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, identity: str) -> bool:
        if self.per_minute <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            hits = self._hits[identity]
            while hits and now - hits[0] > 60:
                hits.popleft()
            if len(hits) >= self.per_minute:
                return False
            hits.append(now)
            return True


def create_app(
    *,
    narrator_service: NarratorService | None = None,
    web_service: WebApplicationService | None = None,
) -> Flask:
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config.from_mapping(
        MAX_CONTENT_LENGTH=int(os.getenv("NARRATOR_MAX_REQUEST_BYTES", str(256 * 1024))),
        JSON_SORT_KEYS=False,
    )
    if web_service is None:
        store = None
        # Sin base las partidas en curso se perderían al cerrar el programa.
        db_path = os.getenv("NARRATOR_WEB_DB", "").strip() or (
            "" if narrator_service else str(PROJECT_ROOT / "data" / "web" / "narrador_web.db"))
        if db_path:
            from narrator.web.store import WebStore

            store = WebStore(db_path)
        web_service = WebApplicationService(
            narrator_service, store,
            library=None if narrator_service else CampaignLibrary(
                os.getenv("NARRATOR_CONFIG_PATH", str(PROJECT_ROOT / "config" / "config.yaml"))),
        )
    service = web_service
    max_upload = int(os.getenv("NARRATOR_MAX_UPLOAD_BYTES", str(200 * 1024 * 1024)))
    limiter = RateLimiter(int(os.getenv("NARRATOR_RATE_LIMIT", "120")))
    # Detrás de un reverse proxy (Caddy/nginx) la IP real viene en X-Forwarded-For.
    trusted_proxies = int(os.getenv("NARRATOR_TRUSTED_PROXIES", "0") or 0)
    if trusted_proxies > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=trusted_proxies, x_proto=trusted_proxies,
                                x_host=trusted_proxies)

    api_key = os.getenv("NARRATOR_API_KEY", "").strip()
    environment = os.getenv("NARRATOR_ENV", "development").strip().lower()
    if environment == "production" and not api_key:
        raise RuntimeError("NARRATOR_API_KEY is required in production")
    allowed_origins = {
        item.strip()
        for item in os.getenv("NARRATOR_ALLOWED_ORIGINS", "").split(",")
        if item.strip()
    }

    @app.before_request
    def assign_request_id() -> None:
        request.request_id = request.headers.get("X-Request-ID") or uuid4().hex
        limit = app.config["MAX_CONTENT_LENGTH"]
        if request.endpoint in UPLOADS:
            limit = request.max_content_length = max_upload
        if request.content_length is not None and request.content_length > limit:
            return jsonify(error_payload(
                "payload_too_large", "request body exceeds configured limit",
                request_id=request.request_id,
            )), 413
        if request.path == "/api/v1/health" or request.path == "/" or request.path.startswith("/static/"):
            return  # la página y sus recursos son públicos; la API exige clave
        address = request.remote_addr or "local"
        supplied = request.headers.get("Authorization", "")
        token = supplied[7:].strip() if supplied.startswith("Bearer ") else ""
        stored_keys = service.sessions.hay_claves_activas()
        if api_key and token and hmac.compare_digest(token, api_key):
            request.owner = ADMIN
        elif stored_keys and (owner := service.sessions.owner_de_clave(token)):
            request.owner = owner
        elif api_key or stored_keys:
            # Los intentos sin clave válida también cuentan: frena la fuerza bruta.
            if not limiter.allow(f"sin-clave:{address}"):
                return jsonify(error_payload(
                    "rate_limited", "too many requests", request_id=request.request_id,
                )), 429
            return jsonify(error_payload(
                "unauthorized", "authentication required",
                request_id=request.request_id,
            )), 401
        else:
            request.owner = "local"  # desarrollo local sin claves configuradas
        identity = request.owner if request.owner != "local" else address
        if not limiter.allow(identity):
            return jsonify(error_payload(
                "rate_limited", "too many requests", request_id=request.request_id,
            )), 429
        origin = request.headers.get("Origin")
        if origin and allowed_origins and origin not in allowed_origins:
            return jsonify(error_payload(
                "forbidden_origin", "origin is not allowed",
                request_id=request.request_id,
            )), 403

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        if environment == "production":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        return response

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/api/v1/health")
    def health():
        return jsonify({"ok": True, "service": "narrator", "api_version": "v1"})

    @app.post("/api/v1/sessions")
    def create_session():
        payload = CreateSessionRequest.from_dict(request.get_json(silent=True))
        session = service.create_session(
            campaign=payload.campaign, system=payload.system, owner=request.owner
        )
        return jsonify({
            "session_id": session.session_id,
            "campaign": session.campaign,
            "system": session.system,
        }), 201

    @app.get("/api/v1/sessions")
    def list_sessions():
        return jsonify({"sessions": service.list_sessions(request.owner)})

    @app.delete("/api/v1/sessions/<session_id>")
    def delete_session(session_id: str):
        service.delete_session(session_id, request.owner)
        return "", 204

    @app.get("/api/v1/campaigns")
    def list_campaigns():
        return jsonify(service.campaigns(request.owner))

    @app.post("/api/v1/campaigns")
    def create_campaign():
        payload = CampaignRequest.from_dict(request.get_json(silent=True))
        with _invalid_as_400():
            campaign = service.create_campaign(
                payload.name, payload.system, payload.template, request.owner)
        return jsonify(campaign), 201

    @app.get("/api/v1/sessions/<session_id>")
    def session_view(session_id: str):
        return jsonify(service.session_view(session_id, request.owner))

    @app.put("/api/v1/sessions/<session_id>/character")
    def save_character(session_id: str):
        character = request.get_json(silent=True)
        if not isinstance(character, dict):
            raise SchemaError("character must be a JSON object")
        return jsonify(service.save_character(session_id, character, request.owner))

    @app.post("/api/v1/sessions/<session_id>/sheet")
    def upload_sheet(session_id: str):
        _, data = _uploaded()
        with _invalid_as_400():
            return jsonify({"job_id": service.load_sheet(session_id, data, request.owner)}), 202

    @app.post("/api/v1/sessions/<session_id>/manuals")
    def upload_manual(session_id: str):
        name, data = _uploaded()
        with _invalid_as_400():
            return jsonify(service.add_manual(session_id, name, data, request.owner)), 201

    @app.delete("/api/v1/sessions/<session_id>/manuals")
    def clear_manuals(session_id: str):
        service.clear_manuals(session_id, request.owner)
        return "", 204

    @app.post("/api/v1/sessions/<session_id>/vault")
    def build_vault(session_id: str):
        with _invalid_as_400():
            return jsonify({"job_id": service.build_vault(session_id, request.owner)}), 202

    @app.post("/api/v1/sessions/<session_id>/world/advance")
    def advance_world(session_id: str):
        return jsonify({"job_id": service.advance_world(session_id, request.owner)}), 202

    @app.get("/api/v1/jobs/<job_id>")
    def job(job_id: str):
        return jsonify(service.job(job_id, request.owner))

    @app.get("/api/v1/sessions/<session_id>/ideas")
    def list_ideas(session_id: str):
        return jsonify({"ideas": service.ideas(session_id, request.owner)})

    @app.post("/api/v1/sessions/<session_id>/ideas")
    def add_idea(session_id: str):
        payload = IdeaRequest.from_dict(request.get_json(silent=True))
        return jsonify({"ideas": service.add_idea(
            session_id, payload.title, payload.content, request.owner)}), 201

    @app.post("/api/v1/sessions/<session_id>/ideas/<idea_id>/promote")
    def promote_idea(session_id: str, idea_id: str):
        kind = (request.get_json(silent=True) or {}).get("kind")
        if kind not in {"npc", "locacion"}:
            raise SchemaError("kind must be 'npc' or 'locacion'")
        return jsonify({"ideas": service.promote_idea(session_id, idea_id, kind, request.owner)})

    @app.get("/api/v1/sessions/<session_id>/export")
    def export(session_id: str):
        filename, text = service.export(session_id, request.owner)
        return Response(text, mimetype="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/api/v1/sessions/<session_id>/world")
    def world_status(session_id: str):
        return jsonify({
            "session_id": session_id,
            "status": service.world_status(session_id, request.owner),
        })

    @app.get("/api/v1/models")
    def models_status():
        return jsonify(service.models_status())

    @app.put("/api/v1/models")
    def change_models():
        payload = ModelsRequest.from_dict(request.get_json(silent=True))
        return jsonify(service.change_models(payload.backend, payload.local_model, request.owner))

    @app.post("/api/v1/rolls/resolve")
    def resolve_roll():
        payload = RollRequest.from_dict(request.get_json(silent=True))
        if payload.count:
            return jsonify({"session_id": payload.session_id, **service.roll(payload, request.owner)})
        result = service.resolve_roll(payload, request.owner)
        return jsonify({"session_id": payload.session_id, "result": result})

    @app.post("/api/v1/turns")
    def submit_turn():
        payload = TurnRequest.from_dict(request.get_json(silent=True))
        return jsonify(service.submit_turn(payload.session_id, payload.text, request.owner))

    @app.post("/api/v1/turns/stream")
    def stream_turn():
        """Server-Sent Events: 'chunk' por fragmento y 'done' con el resultado final."""
        payload = TurnRequest.from_dict(request.get_json(silent=True))
        owner = request.owner
        service.require_session(payload.session_id, owner)
        events: queue.Queue = queue.Queue()

        def worker():
            try:
                result = service.submit_turn(
                    payload.session_id, payload.text, owner,
                    on_chunk=lambda chunk: events.put(("chunk", {"text": chunk})),
                )
                events.put(("done", result))
            except Exception:
                app.logger.exception("Turno en streaming falló")
                events.put(("error", {"code": "internal_error"}))

        threading.Thread(target=worker, daemon=True).start()

        def generate():
            while True:
                kind, data = events.get()
                yield f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                if kind in {"done", "error"}:
                    break

        return Response(stream_with_context(generate()), mimetype="text/event-stream")

    @app.errorhandler(SchemaError)
    def schema_error(exc):
        return jsonify(error_payload(
            "invalid_request", str(exc), request_id=request.request_id
        )), 400

    @app.errorhandler(PermissionError)
    def forbidden_error(exc):
        return jsonify(error_payload(
            "forbidden", str(exc), request_id=request.request_id
        )), 403

    @app.errorhandler(LookupError)
    def not_found_error(exc):
        return jsonify(error_payload(
            "not_found", str(exc), request_id=request.request_id
        )), 404

    @app.errorhandler(413)
    def too_large(_exc):
        return jsonify(error_payload(
            "payload_too_large", "request body exceeds configured limit",
            request_id=request.request_id,
        )), 413

    @app.errorhandler(HTTPException)
    def http_error(exc):
        # 404/405/... conservan su código; antes caían en el 500 genérico.
        code = (exc.name or "http_error").lower().replace(" ", "_")
        return jsonify(error_payload(
            code, exc.name or "error", request_id=getattr(request, "request_id", ""),
        )), exc.code or 500

    @app.errorhandler(Exception)
    def unexpected_error(_exc):
        # Do not expose stack traces, paths, provider errors or internal state.
        app.logger.exception("Unhandled API exception request_id=%s", request.request_id)
        return jsonify(error_payload(
            "internal_error", "internal server error", request_id=request.request_id
        )), 500

    return app
