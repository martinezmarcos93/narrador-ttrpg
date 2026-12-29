"""Una carpeta por campaña: estado, vault, ficha y manuales juntos.

    campanas/<slug>/
        estado.yaml     relojes, secretos, hechos, sesión
        ficha.json      personaje de quien juega
        manual.json     texto de los manuales cargados
        vault/          notas para abrir en Obsidian

La partida anterior a esta organización (``vault.path`` y ``estado.path`` de
config.yaml) sigue donde estaba y aparece como ``principal``. Cada persona con
clave propia tiene su subcarpeta en ``campanas/_personas/``.
"""

from __future__ import annotations

import json
import re
import shutil
import threading
from pathlib import Path
from typing import Any

import yaml

from narrator import resolve_path
from narrator.core.campaign import load_campaign, read_manifest
from narrator.core.entity_registry import fold_name
from narrator.core.narrator_service import NarratorService
from narrator.core.providers import ModelRouter
from narrator.core.state_manager import StateManager
from narrator.logger import logger

PRINCIPAL = "principal"
_LOCAL_OWNERS = ("local", "admin")


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold_name(name)).strip("-")[:60]


class CampaignLibrary:
    def __init__(self, config_path: str = "./config/config.yaml", *, root: "str | Path | None" = None) -> None:
        self.config_path = str(config_path)
        try:
            self.config = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            logger.warning("Config no encontrada en %s; uso valores por defecto", config_path)
            self.config = {}
        self.root = Path(root or resolve_path((self.config.get("campanas") or {}).get("path", "campanas")))
        self.systems = Path(resolve_path(self.config.get("systems_path", "data/systems")))
        self.templates = Path(resolve_path("data/campaigns"))
        prefs = (self.config.get("preferencias") or {}).get("path")
        self.models = ModelRouter(self.config, resolve_path(prefs) if prefs else None)
        self._open: dict[Path, NarratorService] = {}
        self._lock = threading.RLock()

    # ── Rutas ─────────────────────────────────────────────────
    def _base(self, owner: str) -> Path:
        return self.root if owner in _LOCAL_OWNERS else self.root / "_personas" / slugify(owner)

    def carpeta(self, slug: str, owner: str = "local") -> Path:
        """Carpeta de una campaña existente. ``LookupError`` si no la hay."""
        if slug == PRINCIPAL and owner in _LOCAL_OWNERS and self._principal():
            return self._principal().parent
        path = self._base(owner) / slug
        # slugify deja afuera "..", "/" y el prefijo "_" de _personas.
        if not slug or slugify(slug) != slug or not (path / "estado.yaml").exists():
            raise LookupError("campaign not found")
        return path

    def _principal(self) -> "Path | None":
        path = Path(resolve_path((self.config.get("estado") or {}).get("path", "estado_campana.yaml")))
        return path if path.exists() else None

    # ── CRUD ──────────────────────────────────────────────────
    def listar(self, owner: str = "local") -> list[dict[str, Any]]:
        base, found = self._base(owner), []
        states = sorted(base.glob("[!_]*/estado.yaml")) if base.exists() else []
        if owner in _LOCAL_OWNERS and self._principal():
            states.insert(0, self._principal())
        for path in states:
            state = StateManager(str(path))
            if not state.load():
                continue
            meta = state.data["meta"]
            slug = path.parent.name if path.name == "estado.yaml" and path.parent.parent == base else PRINCIPAL
            found.append({"id": slug, "nombre": meta.get("campana") or slug,
                          "sistema": meta.get("sistema", "generic"), "sesion": meta.get("sesion_actual", 0)})
        return found

    def listar_plantillas(self) -> list[dict[str, str]]:
        result = []
        for path in sorted(self.templates.glob("*.yaml")):
            meta = read_manifest(path).get("meta") or {}
            result.append({"id": path.stem, "nombre": meta.get("nombre", path.stem),
                           "sistema": meta.get("sistema", "generic")})
        return result

    def crear(self, nombre: str, sistema: str = "generic", *, owner: str = "local",
              plantilla: str = "") -> str:
        """Crea la carpeta de la campaña y devuelve su id."""
        slug = slugify(nombre)
        if not slug or slug == PRINCIPAL:
            raise ValueError("campaign name needs letters or numbers and cannot be 'principal'")
        if plantilla:
            if plantilla not in {t["id"] for t in self.listar_plantillas()}:
                raise ValueError("unknown campaign template")
            manifest = read_manifest(self.templates / f"{plantilla}.yaml")
            manifest["meta"] = {**(manifest.get("meta") or {}), "nombre": nombre}
        else:
            if not (self.systems / f"{slugify(sistema).replace('-', '_')}.yaml").exists():
                raise ValueError("unknown game system")
            manifest = {"meta": {"nombre": nombre, "sistema": sistema}}
        with self._lock:
            path = self._base(owner) / slug
            if path.exists():
                raise ValueError("a campaign with that name already exists")
            path.mkdir(parents=True)
            try:
                summary = load_campaign(manifest, StateManager(str(path / "estado.yaml")),
                                        path / "vault", systems_path=self.systems)
            except Exception:
                shutil.rmtree(path)  # recién creada acá: no deja una carpeta a medias
                raise
            if summary["protagonista"]:
                self.guardar_ficha(slug, summary["protagonista"], owner)
        return slug

    def obtener(self, slug: str, owner: str = "local") -> NarratorService:
        """Motor de la campaña; uno solo por carpeta mientras el programa corre."""
        path = self.carpeta(slug, owner)
        with self._lock:
            if path not in self._open:
                self._open[path] = NarratorService(
                    self.config_path, campaign_dir=None if slug == PRINCIPAL else path, models=self.models)
            return self._open[path]

    # ── Ficha y manuales ──────────────────────────────────────
    def _file(self, slug: str, owner: str, name: str) -> Path:
        prefix = "estado_campana." if slug == PRINCIPAL else ""
        return self.carpeta(slug, owner) / f"{prefix}{name}"

    def obtener_ficha(self, slug: str, owner: str = "local") -> dict:
        return self._read(self._file(slug, owner, "ficha.json"))

    def guardar_ficha(self, slug: str, ficha: dict, owner: str = "local") -> None:
        self._write(self._file(slug, owner, "ficha.json"), ficha)

    def obtener_manual(self, slug: str, owner: str = "local") -> dict:
        """``{"nombres": [...], "texto": "..."}``"""
        return self._read(self._file(slug, owner, "manual.json")) or {"nombres": [], "texto": ""}

    def guardar_manual(self, slug: str, manual: dict, owner: str = "local") -> None:
        self._write(self._file(slug, owner, "manual.json"), manual)

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            logger.error("Archivo ilegible %s: %s", path, exc)
            return {}

    @staticmethod
    def _write(path: Path, data: dict) -> None:
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(path)
