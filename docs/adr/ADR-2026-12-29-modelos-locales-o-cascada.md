# ADR: modelos locales o cascada gratuita de OpenCode

Fecha: 2026-12-29 · Estado: propuesto (pendiente de revisión)

## Contexto

Los modelos locales que entran en esta máquina narran con calidad básica y a la
vez ocupan memoria. OpenCode ya tiene configurada una cascada de modelos
gratuitos detrás de un proxy LiteLLM local (`127.0.0.1:4010`, alias `auto-free`).

## Decisión

- `ModelRouter` (`narrator/core/providers.py`) es el único punto que elige quién
  narra. Se cambia desde la web, desde el selector de la GUI o con
  `llm.backend` en `config/config.yaml`; la elección queda en
  `data/preferencias.json` (fuera de git).
- En modo `opencode` no se llama a Ollama para nada. La búsqueda en el vault y en
  el cerebro pasa de significado (embeddings) a palabras clave.
- El orden de la cascada **no se copia**: se usa la del proxy. Si cambia en
  `~/.config/opencode-free/litellm.yaml`, el narrador la sigue sola.
- La clave se lee de la variable `LITELLM_MASTER_KEY`; nunca se guarda acá.
- Si la cascada falla no se vuelve a lo local en silencio: el turno se deshace y
  se muestra el error.

## Detalles que salieron de probarlo

- Los modelos razonan antes de escribir y eso descuenta de `max_tokens`: sin un
  margen de 4096 devolvían texto vacío.
- Un modelo saturado se cuelga en vez de fallar. Se manda un límite de 20 s por
  modelo, y tras un salto se sigue 5 minutos con el que respondió.
- No hay streaming real: con él, el proxy no saltó de modelo cuando el primero se colgó.
- Los modelos Zen (`opencode/*-free`) quedan afuera: solo funcionan dentro de
  OpenCode y no son parte de la cascada.

## Consecuencias

El texto de la partida, la ficha, los secretos de la campaña y los fragmentos de
manual que entran en el prompt salen de la máquina, y los proveedores gratuitos
pueden usarlos para entrenar. La interfaz lo avisa. El valor inicial sigue siendo
`ollama`.
