"""Texto de los PDF que adjunta el jugador (manual, suplementos, planilla)."""

from pathlib import Path

from narrator.logger import logger

# Un manual grande ronda los 2 millones de caracteres. El tope solo protege la
# memoria: la selección de qué llega al prompt la hace ManualIndex.
MAX_CHARS = 5_000_000


def extract_pdf_text(path: "str | Path | None" = None, *, data: "bytes | None" = None,
                     max_chars: int = MAX_CHARS) -> str | None:
    """Texto completo del PDF, con ``\\f`` entre páginas (el índice cita "pág. N").

    Devuelve None si no se puede leer: un string de error se confundiría con
    contenido del manual.
    """
    import pymupdf

    try:
        with (pymupdf.open(stream=data, filetype="pdf") if data is not None
              else pymupdf.open(path)) as doc:
            pages, size = [], 0
            for page in doc:
                pages.append(page.get_text())
                size += len(pages[-1])
                if size > max_chars:
                    logger.warning("PDF recortado en la página %s (%s caracteres)", len(pages), size)
                    break
        return "\n\f".join(pages)[:max_chars]
    except Exception as exc:
        logger.error("Error leyendo PDF %s: %s", path or "(subido)", exc, exc_info=True)
        return None
