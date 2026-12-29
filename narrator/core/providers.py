"""Quién narra: los modelos locales (Ollama) o la cascada gratuita de OpenCode.

``ModelRouter`` es el único punto donde se elige. Expone la misma interfaz que
cualquier cliente (``chat`` / ``stream_chat``), así que el motor no sabe cuál
está activo y se puede cambiar en medio de una partida.

- ``ollama``: todo en esta máquina, incluida la búsqueda por significado.
- ``opencode``: no se llama a Ollama para nada. Los pedidos van al proxy
  LiteLLM local que ya usa OpenCode; el orden de los modelos y los reemplazos
  cuando uno agota su cupo se definen ahí, no acá. El texto de la partida sale
  de la máquina hacia proveedores que pueden usarlo para entrenar.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Callable

import requests

from narrator.core.embedder import Embedder
from narrator.core.llm_client import (
    OLLAMA_DEFAULT_URL,
    LLMClient,
    fit_messages,
    is_llm_error,
)
from narrator.logger import logger

BACKENDS = {
    "ollama": "Modelos locales (Ollama)",
    "opencode": "OpenCode: cascada gratuita",
}
CASCADE_URL = "http://127.0.0.1:4010/v1"
CASCADE_MODEL = "auto-free"
CASCADE_KEY_ENV = "LITELLM_MASTER_KEY"


class CascadeClient:
    """Cliente del proxy compatible con OpenAI que tiene configurada la cascada."""

    # Los modelos de la cascada razonan antes de escribir y eso descuenta del
    # mismo tope: sin margen devuelven texto vacío.
    REASONING_MARGIN = 4096
    SHORTCUT_SECONDS = 300
    OPTIONS = frozenset({"base_url", "model", "api_key_env", "num_ctx",
                         "reasoning_effort", "attempt_timeout"})

    def __init__(self, base_url: str = CASCADE_URL, model: str = CASCADE_MODEL,
                 api_key_env: str = CASCADE_KEY_ENV, num_ctx: int = 32_000,
                 reasoning_effort: str = "low", attempt_timeout: int = 20) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key_env = api_key_env
        self.num_ctx = int(num_ctx)
        self.temperature = 0.85
        self.reasoning_effort = reasoning_effort
        self.attempt_timeout = int(attempt_timeout)
        self._shortcut, self._shortcut_until = "", 0.0
        self.last_model = ""  # cuál de la cascada respondió el último pedido

    def _headers(self) -> dict[str, str]:
        key = os.getenv(self.api_key_env, "").strip()
        if not key:
            raise RuntimeError(f"falta la variable de entorno {self.api_key_env}")
        return {"Authorization": f"Bearer {key}"}

    def chat(self, messages: list[dict], max_tokens: int = 300) -> str:
        if self._shortcut and time.monotonic() < self._shortcut_until:
            text = self._request(self._shortcut, messages, max_tokens)
            if not is_llm_error(text):
                return text
        self._shortcut = ""
        return self._request(self.model, messages, max_tokens)

    def _request(self, model: str, messages: list[dict], max_tokens: int) -> str:
        try:
            response = requests.post(
                f"{self.base_url}/chat/completions", headers=self._headers(),
                timeout=(5, self.attempt_timeout * 8),  # puede probar varios modelos
                json={
                    "model": model,
                    "messages": fit_messages(messages, self.num_ctx, max_tokens),
                    "max_tokens": max_tokens + self.REASONING_MARGIN,
                    "temperature": self.temperature,
                    "reasoning_effort": self.reasoning_effort,
                    # Por modelo: uno gratuito saturado se queda colgado en vez de
                    # fallar, y sin esto la cascada espera minutos antes de saltar.
                    "timeout": self.attempt_timeout,
                },
            )
            data = response.json()
            if response.status_code != 200:
                detail = (data.get("error") or {}).get("message") or response.text
                raise RuntimeError(f"HTTP {response.status_code}: {str(detail)[:200]}")
            message = (data.get("choices") or [{}])[0].get("message") or {}
            text = LLMClient.strip_thinking(message.get("content") or "")
            self.last_model = response.headers.get("x-litellm-model-name", "")
            answered = response.headers.get("x-litellm-model-group", "")
            if text and answered and answered != model:
                # Los de adelante están caídos: no volver a esperarlos en cada turno.
                self._shortcut, self._shortcut_until = answered, time.monotonic() + self.SHORTCUT_SECONDS
            return text or f"[Error LLM: {self.last_model or model} devolvió una respuesta vacía]"
        except requests.ConnectionError as exc:
            logger.error("Sin conexión con la cascada: %s", exc)
            return ("[Error LLM: no hay conexión con la cascada de OpenCode; "
                    "¿está activo? systemctl --user status litellm-opencode]")
        except Exception as exc:
            logger.error("Falló la cascada de OpenCode (%s): %s", model, exc, exc_info=True)
            return f"[Error LLM: cascada de OpenCode: {exc}]"

    def stream_chat(self, messages: list[dict], on_chunk: Callable[[str], None],
                    on_done: Callable[[str], None], max_tokens: int = 600) -> None:
        """Entrega el texto de una vez.

        Con streaming real el proxy ya no puede pasar al modelo siguiente si uno
        se cuelga, y casi toda la espera es razonamiento, que no se transmite.
        """
        text = self.chat(messages, max_tokens)
        if not is_llm_error(text):
            on_chunk(text)
        on_done(text)

    def is_connected(self) -> bool:
        try:
            # /models no gasta cupo y además valida la clave.
            return requests.get(f"{self.base_url}/models", headers=self._headers(),
                                timeout=5).status_code == 200
        except Exception as exc:
            logger.info("Cascada de OpenCode no disponible: %s", exc)
            return False


class ModelRouter:
    """Elige el cliente activo según configuración y preferencia guardada."""

    def __init__(self, config: dict | None = None, preferences_path: str | Path | None = None) -> None:
        self._cfg = (config or {}).get("llm") or {}
        self._prefs_path = Path(preferences_path) if preferences_path else None
        prefs = self._leer_preferencias()
        self._local_model = str(prefs.get("modelo_local") or "")
        self._client = None
        self.backend = ""
        self._activate(str(prefs.get("backend") or self._cfg.get("backend") or "ollama"))

    # ── Selección ─────────────────────────────────────────────
    def cambiar(self, backend: str, local_model: str = "") -> dict:
        """Cambia quién narra y lo recuerda para la próxima vez."""
        if local_model:
            self._local_model = local_model
        self._activate(backend)
        if self._prefs_path:
            self._prefs_path.parent.mkdir(parents=True, exist_ok=True)
            self._prefs_path.write_text(json.dumps(
                {"backend": self.backend, "modelo_local": self._local_model},
                ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return self.estado()

    def _activate(self, backend: str) -> None:
        if backend not in BACKENDS:
            raise ValueError(f"Backend de LLM desconocido: '{backend}'. Soportados: {list(BACKENDS)}")
        self.backend = backend
        self._client = None  # se crea al primer uso: elegir no debe tocar la red
        Embedder.local_enabled = backend == "ollama"

    def _leer_preferencias(self) -> dict:
        if not self._prefs_path or not self._prefs_path.exists():
            return {}
        try:
            data = json.loads(self._prefs_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and data.get("backend") in BACKENDS else {}
        except (OSError, ValueError) as exc:
            logger.error("Preferencias ilegibles en %s: %s", self._prefs_path, exc)
            return {}

    @property
    def client(self):
        if self._client is None:
            if self.backend == "opencode":
                cascade = self._cfg.get("opencode") or {}
                self._client = CascadeClient(**{
                    k: v for k, v in cascade.items() if k in CascadeClient.OPTIONS
                })
            else:
                self._client = self._ollama(self._pick_local_model())
        return self._client

    def _ollama(self, model: str) -> LLMClient:
        extra = {"num_ctx": self._cfg["num_ctx"]} if self._cfg.get("num_ctx") else {}
        return LLMClient(base_url=self._cfg.get("base_url") or OLLAMA_DEFAULT_URL, model=model, **extra)

    def modelos_locales(self) -> list[str]:
        """Modelos de Ollama que sirven para narrar (sin los de embeddings)."""
        return [m for m in self._ollama("").get_models() if not re.search(r"embed|^bge|minilm", m)]

    def _pick_local_model(self) -> str:
        """El pedido explícito manda; el de config.yaml, solo si está instalado."""
        if explicit := self._local_model or os.getenv("NARRATOR_MODEL", "").strip():
            return explicit
        wanted = str(self._cfg.get("model") or "")
        installed = self.modelos_locales()
        if not installed or wanted in installed:
            return wanted or "llama3.2"
        logger.warning("El modelo '%s' no está instalado en Ollama; uso '%s'", wanted, installed[0])
        return installed[0]

    # ── Interfaz de cliente ───────────────────────────────────
    @property
    def model(self) -> str:
        return self.client.model

    def chat(self, messages: list[dict], max_tokens: int = 300) -> str:
        return self.client.chat(messages, max_tokens=max_tokens)

    def stream_chat(self, messages, on_chunk, on_done, max_tokens: int = 600) -> None:
        self.client.stream_chat(messages, on_chunk, on_done, max_tokens=max_tokens)

    def is_connected(self) -> bool:
        return self.client.is_connected()

    def estado(self) -> dict:
        local = self.backend == "ollama"
        return {
            "backend": self.backend,
            "opciones": [{"id": k, "nombre": v} for k, v in BACKENDS.items()],
            "disponible": self.is_connected(),
            "modelo": self.model,
            "ultimo_modelo": self.model if local else self.client.last_model,
            "modelos_locales": self.modelos_locales() if local else [],
            "sale_de_la_maquina": not local,
        }


def agregar_argumentos(parser) -> None:
    """Opciones de modelo comunes a los scripts."""
    parser.add_argument("--backend", default="ollama", choices=list(BACKENDS))
    parser.add_argument("--model", default="",
                        help="modelo local, o alias de la cascada si --backend opencode")


def crear_cliente(backend: str, model: str = ""):
    """Cliente suelto para scripts, sin leer ni guardar preferencias."""
    section = {"opencode": {"model": model}} if backend == "opencode" and model else {}
    router = ModelRouter({"llm": {"backend": backend, **section}})
    if backend == "ollama" and model:
        router._local_model = model
    client = router.client
    if not client.is_connected():
        raise SystemExit(f"No hay conexión con {BACKENDS[backend]}")
    return client


