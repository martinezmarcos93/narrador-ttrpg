"""Fachada de aplicación independiente de la interfaz.

Esta clase define el límite entre el motor de narración y cualquier UI:
Dear PyGui, Flask, CLI o una futura API. No importa widgets ni framework web.
"""

from __future__ import annotations

from pathlib import Path
from time import perf_counter

from narrator import resolve_path
from narrator.agents.orchestrator import Orchestrator
from narrator.core import dice_first_guard, fronts, secrets
from narrator.core.event_classifier import detect_event_type
from narrator.core.llm_client import is_llm_error
from narrator.core.memory_manager import MemoryManager
from narrator.core.providers import ModelRouter
from narrator.core.rule_arbiter import RuleArbiter
from narrator.core.stream_filter import StreamFilter
from narrator.logger import logger


class TurnFailed(RuntimeError):
    """El modelo no produjo una narración utilizable; el turno se deshace."""


class NarratorService:
    """API de dominio para una sesión de narración."""

    def __init__(self, config_path: str = "./config/config.yaml", *,
                 campaign_dir: "str | Path | None" = None, models: "ModelRouter | None" = None):
        self.orchestrator = Orchestrator(config_path=config_path, campaign_dir=campaign_dir)
        self.narrator_agent = self.orchestrator.narrator_agent
        self.rule_arbiter = RuleArbiter(builder=self.orchestrator.builder)
        config = self.orchestrator.config
        prefs = (config.get("preferencias") or {}).get("path")
        self.models = models or ModelRouter(config, resolve_path(prefs) if prefs else None)

    @property
    def state_manager(self):
        return self.orchestrator.state

    def prepare_turn(self, app_state: dict):
        return self.orchestrator.prepare_turn(app_state)

    def persist_turn(self, contract) -> dict:
        """Persiste el resumen técnico de un turno completado."""
        contract.mark_persisted()
        self.orchestrator.state.record_turn(contract.to_dict())
        return contract.to_dict()

    def apply_proposal(self, proposal: dict, app_state: dict | None = None) -> dict:
        return self.orchestrator.validate_and_apply_proposal(
            proposal,
            app_state=app_state,
        )

    def apply_proposal_with_fallback(self, proposal: dict, app_state: dict | None = None) -> dict:
        """Aplica lo válido de la propuesta; si no queda nada, solo narración."""
        result = self.orchestrator.validate_and_apply_proposal(
            proposal, app_state=app_state, partial=True,
        )
        if result.get("applied") and result.get("rejected"):
            result["fallback"] = {"mode": "partial", "executed": True}
        elif result.get("applied"):
            result["fallback"] = {"mode": "stateful", "executed": True}
        else:
            result["fallback"] = {
                "mode": "narration_only",
                "executed": False,
                "reason": "invalid_or_rejected_proposal",
            }
        return result

    @staticmethod
    def build_character_changes(character_data: dict | None) -> list[dict]:
        """Convierte JSON legacy en cambios de propuesta sin ejecutar nada."""
        if not isinstance(character_data, dict):
            return []
        return [
            {"field": str(field), "value": value, "reason": "json legacy"}
            for field, value in character_data.items()
        ]

    @classmethod
    def compose_postprocessing_proposal(
        cls, *, narrative_proposal: dict | None = None, character_data: dict | None = None,
        mutations: list | None = None, new_entities: list | None = None,
        include_entities: bool = False,
    ) -> dict:
        """Compone todas las salidas estructuradas del LLM en una sola propuesta."""
        proposal = dict(narrative_proposal) if isinstance(narrative_proposal, dict) else {}
        if not proposal.get("character_changes"):
            legacy_changes = list(mutations or []) or cls.build_character_changes(character_data)
            if legacy_changes:
                proposal["character_changes"] = legacy_changes
        if include_entities:
            for tipo, data in new_entities or []:
                if not isinstance(data, dict):
                    continue
                key = str(data.get("nombre", data.get("name", ""))).strip().lower()
                field = "npcs" if tipo == "npc" else "locations" if tipo in {"location", "locacion"} else None
                if not key or field is None:
                    continue
                existing = proposal.get(field) or []
                if not any(isinstance(item, dict) and str(item.get("nombre", item.get("name", ""))).strip().lower() == key for item in existing):
                    proposal[field] = [*existing, data]
        return proposal

    def apply_character_snapshot(self, character_data: dict, app_state: dict) -> dict:
        """Convierte una salida estructurada de personaje en una propuesta validable."""
        changes = self.build_character_changes(character_data)
        if not changes:
            return {"applied": False, "changes": [], "validation": {"valid": False}}
        return self.apply_proposal({"character_changes": changes}, app_state=app_state)

    def evaluate_causality(self, event_text: str = "", *, next_turn: bool = False) -> dict:
        return self.orchestrator.evaluate_causality(
            event_text,
            next_turn=next_turn,
        )

    def detect_system(self, text: str, app_state: dict) -> str:
        return self.orchestrator.detect_and_set_system(text, app_state)

    def record_event(self, event_type: str, intensity: int = 1) -> None:
        self.orchestrator.record_event(event_type, intensity)

    def world_status(self) -> str:
        return self.orchestrator.get_world_status_text()

    def context_for_phase(self, app_state: dict) -> str:
        return self.orchestrator.get_context_for_phase(app_state)

    def extract_proposal(self, narrative_text: str) -> dict | None:
        return self.narrator_agent.extract_narrative_proposal(narrative_text)

    def clean_narrative(self, narrative_text: str) -> str:
        return self.narrator_agent.strip_system_tags(narrative_text)

    def resolve_roll(
        self,
        *,
        action_text: str,
        character: dict,
        system_slug: str,
        rolls: list[int],
        sides: int,
        context: tuple[str, ...] = (),
    ) -> dict | None:
        return self.rule_arbiter.resolve(
            action_text=action_text,
            character=character,
            system_slug=system_slug,
            rolls=rolls,
            sides=sides,
            context=context,
        )

    def resolve_roll_with_costs(
        self,
        *,
        action_text: str,
        app_state: dict,
        rolls: list[int],
        sides: int,
    ) -> dict | None:
        """Resuelve la tirada y aplica sus costos (p. ej. Fuerza de Voluntad)
        como propuesta validada; la UI nunca muta la ficha directamente.

        El resultado queda en ``app_state`` para que lo narre el próximo turno.
        """
        messages = app_state.get("messages") or []
        previous = [
            next((m.get("content", "") for m in reversed(messages) if m.get("role") == role), "")
            for role in ("user", "assistant")
        ]
        result = self.resolve_roll(
            action_text=action_text,
            character=app_state.get("character") or {},
            system_slug=app_state.get("system_slug", "generic"),
            rolls=rolls,
            sides=sides,
            context=tuple(previous),
        )
        if result:
            app_state["resolucion_mecanica"] = result.get("detalle", "")
            app_state["tirada_banda"] = result.get("banda", "")
        if result and result.get("costos"):
            applied = self.apply_proposal(
                {"character_changes": [dict(c) for c in result["costos"]]},
                app_state=app_state,
            )
            result["costos_aplicados"] = bool(applied.get("applied"))
        return result

    def suggest_roll(self, action_text: str, app_state: dict) -> dict | None:
        return self.rule_arbiter.suggest_roll(
            action_text,
            app_state.get("character") or {},
            app_state.get("system_slug", "generic"),
        )

    # ── Turno completo ────────────────────────────────────────
    def run_turn(self, app_state: dict, player_text: str, llm, *, max_tokens: int = 600,
                 on_chunk=None, defer_memory: bool = False) -> dict:
        """Turno completo sin interfaz: contrato → LLM → propuesta → fugas → persistencia.

        Único camino de un turno, para la web y los scripts. ``llm`` expone
        ``chat(messages, max_tokens)``. Es una transacción: si el modelo falla,
        el estado y el historial quedan como antes y vuelve ``error``.
        Con ``defer_memory`` el llamador debe invocar ``consolidate_memory``.
        """
        messages = app_state.setdefault("messages", [])
        messages_before = len(messages)
        try:
            with self.orchestrator.turn_transaction():
                result = self._play_turn(app_state, player_text, llm, max_tokens, on_chunk)
        except TurnFailed as exc:
            del messages[messages_before:]
            logger.warning("Turno descartado: %s", exc)
            return {
                "text": "", "error": str(exc), "intent": "", "proposal": None,
                "proposal_result": None, "leaks": [], "context_echo": False,
                "suggested_roll": None, "contract": {"errors": ["llm_error"], "state_delta": {}},
            }
        except BaseException:
            del messages[messages_before:]
            raise
        # La tirada ya fue narrada: no debe repetirse en el turno siguiente.
        app_state.pop("resolucion_mecanica", None)
        app_state.pop("tirada_banda", None)
        self._write_vault(player_text, result["text"])
        if not defer_memory:
            self.consolidate_memory(app_state, llm)
        return result

    def _play_turn(self, app_state: dict, player_text: str, llm, max_tokens: int, on_chunk) -> dict:
        started = perf_counter()
        agent, state = self.narrator_agent, self.state_manager
        character = str((app_state.get("character") or {}).get("nombre") or "")

        def redact(text: str) -> tuple[str, list[str]]:
            return secrets.redact_leaks(text, state, character=character)

        app_state["messages"].append({"role": "user", "content": player_text})
        event_type, intensity = detect_event_type(player_text)
        app_state["ultimo_evento"] = event_type
        if self.orchestrator.classify_intent(
            player_text, self.orchestrator.get_active_system(app_state)
        ).advances_fiction:
            self.record_event(event_type, intensity)
        contract = self.prepare_turn(app_state)
        dice_rolled = bool(app_state.get("resolucion_mecanica"))

        memory = self._memory(app_state)
        prompt = contract.narrative_prompt
        if summary := memory.get_summary_text():
            prompt += ("\n\nMEMORIA DE LA SESIÓN (turnos anteriores ya resumidos; el "
                       f"historial reciente llega como mensajes):\n{summary}")
        dialogue = memory.get_unsummarized_messages(app_state["messages"])
        request = [{"role": "system", "content": prompt}, *dialogue]
        contract.advance("llm")
        raw = self._ask(llm, request, max_tokens, on_chunk and StreamFilter(
            agent.strip_system_tags, lambda text: redact(text)[0], on_chunk))
        contract.mark_llm_output(raw)
        if not agent.strip_system_tags(raw):
            raise TurnFailed("el modelo no narró nada")

        composed = {}
        if contract.advances_fiction:
            proposal = agent.extract_narrative_proposal(raw)
            composed = self.compose_postprocessing_proposal(
                narrative_proposal=proposal, mutations=agent.extract_state_mutations(raw),
                new_entities=agent.extract_new_entities(raw), include_entities=True,
            )
        proposal_result = None
        if composed:
            proposal_result = self.apply_proposal_with_fallback(composed, app_state=app_state)
            contract.record_proposal_result(proposal_result)

        _, echoed = agent.strip_context_echo(raw)
        if echoed:
            contract.record_error("context_echo")
        # Después de aplicar: una pista descubierta en este turno ya no es fuga.
        text, leaks = redact(agent.strip_system_tags(raw))
        if leaks:
            contract.record_error(f"knowledge_leak:{','.join(leaks)}")
        if not text:
            text = self._rewrite_without_secrets(llm, request, leaks, max_tokens, redact)
        if contract.advances_fiction and dice_first_guard.check(player_text, text, dice_rolled):
            contract.record_error("dice_first")
        app_state["messages"].append({"role": "assistant", "content": text})
        contract.final_output = text
        contract.state_delta["latency_ms"] = round((perf_counter() - started) * 1000, 1)
        return {
            "text": text,
            "error": "",
            "intent": contract.intent,
            "proposal": composed or None,
            "proposal_result": proposal_result,
            "leaks": leaks,
            "context_echo": echoed,
            "suggested_roll": agent.extract_dice_suggestion(text),
            "contract": self.persist_turn(contract),
        }

    @staticmethod
    def _ask(llm, messages: list[dict], max_tokens: int, on_chunk=None) -> str:
        """Llama al modelo; cualquier forma de error termina en ``TurnFailed``."""
        try:
            if on_chunk is not None and hasattr(llm, "stream_chat"):
                holder: dict = {}
                llm.stream_chat(messages, on_chunk=on_chunk,
                                on_done=lambda full: holder.setdefault("text", full),
                                max_tokens=max_tokens)
                raw = holder.get("text", "")
            else:
                raw = llm.chat(messages, max_tokens=max_tokens)
        except Exception as exc:
            logger.error("El modelo falló: %s", exc, exc_info=True)
            raise TurnFailed(str(exc)) from exc
        if is_llm_error(raw):
            raise TurnFailed((raw or "").strip() or "respuesta vacía del modelo")
        return raw

    def _rewrite_without_secrets(self, llm, request, leaks, max_tokens, redact) -> str:
        """Toda la respuesta delataba un secreto: se pide una versión sin él."""
        bucket = self.state_manager.data.get("secretos", {})
        topics = "; ".join(str(bucket.get(s, {}).get("tema", "")) for s in leaks)
        retry = [*request, {"role": "system", "content": (
            "Tu respuesta revelaba algo que el personaje todavía no sabe. Narrá de nuevo este "
            f"turno sin afirmar ni insinuar la respuesta a: {topics}.")}]
        try:
            text, _ = redact(self.narrator_agent.strip_system_tags(self._ask(llm, retry, max_tokens)))
        except TurnFailed as exc:
            logger.warning("No se pudo reescribir el turno con fuga: %s", exc)
            text = ""
        return text or "Algo no termina de cerrar, pero todavía no sabés qué. ¿Qué hacés?"

    # ── Memoria y sesión ──────────────────────────────────────
    @staticmethod
    def _memory(app_state: dict) -> MemoryManager:
        memory = MemoryManager()
        memory.from_dict(app_state.get("memoria_episodica") or {})
        return memory

    def vault_rebuilt(self) -> None:
        """El vault cambió por fuera de un turno: relee notas y frentes."""
        self.invalidate_retrieval_cache()
        self.orchestrator.sync_fronts()

    def memory_summary(self, app_state: dict) -> str:
        return self._memory(app_state).get_summary_text()

    def consolidate_memory(self, app_state: dict, llm) -> bool:
        """Tareas lentas de fin de turno: resumir lo viejo e indexar notas nuevas."""
        try:
            self.orchestrator.retriever.index_new_files()
        except Exception as exc:
            logger.error("No se pudieron indexar las notas nuevas: %s", exc, exc_info=True)
        memory = self._memory(app_state)
        if not memory.pending_batch(app_state.get("messages", [])):
            return False
        done = memory.summarize_batch(app_state["messages"], llm)
        app_state["memoria_episodica"] = memory.to_dict()
        return done

    def start_session(self, system_name: str = "") -> int:
        """Empieza una sesión de juego: el mundo avanza y se abre el log del vault."""
        state = self.state_manager
        state.start_session()
        self.reset_session_pacing()
        if self.live_vault_updates:
            self.orchestrator.sync_fronts()
            self._ensure_session_log(system_name, new=True)
        return state.get_session_number()

    def _ensure_session_log(self, system_name: str = "", *, new: bool = False) -> None:
        """Abre el log de la sesión en curso (también tras reiniciar el programa)."""
        writer, meta = self.orchestrator.vault_writer, self.state_manager.data["meta"]
        if new or writer._session_file is None:
            writer.start_session(self.state_manager.get_session_number(),
                                 system_name or meta.get("sistema", ""), meta.get("campana", ""))

    def advance_world(self, llm, *, system_slug: str = "generic", on_progress=None) -> dict:
        """Descanso entre sesiones: mueve frentes, simula NPCs y deja un informe.

        Todo o nada, como un turno: si el modelo no responde no se mueve nada.
        """
        with self.orchestrator.turn_transaction():
            result = self.create_world_agent(llm).run(
                system_slug=system_slug, session_number=self.state_manager.get_session_number(),
                on_progress=on_progress,
            )
            # El informe completo queda en el vault del Máster; esto lo lee quien juega.
            result["narrativa"], _ = secrets.redact_leaks(result["narrativa"], self.state_manager)
        if self.live_vault_updates:
            self.orchestrator.sync_fronts()
        return result

    def _write_vault(self, player_text: str, text: str) -> None:
        """El vault de Obsidian refleja lo jugado; nunca es la fuente del estado."""
        if self.live_vault_updates:
            self.orchestrator.sync_fronts()
            self._ensure_session_log()
            self.orchestrator.vault_writer.on_narrator_response_safe(
                player_text, text, session_number=self.state_manager.get_session_number(),
                is_important=self.narrator_agent.is_important_event(text),
            )

    # ── Consultas y servicios para la UI ──────────────────────
    # La UI no debe tocar orchestrator.state/retriever/builder directamente:
    # todo acceso pasa por estos métodos (ver docs/architecture/SERVICE-BOUNDARY.md).

    @property
    def vault_path(self) -> Path:
        return Path(self.orchestrator.retriever.vault_path)

    @property
    def vault_template_path(self) -> Path:
        from narrator import resolve_path

        cfg = self.orchestrator.config.get("vault", {}) or {}
        return Path(resolve_path(cfg.get("template_path", "data/vault_template")))

    @property
    def live_vault_updates(self) -> bool:
        return bool((self.orchestrator.config.get("vault", {}) or {}).get("live_updates", True))

    @property
    def sessions_dir(self) -> Path:
        return self.vault_path / "Sesiones"

    def system_data(self, system_slug: str) -> dict:
        return self.orchestrator.builder.load_system(system_slug)

    def character_sheet_schema(self, system_slug: str) -> dict:
        return self.system_data(system_slug).get("character_sheet_schema") or {}

    def clocks_summary(self) -> str:
        return self.orchestrator.state.get_clocks_summary()

    def fronts_with_clocks(self) -> list:
        return fronts.panel(self.state_manager)

    def scenes_status(self) -> str:
        return self.orchestrator.scenes.get_status_summary()

    def reset_session_pacing(self) -> None:
        self.orchestrator.pacing_agent.reset_session()

    def invalidate_retrieval_cache(self) -> None:
        self.orchestrator.retriever.invalidate_cache()

    def create_world_agent(self, llm):
        from narrator.agents.world_agent import WorldAgent

        return WorldAgent(
            llm=llm,
            retriever=self.orchestrator.retriever,
            state=self.orchestrator.state,
        )

    def create_extractor(self, llm):
        from narrator.agents.extractor_agent import ExtractorAgent

        return ExtractorAgent(llm=llm, builder=self.orchestrator.builder)
