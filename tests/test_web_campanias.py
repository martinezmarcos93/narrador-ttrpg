"""La web completa contra la biblioteca de campañas real; solo se simula el modelo."""

import io
import json
import time

import pymupdf
import pytest

from narrator.core.campaign_library import CampaignLibrary
from narrator.core.state_manager import StateManager
from narrator.web.app import create_app
from narrator.web.service import WebApplicationService
from narrator.web.store import WebStore


class Modelo:
    def __init__(self):
        self.pedidos, self.respuesta = [], "Llueve sobre el puerto."

    def chat(self, messages, max_tokens=300):
        self.pedidos.append(messages)
        return self.respuesta


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.delenv("NARRATOR_API_KEY", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(
        f"systems_path: data/systems\nvault: {{path: '{tmp_path / 'vault'}'}}\n"
        f"estado: {{path: '{tmp_path / 'estado_campana.yaml'}'}}\n"
        f"cerebro: {{path: '{tmp_path / 'cerebro'}'}}\n"
        f"campanas: {{path: '{tmp_path / 'campanas'}'}}\n", encoding="utf-8")
    monkeypatch.setattr("narrator.core.embedder.Embedder.is_available", lambda self: False)
    modelo, store = Modelo(), WebStore(tmp_path / "w.db")
    app = create_app(web_service=WebApplicationService(
        sessions=store, llm=modelo, library=CampaignLibrary(str(config))))
    client = app.test_client()
    client.modelo, client.store, client.raiz = modelo, store, tmp_path / "campanas"
    return client


def _abrir(client, nombre="Noches", plantilla="noches_de_ceniza", sistema="vtm_v20", **kw):
    c = client.post("/api/v1/campaigns", json={"name": nombre, "system": sistema, "template": plantilla}, **kw)
    assert c.status_code == 201, c.json
    return client.post("/api/v1/sessions", json={"campaign": c.json["id"]}, **kw).json["session_id"]


def _pdf(texto):
    doc = pymupdf.open()
    for parrafo in texto:
        doc.new_page().insert_text((40, 60), parrafo)
    return doc.tobytes()


def _subir(client, url, datos, nombre="manual.pdf"):
    return client.post(url, data={"file": (io.BytesIO(datos), nombre)}, content_type="multipart/form-data")


def _esperar(client, job_id):
    for _ in range(100):
        job = client.get(f"/api/v1/jobs/{job_id}").json
        if job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("la tarea no terminó")


def _turno(client, sid, texto="Miro"):
    return client.post("/api/v1/turns", json={"session_id": sid, "text": texto}).json


def test_la_partida_se_retoma_tal_cual(web):
    sid = _abrir(web)
    _turno(web, sid, "Entro al bar")
    vista = web.get(f"/api/v1/sessions/{sid}").json
    assert [m["content"] for m in vista["messages"]] == ["Entro al bar", "Llueve sobre el puerto."]
    assert vista["character"]["nombre"] and vista["sheet"][0]["campos"]
    assert {f["nombre"] for f in vista["fronts"]} >= {"Revuelta anarquista"}
    assert vista["session_number"] == 1


def test_los_turnos_de_una_campania_no_aparecen_en_otra(web):
    a, b = _abrir(web, "A"), _abrir(web, "B", "", "dnd_5e")
    _turno(web, a, "Incendio el muelle")
    _turno(web, b, "Bajo a la mazmorra")
    prompt_b = json.dumps(web.modelo.pedidos[-1], ensure_ascii=False)
    assert "muelle" not in prompt_b and "Constitución" not in prompt_b
    assert web.get(f"/api/v1/sessions/{b}").json["system"] == "dnd_5e"


def test_una_sesion_nueva_recuerda_la_anterior_y_conserva_la_ficha(web):
    sid = _abrir(web)
    web.put(f"/api/v1/sessions/{sid}/character", json={"nombre": "Vera", "destreza": 4})
    web.modelo.respuesta = "Dejás la medalla en el altar."
    _turno(web, sid)
    web.modelo.respuesta = '[{"nombre": "Revuelta anarquista", "ticks": 1, "razon": "Se arman"}]'
    _esperar(web, web.post(f"/api/v1/sessions/{sid}/world/advance", json={}).json["job_id"])
    otra = web.post("/api/v1/sessions", json={"campaign": "noches"}).json["session_id"]
    estado = StateManager(str(web.raiz / "noches" / "estado.yaml"))
    assert estado.load()
    resumen = estado.get_last_session_summary()
    assert "Dejás la medalla en el altar." in resumen and "Se arman" in resumen
    vista = web.get(f"/api/v1/sessions/{otra}").json
    assert vista["messages"] == [] and vista["character"]["nombre"] == "Vera" and vista["session_number"] == 2
    _turno(web, otra)
    assert "Dejás la medalla en el altar." in web.modelo.pedidos[-1][0]["content"]


def test_los_dados_del_servidor_respetan_cantidad_y_caras(web):
    sid = _abrir(web)
    pedido = {"session_id": sid, "action_text": "Disparo", "count": 20, "sides": 10}
    r = web.post("/api/v1/rolls/resolve", json=pedido).json
    assert len(r["rolls"]) == 20 and set(r["rolls"]) <= set(range(1, 11)) and len(set(r["rolls"])) > 1
    for _ in range(5):
        cuatro = web.post("/api/v1/rolls/resolve", json={**pedido, "sides": 4}).json["rolls"]
        assert set(cuatro) <= {1, 2, 3, 4}
    r = web.post("/api/v1/rolls/resolve", json=pedido).json
    assert web.get(f"/api/v1/sessions/{sid}").json["pending_roll"] == r["result"]["detalle"]
    for malo in ({"count": 0}, {"count": 21}, {"count": True}, {"rolls": [1]}):
        assert web.post("/api/v1/rolls/resolve", json={**pedido, **malo}).status_code == 400


def test_el_manual_se_lee_entero_y_se_cita(web):
    sid = _abrir(web, "M", "")
    paginas = ["relleno " * 8 for _ in range(300)] + ["La regla del Umbral Carmesi exige gastar tres velas."]
    r = _subir(web, f"/api/v1/sessions/{sid}/manuals", _pdf(paginas))
    assert r.status_code == 201 and r.json["manuals"] == ["manual.pdf"]
    _turno(web, sid, "Uso el Umbral Carmesi")
    assert "tres velas" in web.modelo.pedidos[-1][0]["content"]
    assert _subir(web, f"/api/v1/sessions/{sid}/manuals", _pdf(["x"])).status_code == 400  # repetido
    web.delete(f"/api/v1/sessions/{sid}/manuals")
    _turno(web, sid, "Uso el Umbral Carmesi")
    assert "tres velas" not in web.modelo.pedidos[-1][0]["content"]


def test_archivos_que_no_son_pdf_o_demasiado_grandes(web, monkeypatch):
    sid = _abrir(web, "M", "")
    for datos in (b"hola", b"%PDF-roto", _pdf([""])):
        assert _subir(web, f"/api/v1/sessions/{sid}/manuals", datos).status_code == 400
    grande = b"%PDF-" + b"0" * 300_000  # supera el tope de JSON, no el de archivos
    assert _subir(web, f"/api/v1/sessions/{sid}/manuals", grande).status_code == 400
    assert web.post("/api/v1/turns", data=b"0" * 300_000).status_code == 413


def test_la_planilla_en_pdf_llena_la_ficha(web):
    sid = _abrir(web, "M", "")
    web.modelo.respuesta = 'Listo: {"nombre": "Ilse", "clan": "Brujah", "fuerza": 3}'
    job = _subir(web, f"/api/v1/sessions/{sid}/sheet", _pdf(["Nombre: Ilse"])).json["job_id"]
    assert _esperar(web, job)["status"] == "done"
    assert "fuerza" in web.modelo.pedidos[-1][0]["content"]  # pide las claves del sistema
    assert web.get(f"/api/v1/sessions/{sid}").json["character"]["nombre"] == "Ilse"
    web.modelo.respuesta = "no sé"
    job = _subir(web, f"/api/v1/sessions/{sid}/sheet", _pdf(["Nombre: X"])).json["job_id"]
    assert _esperar(web, job)["status"] == "error"
    assert web.get(f"/api/v1/sessions/{sid}").json["character"]["nombre"] == "Ilse"


def test_avanzar_el_mundo_desde_la_web(web):
    sid = _abrir(web)
    antes = {f["nombre"]: f["tick"] for f in web.get(f"/api/v1/sessions/{sid}").json["fronts"]}
    web.modelo.respuesta = '[{"nombre": "Revuelta anarquista", "ticks": 1, "razon": "Se arman"}]'
    job = _esperar(web, web.post(f"/api/v1/sessions/{sid}/world/advance", json={}).json["job_id"])
    assert job["status"] == "done", job
    despues = {f["nombre"]: f["tick"] for f in web.get(f"/api/v1/sessions/{sid}").json["fronts"]}
    assert despues["Revuelta anarquista"] == antes["Revuelta anarquista"] + 1


def test_el_relato_entre_sesiones_no_revela_secretos(web):
    sid = _abrir(web)
    secreto = "Valerius ordenó a sus ghouls secuestrar indigentes para un ritual de diablerie"
    respuestas = iter([
        json.dumps([{"nombre": "Revuelta anarquista", "ticks": 1, "razon": secreto}]),
        f"Llueve en Constitución.\n\n{secreto}.",
    ])
    web.modelo.chat = lambda messages, max_tokens=300: next(respuestas)
    job = _esperar(web, web.post(f"/api/v1/sessions/{sid}/world/advance", json={}).json["job_id"])
    assert "Llueve en Constitución." in job["result"]
    assert "diablerie" not in json.dumps(job, ensure_ascii=False)


def test_una_idea_se_vuelve_npc_y_el_narrador_la_conoce(web):
    sid = _abrir(web, "M", "")
    ideas = web.post(f"/api/v1/sessions/{sid}/ideas",
                     json={"title": "Tobías Quirós", "content": "Relojero ciego."}).json["ideas"]
    url = f"/api/v1/sessions/{sid}/ideas/"
    assert web.post(url + "..%2f..%2festado/promote", json={"kind": "npc"}).status_code == 404
    assert web.post(url + ideas[0]["id"] + "/promote", json={"kind": "npc"}).json["ideas"][0]["estado"] == "implemented"
    _turno(web, sid, "Busco a Tobías Quirós")
    assert "Relojero ciego." in web.modelo.pedidos[-1][0]["content"]


def test_exportar(web):
    sid = _abrir(web)
    _turno(web, sid, "Entro al bar")
    r = web.get(f"/api/v1/sessions/{sid}/export")
    texto = r.get_data(as_text=True)
    assert "noches-sesion-01.md" in r.headers["Content-Disposition"]
    assert "**Jugador:** Entro al bar" in texto and "Revuelta anarquista: " in texto


def test_nada_de_una_persona_es_accesible_para_otra(web):
    ana = {"headers": {"Authorization": f"Bearer {web.store.crear_clave('ana')[1]}"}}
    beto = {"headers": {"Authorization": f"Bearer {web.store.crear_clave('beto')[1]}"}}
    sid = _abrir(web, "Secreta", **ana)
    base = f"/api/v1/sessions/{sid}"
    job = web.post(f"{base}/world/advance", json={}, **ana).json["job_id"]
    for metodo, url in (("get", base), ("put", f"{base}/character"), ("get", f"{base}/export"),
                        ("post", f"{base}/world/advance"), ("get", f"{base}/ideas"),
                        ("delete", f"{base}/manuals"), ("get", f"/api/v1/jobs/{job}")):
        assert getattr(web, metodo)(url, json={}, **beto).status_code == 404, url
    assert web.get("/api/v1/campaigns", **beto).json["campanias"] == []
    assert web.post("/api/v1/sessions", json={"campaign": "secreta"}, **beto).status_code == 404
    assert web.get(base, **ana).json["vault_path"] == ""  # no revela rutas del servidor


def test_errores_de_campania_son_400_y_no_dejan_restos(web):
    def crear(**kw):
        return web.post("/api/v1/campaigns", json={"name": "Uno", "system": "generic", **kw}).status_code

    assert crear(system="inexistente") == 400 and crear(template="../../config/config") == 400
    assert not (web.raiz / "uno").exists()
    assert crear() == 201 and crear() == 400


def test_si_falla_la_carga_no_queda_la_carpeta_a_medias(web, monkeypatch):
    def falla(*args, **kwargs):
        raise OSError("disco lleno")

    monkeypatch.setattr("narrator.core.campaign_library.load_campaign", falla)
    pedido = {"name": "Dos", "system": "generic"}
    assert web.post("/api/v1/campaigns", json=pedido).status_code == 500
    monkeypatch.undo()
    monkeypatch.delenv("NARRATOR_API_KEY", raising=False)
    assert web.post("/api/v1/campaigns", json=pedido).status_code == 201
