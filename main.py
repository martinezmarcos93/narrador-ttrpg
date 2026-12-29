"""Punto de entrada del narrador: levanta la web y la abre en el navegador."""

from narrator.web.__main__ import main

if __name__ == "__main__":
    main(open_browser=True)
