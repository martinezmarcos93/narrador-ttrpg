"""Texto en vivo sin etiquetas técnicas ni secretos.

El modelo emite la narración mezclada con bloques para el motor
(``json-proposal``, ``[state: ...]``, ``[[NUEVO_NPC]]``) y a veces una oración
que delata un secreto. El filtro solo deja pasar oraciones completas ya
revisadas; lo dudoso se retiene hasta que se cierre.
"""

from __future__ import annotations

import re
from typing import Callable

_OPEN_MARKERS = re.compile(r"```|\[|<think", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?…][\"'»”)\]*_]*(?=\s)|\n")


class StreamFilter:
    def __init__(self, clean: Callable[[str], str], redact: Callable[[str], str],
                 emit: Callable[[str], None]) -> None:
        self._clean, self._redact, self._emit = clean, redact, emit
        self._raw = ""
        self._sent = ""

    def __call__(self, chunk: str) -> None:
        self._raw += chunk
        # Los bloques cerrados desaparecen; el primer marcador que queda está abierto.
        text = self._clean_closed(self._raw)
        if marker := _OPEN_MARKERS.search(text):
            text = text[:marker.start()]
        ends = [m.end() for m in _SENTENCE_END.finditer(text)]
        if not ends:
            return
        ready = self._redact(self._clean(text[:ends[-1]]))
        if len(ready) > len(self._sent) and ready.startswith(self._sent):
            self._emit(ready[len(self._sent):])
            self._sent = ready

    @staticmethod
    def _clean_closed(text: str) -> str:
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"```[\w-]*\s.*?```", "", text, flags=re.DOTALL)
        text = re.sub(r"\[\[(\w+)\]\].*?\[\[/\1\]\]", "", text, flags=re.DOTALL | re.IGNORECASE)
        return re.sub(r"\[(?!\[)[^\[\]]*\]", "", text)
