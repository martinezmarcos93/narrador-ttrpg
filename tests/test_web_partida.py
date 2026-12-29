"""La web contra el motor real (el modelo es lo único simulado)."""

import threading

import pytest

from narrator.core.campaign import load_campaign, read_manifest
from narrator.core.narrator_service import NarratorService
from narrator.web.app import create_app
from narrator.web.service import WebApplicationService
from narrator.web.store import WebStore


class Modelo:
    def __init__(self, respuesta="Llueve sobre el puerto. Nadie contesta."):
        self.respuesta, self.pedidos = respuesta, []

    def chat(self, messages, max_tokens=300):
        self.pedidos.append(messages)
        return self.respuesta(messages) if callable(self.respuesta) else self.respuesta

    def stream_chat(self, messages, on_chunk, on_done, max_tokens=600):
        full = self.chat(messages, max_tokens)
        for i in range(0, len(full), 7):
            on_chunk(full[i:i + 7])
        on_done(full)


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.delenv("NARRATOR_API_KEY", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(
        f"sistema_activo: vtm_v20\nsystems_path: data/systems\n"
        f"vault: {{path: '{tmp_path / 'vault'}'}}\nestado: {{path: '{tmp_path / 'estado.yaml'}'}}\n"
        f"cerebro: {{path: '{tmp_path / 'cerebro'}'}}\n", encoding="utf-8")
    motor = NarratorService(config_path=str(config))
    motor.orchestrator.retriever._embedder._available = False
    load_campaign(read_manifest("data/campaigns/noches_de_ceniza.yaml"), motor.state_manager,
                  tmp_path / "vault")
    modelo = Modelo()
    app = create_app(web_service=WebApplicationService(motor, WebStore(tmp_path / "w.db"), llm=modelo))
    client = app.test_client()
    sid = client.post("/api/v1/sessions", json={"campaign": "c", "system": "vtm_v20"}).json["session_id"]
    return app, client, sid, modelo, motor


def test_la_tirada_llega_al_turno_siguiente_y_se_narra_una_sola_vez(web):
    _, client, sid, modelo, _ = web
    tirada = client.post("/api/v1/rolls/resolve", json={
        "session_id": sid, "action_text": "Disparo al guardia", "rolls": [9, 8, 2], "sides": 10,
        "system_slug": "vtm_v20", "character": {"nombre": "Vera", "destreza": 3}}).json["result"]
    client.post("/api/v1/turns", json={"session_id": sid, "text": "Disparo"})
    assert tirada["detalle"] in modelo.pedidos[0][0]["content"]
    client.post("/api/v1/turns", json={"session_id": sid, "text": "Espero"})
    assert tirada["detalle"] not in modelo.pedidos[-1][0]["content"]


def test_dos_turnos_simultaneos_conservan_los_cuatro_mensajes(web):
    app, client, sid, modelo, _ = web
    barrera = threading.Barrier(2)

    def jugar(texto):
        barrera.wait()
        app.test_client().post("/api/v1/turns", json={"session_id": sid, "text": texto})

    hilos = [threading.Thread(target=jugar, args=(t,)) for t in ("Entro", "Salgo")]
    [h.start() for h in hilos], [h.join() for h in hilos]
    client.post("/api/v1/turns", json={"session_id": sid, "text": "Miro"})
    usuario = [m["content"] for m in modelo.pedidos[-1] if m["role"] == "user"]
    assert sorted(usuario[:2]) == ["Entro", "Salgo"] and usuario[2] == "Miro"


def test_si_el_modelo_falla_el_turno_no_ocurrio(web):
    _, client, sid, modelo, motor = web
    antes = motor.state_manager.data["escena_actual"].get("turno_narrativo", 0)
    modelo.respuesta = "[Error LLM (404): model not found]"
    r = client.post("/api/v1/turns", json={"session_id": sid, "text": "Entro"}).json
    assert "404" in r["error"] and r["text"] == ""
    assert motor.state_manager.data["escena_actual"].get("turno_narrativo", 0) == antes
    modelo.respuesta = "La puerta cede."
    client.post("/api/v1/turns", json={"session_id": sid, "text": "Entro de nuevo"})
    assert [m["content"] for m in modelo.pedidos[-1][1:]] == ["Entro de nuevo"]


def test_el_stream_no_muestra_bloques_tecnicos(web):
    _, client, sid, modelo, _ = web
    modelo.respuesta = ("<think>plan secreto</think>Se abre la puerta. [state: field=x delta=1] Hace frío.\n"
                        "```json-proposal\n{\"events\": [\"abre\"]}\n```")
    cuerpo = client.post("/api/v1/turns/stream",
                         json={"session_id": sid, "text": "Abro"}).get_data(as_text=True)
    chunks = [b for b in cuerpo.split("\n\n") if b.startswith("event: chunk")]
    assert chunks and "Se abre la puerta." in "".join(chunks)
    for tecnico in ("think", "secreto", "json-proposal", "state:", "events"):
        assert tecnico not in "".join(chunks)


def test_clave_admin_reservada_y_fuerza_bruta_limitada(tmp_path, monkeypatch):
    store = WebStore(tmp_path / "w.db")
    with pytest.raises(ValueError):
        store.crear_clave(" Admin ")
    monkeypatch.setenv("NARRATOR_API_KEY", "k")
    monkeypatch.setenv("NARRATOR_RATE_LIMIT", "2")
    client = create_app(web_service=WebApplicationService(object(), store, llm=object())).test_client()
    malos = [client.get("/api/v1/sessions", headers={"Authorization": "Bearer x"}).status_code
             for _ in range(3)]
    assert malos == [401, 401, 429]
    assert client.get("/api/v1/sessions", headers={"Authorization": "Bearer k"}).status_code == 200


def test_cambiar_de_modelo_es_del_administrador_y_se_valida(tmp_path, monkeypatch):
    class Modelos:
        backend = "ollama"

        def estado(self):
            return {"backend": self.backend}

        def cambiar(self, backend, local_model=""):
            self.backend = backend
            return self.estado()

    class Motor:
        models = Modelos()

    monkeypatch.setenv("NARRATOR_API_KEY", "maestra")
    store = WebStore(tmp_path / "w.db")
    _, ana = store.crear_clave("ana")
    client = create_app(web_service=WebApplicationService(Motor(), store)).test_client()

    def cambiar(clave, backend="opencode"):
        return client.put("/api/v1/models", json={"backend": backend},
                          headers={"Authorization": f"Bearer {clave}"})

    assert cambiar(ana).status_code == 403 and Motor.models.backend == "ollama"
    assert cambiar("maestra", "otro").status_code == 400
    assert cambiar("maestra").json == {"backend": "opencode"}
