"""
src/automations/knowledge_base.py

CS04 - Pilar 2: Suporte à Tomada de Decisão
---------------------------------------------
Base de conhecimento técnica do ativo. Cruza o alerta detectado (métrica
+ severidade) com:
  1) o contexto técnico externo coletado pelo scraper WEG W22 (limites de
     temperatura, guia de troubleshooting) — Pilar 1 da CS03;
  2) procedimentos padrão de manutenção (preventivos e corretivos) por
     métrica, mantidos aqui no código.

O resultado é uma Recomendacao estruturada: tipo de procedimento
(PREVENTIVO/CORRETIVO), prioridade, SLA, equipe responsável e passo a
passo — que o IncidentManager registra na ocorrência e o RagExporter
disponibiliza para o assistente conversacional.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from src.utils.logger import get_logger

logger = get_logger("knowledge_base")


# ─────────────────────────────────────────────
#  Procedimentos padrão por métrica
# ─────────────────────────────────────────────
PROCEDURES: dict[str, dict] = {
    "temperature": {
        "team": "Manutenção Elétrica",
        "label": "Temperatura do enrolamento",
        "preventivo": [
            "Verificar obstrução das aletas e do ventilador de refrigeração",
            "Conferir se a carga acoplada está dentro do nominal",
            "Programar inspeção termográfica do motor e do painel de acionamento",
        ],
        "corretivo": [
            "Reduzir a carga ou parar o motor seguindo o procedimento de bloqueio e etiquetagem (LOTO)",
            "Inspecionar o sistema de ventilação e a temperatura ambiente do local",
            "Medir a resistência de isolamento do enrolamento antes de religar",
            "Abrir análise de causa raiz e registrar a ocorrência no histórico do ativo",
        ],
    },
    "vibration": {
        "team": "Manutenção Mecânica",
        "label": "Vibração",
        "preventivo": [
            "Programar análise de vibração (espectro) no ponto de medição do mancal",
            "Verificar aperto da base e dos parafusos de fixação",
            "Conferir alinhamento do acoplamento e lubrificação dos rolamentos",
        ],
        "corretivo": [
            "Reduzir a carga e avaliar parada controlada do motor",
            "Inspecionar acoplamento, alinhamento e balanceamento do conjunto",
            "Verificar folga e estado dos rolamentos; substituir se houver desgaste",
            "Registrar a leitura de vibração pós-correção para comprovar a normalização",
        ],
    },
    "current_load": {
        "team": "Manutenção Elétrica",
        "label": "Corrente / carga",
        "preventivo": [
            "Medir a corrente em cada fase e comparar com a placa do motor",
            "Revisar a carga acoplada (processo) e o dimensionamento do motor",
            "Verificar tensão de alimentação e desequilíbrio entre fases",
        ],
        "corretivo": [
            "Reduzir a carga imediatamente para evitar atuação da proteção térmica",
            "Medir corrente por fase e verificar curto entre espiras/aterramento",
            "Inspecionar a carga mecânica acoplada (travamento, atrito excessivo)",
            "Revisar o ajuste do relé de sobrecarga antes de religar",
        ],
    },
    "rpm": {
        "team": "Manutenção Mecânica",
        "label": "Rotação",
        "preventivo": [
            "Comparar a rotação medida com a da placa (escorregamento esperado)",
            "Verificar o estado das correias/acoplamentos de transmissão",
            "Programar inspeção dos rolamentos",
        ],
        "corretivo": [
            "Verificar a carga no eixo e possível falha de rolamento",
            "Inspecionar barras do rotor e conexões do enrolamento",
            "Validar o inversor/driver (parametrização de frequência), se houver",
            "Registrar a rotação medida após o reparo",
        ],
    },
    "power_factor": {
        "team": "Engenharia Elétrica",
        "label": "Fator de potência",
        "preventivo": [
            "Avaliar o dimensionamento do motor frente à carga real",
            "Verificar o banco de capacitores e a correção do fator de potência",
            "Acompanhar a tendência do fator de potência nos próximos ciclos",
        ],
        "corretivo": [
            "Verificar o banco de capacitores (falha/queima) e as conexões",
            "Avaliar operação do motor muito abaixo da carga nominal",
            "Medir tensão e corrente por fase para identificar desequilíbrio",
            "Registrar o novo fator de potência após a correção",
        ],
    },
}

GENERIC_PROCEDURE = {
    "team": "Manutenção Geral",
    "label": "Anomalia operacional",
    "preventivo": ["Inspecionar o ativo e programar manutenção preventiva"],
    "corretivo": ["Inspecionar o ativo imediatamente e abrir ordem de manutenção corretiva"],
}

# prioridade e SLA por severidade
SEVERITY_POLICY = {
    "CRITICO": {"procedure_type": "CORRETIVO", "priority": "P1", "sla_hours": 4},
    "ALERTA": {"procedure_type": "PREVENTIVO", "priority": "P2", "sla_hours": 48},
}


@dataclass
class Recomendacao:
    metric: str
    severity: str
    procedure_type: str           # PREVENTIVO | CORRETIVO
    priority: str
    sla_hours: int
    team: str
    probable_cause: Optional[str]
    steps: list[str]
    reference: Optional[str]      # trecho do guia técnico (scraper) usado no cruzamento
    source: str

    def to_text(self) -> str:
        linhas = [
            f"Procedimento {self.procedure_type} — prioridade {self.priority}, "
            f"SLA {self.sla_hours}h, equipe: {self.team}.",
        ]
        if self.probable_cause:
            linhas.append(f"Causa provável: {self.probable_cause}.")
        linhas.append("Passos:")
        linhas += [f"{i}. {passo}" for i, passo in enumerate(self.steps, start=1)]
        if self.reference:
            linhas.append(f"Referência técnica ({self.source}): {self.reference}")
        return "\n".join(linhas)


class KnowledgeBase:
    def __init__(self, technical_context: Optional[dict] = None) -> None:
        # Mesmo dict carregado do JSON do scraper; pode ser trocado depois
        # (ex: quando o ContextRefresher atualiza o arquivo).
        self.technical_context = technical_context or {}

    def recommend(self, metric: str, severity: str, value: Optional[float] = None) -> Recomendacao:
        """Gera a recomendação para um alerta. Nunca levanta exceção: se a
        métrica/severidade não forem conhecidas, devolve um procedimento
        genérico (o fluxo de suporte não pode parar por falta de base)."""
        try:
            proc = PROCEDURES.get(metric, GENERIC_PROCEDURE)
            policy = SEVERITY_POLICY.get(severity, SEVERITY_POLICY["ALERTA"])
            tipo = policy["procedure_type"]
            steps = list(proc["corretivo" if tipo == "CORRETIVO" else "preventivo"])

            cause, reference = None, None
            for entry in self.technical_context.get("troubleshooting_guide", []):
                if entry.get("metric") == metric:
                    cause = entry.get("likely_cause")
                    reference = f"{entry.get('action')} (causa provável: {entry.get('likely_cause')})"
                    break

            if metric == "temperature":
                limits = self.technical_context.get("temperature_tolerance_c", {})
                if limits:
                    ref_temp = (
                        f"limites da classe de isolamento {limits.get('insulation_class', 'F')}: "
                        f"alerta {limits.get('warning_c')}°C, crítico {limits.get('critical_c')}°C"
                    )
                    reference = f"{reference}; {ref_temp}" if reference else ref_temp

            da_pagina = self.technical_context.get("field_sources", {}).get("temperature_tolerance_c") == "pagina"
            if not reference:
                source = "procedimentos internos"
            elif da_pagina:
                source = "catálogo WEG W22 + procedimentos internos"
            else:
                source = "referência normativa IEC 60034-1 + base interna"
            return Recomendacao(
                metric=metric,
                severity=severity,
                procedure_type=tipo,
                priority=policy["priority"],
                sla_hours=policy["sla_hours"],
                team=proc["team"],
                probable_cause=cause,
                steps=steps,
                reference=reference,
                source=source,
            )
        except Exception as exc:  # noqa: BLE001 - suporte nunca pode derrubar o ciclo
            logger.error(f"[KnowledgeBase] Falha ao gerar recomendação ({metric}/{severity}): {exc}")
            return Recomendacao(
                metric=metric, severity=severity, procedure_type="CORRETIVO", priority="P1",
                sla_hours=4, team=GENERIC_PROCEDURE["team"], probable_cause=None,
                steps=list(GENERIC_PROCEDURE["corretivo"]), reference=None,
                source="procedimento genérico (fallback)",
            )

    # ── Exportação para RAG ─────────────────────────────────────────────
    def as_documents(self) -> list[dict]:
        """Documentos de conhecimento técnico para alimentar o assistente/RAG."""
        docs: list[dict] = []
        for metric, proc in PROCEDURES.items():
            for tipo_key, tipo in (("preventivo", "PREVENTIVO"), ("corretivo", "CORRETIVO")):
                passos = "\n".join(f"{i}. {p}" for i, p in enumerate(proc[tipo_key], start=1))
                docs.append({
                    "id": f"kb-{metric}-{tipo.lower()}",
                    "type": "knowledge_base",
                    "asset_tag": None,
                    "text": (
                        f"Procedimento {tipo} para {proc['label'].lower()} fora do padrão. "
                        f"Equipe responsável: {proc['team']}.\n{passos}"
                    ),
                    "metadata": {"metric": metric, "procedure_type": tipo, "team": proc["team"]},
                })

        fontes = self.technical_context.get("field_sources", {})

        def _fonte(campo: str, padrao: str) -> str:
            origem = fontes.get(campo)
            return "página do catálogo WEG W22" if origem == "pagina" else padrao

        limits = self.technical_context.get("temperature_tolerance_c", {})
        if limits:
            fonte = _fonte("temperature_tolerance_c", "referência normativa IEC 60034-1")
            docs.append({
                "id": "kb-weg-w22-temperature-limits",
                "type": "knowledge_base",
                "asset_tag": None,
                "text": (
                    "Limites de temperatura de monitoramento do motor W22 (classe de isolamento "
                    f"{limits.get('insulation_class', 'F')}): alerta a partir de {limits.get('warning_c')}°C "
                    f"e crítico a partir de {limits.get('critical_c')}°C. Fonte: {fonte}."
                ),
                "metadata": {"source": fonte},
            })
        curve = self.technical_context.get("efficiency_curve", [])
        if curve:
            fonte = _fonte("efficiency_curve", "curva de referência IE3")
            pontos = "; ".join(f"{p['load_pct']}% de carga → {p['efficiency_pct']}%" for p in curve)
            docs.append({
                "id": "kb-weg-w22-efficiency-curve",
                "type": "knowledge_base",
                "asset_tag": None,
                "text": f"Curva de rendimento do motor W22: {pontos}. Fonte: {fonte}.",
                "metadata": {"source": fonte},
            })
        for entry in self.technical_context.get("troubleshooting_guide", []):
            docs.append({
                "id": f"kb-troubleshooting-{entry.get('metric')}",
                "type": "knowledge_base",
                "asset_tag": None,
                "text": (
                    f"Troubleshooting ({entry.get('metric')}): causa provável — "
                    f"{entry.get('likely_cause')}. Ação recomendada — {entry.get('action')}."
                ),
                "metadata": {"metric": entry.get("metric"), "source": "base interna do projeto"},
            })
        return docs
