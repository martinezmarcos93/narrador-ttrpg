# ADR — Una sola interfaz, una carpeta por campaña, un solo reloj

**Fecha:** 2026-12-29 · **Estado:** aceptado por Marcos, pendiente de merge

## Contexto
Había dos interfaces (escritorio y web) con funciones distintas, dos simulaciones del mundo
que se contradecían, relojes duplicados en el estado y en las notas de Obsidian, y un único
estado global: dos personas o dos campañas en la web compartían todo.

## Decisión
- La web es la única interfaz. `python main.py` la levanta y la abre.
- Cada campaña es una carpeta (`campanas/<id>/`) con estado, ficha, manual y vault, y tiene su
  propio motor y su propio lock. Son archivos: se copian, se respaldan y se editan a mano.
- El reloj del estado manda. La primera vez se toma el valor más avanzado entre ambos;
  después Obsidian solo lo muestra.
- La partida existente sigue en su ruta y aparece como «principal».

## Consecuencias
- Marcar una casilla a mano en Obsidian ya no mueve un reloj.
- Los guardados de la app de escritorio (`~/.ai_narrator/session.json`) no se importan. En la
  máquina de Marcos no había ninguno; el estado y el vault sí se conservan.
- Volver atrás: `git revert` de los commits de las ramas; los datos no cambian de formato.
