"""Regla única de visibilidad de las notas del vault para el LLM."""

from __future__ import annotations

_RESTRICTED = {"secret", "private", "dm", "hidden", "oculto", "secreto", "privado"}


def is_llm_visible(meta: dict | None) -> bool:
    """False si la nota está marcada como reservada para el director."""
    meta = meta or {}
    if meta.get("llm_visible") is False:
        return False
    return str(meta.get("visibility", meta.get("visibilidad", ""))).strip().lower() not in _RESTRICTED
