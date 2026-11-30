"""
src/automations/rag_exporter.py

CS04 - Pilar 2: Disponibilização de Dados para Assistente/RAG
---------------------------------------------------------------
Estrutura e automatiza o fornecimento dos dados operacionais e dos
registros históricos para alimentar o módulo conversacional de
diagnóstico e consulta técnica.

A cada ciclo do pipeline, gera em data/rag/:
  - operational_documents.jsonl : 1 documento por linha, em linguagem
    natural + metadados, pronto para chunking/embeddings/indexação
      * asset_status    : estado atual de cada motor (última leitura, ocorrências abertas)
      * incident        : cada ocorrência, com recomendação, passos e histórico de transições
      * event           : alertas e mudanças de status recentes
      * knowledge_base  : procedimentos e dados técnicos (scraper WEG W22)
  - manifest.json : data/hora, contagens por tipo (para o assistente saber
    se a base está atualizada)

Também expõe get_operational_context(asset_tag) — a mesma informação em
formato de dicionário, para o assistente consultar direto, sem passar
pelo arquivo.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Optional

from src.automations.knowledge_base import KnowledgeBase
from src.models.database import (
    Asset, AssetEvent, EventSeverity, Incident, IncidentStatus, ProcessedReading,
)
from src.utils.logger import get_logger

logger = get_logger("rag_exporter")

_OPEN_STATUSES = (IncidentStatus.OPEN, IncidentStatus.ESCALATED)


def _fmt_dt(value) -> Optional[str]:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else None


class RagExporter:
    def __init__(
        self,
        session,
        knowledge_base: Optional[KnowledgeBase] = None,
        output_dir: str = os.path.join("data", "rag"),
        max_events: int = 200,
    ) -> None:
        self.session = session
        self.kb = knowledge_base or KnowledgeBase()
        self.output_dir = output_dir
        self.max_events = max_events

    # ─────────────────────────────────────────────
    #  Exportação
    # ─────────────────────────────────────────────
    def export(self) -> dict:
        docs: list[dict] = []
        docs += self._asset_documents()
        docs += self._incident_documents()
        docs += self._event_documents()
        docs += self.kb.as_documents()

        os.makedirs(self.output_dir, exist_ok=True)
        jsonl_path = os.path.join(self.output_dir, "operational_documents.jsonl")
        manifest_path = os.path.join(self.output_dir, "manifest.json")

        # escrita atômica: o assistente nunca lê um arquivo pela metade
        tmp_path = jsonl_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            for doc in docs:
                fh.write(json.dumps(doc, ensure_ascii=False) + "\n")
        os.replace(tmp_path, jsonl_path)

        por_tipo: dict[str, int] = {}
        for d in docs:
            por_tipo[d["type"]] = por_tipo.get(d["type"], 0) + 1
        manifest = {
            "generated_at": datetime.utcnow().isoformat(),
            "documents": len(docs),
            "by_type": por_tipo,
            "file": jsonl_path,
        }
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2, ensure_ascii=False)

        logger.info(f"[RagExporter] {len(docs)} documentos exportados em {jsonl_path} {por_tipo}")
        return manifest

    # ─────────────────────────────────────────────
    #  Documentos
    # ─────────────────────────────────────────────
    def _asset_documents(self) -> list[dict]:
        docs = []
        for asset in self.session.query(Asset).order_by(Asset.asset_tag).all():
            leitura = (self.session.query(ProcessedReading)
                       .filter(ProcessedReading.asset_id == asset.id)
                       .order_by(ProcessedReading.id.desc()).first())
            abertas = (self.session.query(Incident)
                       .filter(Incident.asset_id == asset.id, Incident.status.in_(_OPEN_STATUSES))
                       .count())
            texto = (
                f"Ativo {asset.asset_tag} ({asset.manufacturer or 'WEG'} {asset.model or 'W22'}, "
                f"{asset.rated_power_kw} kW, {asset.rated_rpm} RPM nominais). "
                f"Status operacional atual: {asset.status.value}. "
            )
            meta = {"asset_tag": asset.asset_tag, "status": asset.status.value,
                    "open_incidents": abertas, "updated_at": _fmt_dt(asset.updated_at)}
            if leitura is not None:
                texto += (
                    f"Última leitura: temperatura {leitura.temperature_c} °C, vibração "
                    f"{leitura.vibration_mm_s} mm/s, corrente a {leitura.current_load_pct}% da nominal, "
                    f"fator de potência {leitura.power_factor}, health score {leitura.health_score}. "
                )
                meta["health_score"] = leitura.health_score
            texto += f"Ocorrências abertas: {abertas}."
            docs.append({"id": f"asset-{asset.asset_tag}", "type": "asset_status",
                         "asset_tag": asset.asset_tag, "text": texto, "metadata": meta})
        return docs

    def _incident_documents(self) -> list[dict]:
        docs = []
        incidentes = self.session.query(Incident).order_by(Incident.id).all()
        for inc in incidentes:
            asset = self.session.get(Asset, inc.asset_id)
            tag = asset.asset_tag if asset else "?"
            historico = "\n".join(
                f"- {_fmt_dt(h.changed_at)} [{h.action}] {h.details}" for h in inc.history
            )
            texto = (
                f"Ocorrência #{inc.id} no ativo {tag}: {inc.metric} em nível {inc.severity.value}. "
                f"Status: {inc.status.value}. Aberta em {_fmt_dt(inc.opened_at)}"
                + (f", encerrada em {_fmt_dt(inc.closed_at)} ({inc.resolution_type})" if inc.closed_at else "")
                + f". Ocorreu em {inc.occurrences_count} leitura(s). "
                f"Equipe responsável: {inc.responsible_team}.\n"
                f"Recomendação técnica:\n{inc.recommendation}\n"
                f"Histórico da ocorrência:\n{historico}"
            )
            if inc.resolution_notes:
                texto += f"\nResolução: {inc.resolution_notes}"
            docs.append({
                "id": f"incident-{inc.id}", "type": "incident", "asset_tag": tag, "text": texto,
                "metadata": {
                    "incident_id": inc.id, "asset_tag": tag, "metric": inc.metric,
                    "severity": inc.severity.value, "status": inc.status.value,
                    "procedure_type": inc.procedure_type, "priority": inc.priority,
                    "opened_at": _fmt_dt(inc.opened_at), "closed_at": _fmt_dt(inc.closed_at),
                },
            })
        return docs

    def _event_documents(self) -> list[dict]:
        docs = []
        eventos = (self.session.query(AssetEvent)
                   .filter((AssetEvent.severity != EventSeverity.INFO) |
                           ((AssetEvent.event_type == "STATUS_CHANGE") & (AssetEvent.metric.is_(None))))
                   .order_by(AssetEvent.id.desc()).limit(self.max_events).all())
        for ev in eventos:
            asset = self.session.get(Asset, ev.asset_id)
            tag = asset.asset_tag if asset else "?"
            if ev.event_type == "STATUS_CHANGE":
                texto = f"Em {_fmt_dt(ev.created_at)}, o ativo {tag} teve mudança de status: {ev.suggested_action}."
            else:
                texto = (
                    f"Em {_fmt_dt(ev.created_at)}, alerta {ev.severity.value} no ativo {tag}: "
                    f"{ev.metric} = {ev.metric_value}"
                    + (f" (limiar {ev.threshold_used})" if ev.threshold_used is not None else "")
                    + (f". Ação sugerida: {ev.suggested_action}" if ev.suggested_action else "")
                    + "."
                )
            docs.append({
                "id": f"event-{ev.id}", "type": "event", "asset_tag": tag, "text": texto,
                "metadata": {"event_id": ev.id, "event_type": ev.event_type,
                             "severity": ev.severity.value, "metric": ev.metric,
                             "created_at": _fmt_dt(ev.created_at)},
            })
        return docs

    # ─────────────────────────────────────────────
    #  Consulta direta (sem passar pelo arquivo)
    # ─────────────────────────────────────────────
    def get_operational_context(self, asset_tag: str, last_events: int = 5) -> dict:
        asset = self.session.query(Asset).filter_by(asset_tag=asset_tag).first()
        if asset is None:
            return {"asset_tag": asset_tag, "found": False}

        leitura = (self.session.query(ProcessedReading)
                   .filter(ProcessedReading.asset_id == asset.id)
                   .order_by(ProcessedReading.id.desc()).first())
        abertas = (self.session.query(Incident)
                   .filter(Incident.asset_id == asset.id, Incident.status.in_(_OPEN_STATUSES))
                   .order_by(Incident.opened_at.desc()).all())
        eventos = (self.session.query(AssetEvent)
                   .filter(AssetEvent.asset_id == asset.id, AssetEvent.severity != EventSeverity.INFO)
                   .order_by(AssetEvent.id.desc()).limit(last_events).all())
        return {
            "asset_tag": asset_tag,
            "found": True,
            "status": asset.status.value,
            "last_reading": None if leitura is None else {
                "temperature_c": leitura.temperature_c, "vibration_mm_s": leitura.vibration_mm_s,
                "current_load_pct": leitura.current_load_pct, "power_factor": leitura.power_factor,
                "health_score": leitura.health_score,
            },
            "open_incidents": [
                {"id": i.id, "metric": i.metric, "severity": i.severity.value, "status": i.status.value,
                 "priority": i.priority, "recommendation": i.recommendation}
                for i in abertas
            ],
            "recent_alerts": [
                {"severity": e.severity.value, "metric": e.metric, "value": e.metric_value,
                 "suggested_action": e.suggested_action, "at": _fmt_dt(e.created_at)}
                for e in eventos
            ],
        }
