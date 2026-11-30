"""
src/utils/resilience.py

CS04 - Autonomia e Resiliência
--------------------------------
Utilitários para a automação continuar operando durante falhas ou
indisponibilidades (banco fora do ar, site do fabricante lento, etc.),
sem intervenção manual.
"""
from __future__ import annotations

import functools
import time
from typing import Callable, Tuple, Type

from src.utils.logger import get_logger

logger = get_logger("resilience")


def retry(
    times: int = 3,
    delay: float = 2.0,
    backoff: float = 2.0,
    exceptions: Tuple[Type[BaseException], ...] = (Exception,),
) -> Callable:
    """Decorator: tenta a função até `times` vezes, com espera crescente
    (delay, delay*backoff, ...). Se todas falharem, relança a última exceção
    — quem chama decide como degradar."""

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            espera = delay
            for tentativa in range(1, times + 1):
                try:
                    return func(*args, **kwargs)
                except exceptions as exc:
                    if tentativa == times:
                        logger.error(
                            f"[Retry] {func.__name__} falhou após {times} tentativa(s): {exc}"
                        )
                        raise
                    logger.warning(
                        f"[Retry] {func.__name__} falhou ({exc}); tentativa "
                        f"{tentativa}/{times}, nova tentativa em {espera:.1f}s"
                    )
                    time.sleep(espera)
                    espera *= backoff

        return wrapper

    return decorator
