from narrator.agents.narrator_agent import NarratorAgent
from narrator.core.proposal_executor import ProposalExecutor
from narrator.core.state_manager import StateManager


def test_executor_rejects_whole_proposal_with_one_invalid_item(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    state.set_known_fact("puerta", "cerrada")
    executor = ProposalExecutor(state)
    raw = {"facts": {"puerta": "abierta"}, "clock_changes": [{"name": "inexistente", "delta": 1}]}
    result = executor.execute(raw)
    assert not result.applied
    assert result.changes == []
    assert state.get_known_fact("puerta") == "cerrada"
    # El rescate separa lo válido de lo inválido sin tocar el estado.
    accepted, rejected = executor.salvage(raw)
    assert accepted == {"facts": {"puerta": "abierta"}}
    assert [r["key"] for r in rejected] == ["clock_changes"]
    assert state.get_known_fact("puerta") == "cerrada"


def test_executor_applies_valid_campaign_proposal(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    state.add_clock("alarma", segments=4)
    executor = ProposalExecutor(state)
    result = executor.execute({
        "facts": {"puerta_abierta": True},
        "events": ["El grupo abre la puerta"],
        # Un NPC nuevo debe declararse en la misma propuesta para poder
        # entrar en escena (ContinuityValidator rechaza referencias huérfanas).
        "npcs": [{"nombre": "Guardia"}],
        "npc_presence": {"Guardia": True},
        "consequences": [{"text": "El ruido alerta a los guardias", "trigger": "siguiente turno"}],
        "clock_changes": [{"name": "alarma", "delta": 1}],
        "scene_changes": {"locacion": "Patio"},
    })
    assert result.applied
    assert state.get_known_fact("puerta_abierta") is True
    assert "Guardia" in state.data["escena_actual"]["npcs_presentes"]
    assert state.data["relojes"]["alarma"]["llenos"] == 1
    assert state.get_location() == "Patio"


def test_executor_validates_character_fields_before_mutation(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    agent = NarratorAgent()
    schema = {
        "base_sections": [{
            "fields": [{"key": "hp", "type": "int", "min": 0, "max": 20}]
        }]
    }
    character = {"hp": 10}
    executor = ProposalExecutor(state, agent, schema)
    result = executor.execute({
        "character_changes": [{"field": "hp", "delta": -30}],
    }, character=character)
    assert result.applied
    assert character["hp"] == 0


class _FakeVaultWriter:
    def __init__(self):
        self.created = []

    def create_npc(self, data):
        self.created.append(("npc", data["nombre"]))
        return object()

    def create_locacion(self, data):
        self.created.append(("locacion", data["nombre"]))
        return object()


def test_executor_creates_structured_entities(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    writer = _FakeVaultWriter()
    executor = ProposalExecutor(state, vault_writer=writer)
    result = executor.execute({
        "npcs": [{"nombre": "El Vigía", "rol": "guardián"}],
        "locations": [{"nombre": "Cripta del Norte"}],
        "npc_presence": {"El Vigía": True},
        "scene_changes": {"locacion": "Cripta del Norte"},
    })
    assert result.applied
    assert ("npc", "El Vigía") in writer.created
    assert ("locacion", "Cripta del Norte") in writer.created
    assert "El Vigía" in state.data["escena_actual"]["npcs_presentes"]



class _FailingNarrator:
    @staticmethod
    def character_field_specs(schema):
        return {"hp": {"key": "hp", "type": "int"}}

    @staticmethod
    def apply_state_mutations(character, mutations, allowed_fields=None):
        character["hp"] = 1
        raise RuntimeError("fallo deliberado")


def test_executor_rolls_back_state_character_and_entities(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    character = {"hp": 10}
    from narrator.core.vault_writer import VaultWriter
    vault = VaultWriter(str(tmp_path / "vault"))
    executor = ProposalExecutor(
        state,
        narrator_agent=_FailingNarrator(),
        character_schema={"base_sections": [{"fields": [{"key": "hp", "type": "int"}]}]},
        vault_writer=vault,
    )

    result = executor.execute({
        "facts": {"temporary": True},
        "npcs": [{"nombre": "NPC Temporal"}],
        "character_changes": [{"field": "hp", "delta": -3}],
    }, character=character)

    assert not result.applied
    assert result.rolled_back
    assert character["hp"] == 10
    assert "temporary" not in state.data["hechos_conocidos"]
    assert not (tmp_path / "vault" / "NPCs" / "NPC_Temporal.md").exists()
    assert any(issue.code == "proposal_execution_failed" for issue in result.report.issues)


def test_executor_success_keeps_created_entity(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    from narrator.core.vault_writer import VaultWriter
    vault = VaultWriter(str(tmp_path / "vault"))
    executor = ProposalExecutor(state, vault_writer=vault)

    result = executor.execute({
        "facts": {"persistent": True},
        "npcs": [{"nombre": "Guardia Persistente"}],
    })

    assert result.applied
    assert state.get_known_fact("persistent") is True
    assert (tmp_path / "vault" / "NPCs" / "Guardia_Persistente.md").exists()


class _CountingState(StateManager):
    def __init__(self, path):
        super().__init__(path)
        self.disk_writes = 0

    def _save_now(self):
        self.disk_writes += 1
        super()._save_now()


def test_executor_success_persists_state_once(tmp_path):
    state = _CountingState(str(tmp_path / "estado.yaml"))
    state.set_known_fact("existing", True)
    state.disk_writes = 0

    result = ProposalExecutor(state).execute({
        "facts": {"new_fact": True},
        "events": ["evento"],
    })

    assert result.applied
    assert state.disk_writes == 1
    assert state.get_known_fact("new_fact") is True


def test_executor_failure_restores_existing_file_once(tmp_path):
    state = _CountingState(str(tmp_path / "estado.yaml"))
    state.set_known_fact("existing", True)
    state.disk_writes = 0

    result = ProposalExecutor(
        state,
        narrator_agent=_FailingNarrator(),
        character_schema={"base_sections": [{"fields": [{"key": "hp", "type": "int"}]}]},
    ).execute(
        {"facts": {"temporary": True}, "character_changes": [{"field": "hp", "delta": -1}]},
        character={"hp": 10},
    )

    assert not result.applied
    assert result.rolled_back
    assert state.disk_writes == 1
    assert state.get_known_fact("temporary") is None
    assert state.get_known_fact("existing") is True


def test_executor_failure_without_existing_file_leaves_no_state_file(tmp_path):
    state = _CountingState(str(tmp_path / "estado.yaml"))

    result = ProposalExecutor(
        state,
        narrator_agent=_FailingNarrator(),
        character_schema={"base_sections": [{"fields": [{"key": "hp", "type": "int"}]}]},
    ).execute(
        {"facts": {"temporary": True}, "character_changes": [{"field": "hp", "delta": -1}]},
        character={"hp": 10},
    )

    assert not result.applied
    assert result.rolled_back
    assert not state.path.exists()


class _PartiallyFailingVault:
    def __init__(self):
        self.created = []

    def create_npc(self, data):
        marker = f"npc:{data['nombre']}"
        self.created.append(marker)
        return marker

    def create_locacion(self, data):
        raise RuntimeError("fallo creando locación")

    def rollback_created_entities(self, paths):
        self.created = [item for item in self.created if item not in paths]


def test_executor_rolls_back_entities_when_entity_creation_fails_mid_batch(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    vault = _PartiallyFailingVault()
    executor = ProposalExecutor(state, vault_writer=vault)

    result = executor.execute({
        "npcs": [{"nombre": "NPC Parcial"}],
        "locations": [{"nombre": "Locación Fallida"}],
    })

    assert not result.applied
    assert result.rolled_back
    assert vault.created == []
    assert not state.path.exists()


def test_executor_uses_public_batch_api_for_nested_transaction(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    state.begin_batch()
    result = ProposalExecutor(state).execute({
        "facts": {"inside": True},
    })
    assert result.applied
    assert state.batch_depth == 1
    assert state.get_known_fact("inside") is True
    state.end_batch()
    assert state.path.exists()


def test_mudarse_a_un_lugar_no_declarado_lo_registra(tmp_path):
    state = StateManager(str(tmp_path / "estado.yaml"))
    executor = ProposalExecutor(state)
    state.set_location("Puerto")
    raw = {"scene_changes": {"locacion": "Terraza del faro"}, "events": ["Sube al faro"]}
    assert not executor.execute(raw).applied
    accepted, rejected = executor.salvage(raw)
    assert rejected == [] and accepted["locations"] == [{"nombre": "Terraza del faro"}]
    assert executor.execute(accepted).applied
    assert state.get_location() == "Terraza del faro"
