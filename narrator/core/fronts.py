"""Frentes: umbrales, avance por sesión e interacción entre frentes (Fase D).

Definición en ``estado.frentes[<nombre>]`` (todas opcionales)::

    umbrales: {2: "El culto secuestra a un testigo", 4: "Se abre la grieta"}
    al_llenarse: [{frente: "Guardia", delta: 2}]   # interacción entre frentes
    avance_por_sesion: 1                             # reloj que corre solo

``change_clock`` es el ÚNICO punto que mueve un reloj: recorta al rango,
registra eventos de umbral y de frente lleno (que alimentan la causalidad) y
propaga ``al_llenarse`` con profundidad acotada para impedir ciclos.

El reloj vive en el estado de la campaña. Las casillas de la nota de Obsidian
son su reflejo: se leen una sola vez, al incorporar un frente que el estado no
conoce, y desde ahí las escribe ``reflejar_en_vault``.
"""

from __future__ import annotations

import re
from pathlib import Path

from narrator.core.entity_registry import fold_name
from narrator.logger import logger

_BOX = re.compile(r"\[[ xX]\]")
MAX_FRONT_CASCADE = 3


def _thresholds(front: dict) -> dict[int, str]:
    result = {}
    for key, text in (front.get("umbrales") or {}).items():
        try:
            result[int(key)] = str(text)
        except (TypeError, ValueError):
            continue
    return result


def change_clock(state, name: str, delta: int, *, actor: str = "frentes", depth: int = 0) -> list[str]:
    """Aplica ``delta`` al reloj ``name``; devuelve los eventos producidos."""
    clock = state.data.get("relojes", {}).get(name)
    if clock is None:
        return []
    before = int(clock.get("llenos", 0) or 0)
    maximum = int(clock.get("segmentos", 6) or 6)
    after = min(max(0, before + int(delta)), maximum)
    clock["llenos"] = after
    events = [f"reloj {name}: {before}->{after}"]
    if after == before:
        return events

    front = state.data.get("frentes", {}).get(name) or {}
    notable = []
    for value, text in sorted(_thresholds(front).items()):
        if before < value <= after:
            notable.append(f"frente {name} umbral {value}: {text}")
    if before < maximum <= after:
        notable.append(f"frente {name} lleno")
    for event in notable:
        state._append_event(event, actor=actor)
    events.extend(notable)

    if before < maximum <= after and depth < MAX_FRONT_CASCADE:
        for link in front.get("al_llenarse") or []:
            if not isinstance(link, dict):
                continue
            target = str(link.get("frente") or "").strip()
            try:
                link_delta = int(link.get("delta", 1))
            except (TypeError, ValueError):
                continue
            if target and target != name:
                events.extend(change_clock(state, target, link_delta, actor=actor, depth=depth + 1))
    return events


def session_advance(state) -> list[str]:
    """Avanza los frentes activos con ``avance_por_sesion`` (el mundo no espera)."""
    events = []
    for name, front in (state.data.get("frentes") or {}).items():
        if front.get("estado", "activo") not in {"activo", "active", "en_marcha"}:
            continue
        try:
            step = int(front.get("avance_por_sesion", 0) or 0)
        except (TypeError, ValueError):
            continue
        if step:
            events.extend(change_clock(state, front.get("reloj", name), step))
    return events


def importar_del_vault(state, notes: list[dict]) -> list[str]:
    """Incorpora al estado los frentes que solo existen como nota; devuelve cuáles."""
    known = {fold_name(name): name for name in state.data.get("frentes") or {}}
    added = []
    # Partidas viejas: nota y estado avanzaban por separado. La primera vez vale
    # el que más avanzó, para no borrar progreso al pisar las casillas.
    first_time = not state.data["meta"].get("relojes_unificados")
    for note in notes:
        name = str(note["meta"].get("nombre") or "").strip()
        if not name:
            continue
        boxes = _BOX.findall(note["body"])
        if existing := known.get(fold_name(name)):
            clock = state.data["relojes"].get(state.data["frentes"][existing].get("reloj", existing))
            if first_time and clock:
                marked = sum(box != "[ ]" for box in boxes)
                clock["llenos"] = min(max(int(clock.get("llenos", 0)), marked), int(clock.get("segmentos", 6)))
            continue
        state.add_front(name, str(note["meta"].get("escasez") or ""), len(boxes) or 6)
        state.data["relojes"][name]["llenos"] = sum(box != "[ ]" for box in boxes)
        known[fold_name(name)] = name
        added.append(name)
    if first_time and notes:
        state.data["meta"]["relojes_unificados"] = True
    if added or (first_time and notes):
        state.save()
    return added


def reflejar_en_vault(state, notes: list[dict]) -> list[Path]:
    """Marca en cada nota de frente tantas casillas como lleva el reloj."""
    clocks = {}
    for name, front in (state.data.get("frentes") or {}).items():
        if clock := state.data.get("relojes", {}).get(front.get("reloj", name)):
            clocks[fold_name(name)] = int(clock.get("llenos", 0) or 0)
    changed = []
    for note in notes:
        filled = clocks.get(fold_name(note["meta"].get("nombre")))
        if filled is None:
            continue
        path = Path(note["path"])
        try:
            text = path.read_text(encoding="utf-8")
            seen = iter(range(len(text)))
            updated = _BOX.sub(lambda _: "[x]" if next(seen) < filled else "[ ]", text)
            if updated != text:
                path.write_text(updated, encoding="utf-8")
                changed.append(path)
        except OSError as exc:
            logger.error("No se pudo reflejar el reloj en %s: %s", path, exc)
    return changed


def panel(state) -> list[dict]:
    """Frentes con su reloj, para mostrar."""
    result = []
    for name, front in (state.data.get("frentes") or {}).items():
        clock = state.data.get("relojes", {}).get(front.get("reloj", name)) or {}
        result.append({
            "nombre": name, "estado": front.get("estado", "activo"),
            "objetivo": front.get("objetivo", ""), "faccion": front.get("faccion", ""),
            "escasez": front.get("descripcion", ""),
            "tick": int(clock.get("llenos", 0) or 0), "max": int(clock.get("segmentos", 6) or 6),
        })
    return result
