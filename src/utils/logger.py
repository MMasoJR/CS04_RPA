"""
src/utils/logger.py
Logger do projeto (RECONSTRUÍDO — o arquivo original se perdeu).
Formato igual ao dos logs anteriores:
    2026-08-28T11:11:28.964 | INFO     | orchestrator | mensagem
Grava no console e em logs/pipeline_YYYYMMDD.log
"""
import logging
import os
import sys
from datetime import datetime

from config.settings import settings


class _IsoFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(record.msecs):03d}"


_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)-40s | %(message)s"


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(getattr(logging, str(settings.log_level).upper(), logging.INFO))
    formatter = _IsoFormatter(_FORMAT)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    logger.addHandler(console)

    try:
        os.makedirs(settings.log_dir, exist_ok=True)
        arquivo = os.path.join(settings.log_dir, f"pipeline_{datetime.now():%Y%m%d}.log")
        file_handler = logging.FileHandler(arquivo, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError:
        pass  # sem permissão de escrita: segue só com o console

    logger.propagate = False
    return logger
