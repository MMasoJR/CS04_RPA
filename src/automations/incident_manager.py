"""
src/automations/incident_manager.py

CS04 - Pilar 2: Encerramento e Rastreabilidade do Evento
----------------------------------------------------------
Gerencia o ciclo de vida completo de uma falha, a partir dos eventos
gerados pelo RulesEngine:

    alerta detectado ──► OPEN ──► ESCALATED ──► RESOLVED
                           │                        ▲
                           └────────────────────────┘ (normalização sustentada)

Regras:
  - Evento ALERTA/CRITICO sem ocorrência aberta para (ativo, métrica)
    -> abre ocorrência com a recomendação técnica da KnowledgeBase.
        * CRITICO: já nasce ENCAMINHADA à equipe de manutenção (P1).
        * ALERTA : nasce OPEN (preventiva, P2).
  - Evento repetido na mesma ocorrência -> conta a reincidência; se a
    severidade piora (ALERTA -> CRITICO) ou a reincidência chega ao
    limite, encaminha à manutenção.
  - Leituras normais seguidas (normal_cycles_to_resolve) -> encerra a
    ocorrência automaticamente, registrando o tipo de resolução.
  - Operador pode registrar a resolução manualmente (resolve_manually).

Toda transição vira uma linha em incident_history (trilha de auditoria),
e o status do ativo é reconciliado a partir das ocorrências abertas — uma
única fonte da verdade para banco, histórico de eventos e dashboard.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from src.automations.knowledge_base import KnowledgeBase
from src.models.database import (
    Asset, AssetEvent, AssetStatus, EventSeverity,
    Incident, IncidentHistory, IncidentStatus,
)
from src.utils.logger import get_logger

logger = get_logger("incident_manager")

_SEVERITY_RANK = {"INFO": 0, "ALERTA": 1, "CRITICO": 2}
_OPEN_STATUSES = (IncidentStatus.OPEN, IncidentStatus.ESCALATED)


@dataclass
class IncidentSummary:
    opened: int = 0
    escalated: int = 0
    resolved: int = 0
    updated: int = 0
    errors: list[str] = field(default_factory=list)
    # detalhes (para logs/evidência): lista de dicts com id, asset_tag, ação...
    actions: list[dict] = field(default_factory=list)


class IncidentManager:
    def __init__(
        self,
        session,
        knowledge_base: Optional[KnowledgeBase] = None,
        normal_cycles_to_resolve: int = 3,
        escalate_after_occurrences: int = 3,
    ) -> None:
        self.session = session
        self.kb = knowledge_base or KnowledgeBase()
        self.normal_cycles_to_resolve = normal_cycles_to_resolve
        self.escalate_after_occurrences = escalate_after_occurrences

    # ─────────────────────────────────────────────
    #  API principal
    # ─────────────────────────────────────────────
    def process_events(self, events) -> IncidentSummary:
        """Processa os AssetEvent (dataclass do RulesEngine) de um ciclo.
        Cada evento é tratado isoladamente: falha em um não impede os
        demais (rollback apenas do evento problemático)."""
        summary = IncidentSummary()
        for event in events:
            try:
                self._process_event(event, summary)
                self.session.commit()
            except Exception as exc:  # noqa: BLE001
                self.session.rollback()
                msg = f"{getattr(event, 'asset_tag', '?')}: {exc}"
                summary.errors.append(msg)
                logger.error(f"[IncidentManager] Falha ao processar evento — {msg}")
        return summary

    def reconcile_status(self, asset_tags, previous_status: Optional[dict] = None) -> list[dict]:
        """Sincroniza Asset.status com as ocorrências abertas (fonte única
        da verdade) e registra um evento STATUS_CHANGE quando o status
        realmente mudou em relação ao início do ciclo."""
        changes: list[dict] = []
        previous_status = previous_status or {}
        for tag in sorted(set(asset_tags)):
            try:
                asset = self._get_asset(tag)
                if asset is None:
                    continue
                # status definidos manualmente (manutenção/offline) não são sobrescritos
                if asset.status in (AssetStatus.MAINTENANCE, AssetStatus.OFFLINE):
                    continue

                abertas = self._open_incidents(asset.id)
                if any(i.severity == EventSeverity.CRITICO for i in abertas):
                    novo = AssetStatus.CRITICAL
                elif abertas:
                    novo = AssetStatus.WARNING
                else:
                    novo = AssetStatus.OPERATIONAL

                anterior = self._as_status(previous_status.get(tag, asset.status))
                asset.status = novo
                asset.updated_at = datetime.utcnow()

                if novo != anterior:
                    sev = {AssetStatus.CRITICAL: EventSeverity.CRITICO,
                           AssetStatus.WARNING: EventSeverity.ALERTA}.get(novo, EventSeverity.INFO)
                    self.session.add(AssetEvent(
                        asset_id=asset.id,
                        event_type="STATUS_CHANGE",
                        severity=sev,
                        metric=None,
                        suggested_action=f"Status alterado de {anterior.value} para {novo.value}",
                        created_at=datetime.utcnow(),
                    ))
                    changes.append({"asset_tag": tag, "from": anterior.value, "to": novo.value})
                self.session.commit()
            except Exception as exc:  # noqa: BLE001
                self.session.rollback()
                logger.error(f"[IncidentManager] Falha ao reconciliar status de {tag}: {exc}")
        return changes

    def resolve_manually(self, incident_id: int, notes: str = "", resolved_by: str = "operador") -> bool:
        """Registro de resolução feito por uma pessoa (ex: botão do dashboard
        após a manutenção concluir o atendimento). Retorna False se a
        ocorrência não existe ou já está encerrada."""
        try:
            inc = self.session.get(Incident, incident_id)
            if inc is None or inc.status == IncidentStatus.RESOLVED:
                return False
            self._resolve(
                inc, "MANUAL",
                f"Resolução registrada por {resolved_by}. {notes}".strip(),
                IncidentSummary(),
            )
            self.session.flush()
            asset = self.session.get(Asset, inc.asset_id)
            self.session.commit()
            if asset is not None:
                self.reconcile_status([asset.asset_tag])
            return True
        except Exception as exc:  # noqa: BLE001
            self.session.rollback()
            logger.error(f"[IncidentManager] Falha ao registrar resolução manual #{incident_id}: {exc}")
            return False

    # ─────────────────────────────────────────────
    #  Regras por evento
    # ─────────────────────────────────────────────
    def _process_event(self, event, summary: IncidentSummary) -> None:
        asset = self._get_asset(event.asset_tag)
        if asset is None:
            raise ValueError(f"ativo {event.asset_tag} não encontrado")

        abertas = self._open_incidents(asset.id)

        # Leitura normal: conta rumo ao encerramento automático
        if event.severity == "INFO":
            for inc in abertas:
                inc.consecutive_normal_count = (inc.consecutive_normal_count or 0) + 1
                if inc.consecutive_normal_count >= self.normal_cycles_to_resolve:
                    tipo = ("ESCALATED_THEN_NORMALIZED"
                            if inc.status == IncidentStatus.ESCALATED else "AUTO_NORMALIZED")
                    self._resolve(
                        inc, tipo,
                        f"Encerrada automaticamente: {inc.consecutive_normal_count} leituras "
                        f"consecutivas dentro do padrão."
                        + (" Ocorrência havia sido encaminhada à manutenção — recomenda-se "
                           "confirmar a causa raiz." if tipo == "ESCALATED_THEN_NORMALIZED" else ""),
                        summary,
                    )
            return

        # Anomalia: o ativo não está saudável -> zera contagem de normalidade
        for inc in abertas:
            inc.consecutive_normal_count = 0

        existente = next((i for i in abertas if i.metric == event.metric), None)
        if existente is None:
            self._open_incident(asset, event, summary)
        else:
            self._update_incident(existente, event, summary)

    def _open_incident(self, asset: Asset, event, summary: IncidentSummary) -> None:
        rec = self.kb.recommend(event.metric, event.severity, event.metric_value)
        agora = datetime.utcnow()
        inc = Incident(
            asset_id=asset.id,
            metric=event.metric,
            severity=EventSeverity(event.severity),
            status=IncidentStatus.OPEN,
            opened_at=agora,
            last_seen_at=agora,
            occurrences_count=1,
            consecutive_normal_count=0,
            opening_event_id=self._latest_event_id(asset.id, event.metric),
            procedure_type=rec.procedure_type,
            priority=rec.priority,
            sla_hours=rec.sla_hours,
            responsible_team=rec.team,
            recommendation=rec.to_text(),
        )
        self.session.add(inc)
        self.session.flush()  # garante inc.id
        self._log(inc, "OPENED", None, IncidentStatus.OPEN,
                  f"Alerta {event.severity} em {event.metric} (valor={event.metric_value}). "
                  f"Recomendação {rec.procedure_type} registrada.")
        summary.opened += 1
        summary.actions.append({"incident_id": inc.id, "asset_tag": asset.asset_tag,
                                "action": "OPENED", "severity": event.severity})
        logger.info(f"[IncidentManager] Ocorrência #{inc.id} aberta — {asset.asset_tag} "
                    f"{event.metric} {event.severity} ({rec.procedure_type}, {rec.priority})")

        if event.severity == "CRITICO":
            self._escalate(inc, f"Severidade crítica: encaminhada à equipe {rec.team} "
                                f"(prioridade {rec.priority}, SLA {rec.sla_hours}h).", summary)

    def _update_incident(self, inc: Incident, event, summary: IncidentSummary) -> None:
        inc.occurrences_count = (inc.occurrences_count or 0) + 1
        inc.last_seen_at = datetime.utcnow()
        summary.updated += 1

        piorou = _SEVERITY_RANK[event.severity] > _SEVERITY_RANK[inc.severity.value]
        if piorou:
            antiga = inc.severity.value
            rec = self.kb.recommend(event.metric, event.severity, event.metric_value)
            inc.severity = EventSeverity(event.severity)
            inc.procedure_type = rec.procedure_type
            inc.priority = rec.priority
            inc.sla_hours = rec.sla_hours
            inc.responsible_team = rec.team
            inc.recommendation = rec.to_text()
            self._log(inc, "SEVERITY_UPGRADED", inc.status, inc.status,
                      f"Severidade {antiga} -> {event.severity}; recomendação atualizada "
                      f"({rec.procedure_type}, {rec.priority}).")
            summary.actions.append({"incident_id": inc.id, "action": "SEVERITY_UPGRADED",
                                    "severity": event.severity})

        if inc.status == IncidentStatus.OPEN:
            if inc.severity == EventSeverity.CRITICO:
                self._escalate(inc, "Severidade crítica: encaminhada à manutenção.", summary)
            elif inc.occurrences_count >= self.escalate_after_occurrences:
                self._escalate(
                    inc,
                    f"Reincidência: {inc.occurrences_count} leituras anômalas sem normalização — "
                    f"encaminhada à equipe {inc.responsible_team}.",
                    summary,
                )

    # ─────────────────────────────────────────────
    #  Transições
    # ─────────────────────────────────────────────
    def _escalate(self, inc: Incident, motivo: str, summary: IncidentSummary) -> None:
        anterior = inc.status
        inc.status = IncidentStatus.ESCALATED
        self._log(inc, "ESCALATED", anterior, IncidentStatus.ESCALATED, motivo)
        summary.escalated += 1
        summary.actions.append({"incident_id": inc.id, "action": "ESCALATED"})
        logger.info(f"[IncidentManager] Ocorrência #{inc.id} encaminhada — {motivo}")

    def _resolve(self, inc: Incident, tipo: str, notas: str, summary: IncidentSummary) -> None:
        anterior = inc.status
        inc.status = IncidentStatus.RESOLVED
        inc.closed_at = datetime.utcnow()
        inc.resolution_type = tipo
        inc.resolution_notes = notas
        self._log(inc, "RESOLVED", anterior, IncidentStatus.RESOLVED, f"[{tipo}] {notas}")
        summary.resolved += 1
        summary.actions.append({"incident_id": inc.id, "action": "RESOLVED", "resolution_type": tipo})
        logger.info(f"[IncidentManager] Ocorrência #{inc.id} encerrada ({tipo})")

    def _log(self, inc: Incident, action: str, de, para, detalhes: str) -> None:
        self.session.add(IncidentHistory(
            incident_id=inc.id,
            changed_at=datetime.utcnow(),
            action=action,
            from_status=self._status_value(de),
            to_status=self._status_value(para),
            details=detalhes,
        ))

    # ─────────────────────────────────────────────
    #  Consultas auxiliares
    # ─────────────────────────────────────────────
    def get_open_incidents(self) -> list[Incident]:
        return (self.session.query(Incident)
                .filter(Incident.status.in_(_OPEN_STATUSES))
                .order_by(Incident.opened_at.desc()).all())

    def _get_asset(self, tag: str) -> Optional[Asset]:
        return self.session.query(Asset).filter_by(asset_tag=tag).first()

    def _open_incidents(self, asset_id: int) -> list[Incident]:
        return (self.session.query(Incident)
                .filter(Incident.asset_id == asset_id, Incident.status.in_(_OPEN_STATUSES))
                .all())

    def _latest_event_id(self, asset_id: int, metric: str) -> Optional[int]:
        row = (self.session.query(AssetEvent.id)
               .filter(AssetEvent.asset_id == asset_id, AssetEvent.metric == metric,
                       AssetEvent.severity != EventSeverity.INFO)
               .order_by(AssetEvent.id.desc()).first())
        return row[0] if row else None

    @staticmethod
    def _status_value(value) -> Optional[str]:
        if value is None:
            return None
        return value.value if hasattr(value, "value") else str(value)

    @staticmethod
    def _as_status(value) -> AssetStatus:
        if isinstance(value, AssetStatus):
            return value
        try:
            return AssetStatus(str(value))
        except ValueError:
            return AssetStatus.OPERATIONAL
