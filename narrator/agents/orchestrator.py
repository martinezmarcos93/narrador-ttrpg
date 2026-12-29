"""
Orchestrator — coordina agentes y construye el contexto correcto para cada llamada al LLM.
Es Python puro: no hace llamadas al LLM, solo decide QUÉ contexto armar y QUIÉN habla.
"""

from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import yaml

from narrator import resolve_path
from narrator.agents.narrator_agent import NarratorAgent
from narrator.core import lorebook, mention_detector, secrets
from narrator.core.causality_engine import CausalityEngine
from narrator.core.entity_registry import EntityRegistry
from narrator.core.intent_classifier import classify_intent
from narrator.core.knowledge_router import KnowledgeRouter
from narrator.core.knowledge_visibility import KnowledgeVisibility
from narrator.core.prompt_builder import PromptBuilder
from narrator.core.proposal_executor import ProposalExecutor
from narrator.core.retriever import VaultRetriever
from narrator.core.scene_manager import SceneManager
from narrator.core.state_manager import StateManager
from narrator.core.system_pack import SystemPack
from narrator.core.theory_engine import (
    InvestigationEngine,
    MasterMoveEngine,
    PacingToneAgent,
    WorldSimulationEngine,
)
from narrator.core.turn_contract import TurnContract
from narrator.core.vault_writer import VaultWriter
from narrator.core.visibility import is_llm_visible
from narrator.logger import logger

# Palabras de documentos recuperados por turno (el estado va aparte).
CONTEXT_WORDS = 700
_THEORY_ENGINE_PATH = Path(__file__).parent.parent / "core" / "theory_engine"


class Orchestrator:
    def __init__(self, config_path: str = "./config/config.yaml"):
        self.config = self._load_config(config_path)

        # Rutas del config ancladas a la raíz del proyecto (no al CWD)
        systems_path = str(resolve_path(self.config.get("systems_path", "data/systems")))
        vault_path = str(resolve_path(self.config.get("vault", {}).get("path", "vault")))
        brain_cfg = self.config.get("cerebro", {}) or {}
        brain_path = str(resolve_path(brain_cfg.get("path", "cerebro")))
        brain_embedding_model = brain_cfg.get("embedding_model", "nomic-embed-text")
        state_path = str(resolve_path(self.config.get("estado", {}).get("path", "estado_campana.yaml")))

        self.builder = PromptBuilder(systems_path=systems_path)
        self.retriever = VaultRetriever(
            vault_path=vault_path,
            brain_path=brain_path,
            brain_embedding_model=brain_embedding_model,
        )
        self.state = StateManager(state_path=state_path)
        self.state.load()
        self.scenes = SceneManager(retriever=self.retriever, state=self.state)

        self.master_moves = MasterMoveEngine(config_path=_THEORY_ENGINE_PATH)
        self.pacing_agent = PacingToneAgent(config_path=_THEORY_ENGINE_PATH)
        self.world_sim = WorldSimulationEngine(
            config_path=_THEORY_ENGINE_PATH,
            vault_path=Path(vault_path),
        )
        self.investigation = InvestigationEngine(
            config_path=_THEORY_ENGINE_PATH,
            vault_path=Path(vault_path),
        )
        self._investigation_quiet_turns: int = 0
        self.knowledge_router = KnowledgeRouter(self.retriever)
        self._last_retrieved_context = ""
        self._last_retrieval_metrics: dict = {}
        self.narrator_agent = NarratorAgent()
        self.vault_writer = VaultWriter(vault_path=vault_path)
        self.entity_registry = EntityRegistry(vault_path)
        self.proposal_executor = ProposalExecutor(
            self.state,
            narrator_agent=self.narrator_agent,
            vault_writer=self.vault_writer,
            entity_registry=self.entity_registry,
        )
        self.causality = CausalityEngine(self.state)
        self.knowledge_visibility = KnowledgeVisibility(self.state)

    def _load_config(self, path: str) -> dict:
        try:
            with open(path, encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except FileNotFoundError:
            logger.warning("Config no encontrada en %s; uso valores por defecto", path)
            return {}
        except Exception as e:
            logger.error("Config ilegible en %s: %s", path, e, exc_info=True)
            return {}

    # ── Transacción de turno ──────────────────────────────────
    @property
    def _pending_interruption(self) -> str:
        """Frente cuyo reloj se llenó en vivo y debe interrumpir la escena.
        Vive en el estado: sobrevive a un reinicio y a un turno fallido."""
        return str(self.state.data.get("meta", {}).get("interrupcion_pendiente") or "")

    @_pending_interruption.setter
    def _pending_interruption(self, nombre: str) -> None:
        self.state.data.setdefault("meta", {})["interrupcion_pendiente"] = nombre

    @contextmanager
    def turn_transaction(self):
        """Preparar un turno consume cosas (consecuencias, evento forzoso, ritmo).
        Si el bloque lanza, todo vuelve a como estaba; si termina, se guarda una vez."""
        snapshot = deepcopy(self.state.data)
        pacing = deepcopy(self.pacing_agent.__dict__)
        quiet_turns = self._investigation_quiet_turns
        self.state.begin_batch()
        try:
            yield
        except BaseException:
            self.state.data = snapshot
            self.state.rollback_batch()
            self.pacing_agent.__dict__.update(pacing)
            self._investigation_quiet_turns = quiet_turns
            raise
        self.state.end_batch()

    # ── Theory engine ─────────────────────────────────────────
    def get_world_status_text(self) -> str:
        """Resumen del WorldSimulationEngine para el system prompt."""
        status = self.world_sim.get_world_status()
        lines = []
        critical = status.get("critical_fronts", {})
        if critical:
            lines.append("Frentes críticos: " + ", ".join(
                f"{n} (etapa {s})" for n, s in critical.items()
            ))
        rep = status.get("reputation", {})
        if rep:
            lines.append("Reputación: " + ", ".join(
                f"{f}: {v:+d}" for f, v in rep.items()
            ))
        events = status.get("recent_events", [])
        if events:
            lines.append("Eventos recientes:\n" + "\n".join(f"  - {e}" for e in events[-3:]))
        return "\n".join(lines)

    def get_investigation_hint(self, app_state: dict) -> str:
        """
        Aplica la Regla de los 3 indicios.
        Devuelve una instrucción para el narrador si los jugadores llevan
        varios turnos sin avanzar en un misterio activo; cadena vacía si todo fluye.
        """
        ultimo = app_state.get("ultimo_evento", "dialogo")
        if ultimo in ("exploracion", "dialogo"):
            self._investigation_quiet_turns += 1
        else:
            self._investigation_quiet_turns = 0

        context = {"quiet_turns": self._investigation_quiet_turns}
        blockade = self.investigation.check_for_blockade(context)
        if not blockade:
            summary = self.investigation.get_active_mysteries_summary()
            return f"Misterios activos:\n{summary}" if summary else ""

        mystery_id = blockade["mystery_id"]
        stall = self.investigation.resolve_stall(mystery_id)
        self._investigation_quiet_turns = 0  # reset tras sugerir pista
        return (
            f"REGLA DE LOS 3 INDICIOS — los jugadores llevan varios turnos sin avanzar.\n"
            f"Pista sugerida para '{mystery_id}': {stall.get('description', '')}\n"
            f"Instrucción: {stall.get('instruction', '')}"
        )

    def record_event(self, event_type: str, intensity: int = 1) -> None:
        """Registra un evento de sesión (llamar desde app.py tras cada turno)."""
        self.pacing_agent.update_event_history(event_type, intensity)
        self._react_fronts(event_type, intensity)

    def _react_fronts(self, event_type: str, intensity: int) -> None:
        """Fronts reactivos (C3): las acciones del jugador aceleran en vivo
        los relojes de los frentes sensibles a ese tipo de evento
        (frontmatter ``reactivo_a``). Reloj lleno → interrupción forzosa."""
        try:
            fronts = self.retriever.get_by_type("frente")
        except Exception as e:
            logger.error(f"Fronts reactivos: error leyendo frentes: {e}", exc_info=True)
            return
        ticks = 2 if intensity >= 3 else 1
        for front in fronts:
            meta = front.get("meta", {})
            nombre = meta.get("nombre", "")
            reactivo = meta.get("reactivo_a") or []
            if not nombre or event_type not in reactivo:
                continue
            ya_lleno = self.state.is_clock_full(nombre)
            self.state.add_front(nombre, meta.get("escasez", ""))
            self.state.advance_front_clock(nombre, ticks)
            if not ya_lleno and self.state.is_clock_full(nombre):
                self._pending_interruption = nombre

    def _build_move_context(self, app_state: dict, active_fronts: str, active_npcs: str) -> dict:
        relojes = self.state.data.get("relojes", {})
        relojes_por_estallar = sum(
            1 for c in relojes.values()
            if c.get("llenos", 0) >= c.get("segmentos", 6) - 1
        )
        return {
            # Banda '10+'/'7-9'/'6-' calculada en do_roll (app.py). NO usar
            # last_dice_result: se consume antes de armar el contexto.
            "tirada_resultado": app_state.get("tirada_banda"),
            "tiempo_sin_accion": 0,
            "frente_activo": bool(active_fronts),
            "jugadores_bloqueados": app_state.get("jugadores_bloqueados", False),
            "peligro_inminente": relojes_por_estallar > 0,
            "ultimo_evento": app_state.get("ultimo_evento", "dialogo"),
            "sesion_tiempo_total": self.state.get_session_number(),
            "relojes_por_estallar": relojes_por_estallar,
            "pnj_en_escena": bool(active_npcs),
        }

    # ── Sistema activo ────────────────────────────────────────
    def get_active_system(self, app_state: dict) -> str:
        if app_state.get("system_slug"):
            return app_state["system_slug"]
        return self.config.get("sistema_activo", "generic")

    def detect_and_set_system(self, text: str, app_state: dict) -> str:
        slug = self.builder.detect_system_from_text(text)
        app_state["system_slug"] = slug
        return slug

    # ── Context builders ──────────────────────────────────────
    def _get_last_user_message(self, app_state: dict) -> str:
        messages = app_state.get("messages", [])
        for msg in reversed(messages):
            if msg.get("role") == "user":
                return msg["content"]
        return ""

    def _get_last_assistant_message(self, app_state: dict) -> str:
        messages = app_state.get("messages", [])
        for msg in reversed(messages):
            if msg.get("role") == "assistant":
                return msg["content"]
        return ""

    def _get_known_entity_names(self) -> "list[str]":
        """Nombres de entidades que el retrieval puede exponer por mención."""
        names = []
        for tipo in ("npc", "locacion"):
            for item in self.retriever.get_by_type(tipo, max_files=50):
                meta = item.get("meta", {}) or {}
                if not is_llm_visible(meta):
                    continue
                nombre = meta.get("nombre")
                if nombre:
                    names.append(nombre)
        return names

    def _get_narrative_state_context(self, app_state: dict) -> str:
        """Contexto de estado visible para el narrador sin filtrar secretos del mundo."""
        character = app_state.get("character") or {}
        character_name = (
            character.get("nombre")
            or character.get("name")
            or character.get("personaje")
            or ""
        )
        base = self.state.get_turn_context_text(for_prompt=True)
        facts = self.state.get_narrated_facts_text()
        if facts:
            base += f"\nHechos establecidos en la ficción: {facts}"
        knowledge = self.knowledge_visibility.narrator_view(
            character=str(character_name),
            include_player=True,
        )
        relation_entities = list(self.state.data.get("escena_actual", {}).get("npcs_presentes", []))
        if character_name:
            relation_entities.append(str(character_name))
        relation_graph = self.state.get_relation_graph_text(relation_entities, max_edges=10)
        scene_entities = list(relation_entities)
        location = self.state.get_location()
        if location:
            scene_entities.append(location)
        secrets_text = secrets.narrator_section(
            self.state, scene_entities=scene_entities, character=str(character_name),
        )
        parts = [base]
        if knowledge:
            parts.append(knowledge)
        if secrets_text:
            parts.append(secrets_text)
        if relation_graph:
            parts.append("GRAFO SOCIAL RELEVANTE:\n" + relation_graph)
        return "\n".join(parts)

    def build_narrator_context(self, app_state: dict, *, advance: bool = True,
                               turn_need: str = "") -> str:
        """System prompt del narrador. Con ``advance=False`` (consulta fuera de la
        ficción) no mueve ritmo, escenas ni eventos pendientes."""
        system_slug = self.get_active_system(app_state)
        last_user_msg = self._get_last_user_message(app_state)
        # Lorebook (Fase 5): reglas del sistema activo indexadas por keyword,
        # complemento liviano cuando no hay búsqueda semántica disponible.
        lorebook_entries = self.builder.load_system(system_slug).get("lorebook", [])

        # Recuperación unificada: cerebro, sistema, manual y campaña llegan
        # al prompt conservando su procedencia y autoridad relativa.
        brain_query = last_user_msg or "escena, personaje, conflicto, investigación y consecuencias"
        manual_text = app_state.get("manual_text", "")
        system_pack = SystemPack.load(
            system_slug,
            getattr(self.builder, "systems_path", "data/systems"),
        )
        vault_ctx, retrieval_metrics = self.knowledge_router.retrieve_with_metrics(
            brain_query,
            system_pack,
            manual_text=manual_text,
            max_words=CONTEXT_WORDS,
        )
        self._last_retrieval_metrics = retrieval_metrics.to_dict()
        brain_ctx = ""
        self._last_retrieved_context = vault_ctx

        # Recall por mención: complementa el contexto híbrido, pero ya no lo
        # reemplaza. Así el cerebro y los manuales siguen presentes aunque
        # exista una ficha de NPC/locación muy relevante.
        if last_user_msg:
            mentioned = mention_detector.detect_mentions(
                last_user_msg, self._get_known_entity_names()
            )
            for name in mentioned[:3]:
                for fragment in self.knowledge_router.retrieve_visible_campaign_fragments(name, limit=1):
                    if fragment.text and fragment.text not in vault_ctx:
                        vault_ctx = f"{vault_ctx}\n---\n{fragment.render()}".strip()

        # Lorebook (Fase 5): reglas puntuales del System Pack disparadas por
        # keyword. Es texto explícito del pack, así que entra como capa system.
        if last_user_msg and lorebook_entries:
            lore_text = lorebook.get_matching_content(
                lorebook_entries, last_user_msg, max_words=150
            )
            if lore_text and lore_text not in vault_ctx:
                vault_ctx = f"{vault_ctx}\n---\n[SYSTEM | lorebook]\n{lore_text}".strip()


        active_npcs = self.retriever.get_active_npcs_summary(
            max_npcs=6, present=self.state.data["escena_actual"].get("npcs_presentes"),
        )
        active_fronts = self.retriever.get_active_fronts_summary()
        world_status = self.get_world_status_text()
        pacing, master_move, investigation_hint, forced_event, unlocked = "", None, "", "", []
        if advance:
            pacing = self.pacing_agent.tick()["instruction"]
            move_ctx = self._build_move_context(app_state, active_fronts, active_npcs)
            master_move = self.master_moves.select_move(move_ctx)
            investigation_hint = self.get_investigation_hint(app_state)
            # Escenas (C2): evaluar desbloqueos/jugadas de forma determinística
            unlocked = self.scenes.evaluate(
                player_text=last_user_msg,
                narrator_text=self._get_last_assistant_message(app_state),
            )["desbloqueadas"]
            # Fronts reactivos (C3): interrupción forzosa de un reloj llenado en vivo
            forced_event = self._pending_interruption
            if forced_event:
                self._pending_interruption = ""
        scenes_info = self.scenes.get_prompt_section(unlocked)

        return self.builder.build_narrator_prompt(
            system_slug=system_slug,
            vault_context=vault_ctx,
            brain_context=brain_ctx,
            character=app_state.get("character") or None,
            last_session=self.state.get_last_session_summary(),
            active_npcs=active_npcs,
            active_fronts=active_fronts,
            pacing_instruction=pacing,
            master_move=master_move,
            world_status=world_status,
            investigation_hint=investigation_hint,
            mechanical_resolution=app_state.get("resolucion_mecanica", ""),
            scenes_info=scenes_info,
            forced_event=forced_event,
            combat_status=self.state.get_combat_status_text(),
            turn_need=turn_need,
            state_context=self._get_narrative_state_context(app_state),
        )

    def build_char_creation_context(self, app_state: dict) -> str:
        system_slug = self.get_active_system(app_state)
        manual_text = app_state.get("manual_text", "")
        brain_ctx = self.retriever.get_brain_context(
            f"creación de personaje {system_slug} atributos habilidades arquetipos ventajas desventajas",
            max_words=500,
            system=system_slug,
        )
        return self.builder.build_char_creation_prompt(
            system_slug=system_slug,
            manual_excerpt=manual_text,
            brain_context=brain_ctx,
        )


    def validate_and_apply_proposal(
        self,
        proposal: dict,
        app_state: dict | None = None,
        *,
        partial: bool = False,
    ) -> dict:
        """Con ``partial`` aplica los ítems válidos aunque otros se rechacen.

        Punto único para futuras propuestas estructuradas del LLM."""
        character = app_state.get("character") if app_state else None
        system_slug = self.get_active_system(app_state or {})
        try:
            schema = self.builder.load_system(system_slug).get("character_sheet_schema", {})
        except Exception as e:
            logger.error("No se pudo cargar el schema de ficha de '%s': %s", system_slug, e, exc_info=True)
            schema = {}
        self.proposal_executor.character_schema = schema
        try:
            pack = SystemPack.load(
                system_slug,
                getattr(self.builder, "systems_path", "data/systems"),
            )
            contract_errors = pack.validate_front_contract()
            if contract_errors:
                logger.warning("System Pack con contrato de frentes inválido: %s", contract_errors)
            allowed_fronts = (
                set(pack.fronts)
                | set(self.state.data.get("frentes", {}))
                | set(self.entity_registry.names("frente"))
            )
            self.proposal_executor.configure_front_contract(allowed_fronts)
            self.proposal_executor.configure_system_rules(pack.continuity_rules, pack.slug)
        except Exception as exc:
            logger.warning("No se pudo configurar el contrato del System Pack: %s", exc)
        executor = self.proposal_executor
        result = executor.execute(proposal, character=character)
        payload = {
            "applied": result.applied,
            "changes": result.changes,
            "validation": result.report.to_dict(),
        }
        if partial and not result.applied and not result.rolled_back:
            accepted, rejected = executor.salvage(proposal)
            payload["rejected"] = rejected
            if accepted:
                retry = executor.execute(accepted, character=character)
                payload.update(applied=retry.applied, changes=retry.changes,
                               validation=retry.report.to_dict())
        return payload

    def apply_world_advances(self, advances: list[dict]) -> list[str]:
        """Aplica avances de mundo en el límite de servicio, no desde la UI."""
        applied = []
        for adv in advances or []:
            nombre = str(adv.get("nombre") or "").strip()
            if not nombre:
                continue
            try:
                ticks = int(adv.get("ticks", 1))
            except (TypeError, ValueError):
                ticks = 1
            razon = str(adv.get("razon") or "").strip()
            self.state.add_front(nombre, razon)
            self.state.advance_front_clock(nombre, ticks)
            if self.world_sim.get_front_stage(nombre) is None:
                self.world_sim.initialize_front(
                    nombre, razon, initial_stage=0, max_stage=6
                )
            self.world_sim.advance_front(nombre, ticks)
            applied.append(nombre)
        return applied

    def evaluate_causality(self, event_text: str = "", *, next_turn: bool = False) -> dict:
        """Activa consecuencias pendientes cuando su trigger/due ya se cumple."""
        activations = self.causality.evaluate(event_text, next_turn=next_turn)
        return {
            "activated": bool(activations),
            "count": len(activations),
            "summary": self.causality.summary(activations),
            "metrics": dict(self.causality.last_metrics),
            "provenance_ids": [
                item.provenance_id for item in activations if item.provenance_id
            ],
        }

    # ── Contrato formal de turno ──────────────────────────────
    def classify_intent(self, text: str, system_slug: str = "generic"):
        """Clasificación determinista de la intención con las acciones del pack."""
        try:
            resolution = self.builder.load_system(system_slug).get("resolution") or {}
        except Exception as exc:
            logger.error("No se pudo cargar resolution de '%s': %s", system_slug, exc, exc_info=True)
            resolution = {}
        return classify_intent(text, resolution)

    def prepare_turn(self, app_state: dict) -> TurnContract:
        """Ejecuta las etapas Python del contrato hasta dejar listo el prompt.

        No llama al LLM. La respuesta generativa queda fuera de este método.
        """
        system_slug = self.get_active_system(app_state)
        input_text = self._get_last_user_message(app_state)
        intent = self.classify_intent(input_text, system_slug)
        # Una consulta de reglas o fuera de rol no mueve el reloj de la ficción.
        advances = intent.advances_fiction
        if advances:
            self.state.increment_turn()
        # La cascada se alimenta con los hechos registrados desde el último turno
        # (eventos de propuestas, avances de mundo, relaciones, secretos).
        causal_result: dict = {}
        if advances:
            new_events = self.state.pending_causal_events()
            causal_result = self.evaluate_causality(" | ".join(new_events), next_turn=True)
            self.state.mark_causal_events_consumed()
        contract = TurnContract(
            input_text=input_text,
            system_slug=system_slug,
            character_snapshot=dict(app_state.get("character") or {}),
        )
        contract.advance("interpretation")
        contract.interpretation = input_text.strip()
        contract.advance("intent")
        contract.advances_fiction = advances
        contract.intent = intent.kind
        contract.intent_details = intent.to_dict()
        contract.provenance.append(f"interpretación: {intent.reason}")
        contract.causal_metrics = dict(causal_result.get("metrics") or {})
        if causal_result.get("activated"):
            contract.provenance.append(
                f"causalidad: {causal_result.get('count', 0)} consecuencia(s) activada(s)"
            )
            contract.state_delta["causalidad"] = dict(contract.causal_metrics)
            for activation in self.causality.last_activations:
                if activation.provenance_id:
                    contract.provenance.append(
                        f"causal_provenance:{activation.provenance_id}"
                    )

        contract.advance("rule_need")
        if app_state.get("resolucion_mecanica"):
            contract.rule_need = "resolver y narrar una tirada ya ejecutada"
        elif app_state.get("pending_roll"):
            contract.rule_need = "hay una tirada pendiente de resolución"
        elif intent.needs_roll:
            label = (intent.action or {}).get("etiqueta", "")
            contract.rule_need = (
                f"la acción puede requerir tirada ({label})" if label
                else "la acción puede requerir tirada"
            )
        elif intent.kind in {"rules_question", "lore_question"}:
            contract.rule_need = "responder con reglas/lore recuperados, sin tirada"
        elif intent.kind == "out_of_character":
            contract.rule_need = "consulta fuera de personaje: no avanzar la ficción"
        elif contract.intent == "player_action":
            contract.rule_need = "determinar si la acción requiere resolución mecánica"
        else:
            contract.rule_need = "sin resolución mecánica explícita"

        contract.advance("retrieval")
        prompt = self.build_narrator_context(
            app_state, advance=advances,
            turn_need=contract.rule_need if intent.needs_roll or not advances else "",
        )
        contract.retrieved_context = self._last_retrieved_context
        contract.retrieval_metrics = dict(self._last_retrieval_metrics)
        contract.state_snapshot = self.state.get_turn_context_text()
        if contract.retrieved_context:
            contract.record_source("KnowledgeRouter")
        contract.record_source("StateManager")

        contract.advance("resolution")
        if app_state.get("resolucion_mecanica"):
            contract.mechanical_resolution = {
                "detalle": app_state.get("resolucion_mecanica", ""),
                "banda": app_state.get("tirada_banda", ""),
            }

        contract.advance("state_update")
        contract.state_delta.update(app_state.get("turn_state_delta") or {})
        contract.advance("context_selection")
        contract.advance("narrative_prompt")
        contract.narrative_prompt = prompt
        return contract

    # ── Dispatch principal ────────────────────────────────────
    def get_context_for_phase(self, app_state: dict) -> str:
        """
        Punto de entrada principal. Devuelve el system prompt correcto
        según la fase actual de la sesión.
        """
        phase = app_state.get("phase", "idle")
        if phase == "char_creation":
            return self.build_char_creation_context(app_state)
        return self.build_narrator_context(app_state)
