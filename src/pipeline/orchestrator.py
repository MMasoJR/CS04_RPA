"""
src/pipeline/orchestrator.py
Orquestrador principal do pipeline de automação RPA.

Fluxo de execução por ciclo (CS04 — pipeline integrado end-to-end):

  [1] COLLECT → [2] LOAD RAW → [3] TRANSFORM → [4] VALIDATE → [5] LOAD PROCESSED
      → [6] ANOMALY DETECTION → [7] RULES ENGINE → [8] INCIDENT LIFECYCLE
      → [9] SNAPSHOT + RAG

Os estágios 6-9 ficam em src/pipeline/operational_flow.py (OperationalFlow).

Sincronização contínua e resiliência:
  - o contexto técnico do scraper é verificado a cada ciclo e atualizado
    sozinho quando está velho;
  - a conexão com o banco tem retry com backoff; se o banco estiver fora do
    ar o ciclo é pulado (e registrado em log) em vez de derrubar o processo —
    no próximo ciclo a automação se recupera sozinha;
  - cada estágio do fluxo operacional tem seu próprio try/except.

Modos de operação:
  - batch     : Executa em intervalos fixos via APScheduler
  - streaming : Loop contínuo com intervalo curto (quasi real-time)
  - once      : Executa uma vez e encerra (útil para testes/CI)
"""
import uuid
import sys
from datetime import datetime
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config.settings import settings
from src.models.database import PipelineStatus
from src.collector.sensor_simulator import DataCollector
from src.transformer.normalizer import DataTransformer
from src.validator.data_validator import DataValidator
from src.loader.db_loader import DataLoader
from src.intelligence.anomaly_model import AnomalyDetector
from src.automations.rules_engine import RulesEngine, load_technical_context
from src.automations.knowledge_base import KnowledgeBase
from src.automations.context_refresher import ContextRefresher
from src.pipeline.operational_flow import OperationalFlow
from src.utils.resilience import retry
from src.utils.logger import get_logger

logger = get_logger("orchestrator")


class PipelineOrchestrator:
    """
    Implementa o fluxo completo de automação RPA para ingestão,
    transformação, validação, persistência, detecção de anomalias,
    suporte operacional (recomendações + ocorrências) e fornecimento de
    dados ao assistente/RAG.
    """

    def __init__(self):
        logger.info("=" * 70)
        logger.info("  Motor Monitoring Pipeline — Inicializando")
        logger.info(f"  Modo: {settings.pipeline_mode.upper()}")
        logger.info(f"  Intervalo: {settings.batch_interval_seconds}s")
        logger.info("=" * 70)

        self.collector = DataCollector()
        self.transformer = DataTransformer()
        self.validator = DataValidator()

        # CS03/CS04: contexto técnico, base de conhecimento e fluxo operacional
        self.context_refresher = ContextRefresher(max_age_hours=settings.context_max_age_hours)
        technical_context = load_technical_context()
        self.knowledge_base = KnowledgeBase(technical_context)
        self.flow = OperationalFlow(
            detector=AnomalyDetector(),
            rules_engine=RulesEngine(technical_context),
            knowledge_base=self.knowledge_base,
            rag_dir=settings.rag_export_dir,
            normal_cycles_to_resolve=settings.incident_normal_cycles_to_resolve,
            escalate_after_occurrences=settings.incident_escalate_after_occurrences,
            retrain_every_cycles=settings.retrain_every_cycles,
        )
        self._run_count = 0

    # ─────────────────────────────────────────────
    #  Sincronização do contexto técnico (Pilar 1 — CS04)
    # ─────────────────────────────────────────────
    def _sync_technical_context(self):
        try:
            if self.context_refresher.refresh_if_stale():
                self.flow.reload_context(load_technical_context())
                logger.info("[Pipeline] Contexto técnico recarregado nas regras e na base de conhecimento")
        except Exception as exc:  # noqa: BLE001 - nunca derruba o ciclo
            logger.warning(f"[Pipeline] Falha ao sincronizar contexto técnico: {exc}")

    # ─────────────────────────────────────────────
    #  Conexão com o banco, com retry
    # ─────────────────────────────────────────────
    def _open_loader(self):
        @retry(times=settings.db_connect_retries, delay=2.0, backoff=2.0)
        def _connect():
            return DataLoader(None)

        try:
            return _connect()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[Pipeline] Banco de dados indisponível: {exc}")
            return None

    def run_cycle(self):
        """Executa um ciclo completo do pipeline."""
        run_id = str(uuid.uuid4())
        cycle_start = datetime.utcnow()
        self._run_count += 1

        logger.info(f"{'─'*60}")
        logger.info(f"[Pipeline] Ciclo #{self._run_count} | run_id={run_id[:8]}...")
        logger.info(f"{'─'*60}")

        self._sync_technical_context()

        loader = self._open_loader()
        if loader is None:
            logger.error(
                f"[Pipeline] Ciclo #{self._run_count} ignorado (sem conexão com o banco). "
                "Nova tentativa no próximo ciclo."
            )
            return

        try:
            # ═══════════════════════════════════════
            #  STAGE 1: COLLECT
            # ═══════════════════════════════════════
            stage_start = datetime.utcnow()
            logger.info("[STAGE 1/9] COLLECT — Coletando dados dos sensores...")

            raw_readings = self.collector.collect_all()

            loader.log_pipeline_run(
                run_id=run_id, stage="collect",
                status=PipelineStatus.SUCCESS,
                started_at=stage_start,
                records_input=0,
                records_output=len(raw_readings),
            )

            if not raw_readings:
                logger.warning("[STAGE 1] Nenhuma leitura coletada. Ciclo encerrado.")
                return

            # ═══════════════════════════════════════
            #  STAGE 2: LOAD RAW
            # ═══════════════════════════════════════
            stage_start = datetime.utcnow()
            logger.info(f"[STAGE 2/9] LOAD RAW — Persistindo {len(raw_readings)} leituras brutas...")

            raw_ids = loader.insert_raw_readings(raw_readings)

            loader.log_pipeline_run(
                run_id=run_id, stage="load_raw",
                status=PipelineStatus.SUCCESS,
                started_at=stage_start,
                records_input=len(raw_readings),
                records_output=len(raw_ids),
                records_failed=len(raw_readings) - len(raw_ids),
            )

            # ═══════════════════════════════════════
            #  STAGE 3: TRANSFORM
            # ═══════════════════════════════════════
            stage_start = datetime.utcnow()
            logger.info(f"[STAGE 3/9] TRANSFORM — Normalizando {len(raw_readings)} leituras...")

            ids_for_transform = raw_ids[:len(raw_readings)]
            normalized = self.transformer.transform_batch(raw_readings, ids_for_transform)

            loader.log_pipeline_run(
                run_id=run_id, stage="transform",
                status=PipelineStatus.SUCCESS,
                started_at=stage_start,
                records_input=len(raw_readings),
                records_output=len(normalized),
                records_failed=len(raw_readings) - len(normalized),
            )

            # ═══════════════════════════════════════
            #  STAGE 4: VALIDATE
            # ═══════════════════════════════════════
            stage_start = datetime.utcnow()
            logger.info(f"[STAGE 4/9] VALIDATE — Validando {len(normalized)} leituras normalizadas...")

            valid_readings, invalid_readings = self.validator.validate_batch(normalized)

            loader.log_pipeline_run(
                run_id=run_id, stage="validate",
                status=PipelineStatus.SUCCESS if not invalid_readings else PipelineStatus.PARTIAL,
                started_at=stage_start,
                records_input=len(normalized),
                records_output=len(valid_readings),
                records_failed=len(invalid_readings),
            )

            # ═══════════════════════════════════════
            #  STAGE 5: LOAD PROCESSED
            # ═══════════════════════════════════════
            stage_start = datetime.utcnow()
            logger.info(f"[STAGE 5/9] LOAD — Persistindo {len(normalized)} leituras processadas...")

            loaded_count = loader.insert_processed_readings(normalized)

            loader.log_pipeline_run(
                run_id=run_id, stage="load_processed",
                status=PipelineStatus.SUCCESS,
                started_at=stage_start,
                records_input=len(normalized),
                records_output=loaded_count,
            )

            # ═══════════════════════════════════════
            #  STAGES 6-9: anomalia → regras → ocorrências → snapshot/RAG
            # ═══════════════════════════════════════
            base_readings = valid_readings if valid_readings else normalized
            logger.info(f"[STAGE 6-9/9] OPERATIONAL FLOW — {len(base_readings)} leitura(s)...")
            flow_result = self.flow.run(loader, base_readings, run_id=run_id)

            # ═══════════════════════════════════════
            #  SUMÁRIO
            # ═══════════════════════════════════════
            elapsed = (datetime.utcnow() - cycle_start).total_seconds()
            inc = flow_result.incident_summary
            logger.info(f"{'═'*60}")
            logger.info(f"[Pipeline] ✓ Ciclo #{self._run_count} concluído em {elapsed:.2f}s")
            logger.info(f"           Coletados    : {len(raw_readings)}")
            logger.info(f"           Normalizados : {len(normalized)}")
            logger.info(f"           Válidos      : {len(valid_readings)}")
            logger.info(f"           Inválidos    : {len(invalid_readings)}")
            logger.info(f"           Persistidos  : {loaded_count}")
            logger.info(f"           Anomalias    : {flow_result.anomalies}")
            logger.info(f"           Ocorrências  : {inc.opened} abertas | {inc.escalated} encaminhadas | {inc.resolved} encerradas")
            if flow_result.rag_manifest:
                logger.info(f"           Dados p/ RAG : {flow_result.rag_manifest['documents']} documentos")
            if flow_result.errors:
                logger.warning(f"           Falhas       : {flow_result.errors}")
            logger.info(f"{'═'*60}")

        except Exception as e:
            logger.error(f"[Pipeline] FALHA no ciclo #{self._run_count}: {e}", exc_info=True)
            try:
                loader.session.rollback()
                loader.log_pipeline_run(
                    run_id=run_id, stage="pipeline",
                    status=PipelineStatus.FAILED,
                    started_at=cycle_start,
                    error_message=str(e),
                )
            except Exception:
                pass
        finally:
            loader.close()

    def _safe_cycle(self):
        """Wrapper usado pelo agendador: nada que aconteça num ciclo pode
        derrubar o processo."""
        try:
            self.run_cycle()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[Orchestrator] Erro inesperado no ciclo (processo continua): {exc}", exc_info=True)

    def run_once(self):
        """Executa um único ciclo (modo CI/teste)."""
        logger.info("[Orchestrator] Modo: ONCE")
        self._safe_cycle()
        logger.info("[Orchestrator] Execução concluída.")

    def run_batch(self):
        """Executa em loop com intervalo definido via APScheduler."""
        interval = settings.batch_interval_seconds
        logger.info(f"[Orchestrator] Modo: BATCH | Intervalo: {interval}s")

        self._safe_cycle()

        scheduler = BlockingScheduler(timezone="UTC")
        scheduler.add_job(
            func=self._safe_cycle,
            trigger=IntervalTrigger(seconds=interval),
            id="motor_pipeline",
            name="Motor Data Pipeline",
            max_instances=1,
            misfire_grace_time=10,
        )

        logger.info("[Orchestrator] Scheduler iniciado. Pressione Ctrl+C para encerrar.")
        try:
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            logger.info("[Orchestrator] Pipeline encerrado pelo usuário.")
            scheduler.shutdown()


def main():
    orchestrator = PipelineOrchestrator()
    mode = settings.pipeline_mode.lower()

    if mode == "once":
        orchestrator.run_once()
    elif mode in ("batch", "streaming"):
        orchestrator.run_batch()
    else:
        logger.error(f"[Orchestrator] Modo inválido: {mode}. Use: once | batch | streaming")
        sys.exit(1)


if __name__ == "__main__":
    main()
