"""
src/pipeline/operational_flow.py

CS04 - Pilar 1: Consolidação do Fluxo de Automação (RPA End-to-End)
---------------------------------------------------------------------
Orquestra a parte "inteligente" do pipeline, depois que as leituras já
foram coletadas, normalizadas, validadas e carregadas (estágios 1-5 do
orchestrator):

    [6] ANOMALY DETECTION  modelo de ML (+ limiares físicos)
    [7] RULES ENGINE       severidade, evento no log histórico, status do ativo
    [8] INCIDENT LIFECYCLE abertura/encaminhamento/encerramento da ocorrência,
                           recomendação técnica e reconciliação do status
    [9] SNAPSHOT + RAG     foto do estado dos ativos e dados para o assistente

É usado tanto pelo orchestrator (produção) quanto pelos scripts de
simulação/evidência — o que é testado é exatamente o que roda de verdade.

Resiliência: cada estágio tem seu próprio try/except. Se um estágio falha,
o erro é registrado em pipeline_logs, a sessão do banco é recuperada
(rollback) e os estágios seguintes que não dependem dele continuam.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from src.automations.incident_manager import IncidentManager, IncidentSummary
from src.automations.knowledge_base import KnowledgeBase
from src.automations.rag_exporter import RagExporter
from src.automations.rules_engine import RulesEngine
from src.intelligence.anomaly_model import AnomalyDetector
from src.models.database import Asset, PipelineStatus
from src.utils.logger import get_logger

logger = get_logger("operational_flow")


@dataclass
class FlowResult:
    signals: list = field(default_factory=list)
    events: list = field(default_factory=list)
    incident_summary: IncidentSummary = field(default_factory=IncidentSummary)
    status_changes: list = field(default_factory=list)
    rag_manifest: Optional[dict] = None
    errors: list = field(default_factory=list)

    @property
    def anomalies(self) -> int:
        return sum(1 for s in self.signals if s.is_anomaly)


class OperationalFlow:
    def __init__(
        self,
        detector: AnomalyDetector,
        rules_engine: RulesEngine,
        knowledge_base: KnowledgeBase,
        rag_dir: str = "data/rag",
        normal_cycles_to_resolve: int = 3,
        escalate_after_occurrences: int = 3,
        retrain_every_cycles: int = 0,
    ) -> None:
        self.detector = detector
        self.rules_engine = rules_engine
        self.kb = knowledge_base
        self.rag_dir = rag_dir
        self.normal_cycles_to_resolve = normal_cycles_to_resolve
        self.escalate_after_occurrences = escalate_after_occurrences
        self.retrain_every_cycles = retrain_every_cycles
        self._cycles = 0

    def reload_context(self, technical_context: dict) -> None:
        """Propaga um contexto técnico recém-atualizado (scraper) para as
        regras e para a base de conhecimento, sem reiniciar o pipeline."""
        self.rules_engine.technical_context = technical_context
        self.kb.technical_context = technical_context

    # ─────────────────────────────────────────────
    #  Execução
    # ─────────────────────────────────────────────
    def run(self, loader, readings, run_id: Optional[str] = None,
            export_rag: bool = True, log_pipeline: bool = True) -> FlowResult:
        result = FlowResult()
        if not readings:
            return result

        self._cycles += 1
        self._maybe_retrain(loader)
        tags = [r.asset_tag for r in readings]

        # ── STAGE 6: detecção de anomalias ───────────────────────────────
        inicio = datetime.utcnow()
        try:
            result.signals = self.detector.predict_batch(readings)
            self._log(loader, log_pipeline, run_id, "anomaly_detection", PipelineStatus.SUCCESS, inicio,
                      len(readings), result.anomalies)
        except Exception as exc:  # noqa: BLE001
            self._fail(loader, result, log_pipeline, run_id, "anomaly_detection", inicio, len(readings), exc)

        # ── STAGE 7: motor de regras (eventos + status) ────────────────────
        previous_status: dict = {}
        if result.signals:
            inicio = datetime.utcnow()
            try:
                previous_status = self._status_before(loader, tags)
                result.events = self.rules_engine.process_batch(result.signals)
                loader.log_events(result.events)
                loader.update_asset_status([
                    {"asset_tag": e.asset_tag, "status": self.rules_engine.status_for(e)}
                    for e in result.events
                ])
                self._log(loader, log_pipeline, run_id, "rules_engine", PipelineStatus.SUCCESS, inicio,
                          len(result.signals), len(result.events))
            except Exception as exc:  # noqa: BLE001
                result.events = []
                self._fail(loader, result, log_pipeline, run_id, "rules_engine", inicio, len(result.signals), exc)

        # ── STAGE 8: ciclo de vida das ocorrências + suporte operacional ───
        if result.events:
            inicio = datetime.utcnow()
            try:
                manager = IncidentManager(
                    loader.session, self.kb,
                    normal_cycles_to_resolve=self.normal_cycles_to_resolve,
                    escalate_after_occurrences=self.escalate_after_occurrences,
                )
                result.incident_summary = manager.process_events(result.events)
                result.status_changes = manager.reconcile_status(tags, previous_status)
                resumo = result.incident_summary
                status = PipelineStatus.PARTIAL if resumo.errors else PipelineStatus.SUCCESS
                self._log(
                    loader, log_pipeline, run_id, "incident_lifecycle", status, inicio,
                    len(result.events), resumo.opened + resumo.escalated + resumo.resolved,
                    failed=len(resumo.errors),
                    error="; ".join(resumo.errors),
                    metadata={
                        "opened": resumo.opened, "escalated": resumo.escalated,
                        "resolved": resumo.resolved, "updated": resumo.updated,
                        "actions": resumo.actions, "status_changes": result.status_changes,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                self._fail(loader, result, log_pipeline, run_id, "incident_lifecycle", inicio, len(result.events), exc)

        # ── STAGE 9: snapshot + dados para o assistente/RAG ───────────────
        inicio = datetime.utcnow()
        falhas_stage9 = 0
        try:
            loader.generate_snapshot(readings)
        except Exception as exc:  # noqa: BLE001
            falhas_stage9 += 1
            self._recover(loader)
            result.errors.append(f"snapshot: {exc}")
            logger.error(f"[OperationalFlow] Falha ao gerar snapshot: {exc}", exc_info=True)

        if export_rag:
            try:
                result.rag_manifest = RagExporter(loader.session, self.kb, self.rag_dir).export()
            except Exception as exc:  # noqa: BLE001
                falhas_stage9 += 1
                self._recover(loader)
                result.errors.append(f"rag_export: {exc}")
                logger.error(f"[OperationalFlow] Falha ao exportar dados para RAG: {exc}", exc_info=True)

        self._log(
            loader, log_pipeline, run_id, "snapshot_rag",
            PipelineStatus.PARTIAL if falhas_stage9 else PipelineStatus.SUCCESS, inicio,
            len(readings), (result.rag_manifest or {}).get("documents", 0), failed=falhas_stage9,
            metadata=result.rag_manifest,
        )
        return result

    # ─────────────────────────────────────────────
    #  Auxiliares
    # ─────────────────────────────────────────────
    def _maybe_retrain(self, loader) -> None:
        if not self.retrain_every_cycles:
            return
        if (self._cycles - 1) % self.retrain_every_cycles != 0:
            return
        try:
            self.detector.retrain(loader.session)
        except Exception as exc:  # noqa: BLE001
            self._recover(loader)
            logger.warning(f"[OperationalFlow] Retreino automático falhou (segue com o modelo atual): {exc}")

    @staticmethod
    def _status_before(loader, tags) -> dict:
        rows = loader.session.query(Asset).filter(Asset.asset_tag.in_(set(tags))).all()
        return {a.asset_tag: a.status for a in rows}

    @staticmethod
    def _recover(loader) -> None:
        try:
            loader.session.rollback()
        except Exception:  # noqa: BLE001
            pass

    def _fail(self, loader, result, log_pipeline, run_id, stage, inicio, n_in, exc) -> None:
        self._recover(loader)
        result.errors.append(f"{stage}: {exc}")
        logger.error(f"[OperationalFlow] Falha no estágio '{stage}': {exc}", exc_info=True)
        self._log(loader, log_pipeline, run_id, stage, PipelineStatus.FAILED, inicio, n_in, 0,
                  failed=n_in, error=str(exc))

    @staticmethod
    def _log(loader, enabled, run_id, stage, status, inicio, n_in, n_out,
             failed=0, error="", metadata=None) -> None:
        if not enabled:
            return
        loader.log_pipeline_run(
            run_id=run_id or "n/a", stage=stage, status=status, started_at=inicio,
            records_input=n_in, records_output=n_out, records_failed=failed,
            error_message=error, extra_metadata=metadata,
        )
