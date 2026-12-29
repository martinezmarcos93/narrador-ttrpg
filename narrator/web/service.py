"""Application service facade used by HTTP routes.

No Flask objects are allowed here. This keeps the web adapter replaceable and
makes authorization/session checks explicit at the boundary.
"""
from __future__ import annotations

import threading
from typing import Any, Callable

from narrator.core.narrator_service import NarratorService
from narrator.logger import logger
from narrator.web.session_store import ADMIN, SessionStore, WebSession


class WebApplicationService:
    def __init__(
        self,
        narrator_service: NarratorService,
        sessions: SessionStore | None = None,
        llm=None,
    ) -> None:
        self.narrator = narrator_service
        self.sessions = sessions or SessionStore()
        self._llm = llm
        # El motor comparte un único estado de campaña: los turnos se serializan.
        self._turn_lock = threading.Lock()

    @property
    def llm(self):
        return self._llm if self._llm is not None else self.narrator.models

    def models_status(self) -> dict[str, Any]:
        return self.narrator.models.estado()

    def change_models(self, backend: str, local_model: str, owner: str) -> dict[str, Any]:
        """Es una decisión del servidor entero: solo la toma quien lo administra."""
        if owner not in (ADMIN, "local"):
            raise PermissionError("only the administrator can change the model")
        with self._turn_lock:  # nunca a mitad de un turno
            return self.narrator.models.cambiar(backend, local_model)

    def create_session(self, *, campaign: str, system: str, owner: str = "local") -> WebSession:
        return self.sessions.create(campaign=campaign, system=system, owner=owner)

    def require_session(self, session_id: str, owner: str | None = None) -> WebSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise LookupError("session not found")
        # Una sesión ajena se reporta como inexistente (no se revela que existe).
        if owner not in (None, ADMIN) and session.data.get("owner", "local") != owner:
            raise LookupError("session not found")
        return session

    def list_sessions(self, owner: str) -> list[dict[str, Any]]:
        sessions = self.sessions.listar_sesiones(None if owner == ADMIN else owner)
        return [{"session_id": s.session_id, "campaign": s.campaign, "system": s.system}
                for s in sessions]

    def delete_session(self, session_id: str, owner: str | None = None) -> None:
        self.require_session(session_id, owner)
        self.sessions.delete(session_id)

    def world_status(self, session_id: str, owner: str | None = None) -> str:
        self.require_session(session_id, owner)
        return self.narrator.world_status()

    def resolve_roll(self, request: Any, owner: str | None = None) -> dict[str, Any] | None:
        """Resuelve la tirada y la deja en la sesión para que la narre el próximo turno."""
        with self._turn_lock:
            session = self.require_session(request.session_id, owner)
            app_state = self._app_state(session)
            if request.character and not app_state.get("character"):
                app_state["character"] = request.character
            result = self.narrator.resolve_roll_with_costs(
                action_text=request.action_text, app_state=app_state,
                rolls=request.rolls, sides=request.sides,
            )
            self.sessions.save(session)
        return result

    @staticmethod
    def _app_state(session: WebSession) -> dict[str, Any]:
        return session.data.setdefault("app_state", {
            "system_slug": session.system, "messages": [], "character": {},
        })

    def _consolidate(self, session_id: str) -> None:
        """Resume la memoria después de responder, sin demorar al jugador."""
        with self._turn_lock:
            session = self.sessions.get(session_id)
            if session is None:
                return
            try:
                if self.narrator.consolidate_memory(self._app_state(session), self.llm):
                    self.sessions.save(session)
            except Exception as exc:
                logger.error("Falló la memoria de la sesión: %s", exc, exc_info=True)

    def submit_turn(self, session_id: str, text: str, owner: str | None = None,
                    on_chunk: Callable[[str], None] | None = None) -> dict[str, Any]:
        self.require_session(session_id, owner)  # 404 sin esperar el turno en curso
        with self._turn_lock:
            # Se lee dentro del lock: si no, dos turnos simultáneos parten del
            # mismo historial y el segundo pisa al primero.
            session = self.require_session(session_id, owner)
            result = self.narrator.run_turn(
                self._app_state(session), text, self.llm, on_chunk=on_chunk, defer_memory=True,
            )
            self.sessions.save(session)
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
