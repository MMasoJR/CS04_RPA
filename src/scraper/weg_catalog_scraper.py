"""
src/scraper/weg_catalog_scraper.py

CS03 - Pilar 1: Coleta Externa de Dados (Web Scraping)
--------------------------------------------------------
Robo (Playwright) que navega no catalogo tecnico WEG (linha W22), le o texto
da pagina e extrai os dados tecnicos que encontrar:
  - classe de isolamento do motor  -> dela derivo os limites de temperatura
    (elevacao admissivel, IEC 60034-1);
  - curva de rendimento (25/50/75/100% de carga).
O guia de troubleshooting e a base interna do projeto (nao vem da pagina).

TRANSPARENCIA DA COLETA: para cada dado o JSON registra a origem em
`field_sources` ("pagina" ou "referencia_normativa_IEC_60034-1" /
"referencia_IE3" / "base_interna") e o `scrape_status` reflete isso:
  success         tudo que e extraivel veio da pagina
  partial         parte veio da pagina, parte da referencia
  reference_only  a pagina foi acessada, mas nada foi reconhecido nela
  timeout_fallback / error_fallback  nao foi possivel acessar a pagina
Assim a evidencia nunca afirma que um valor veio do site quando nao veio.

Saida: data/weg_w22_technical_context.json e .csv

Uso:
    python -m src.scraper.weg_catalog_scraper
"""
from __future__ import annotations

import csv
import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Optional

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

from src.utils.logger import get_logger

logger = get_logger("scraper")

DATA_DIR = "data"
os.makedirs(DATA_DIR, exist_ok=True)

WEG_CATALOG_URL = (
    "https://www.weg.net/catalog/weg/BR/pt/Motores-El%C3%A9tricos/"
    "Motores-de-Indu%C3%A7%C3%A3o/Baixa-Tens%C3%A3o/Trif%C3%A1sico/"
    "Uso-Geral/Linha-W22-Uso-Geral/c/BR_MOTGENIND_LOWVOLT_TRIF"
)

# IEC 60034-1 — elevacao de temperatura admissivel (K) por classe de isolamento
INSULATION_RISE_K = {"A": 60, "E": 75, "B": 80, "F": 105, "H": 125}
WARNING_MARGIN_C = 15.0      # alerta = limite - 15 (classe F: 90 / 105)
DEFAULT_INSULATION_CLASS = "F"

REFERENCE_EFFICIENCY = [
    {"load_pct": 25, "efficiency_pct": 88.5},
    {"load_pct": 50, "efficiency_pct": 92.1},
    {"load_pct": 75, "efficiency_pct": 93.4},
    {"load_pct": 100, "efficiency_pct": 93.0},
]

SRC_PAGE = "pagina"
SRC_NORM = "referencia_normativa_IEC_60034-1"
SRC_IE3 = "referencia_IE3"
SRC_INTERNAL = "base_interna"


def limits_for_class(insulation_class: str) -> dict:
    critical = float(INSULATION_RISE_K[insulation_class])
    return {"warning_c": critical - WARNING_MARGIN_C, "critical_c": critical,
            "insulation_class": insulation_class}


def parse_insulation_class(text: str) -> Optional[str]:
    """Procura 'Classe de isolamento: F' (ou 'classe termica F') no texto da pagina."""
    m = re.search(r"(?i:classe\s+(?:de\s+isolamento|t[eé]rmica))\D{0,30}?\b([ABEFH])\b", text)
    return m.group(1) if m else None


def parse_efficiency_curve(text: str) -> Optional[list]:
    """Procura os 4 pontos de rendimento (25/50/75/100% de carga) no texto."""
    pontos: dict[int, float] = {}
    for carga, rend in re.findall(r"\b(25|50|75|100)\s*%[^\d\n]{0,25}?(\d{2}[.,]\d{1,2})\b", text):
        valor = float(rend.replace(",", "."))
        if 70.0 <= valor <= 99.5:
            pontos.setdefault(int(carga), valor)
    if set(pontos) == {25, 50, 75, 100}:
        return [{"load_pct": k, "efficiency_pct": pontos[k]} for k in (25, 50, 75, 100)]
    return None


@dataclass
class MotorTechnicalContext:
    """Contexto tecnico complementar consumido pelo motor de regras e pela base de conhecimento."""

    product_line: str = "WEG W22"
    source_url: str = WEG_CATALOG_URL
    collected_at: str = ""
    page_title: Optional[str] = None
    temperature_tolerance_c: dict = field(default_factory=dict)
    efficiency_curve: list = field(default_factory=list)
    troubleshooting_guide: list = field(default_factory=list)
    field_sources: dict = field(default_factory=dict)
    scrape_status: str = "pending"
    error_detail: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _troubleshooting_guide() -> list:
    # Mapeado pelos mesmos nomes de metrica do normalizer/validator
    return [
        {"metric": "temperature", "likely_cause": "Sobrecarga ou ventilacao obstruida", "action": "Reduzir carga e verificar ventilacao"},
        {"metric": "vibration", "likely_cause": "Desalinhamento/desbalanceamento", "action": "Inspecionar acoplamento e base"},
        {"metric": "current_load", "likely_cause": "Sobrecarga mecanica ou eletrica", "action": "Medir corrente por fase e revisar carga acoplada"},
        {"metric": "rpm", "likely_cause": "Escorregamento anormal ou falha de rolamento", "action": "Verificar rolamentos e carga no eixo"},
        {"metric": "power_factor", "likely_cause": "Motor operando abaixo da carga nominal", "action": "Avaliar dimensionamento e banco de capacitores"},
    ]


class WegCatalogScraper:
    def __init__(self, headless: bool = True, timeout_ms: int = 20_000, settle_ms: int = 8_000) -> None:
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.settle_ms = settle_ms     # espera (best-effort) a pagina terminar de carregar

    def scrape(self) -> MotorTechnicalContext:
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=self.headless)
                page = browser.new_page()
                page.set_default_timeout(self.timeout_ms)
                logger.info("[Scraper] Navegando ate o catalogo WEG W22...")
                page.goto(WEG_CATALOG_URL, wait_until="domcontentloaded")
                try:
                    page.wait_for_load_state("networkidle", timeout=self.settle_ms)
                except PlaywrightTimeoutError:
                    pass  # pagina com requisicoes em andamento: le o que ja carregou
                text = page.inner_text("body")
                title = page.title()
                browser.close()
            ctx = self.build_context(text, title)
            logger.info(f"[Scraper] Pagina lida ({len(text)} caracteres) — status={ctx.scrape_status} "
                        f"origem dos dados: {ctx.field_sources}")
            return ctx
        except PlaywrightTimeoutError as exc:
            return self._failed("timeout_fallback", exc, "Timeout no catalogo WEG")
        except Exception as exc:  # noqa: BLE001 - robo precisa degradar, nao quebrar o pipeline
            return self._failed("error_fallback", exc, "Falha no scraping")

    def build_context(self, page_text: str, page_title: Optional[str] = None) -> MotorTechnicalContext:
        """Extrai o que for reconhecido no texto da pagina e completa o resto
        com referencias normativas, registrando a origem de cada dado."""
        ctx = MotorTechnicalContext(collected_at=datetime.utcnow().isoformat(), page_title=page_title)

        insulation = parse_insulation_class(page_text)
        if insulation:
            ctx.temperature_tolerance_c = limits_for_class(insulation)
            ctx.field_sources["temperature_tolerance_c"] = SRC_PAGE
        curve = parse_efficiency_curve(page_text)
        if curve:
            ctx.efficiency_curve = curve
            ctx.field_sources["efficiency_curve"] = SRC_PAGE

        da_pagina = sum(1 for v in ctx.field_sources.values() if v == SRC_PAGE)
        ctx.scrape_status = "success" if da_pagina == 2 else ("partial" if da_pagina == 1 else "reference_only")
        self._apply_fallback(ctx)
        return ctx

    def _failed(self, status: str, exc: Exception, mensagem: str) -> MotorTechnicalContext:
        ctx = MotorTechnicalContext(collected_at=datetime.utcnow().isoformat(),
                                    scrape_status=status, error_detail=str(exc))
        logger.warning(f"[Scraper] {mensagem}, aplicando referencias normativas: {exc}")
        self._apply_fallback(ctx)
        return ctx

    def _apply_fallback(self, ctx: MotorTechnicalContext) -> None:
        """Completa o que a pagina nao forneceu, sempre registrando a origem."""
        if not ctx.temperature_tolerance_c:
            ctx.temperature_tolerance_c = limits_for_class(DEFAULT_INSULATION_CLASS)
            ctx.field_sources["temperature_tolerance_c"] = SRC_NORM
        if not ctx.efficiency_curve:
            ctx.efficiency_curve = [dict(p) for p in REFERENCE_EFFICIENCY]
            ctx.field_sources["efficiency_curve"] = SRC_IE3
        if not ctx.troubleshooting_guide:
            ctx.troubleshooting_guide = _troubleshooting_guide()
            ctx.field_sources["troubleshooting_guide"] = SRC_INTERNAL


def save_evidence(ctx: MotorTechnicalContext) -> tuple[str, str]:
    json_path = os.path.join(DATA_DIR, "weg_w22_technical_context.json")
    csv_path = os.path.join(DATA_DIR, "weg_w22_technical_context.csv")

    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(ctx.to_dict(), fh, indent=2, ensure_ascii=False)

    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["product_line", "warning_c", "critical_c", "insulation_class",
                         "temperature_source", "efficiency_source", "scrape_status", "collected_at"])
        writer.writerow([
            ctx.product_line,
            ctx.temperature_tolerance_c.get("warning_c"),
            ctx.temperature_tolerance_c.get("critical_c"),
            ctx.temperature_tolerance_c.get("insulation_class"),
            ctx.field_sources.get("temperature_tolerance_c"),
            ctx.field_sources.get("efficiency_curve"),
            ctx.scrape_status,
            ctx.collected_at,
        ])
    logger.info(f"[Scraper] Evidencia salva em {json_path} e {csv_path}")
    return json_path, csv_path


def main() -> None:
    ctx = WegCatalogScraper().scrape()
    save_evidence(ctx)


if __name__ == "__main__":
    main()
