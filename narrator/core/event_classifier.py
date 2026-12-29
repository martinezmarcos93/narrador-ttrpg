"""Tipo e intensidad del evento que declara el jugador (ritmo y frentes reactivos)."""

from narrator.core.entity_registry import fold_name
from narrator.core.intent_classifier import contains_terms

EVENT_KEYWORDS: dict[str, tuple[tuple[str, ...], int]] = {
    "combate":     (("ataco", "atacar", "ataque", "disparo", "disparar", "golpeo", "golpear",
                     "peleo", "pelear", "lucho", "combate", "hiero", "mato", "matar",
                     "corto", "apuñalo", "apuñalar"), 2),
    "persecucion": (("huyo", "huir", "escapo", "escapar", "corro", "perseguido", "persigo",
                     "fuga"), 3),
    "horror":      (("me aterroriza", "me aterra", "horror", "sanidad", "enloquezco",
                     "cordura", "locura"), 3),
    "exploracion": (("investigo", "investigar", "busco", "buscar", "examino", "examinar",
                     "exploro", "explorar", "inspecciono", "observo", "miro alrededor",
                     "pistas"), 1),
    "descanso":    (("descanso", "descansar", "duermo", "dormir", "descansamos", "acampo",
                     "me recupero", "recuperarse"), 1),
}


def detect_event_type(text: str) -> tuple[str, int]:
    """Devuelve (tipo, intensidad); 'dialogo' si no hay señal."""
    folded = fold_name(text)
    for event_type, (keywords, intensity) in EVENT_KEYWORDS.items():
        if contains_terms(folded, keywords):
            return event_type, intensity
    return "dialogo", 1
