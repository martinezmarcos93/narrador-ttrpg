"""Servicio de aplicación de la web, sin objetos de Flask.

Cada sesión pertenece a una persona y a una campaña. Los turnos de una misma
campaña se ordenan con un lock; campañas distintas no se esperan.
"""
from __future__ import annotations

import json
import random
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from narrator.core import character_view
from narrator.core.document_loader import extract_pdf_text
from narrator.core.ideas_inbox import IdeasInbox
from narrator.core.narrator_service import NarratorService
from narrator.core.sheet_parser import parse_character_sheet
from narrator.core.system_detection import identify_manual
from narrator.logger import logger
from narrator.web.session_store import ADMIN, SessionStore, WebSession

_RNG = random.SystemRandom()
_MAX_JOBS = 50


class WebApplicationService:
    def __init__(
        self,
        narrator_service: NarratorService | None = None,
        sessions: SessionStore | None = None,
        llm=None,
        library=None,
    ) -> None:
        """``library`` da un motor por campaña; ``narrator_service`` es uno fijo."""
        self._fixed = narrator_service
        self.library = library
        self.sessions = sessions or SessionStore()
        self._llm = llm
        self._locks: dict[int, threading.Lock] = defaultdict(threading.Lock)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._jobs_lock = threading.Lock()

    # ── Motor, modelo y sesión ────────────────────────────────
    @property
    def models(self):
        return self.library.models if self.library else self._fixed.models

    @property
    def llm(self):
        return self._llm if self._llm is not None else self.models

    def _engine(self, session: WebSession) -> NarratorService:
        if self.library:
            return self.library.obtener(session.campaign, session.data.get("owner", "local"))
        return self._fixed

    def _lock(self, engine) -> threading.Lock:
        with self._jobs_lock:
            return self._locks[id(engine)]

    def _open(self, session_id: str, owner: str | None) -> tuple[NarratorService, threading.Lock]:
        engine = self._engine(self.require_session(session_id, owner))
        return engine, self._lock(engine)

    @staticmethod
    def _app_state(session: WebSession) -> dict[str, Any]:
        return session.data.setdefault("app_state", {
            "system_slug": session.system, "messages": [], "character": {},
        })

    def _load(self, session_id: str, owner: str | None) -> tuple[WebSession, dict[str, Any]]:
        """Sesión y estado del motor. Llamar con el lock de la campaña tomado:
        si no, dos turnos simultáneos parten del mismo historial."""
        session = self.require_session(session_id, owner)
        app_state = self._app_state(session)
        if self.library:
            who = session.data.get("owner", "local")
            app_state["character"] = self.library.obtener_ficha(session.campaign, who)
            app_state["manual_text"] = self.library.obtener_manual(session.campaign, who).get("texto", "")
        return session, app_state

    def _save(self, session: WebSession, app_state: dict[str, Any]) -> None:
        if self.library:  # la ficha y el manual viven en la carpeta de la campaña
            self.library.guardar_ficha(
                session.campaign, app_state.get("character") or {}, session.data.get("owner", "local"))
            session.data["app_state"] = {
                k: v for k, v in app_state.items() if k not in {"character", "manual_text"}}
        self.sessions.save(session)

    def require_session(self, session_id: str, owner: str | None = None) -> WebSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise LookupError("session not found")
        # Una sesión ajena se reporta como inexistente (no se revela que existe).
        if owner not in (None, ADMIN) and session.data.get("owner", "local") != owner:
            raise LookupError("session not found")
        return session

    # ── Campañas y sesiones ───────────────────────────────────
    def campaigns(self, owner: str) -> dict[str, Any]:
        if not self.library:
            return {"campanias": [], "plantillas": []}
        return {"campanias": self.library.listar(owner), "plantillas": self.library.listar_plantillas()}

    def create_campaign(self, name: str, system: str, template: str, owner: str) -> dict[str, Any]:
        slug = self.library.crear(name, system, owner=owner, plantilla=template)
        return next(c for c in self.library.listar(owner) if c["id"] == slug)

    def create_session(self, *, campaign: str, system: str, owner: str = "local") -> WebSession:
        """Empieza una sesión de juego nueva en una campaña existente."""
        if self.library:
            system = self.library.obtener(campaign, owner).state_manager.data["meta"].get("sistema", system)
        session = self.sessions.create(campaign=campaign, system=system, owner=owner)
        if self.library:
            engine, lock = self._open(session.session_id, owner)
            with lock:
                self._remember_previous(engine, session, owner)
                engine.start_session()
        return session

    def _remember_previous(self, engine, session: WebSession, owner: str) -> None:
        """El narrador recibe lo que pasó la última vez que se jugó la campaña."""
        previous = [s for s in self.sessions.listar_sesiones(owner)
                    if s.campaign == session.campaign and s.session_id != session.session_id
                    and (s.data.get("app_state") or {}).get("messages")]
        if not previous:
            return
        old = previous[-1].data["app_state"]
        summary = engine.memory_summary(old)
        last = next((m["content"] for m in reversed(old["messages"]) if m["role"] == "assistant"), "")
        engine.state_manager.add_session_summary(f"{summary}\nÚltima escena: {last[:600]}".strip())

    def list_sessions(self, owner: str) -> list[dict[str, Any]]:
        sessions = self.sessions.listar_sesiones(None if owner == ADMIN else owner)
        return [{"session_id": s.session_id, "campaign": s.campaign, "system": s.system,
                 "messages": len((s.data.get("app_state") or {}).get("messages") or [])}
                for s in sessions]

    def delete_session(self, session_id: str, owner: str | None = None) -> None:
        self.require_session(session_id, owner)
        self.sessions.delete(session_id)

    def session_view(self, session_id: str, owner: str | None = None) -> dict[str, Any]:
        """Todo lo que la pantalla necesita para dibujar la sesión."""
        engine, _ = self._open(session_id, owner)
        session, app_state = self._load(session_id, owner)
        who = session.data.get("owner", "local")
        meta = engine.state_manager.data["meta"]
        character = app_state.get("character") or {}
        manual = self.library.obtener_manual(session.campaign, who) if self.library else {}
        return {
            "session_id": session_id, "campaign": session.campaign,
            "campaign_name": meta.get("campana", session.campaign), "system": session.system,
            "session_number": engine.state_manager.get_session_number(),
            "messages": [m for m in app_state["messages"] if m.get("role") in {"user", "assistant"}],
            "character": character,
            "sheet": character_view.build(engine.character_sheet_schema(session.system), character),
            "fronts": engine.fronts_with_clocks(),
            "world": engine.world_status(), "scenes": engine.scenes_status(),
            "manuals": manual.get("nombres", []),
            "pending_roll": app_state.get("resolucion_mecanica", ""),
            "vault_path": str(engine.vault_path) if who in ("local", ADMIN) else "",
        }

    def world_status(self, session_id: str, owner: str | None = None) -> str:
        return self._open(session_id, owner)[0].world_status()

    # ── Modelos ───────────────────────────────────────────────
    def models_status(self) -> dict[str, Any]:
        return self.models.estado()

    def change_models(self, backend: str, local_model: str, owner: str) -> dict[str, Any]:
        """Es una decisión del servidor entero: solo la toma quien lo administra."""
        if owner not in (ADMIN, "local"):
            raise PermissionError("only the administrator can change the model")
        return self.models.cambiar(backend, local_model)

    # ── Turnos y tiradas ──────────────────────────────────────
    def resolve_roll(self, request: Any, owner: str | None = None) -> dict[str, Any] | None:
        """Resuelve la tirada y la deja en la sesión para que la narre el próximo turno."""
        engine, lock = self._open(request.session_id, owner)
        with lock:
            session, app_state = self._load(request.session_id, owner)
            if request.character and not app_state.get("character"):
                app_state["character"] = request.character
            result = engine.resolve_roll_with_costs(
                action_text=request.action_text, app_state=app_state,
                rolls=request.rolls, sides=request.sides,
            )
            self._save(session, app_state)
        return result

    def roll(self, request: Any, owner: str | None = None) -> dict[str, Any]:
        """Tira los dados en el servidor y los interpreta con las reglas del sistema."""
        request.rolls.extend(_RNG.randint(1, request.sides) for _ in range(request.count))
        return {"rolls": request.rolls, "sides": request.sides,
                "result": self.resolve_roll(request, owner)}

    def submit_turn(self, session_id: str, text: str, owner: str | None = None,
                    on_chunk: Callable[[str], None] | None = None) -> dict[str, Any]:
        engine, lock = self._open(session_id, owner)
        with lock:
            session, app_state = self._load(session_id, owner)
            result = engine.run_turn(app_state, text, self.llm, on_chunk=on_chunk, defer_memory=True)
            self._save(session, app_state)
        if not result.get("error"):
            threading.Thread(target=self._consolidate, args=(session_id,), daemon=True).start()
        contract = result.get("contract") or {}
        return {
            "session_id": session_id,
            "turn_id": contract.get("turn_id", ""),
            "text": result["text"],
            "intent": result.get("intent", ""),
            "proposal_applied": bool((result.get("proposal_result") or {}).get("applied")),
            "error": result.get("error", ""),
            "suggested_roll": result.get("suggested_roll"),
            "leaks": len(result.get("leaks") or []),
            "errors": contract.get("errors", []),
        }

    def _consolidate(self, session_id: str) -> None:
        """Resume la memoria después de responder, sin demorar al jugador."""
        try:
            engine, lock = self._open(session_id, None)
            with lock:
                session, app_state = self._load(session_id, None)
                if engine.consolidate_memory(app_state, self.llm):
                    self._save(session, app_state)
        except LookupError:
            return  # la borraron mientras tanto
        except Exception as exc:
            logger.error("Falló la memoria de la sesión: %s", exc, exc_info=True)

    # ── Ficha ─────────────────────────────────────────────────
    def save_character(self, session_id: str, character: dict, owner: str | None = None) -> dict:
        _, lock = self._open(session_id, owner)
        with lock:
            session, app_state = self._load(session_id, owner)
            app_state["character"] = character
            self._save(session, app_state)
        return self.session_view(session_id, owner)

    def load_sheet(self, session_id: str, data: bytes, owner: str | None = None) -> str:
        """Lee la planilla en PDF y arma la ficha (tarea en segundo plano)."""
        engine, _ = self._open(session_id, owner)
        text = self._pdf(data)
        session = self.require_session(session_id, owner)

        def work(progress):
            progress("Leyendo la planilla…")
            character = parse_character_sheet(
                text, self.llm, system_name=session.system,
                schema=engine.character_sheet_schema(session.system))
            if not character:
                raise RuntimeError("no se pudo interpretar la planilla; cargá los datos a mano")
            self.save_character(session_id, character, owner)
            return f"Ficha de {character.get('nombre', 'tu personaje')} cargada."

        return self._start_job(work, owner)

    # ── Manuales y vault ──────────────────────────────────────
    @staticmethod
    def _pdf(data: bytes) -> str:
        text = extract_pdf_text(data=data) if data.startswith(b"%PDF-") else None
        if not text:
            raise ValueError("the file is not a readable PDF")
        if not text.strip():
            raise ValueError("the PDF has no text (scanned images need OCR first)")
        return text

    def add_manual(self, session_id: str, name: str, data: bytes, owner: str | None = None) -> dict[str, Any]:
        """Suma un manual o suplemento a la campaña."""
        engine, lock = self._open(session_id, owner)
        text = self._pdf(data)
        identity = identify_manual(text, self.library.systems)
        with lock:
            session = self.require_session(session_id, owner)
            who = session.data.get("owner", "local")
            manual = self.library.obtener_manual(session.campaign, who)
            if name in manual["nombres"]:
                raise ValueError("that manual is already loaded")
            self.library.guardar_manual(session.campaign, {
                "nombres": [*manual["nombres"], name],
                "texto": "\n\f".join(t for t in (manual["texto"], text) if t),
            }, who)
        return {"manuals": [*manual["nombres"], name], "identity": identity.to_dict(),
                "warning": identity.warning}

    def clear_manuals(self, session_id: str, owner: str | None = None) -> None:
        _, lock = self._open(session_id, owner)
        with lock:
            session = self.require_session(session_id, owner)
            self.library.guardar_manual(session.campaign, {"nombres": [], "texto": ""},
                                        session.data.get("owner", "local"))

    def build_vault(self, session_id: str, owner: str | None = None) -> str:
        """Extrae NPCs, lugares, facciones y frentes de los manuales al vault."""
        engine, lock = self._open(session_id, owner)
        session, app_state = self._load(session_id, owner)
        if not app_state.get("manual_text"):
            raise ValueError("load a manual first")

        def work(progress):
            with lock:
                result = engine.create_extractor(self.llm).run(
                    pdf_text=app_state["manual_text"], system_slug=session.system,
                    system_name=session.system, vault_path=str(engine.vault_path),
                    template_path=str(engine.vault_template_path), on_progress=progress)
                engine.vault_rebuilt()
            return (f"Vault construido: {result['npcs']} NPCs, {result['locaciones']} lugares, "
                    f"{result['facciones']} facciones y {result['frentes']} frentes.")

        return self._start_job(work, owner)

    def advance_world(self, session_id: str, owner: str | None = None) -> str:
        engine, lock = self._open(session_id, owner)
        system = self.require_session(session_id, owner).system

        def work(_progress):  # los pasos cuentan lo que traman los frentes: no se muestran
            with lock:
                return engine.advance_world(self.llm, system_slug=system)["narrativa"]

        return self._start_job(work, owner)

    # ── Tareas en segundo plano ───────────────────────────────
    def _start_job(self, work: Callable[[Callable[[str], None]], str], owner: str | None) -> str:
        job_id = uuid4().hex
        job = {"owner": owner, "status": "running", "steps": [], "result": "", "error": ""}
        with self._jobs_lock:
            for old in [k for k, j in self._jobs.items() if j["status"] != "running"][:-_MAX_JOBS]:
                del self._jobs[old]
            self._jobs[job_id] = job

        def run():
            try:
                job["result"] = work(lambda message: job["steps"].append(str(message).strip()))
                job["status"] = "done"
            except Exception as exc:
                logger.error("Falló una tarea en segundo plano: %s", exc, exc_info=True)
                job["error"], job["status"] = str(exc)[:300], "error"

        threading.Thread(target=run, daemon=True).start()
        return job_id

    def job(self, job_id: str, owner: str | None) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None or job["owner"] != owner:
            raise LookupError("job not found")
        return {k: (list(v) if k == "steps" else v) for k, v in job.items() if k != "owner"}

    # ── Ideas ─────────────────────────────────────────────────
    def ideas(self, session_id: str, owner: str | None = None) -> list[dict[str, str]]:
        inbox = IdeasInbox(self._open(session_id, owner)[0].vault_path)
        return [{"id": i["path"].stem, "titulo": str(i["meta"].get("titulo", i["path"].stem)),
                 "estado": str(i["meta"].get("estado", ""))}
                for i in sorted(inbox.list_by_state(), key=lambda i: i["path"].name)]

    def add_idea(self, session_id: str, title: str, content: str, owner: str | None = None) -> list:
        IdeasInbox(self._open(session_id, owner)[0].vault_path).create(title, content)
        return self.ideas(session_id, owner)

    def promote_idea(self, session_id: str, idea_id: str, kind: str, owner: str | None = None) -> list:
        engine, _ = self._open(session_id, owner)
        inbox = IdeasInbox(engine.vault_path)
        # Se busca entre las que existen: el id nunca se usa para armar una ruta.
        idea = next((i for i in inbox.list_by_state() if i["path"].stem == idea_id), None)
        if idea is None:
            raise LookupError("idea not found")
        inbox.promote(idea["path"], kind)
        engine.invalidate_retrieval_cache()
        return self.ideas(session_id, owner)

    # ── Exportación ───────────────────────────────────────────
    def export(self, session_id: str, owner: str | None = None) -> tuple[str, str]:
        """(nombre de archivo, Markdown) con la transcripción, la ficha y los relojes."""
        view = self.session_view(session_id, owner)
        number = view["session_number"]
        lines = [f"# {view['campaign_name']} — sesión {number}", "", f"**Sistema:** {view['system']}", ""]
        for message in view["messages"]:
            who = "Jugador" if message["role"] == "user" else "Narrador"
            lines += [f"**{who}:** {message['content']}", ""]
        if view["character"]:
            lines += ["## Ficha", "", "```json",
                      json.dumps(view["character"], ensure_ascii=False, indent=2), "```", ""]
        if view["fronts"]:
            lines += ["## Frentes", ""] + [f"- {f['nombre']}: {f['tick']}/{f['max']}" for f in view["fronts"]]
        return Path(f"{view['campaign']}-sesion-{number:02d}.md").name, "\n".join(lines) + "\n"
