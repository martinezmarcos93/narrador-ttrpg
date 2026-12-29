"""
LLM Client — wrapper para Ollama local.
Maneja streaming y llamadas síncronas, gestión de modelos.
"""

import json
from typing import Callable

import requests

from narrator.logger import logger

OLLAMA_DEFAULT_URL = "http://localhost:11434"
DEFAULT_NUM_CTX = 8192
_CHARS_PER_TOKEN = 3  # cota conservadora para español


def is_llm_error(text: str) -> bool:
    """True si la respuesta es un error del cliente o viene vacía."""
    return not (text or "").strip() or text.lstrip().startswith("[Error")


def fit_messages(messages: list[dict], num_ctx: int, max_tokens: int) -> list[dict]:
    """Quita los mensajes más viejos (nunca el system ni el último) hasta que entre."""
    budget = (num_ctx - max_tokens) * _CHARS_PER_TOKEN
    head = [m for m in messages[:1] if m.get("role") == "system"]
    rest = messages[len(head):]
    used = sum(len(m.get("content", "")) for m in head + rest[-1:])
    kept = rest[-1:]
    for message in reversed(rest[:-1]):
        used += len(message.get("content", ""))
        if used > budget:
            break
        kept.insert(0, message)
    return head + kept


class LLMClient:
    def __init__(self, base_url: str = OLLAMA_DEFAULT_URL, model: str = "llama3.2",
                 num_ctx: int = DEFAULT_NUM_CTX):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.temperature = 0.85
        self.top_p = 0.9
        self.timeout = 120
        # Sin num_ctx Ollama usa 4096 y descarta en silencio el principio del
        # prompt, justo donde van las reglas del narrador.
        self.num_ctx = int(num_ctx)
        self._thinking: bool | None = None

    def supports_thinking(self) -> bool:
        """True si el modelo razona (qwen3, deepseek-r1...): se le pide no hacerlo,
        porque el razonamiento consume el presupuesto de tokens del narrador."""
        if self._thinking is None:
            try:
                r = requests.post(f"{self.base_url}/api/show", json={"model": self.model}, timeout=5)
                caps = r.json().get("capabilities", []) if r.status_code == 200 else []
                self._thinking = "thinking" in caps
            except Exception as e:
                logger.info("No pude consultar capacidades de %s: %s", self.model, e)
                self._thinking = False
        return self._thinking

    def _base_payload(self, messages: list[dict], max_tokens: int, stream: bool) -> dict:
        payload = {
            "model": self.model,
            "messages": fit_messages(messages, self.num_ctx, max_tokens),
            "stream": stream,
            "options": {
                "temperature": self.temperature,
                "top_p": self.top_p,
                "num_predict": max_tokens,
                "num_ctx": self.num_ctx,
            },
        }
        if self.supports_thinking():
            payload["think"] = False
        return payload

    @staticmethod
    def strip_thinking(text: str) -> str:
        import re

        return re.sub(r"<think>.*?(?:</think>|$)", "", text or "", flags=re.DOTALL).strip()

    # ── Model management ──────────────────────────────────────
    def get_models(self) -> list[str]:
        try:
            r = requests.get(f"{self.base_url}/api/tags", timeout=5)
            if r.status_code == 200:
                return [m["name"] for m in r.json().get("models", [])]
        except Exception as e:
            logger.error(f"Error inesperado: {e}", exc_info=True)
        return []

    def is_connected(self) -> bool:
        return bool(self.get_models())

    # ── Sync call ─────────────────────────────────────────────
    def chat(self, messages: list[dict], max_tokens: int = 300) -> str:
        """Non-streaming call. Returns full response text."""
        payload = self._base_payload(messages, max_tokens, stream=False)
        try:
            r = requests.post(
                f"{self.base_url}/api/chat",
                json=payload,
                timeout=self.timeout,
            )
            if r.status_code != 200:
                # p.ej. 404 si el modelo no está descargado: antes volvía "".
                return f"[Error LLM ({r.status_code}): {r.text[:200]}]"
            return self.strip_thinking(r.json().get("message", {}).get("content", ""))
        except Exception as e:
            logger.error("Fallo en llamada síncrona al LLM: %s", e, exc_info=True)
            return f"[Error LLM: {e}]"

    # ── Streaming call ────────────────────────────────────────
    def stream_chat(
        self,
        messages: list[dict],
        on_chunk: Callable[[str], None],
        on_done: Callable[[str], None],
        max_tokens: int = 600,
    ):
        """
        Streaming call. Invoca on_chunk por cada token recibido
        y on_done con el texto completo al terminar.
        """
        payload = self._base_payload(messages, max_tokens, stream=True)
        try:
            with requests.post(
                f"{self.base_url}/api/chat",
                json=payload,
                stream=True,
                timeout=self.timeout,
            ) as resp:
                if resp.status_code != 200:
                    # p.ej. 404 si el modelo no existe en Ollama
                    try:
                        err = resp.json().get("error", resp.text[:200])
                    except ValueError:
                        err = resp.text[:200]
                    on_done(f"[Error LLM ({resp.status_code}): {err}]")
                    return
                full = ""
                for line in resp.iter_lines():
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError as e:
                        logger.error(f"Línea de stream no parseable: {e}")
                        continue
                    if data.get("error"):
                        on_done(f"[Error LLM: {data['error']}]")
                        return
                    chunk = data.get("message", {}).get("content", "")
                    if chunk:
                        full += chunk
                        on_chunk(chunk)
                    if data.get("done"):
                        break
                on_done(full)
        except Exception as e:
            on_done(f"[Error de conexión: {e}]")
