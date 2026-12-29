"""Selector de modelos: locales (Ollama) o cascada gratuita de OpenCode.

La cascada se prueba contra un servidor HTTP de verdad, no contra un mock.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from narrator.core.embedder import Embedder
from narrator.core.providers import CascadeClient, ModelRouter

PEDIDO = [{"role": "system", "content": "Sos el narrador."}, {"role": "user", "content": "Entro."}]


@pytest.fixture(autouse=True)
def _aislar(monkeypatch):
    monkeypatch.setattr(Embedder, "local_enabled", True)
    monkeypatch.delenv("NARRATOR_MODEL", raising=False)
    monkeypatch.setenv("LITELLM_MASTER_KEY", "clave-de-prueba")


@pytest.fixture
def proxy():
    """Imita al proxy LiteLLM; ``proxy.modo`` elige cómo se porta."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _responder(self, status, body, tipo="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", tipo)
            self.send_header("x-litellm-model-name", "gemini/gratis")
            self.send_header("x-litellm-model-group", self.server.responde)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            ok = self.headers.get("Authorization") == "Bearer clave-de-prueba"
            self._responder(200 if ok else 401, b"{}")

        def do_POST(self):
            pedido = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.pedidos.append(pedido)
            if self.server.modo == "caido":
                return self._responder(429, json.dumps({"error": {"message": "sin cupo"}}).encode())
            texto = None if self.server.modo == "vacio" else "La niebla avanzó."
            self._responder(200, json.dumps({"choices": [{"message": {"content": texto}}]}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.pedidos, server.modo, server.responde = [], "ok", "auto-free"
    server.url = f"http://127.0.0.1:{server.server_port}/v1"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _router(proxy, **kwargs):
    # Ollama apunta a un puerto cerrado: si algo lo llama, no hay respuesta.
    return ModelRouter({"llm": {"backend": "opencode", "base_url": "http://127.0.0.1:9",
                                "opencode": {"base_url": proxy.url}}}, **kwargs)


def test_por_defecto_narra_ollama_con_el_modelo_de_la_configuracion():
    router = ModelRouter({"llm": {"model": "mistral:7b", "base_url": "http://127.0.0.1:9"}})
    assert router.backend == "ollama" and router.model == "mistral:7b"
    assert router.client.base_url == "http://127.0.0.1:9"
    assert Embedder.local_enabled


def test_si_el_modelo_configurado_no_esta_instalado_usa_uno_que_si(monkeypatch):
    monkeypatch.setattr("narrator.core.providers.LLMClient.get_models",
                        lambda self: ["nomic-embed-text:latest", "bge-m3:latest", "qwen3:1.7b"])
    router = ModelRouter({"llm": {"model": "mistral:7b"}})
    assert router.model == "qwen3:1.7b"
    assert router.modelos_locales() == ["qwen3:1.7b"]


def test_backend_desconocido_da_error_claro():
    with pytest.raises(ValueError, match="lmstudio"):
        ModelRouter({"llm": {"backend": "lmstudio"}})


def test_opencode_narra_por_la_cascada_y_deja_margen_para_razonar(proxy):
    router = _router(proxy)
    assert router.chat(PEDIDO, max_tokens=600) == "La niebla avanzó."
    pedido = proxy.pedidos[0]
    assert pedido["model"] == "auto-free" and pedido["messages"] == PEDIDO
    assert pedido["max_tokens"] >= 600 + 1500  # si no, el razonamiento se come la respuesta
    estado = router.estado()
    assert estado["disponible"] and estado["sale_de_la_maquina"]
    assert estado["ultimo_modelo"] == "gemini/gratis"


def test_cada_modelo_tiene_un_limite_de_espera_menor_que_el_total(proxy):
    router = _router(proxy)
    router.chat(PEDIDO)
    assert 0 < proxy.pedidos[0]["timeout"] <= 30


def test_tras_un_salto_sigue_con_el_que_respondio_y_vuelve_si_falla(proxy, monkeypatch):
    router = _router(proxy)
    proxy.responde = "respaldo-b"
    [router.chat(PEDIDO) for _ in range(2)]
    proxy.modo = "caido"
    router.chat(PEDIDO)
    proxy.modo = "ok"
    router.chat(PEDIDO)
    ahora = __import__("time").monotonic()
    monkeypatch.setattr("narrator.core.providers.time.monotonic", lambda: ahora + 3600)
    router.chat(PEDIDO)
    assert [p["model"] for p in proxy.pedidos] == [
        "auto-free", "respaldo-b",       # salto recordado
        "respaldo-b", "auto-free",       # falla el atajo: cascada completa en el mismo pedido
        "auto-free", "auto-free",        # olvidado; y el nuevo atajo vence con el tiempo
    ]


def test_el_modo_en_vivo_entrega_el_texto_y_no_muestra_errores(proxy):
    partes, final = [], []
    router = _router(proxy)
    router.stream_chat(PEDIDO, partes.append, final.append)
    assert partes == final == ["La niebla avanzó."]
    proxy.modo = "caido"
    router.stream_chat(PEDIDO, partes.append, final.append)
    assert len(partes) == 1 and final[1].startswith("[Error")


@pytest.mark.parametrize("modo,pista", [("caido", "sin cupo"), ("vacio", "vacía")])
def test_los_fallos_de_la_cascada_se_informan_como_error(proxy, modo, pista):
    proxy.modo = modo
    texto = _router(proxy).chat(PEDIDO)
    assert texto.startswith("[Error") and pista in texto


def test_sin_clave_o_sin_proxy_el_mensaje_dice_que_falta(proxy, monkeypatch):
    assert "litellm-opencode" in CascadeClient(base_url="http://127.0.0.1:9/v1").chat(PEDIDO)
    monkeypatch.delenv("LITELLM_MASTER_KEY")
    assert "LITELLM_MASTER_KEY" in _router(proxy).chat(PEDIDO)
    assert not _router(proxy).is_connected()


def test_opencode_apaga_todo_lo_local(proxy, monkeypatch):
    embedder = Embedder()
    embedder._available = True  # ya estaba en uso cuando se apagó
    llamadas = []
    monkeypatch.setattr("narrator.core.embedder.requests.post", lambda *a, **k: llamadas.append(a))
    router = _router(proxy)
    assert not embedder.is_available() and embedder.embed("cripta") == []
    router.estado()
    assert llamadas == []
    router.cambiar("ollama", "qwen3:1.7b")
    assert embedder.is_available() and router.model == "qwen3:1.7b"


def test_la_eleccion_se_recuerda(proxy, tmp_path):
    prefs = tmp_path / "data" / "preferencias.json"
    ModelRouter({"llm": {"opencode": {"base_url": proxy.url}}}, prefs).cambiar("opencode")
    assert ModelRouter({"llm": {"backend": "ollama"}}, prefs).backend == "opencode"
    prefs.write_text("{roto", encoding="utf-8")
    assert ModelRouter({"llm": {"backend": "ollama"}}, prefs).backend == "ollama"
