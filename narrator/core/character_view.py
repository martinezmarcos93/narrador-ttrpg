"""La ficha lista para mostrar: secciones, valores formateados y derivados."""

from __future__ import annotations

from typing import Any

from narrator.core import character_sheet, derived_stats
from narrator.core.entity_registry import fold_name


def _value(value: Any, section: dict, field: dict, formula: "dict | None") -> dict[str, Any]:
    if isinstance(value, list):
        return {"texto": ", ".join(str(v) for v in value)}
    if isinstance(value, dict):
        return {"texto": ", ".join(f"{k} {v}" for k, v in value.items())}
    try:
        number = int(value)
    except (TypeError, ValueError):
        return {"texto": str(value)}
    if section.get("display") == "dots":
        maximum = int(field.get("max", 5) or 5)
        return {"texto": str(number), "puntos": max(0, min(number, maximum)), "max": maximum}
    if section.get("display") == "stat_block" and formula:
        try:
            return {"texto": f"{number} ({derived_stats.evaluate(formula, {'value': number}):+d})"}
        except derived_stats.DerivedStatError:
            pass
    return {"texto": str(number)}


def build(schema: dict, character: dict) -> list[dict[str, Any]]:
    """``[{"nombre", "campos": [{"etiqueta", "texto", "puntos"?, "max"?}]}]``"""
    if not character:
        return []
    schema = schema or {}
    sections = list(schema.get("base_sections") or [])
    archetype = fold_name(character.get(schema.get("archetype_key", "")))
    for key, extra in (schema.get("conditional_sections") or {}).items():
        if archetype and fold_name(key) == archetype:
            sections += extra
    used, result = set(), []
    for section in sections:
        fields = []
        for field in section.get("fields") or []:
            key = field.get("key", "")
            used.add(key)
            if section.get("display") != "track" and character.get(key) not in (None, ""):
                fields.append({"etiqueta": field.get("label", key),
                               **_value(character[key], section, field, schema.get("stat_modifier_formula"))})
        if section.get("display") == "track":
            status = character_sheet.track_status(section, character)
            used.add(section.get("track_field"))
            penalty = f" ({status['penalty']:+d})" if status["penalty"] else ""
            fields.append({"etiqueta": "Estado", "texto": f"{status['label']}{penalty}",
                           "puntos": status["marked"], "max": len(section.get("levels") or [])})
        if fields:
            result.append({"nombre": section.get("name", ""), "campos": fields})
    derived = character_sheet.compute_derived(schema, character)
    for name, data in (("Derivados", derived),
                       ("Otros", {k: v for k, v in character.items() if k not in used | set(derived)})):
        fields = [{"etiqueta": k.replace("_", " ").capitalize(), **_value(v, {}, {}, None)}
                  for k, v in data.items() if v not in (None, "", [], {})]
        if fields:
            result.append({"nombre": name, "campos": fields})
    return result
