"""
src/automations/context_refresher.py

CS04 - Pilar 1: Sincronização Contínua
-----------------------------------------
Mantém o contexto técnico externo (scraper WEG W22) sempre atualizado sem
intervenção manual: a cada ciclo do pipeline verifica a idade do arquivo
data/weg_w22_technical_context.json e, se estiver velho (ou inexistente),
roda o robô de scraping de novo.

Resiliência:
  - nunca levanta exceção — se o site estiver fora do ar ou o navegador não
    estiver instalado, mantém o último contexto válido (ou o fallback
    normativo que o próprio scraper grava);
  - falha de acesso (timeout/erro): tenta de novo em 1 hora, para recuperar o
    contexto assim que o site voltar;
  - página acessada mas só parcialmente reconhecida (partial/reference_only):
    tenta de novo em 12 horas — o conteúdo da página raramente muda, então não
    vale repetir a coleta a todo momento.
"""
from __future__ import annotations

import json
import os
import time
from typing import Callable, Optional

from src.utils.logger import get_logger

logger = get_logger("context_refresher")

TECHNICAL_CONTEXT_PATH = os.path.join("data", "weg_w22_technical_context.json")
HARD_FAILURES = {"timeout_fallback", "error_fallback"}


def _default_scrape() -> None:
    # import tardio: o pipeline funciona mesmo sem o Playwright instalado
    from src.scraper.weg_catalog_scraper import WegCatalogScraper, save_evidence

    ctx = WegCatalogScraper().scrape()
    save_evidence(ctx)


class ContextRefresher:
    def __init__(
        self,
        path: str = TECHNICAL_CONTEXT_PATH,
        max_age_hours: float = 24.0,
        retry_after_fallback_hours: float = 1.0,
        partial_retry_hours: float = 12.0,
        scrape_fn: Optional[Callable[[], None]] = None,
    ) -> None:
        self.path = path
        self.max_age_hours = max_age_hours
        self.retry_after_fallback_hours = retry_after_fallback_hours
        self.partial_retry_hours = partial_retry_hours
        self._scrape_fn = scrape_fn or _default_scrape

    def is_stale(self) -> bool:
        if not os.path.exists(self.path):
            return True
        idade_h = (time.time() - os.path.getmtime(self.path)) / 3600
        limite = self.max_age_hours
        try:
            with open(self.path, encoding="utf-8") as fh:
                status = json.load(fh).get("scrape_status")
            if status in HARD_FAILURES:
                limite = min(limite, self.retry_after_fallback_hours)
            elif status != "success":
                limite = min(limite, self.partial_retry_hours)
        except Exception:  # noqa: BLE001 - arquivo corrompido => considerar velho
            return True
        return idade_h >= limite

    def refresh_if_stale(self) -> bool:
        """Retorna True se o contexto foi atualizado agora."""
        if not self.is_stale():
            return False
        logger.info("[ContextRefresher] Contexto técnico ausente/desatualizado — executando scraper...")
        try:
            self._scrape_fn()
            logger.info("[ContextRefresher] Contexto técnico atualizado")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"[ContextRefresher] Não foi possível atualizar o contexto ({exc}); "
                "mantendo o último contexto disponível"
            )
            return False
