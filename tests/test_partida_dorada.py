"""Partida dorada: turnos completos con LLM simulado, mirando QUÉ llega al prompt.

A diferencia de los tests por módulo, acá se comprueba el circuito entero:
lo que el motor guarda tiene que volver al narrador y mover el mundo.
"""
import json
from pathlib import Path

import pytest

from narrator.core import secrets
from narrator.core.campaign import load_campaign, read_manifest
from narrator.core.narrator_service import NarratorService

ROOT = Path(__file__).resolve().parent.parent


class Guion:
    """LLM simulado: responde lo guionado y recuerda cada prompt recibido."""

    def __init__(self, *respuestas):
        self.respuestas = list(respuestas)
        self.pedidos = []

    def chat(self, messages, max_tokens=0):
        self.pedidos.append(messages)
        if len(self.respuestas) > 1:
            return self.respuestas.pop(0)
        return self.respuestas[0] if self.respuestas else "La noche sigue."

    @property
    def prompt(self):
        return self.pedidos[0][0]["content"]


def con_propuesta(texto="Narro.", **propuesta):
    return f"{texto}\n```json-proposal\n{json.dumps(propuesta, ensure_ascii=False)}\n```"


class Partida:
    def __init__(self, tmp_path):
        config = tmp_path / "config.yaml"
        config.write_text(
            f"systems_path: {ROOT / 'data' / 'systems'}\n"
            f"vault:\n  path: {tmp_path / 'vault'}\n"
            f"cerebro:\n  path: {tmp_path / 'cerebro'}\n"
            f"estado:\n  path: {tmp_path / 'estado.yaml'}\n",
            encoding="utf-8",
        )
        self.vault = tmp_path / "vault"
        self.service = NarratorService(config_path=str(config))
        self.state = self.service.state_manager
        resumen = load_campaign(
            read_manifest(ROOT / "data/campaigns/noches_de_ceniza.yaml"),
            self.state, self.vault, systems_path=ROOT / "data/systems",
        )
        self.app = {"system_slug": "vtm_v20", "messages": [],
                    "character": resumen["protagonista"]}

    def turno(self, texto, *respuestas):
        llm = Guion(*respuestas)
        self.resultado = self.service.run_turn(self.app, texto, llm)
        return llm.prompt


@pytest.fixture
def partida(tmp_path, monkeypatch):
    monkeypatch.setattr("narrator.core.embedder.Embedder.is_available", lambda self: False)
    return Partida(tmp_path)


def test_nombrar_a_cualquier_entidad_no_rompe_el_turno(partida):
    for nombre in ("Valerius", "Mara Quiroga", "El Tuerto", "Hermana Clara", "Camarilla",
                   "Comedor San Roque", "Túneles de la Línea A"):
        partida.turno(f"Hablo con {nombre}")
        assert partida.resultado["text"]


def test_las_notas_de_campania_llegan_al_narrador(partida):
    prompt = partida.turno("Bajo a los túneles del subte a buscar refugio")
    assert "Dominio Nosferatu" in prompt


def test_la_regla_de_la_casa_siempre_esta_presente(partida):
    prompt = partida.turno("Camino por la calle")
    assert "se recupera completa al inicio de cada sesión" in prompt


def test_un_hecho_guardado_vuelve_al_prompt_y_se_puede_cambiar(partida):
    partida.turno("Reviso el sótano", con_propuesta(facts={"puerta_sotano": "cerrada_con_llave"}))
    assert "puerta_sotano=cerrada_con_llave" in partida.turno("Sigo")
    sangre = partida.app["character"]["sangre"]
    partida.turno("La abro", con_propuesta(
        facts={"puerta_sotano": "abierta"},
        character_changes=[{"field": "sangre", "delta": -1}],
    ))
    assert partida.app["character"]["sangre"] == sangre - 1
    prompt = partida.turno("Bajo")
    assert "puerta_sotano=abierta" in prompt and "cerrada_con_llave" not in prompt


def test_el_turno_avanza_y_dispara_vencimientos(partida):
    partida.state.add_pending_consequence("Llega la policía", due="turno:3")
    for esperado in (1, 2, 3):
        partida.turno("Espero en la esquina")
        assert partida.state.data["escena_actual"]["turno_narrativo"] == esperado
    assert not any(c["consecuencia"] == "Llega la policía"
                   for c in partida.state.get_pending_consequences())


def test_una_pregunta_de_reglas_no_consume_turno(partida):
    partida.turno("(fuera de rol) ¿cómo funciona la Celeridad?")
    assert partida.state.data["escena_actual"]["turno_narrativo"] == 0


def test_error_del_llm_no_deja_rastro_y_conserva_lo_pendiente(partida):
    partida.service.orchestrator._pending_interruption = "Revuelta anarquista"
    partida.turno("Entro", "[Error LLM: connection refused]")
    assert partida.resultado["error"]
    assert partida.app["messages"] == []
    assert partida.state.data["escena_actual"]["turno_narrativo"] == 0
    prompt = partida.turno("Entro", "Entrás.")
    assert "EVENTO FORZOSO" in prompt
    assert "EVENTO FORZOSO" not in partida.turno("Sigo")


def test_lo_invalido_se_descarta_y_lo_valido_se_aplica(partida):
    partida.turno("Peleo", con_propuesta(
        events=["Lucía rompió la vidriera"],
        npcs=[{"nombre": "Bruno", "rol": "matón"}],
        character_changes=[{"field": "hp", "delta": -3}, {"field": "salud_danio", "delta": 1}],
    ))
    resultado = partida.resultado["proposal_result"]
    assert resultado["applied"] and resultado["fallback"]["mode"] == "partial"
    assert len(resultado["rejected"]) == 1 and "hp" in str(resultado["rejected"][0])
    assert partida.app["character"]["salud_danio"] == 1
    assert "hp" not in partida.app["character"]
    assert (partida.vault / "NPCs" / "Bruno.md").exists()
    assert "Lucía rompió la vidriera" in partida.turno("Sigo")


def test_npc_oculto_no_llega_al_narrador_y_los_presentes_si(partida):
    (partida.vault / "NPCs" / "AAA.md").write_text(
        '---\ntipo: npc\nnombre: "Traidor Oculto"\nrol: asesino\nvisibilidad: secreto\n---\nx',
        encoding="utf-8")
    for i in range(12):
        (partida.vault / "NPCs" / f"A{i}.md").write_text(
            f'---\ntipo: npc\nnombre: "Relleno {i}"\nrol: extra\n---\nx', encoding="utf-8")
    prompt = partida.turno("Miro alrededor")
    assert "Traidor Oculto" not in prompt
    assert "Ghoul que regenta un comedor" in prompt  # Hermana Clara está en escena


def test_npc_con_comillas_queda_legible(partida):
    partida.turno("Miro", con_propuesta(npcs=[{"nombre": 'Juan "Rata" Pérez', "rol": "soplón: vende"}]))
    npcs = partida.service.orchestrator.retriever.get_by_type("npc", max_files=99)
    assert any(n["meta"].get("nombre") == 'Juan "Rata" Pérez' for n in npcs)


def test_secreto_descubierto_por_la_protagonista_deja_de_estar_oculto(partida):
    for _ in range(3):
        secrets.reveal_clue(partida.state, "cacería-valerius", character="Lucía Ferro")
    partida.state.data["escena_actual"]["npcs_presentes"] = ["Valerius"]
    verdad = "Valerius ordenó a sus ghouls secuestrar indigentes."
    prompt = partida.turno("Lo encaro", verdad)
    assert "oculto 0/3" not in prompt and "REVELADO" in prompt
    assert partida.resultado["leaks"] == [] and partida.resultado["text"] == verdad


def test_una_fuga_se_borra_del_texto_pero_no_lo_demas(partida):
    partida.turno("Pienso", "Llueve sobre el comedor. Valerius ordenó a sus ghouls secuestrar "
                            "indigentes para un ritual. Un perro ladra.")
    assert partida.resultado["leaks"] == ["cacería-valerius"]
    assert partida.resultado["text"] == "Llueve sobre el comedor. Un perro ladra."
    assert "secuestrar" not in partida.app["messages"][-1]["content"]


def test_el_estado_no_se_duplica_ni_ahoga_el_contexto(partida):
    for i in range(12):
        partida.state.set_flag(f"flag_{i}", "valor con varias palabras para simular " * 2)
    for i in range(8):
        partida.state.add_pending_consequence("algo va a pasar en la ciudad de noche " * 6 + str(i),
                                              trigger=f"raro{i}")
    prompt = partida.turno("Bajo a los túneles del subte")
    assert prompt.count("NPCs presentes:") == 1
    assert "Dominio Nosferatu" in prompt


def test_la_causalidad_queda_en_el_registro_del_turno(partida):
    partida.state.add_pending_consequence("Suena un disparo", trigger="siguiente turno")
    partida.turno("Espero")
    assert partida.resultado["contract"]["state_delta"]["causalidad"]["activations"] == 1


def test_veinte_turnos_seguidos_mantienen_un_estado_coherente(partida):
    for i in range(20):
        partida.turno(f"Avanzo por la calle número {i}", con_propuesta(
            f"Paso {i}.", events=[f"Lucía cruzó la calle {i}"], facts={"ultima_calle": i}))
        assert partida.resultado["proposal_result"]["applied"], i
    assert partida.state.data["escena_actual"]["turno_narrativo"] == 20
    prompt = partida.turno("Miro atrás")
    assert "ultima_calle=19" in prompt and "Lucía cruzó la calle 19" in prompt
    assert len(partida.app["messages"]) == 42
