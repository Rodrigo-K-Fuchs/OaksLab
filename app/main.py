"""Ponto de entrada: python -m app.main"""
from __future__ import annotations

import argparse
import logging
import sys
import threading

from PySide6.QtWidgets import QApplication, QMessageBox

from core import paths
from core.config import AppConfig
from core.runtime import BotRuntime
from game.catalog import ITEM_DB
from ui.bridge import QtInstanceListener
from ui.main_window import MainWindow, load_stylesheet


def setup_logging() -> None:
    paths.ensure_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(paths.LOGS_DIR / "bot.log", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    # Usado só pelo reinício pedido pela API local (app/control.py); não digite à mão.
    parser.add_argument("--resume-command")
    args = parser.parse_args()
    setup_logging()
    cfg = AppConfig.load()
    cfg.save()  # cria data/config.json na primeira vez

    # nomes, preços e ícones dos itens (do site do jogo, com cache); não segura a abertura
    threading.Thread(target=ITEM_DB.ensure_loaded, name="item-db", daemon=True).start()

    app = QApplication(sys.argv)
    app.setApplicationName("Oak's Lab")
    app.setStyleSheet(load_stylesheet())

    listener = QtInstanceListener()
    runtime = BotRuntime(cfg, listener)
    runtime.start()

    window = MainWindow(cfg, runtime, listener)
    # Use all desktop space so every 2x2 tile has enough width for the game's
    # desktop layout (the normal reference is roughly 16:9 per account).
    window.showMaximized()
    if cfg.load_problem:
        QMessageBox.warning(window, "Configuração", cfg.load_problem)
    control = debug_api = None
    if cfg.debug_api or args.resume_command:
        # API local de suporte: só com "debug_api": true em data/config.json.
        from app.control import AppControl
        from core.debug_api import ensure_started
        control = AppControl(window, cfg, runtime, resume_command=args.resume_command)
        try:
            debug_api = ensure_started()
            logging.getLogger(__name__).info("API local de suporte ligada (data/debug-api.json)")
        except OSError:
            logging.getLogger(__name__).exception("não iniciou a API local de suporte")
    try:
        return app.exec()
    finally:
        if control is not None:
            control.close()
        if debug_api is not None:
            debug_api.stop()
        if control is not None:
            control.relaunch()


if __name__ == "__main__":
    sys.exit(main())
