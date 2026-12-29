"""
Detector de menciones — recall automático por nombre conocido en el mensaje
del jugador, sin comando explícito.

A diferencia de una regex ciega de "nombre propio capitalizado" (muchos
falsos positivos en español, donde toda oración empieza en mayúscula), esto
matchea contra una lista de nombres YA CONOCIDOS del vault (NPCs, Locaciones)
— substring case-insensitive, con preferencia por el apellido si el nombre
es compuesto (mismo criterio que ya usa VaultWriter para notas reactivas).
"""

import re

from narrator.core.entity_registry import fold_name


def detect_mentions(text: str, known_names: "list[str]") -> "list[str]":
    """Devuelve los nombres de `known_names` mencionados en `text`
    (aparición literal, o de su última palabra si el nombre es compuesto).
    Preserva el orden de `known_names`, sin duplicados."""
    if not text or not known_names:
        return []
    folded = fold_name(text)

    def appears(name: str) -> bool:
        # Palabra completa: "Ana" no está mencionada en "mañana".
        return bool(re.search(r"(?<![a-z0-9ñ])" + re.escape(name) + r"(?![a-z0-9ñ])", folded))

    mentioned = []
    for name in known_names:
        name_lower = fold_name(name)
        if not name_lower:
            continue
        parts = name_lower.split()
        matched = appears(name_lower) or (len(parts) > 1 and appears(parts[-1]))
        if matched and name not in mentioned:
            mentioned.append(name)
    return mentioned
