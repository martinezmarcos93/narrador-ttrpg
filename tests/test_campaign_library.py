"""Una carpeta por campaña y un solo reloj por frente."""

import json

import pytest

from narrator.core.campaign_library import CampaignLibrary
from narrator.core.fronts import change_clock

FRENTE = "Revuelta anarquista"


@pytest.fixture
def biblioteca(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        f"systems_path: data/systems\nvault: {{path: '{tmp_path / 'vault'}'}}\n"
        f"estado: {{path: '{tmp_path / 'estado_campana.yaml'}'}}\n"
        f"cerebro: {{path: '{tmp_path / 'cerebro'}'}}\n"
        f"campanas: {{path: '{tmp_path / 'campanas'}'}}\n", encoding="utf-8")
    return CampaignLibrary(str(config))


def _nota(motor):
    return next((motor.vault_path / "Frentes").glob("Revuelta*.md"))


class Modelo:
    def __init__(self, avances):
        self.avances = avances

    def chat(self, messages, max_tokens=300):
        if "array JSON" in messages[0]["content"]:
            return self.avances if isinstance(self.avances, str) else json.dumps(self.avances)
        return "La ciudad contiene el aliento."


def test_dos_campanias_no_comparten_nada(biblioteca):
    a = biblioteca.crear("Noches de Ceniza", plantilla="noches_de_ceniza")
    b = biblioteca.crear("Mazmorra", "dnd_5e")
    motor_a, motor_b = biblioteca.obtener(a), biblioteca.obtener(b)
    motor_a.state_manager.set_known_fact("puerta", "abierta")
    assert motor_b.state_manager.get_known_fact("puerta") is None
    assert motor_b.fronts_with_clocks() == []
    assert not list(motor_b.vault_path.rglob("Hermana*"))
    assert biblioteca.obtener_ficha(a) and not biblioteca.obtener_ficha(b)
    assert {c["id"] for c in biblioteca.listar()} == {a, b}
    assert biblioteca.obtener(a) is motor_a


def test_cada_persona_ve_solo_sus_campanias(biblioteca):
    biblioteca.crear("Secreta", owner="ana")
    assert [c["id"] for c in biblioteca.listar("ana")] == ["secreta"]
    assert biblioteca.listar("beto") == [] and biblioteca.listar() == []
    with pytest.raises(LookupError):
        biblioteca.obtener("secreta", "beto")


@pytest.mark.parametrize("slug", ["../x", "_personas", "", "..", "a/b", "/etc", "principal"])
def test_no_se_puede_salir_de_la_carpeta(biblioteca, slug):
    with pytest.raises(LookupError):
        biblioteca.obtener(slug)


def test_nombres_invalidos_o_repetidos(biblioteca):
    biblioteca.crear("Uno")
    for nombre, sistema in (("uno", "generic"), ("!!", "generic"), ("Principal", "generic"), ("Dos", "../x")):
        with pytest.raises(ValueError):
            biblioteca.crear(nombre, sistema)


def test_la_partida_anterior_sigue_disponible_como_principal(biblioteca, tmp_path):
    from narrator.core.state_manager import StateManager

    viejo = StateManager(str(tmp_path / "estado_campana.yaml"))
    viejo.data["meta"]["campana"] = "La de siempre"
    viejo.save()
    assert biblioteca.listar()[0] == {"id": "principal", "nombre": "La de siempre",
                                      "sistema": "generic", "sesion": 0}
    assert biblioteca.obtener("principal").vault_path == tmp_path / "vault"
    assert biblioteca.listar("ana") == []


def test_la_nota_de_obsidian_refleja_el_reloj_y_no_al_reves(biblioteca):
    motor = biblioteca.obtener(biblioteca.crear("N", plantilla="noches_de_ceniza"))
    change_clock(motor.state_manager, FRENTE, 2)
    motor.orchestrator.sync_fronts()
    assert _nota(motor).read_text(encoding="utf-8").count("[x]") == 2
    _nota(motor).write_text(_nota(motor).read_text(encoding="utf-8").replace("[ ]", "[x]"), encoding="utf-8")
    motor.orchestrator.retriever.invalidate_cache()
    motor.orchestrator.sync_fronts()
    assert _nota(motor).read_text(encoding="utf-8").count("[x]") == 2
    assert next(f for f in motor.fronts_with_clocks() if f["nombre"] == FRENTE)["tick"] == 2


def test_partida_vieja_conserva_el_avance_que_solo_estaba_en_la_nota(biblioteca):
    motor = biblioteca.obtener(biblioteca.crear("N", plantilla="noches_de_ceniza"))
    motor.state_manager.data["meta"].pop("relojes_unificados")
    nota = _nota(motor)
    nota.write_text(nota.read_text(encoding="utf-8").replace("[ ]", "[x]", 3), encoding="utf-8")
    motor.orchestrator.retriever.invalidate_cache()
    motor.orchestrator.sync_fronts()
    assert next(f for f in motor.fronts_with_clocks() if f["nombre"] == FRENTE)["tick"] == 3


def test_una_nota_nueva_de_frente_entra_con_su_avance(biblioteca):
    motor = biblioteca.obtener(biblioteca.crear("N"))
    carpeta = motor.vault_path / "Frentes"
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / "Marea.md").write_text(
        "---\ntipo: frente\nnombre: Marea\n---\n1. [x] a\n2. [ ] b\n3. [ ] c\n", encoding="utf-8")
    motor.orchestrator.retriever.invalidate_cache()
    motor.orchestrator.sync_fronts()
    frente = motor.fronts_with_clocks()[0]
    assert (frente["nombre"], frente["tick"], frente["max"]) == ("Marea", 1, 3)


def test_avanzar_el_mundo_mueve_cada_reloj_una_vez(biblioteca):
    motor = biblioteca.obtener(biblioteca.crear("N", plantilla="noches_de_ceniza"))
    avance = {"nombre": FRENTE, "ticks": 99, "razon": "Se reúnen en el puerto"}
    resultado = motor.advance_world(Modelo([avance, avance, {"nombre": "Inventado", "ticks": 1}, "x"]))
    assert [(a["nombre"], a["ticks"]) for a in resultado["advances"]] == [(FRENTE, 2)]
    assert next(f for f in motor.fronts_with_clocks() if f["nombre"] == FRENTE)["tick"] == 2
    assert _nota(motor).read_text(encoding="utf-8").count("[x]") == 2


def test_si_el_modelo_falla_el_mundo_no_se_mueve(biblioteca):
    motor = biblioteca.obtener(biblioteca.crear("N", plantilla="noches_de_ceniza"))
    antes = motor.fronts_with_clocks()
    with pytest.raises(RuntimeError, match="sin cupo"):
        motor.advance_world(Modelo("[Error LLM: sin cupo]"))
    assert motor.fronts_with_clocks() == antes


def test_frente_reactivo_del_manifiesto_avanza_con_el_combate(biblioteca):
    motor = biblioteca.obtener(biblioteca.crear("N", plantilla="noches_de_ceniza"))
    motor.record_event("combate", 2)
    motor.record_event("dialogo", 1)
    assert next(f for f in motor.fronts_with_clocks() if f["nombre"] == FRENTE)["tick"] == 1
