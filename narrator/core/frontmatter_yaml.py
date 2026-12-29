"""Escritura segura de valores en frontmatter YAML."""

import json


def yaml_str(value: object) -> str:
    """Texto entre comillas dobles, escapado. Un nombre como ``Juan "Rata"``
    interpolado a mano deja el frontmatter ilegible y la nota invisible."""
    return json.dumps(" ".join(str(value or "").split()), ensure_ascii=False)
