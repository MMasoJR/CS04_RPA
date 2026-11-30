"""
tests/test_pipeline_local.py
Teste local do pipeline completo — CS02 (collect → transform → validate →
load) + CS03 (scraper, modelo de ML, motor de regras) + CS04 (ocorrências
e rastreabilidade, base de conhecimento, dados para RAG, resiliência e
evidência de execução ponta a ponta).

O DataLoader agora persiste de verdade via SQLAlchemy (antes era CSV).
Os testes que envolvem o loader injetam uma sessão SQLite in-memory
(`DataLoader(session=...)`), então não precisam de um Postgres real
nem sujam nenhum arquivo em disco. Os testes do scraper e do modelo de
anomalia continuam usando um diretório temporário (`tmp_data_dir`),
porque esses dois módulos ainda são baseados em arquivo
(data/weg_w22_technical_context.json e data/processed_readings.csv).
"""
import os
import sys
import uuid
from datetime import datetime

import pytest
from sqlalchemy import create_engine

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.models.database import (
    Base, get_session_factory, Asset, SensorReading, ProcessedReading, AssetSnapshot, AssetEvent,
    PipelineStatus, PipelineLog, Incident, IncidentHistory, IncidentStatus, AssetStatus as DbAssetStatus,
)
from src.collector.sensor_simulator import DataCollector, MOTOR_CATALOG
from src.transformer.normalizer import DataTransformer, NormalizedReading
from src.validator.data_validator import DataValidator
from src.loader.db_loader import DataLoader
from src.intelligence.anomaly_model import AnomalyDetector, AnomalySignal
from src.automations.rules_engine import RulesEngine, Severity, AssetStatus, AssetEvent as RuleEvent
from src.automations.knowledge_base import KnowledgeBase
from src.automations.incident_manager import IncidentManager
from src.automations.rag_exporter import RagExporter
from src.automations.context_refresher import ContextRefresher
from src.pipeline.operational_flow import OperationalFlow
from src.utils.resilience import retry
from src.scraper.weg_catalog_scraper import (
    WegCatalogScraper, MotorTechnicalContext, parse_insulation_class, parse_efficiency_curve,
    limits_for_class, save_evidence,
)
from src.utils.logger import get_logger

logger = get_logger("test_pipeline")


# ─────────────────────────────────────────────
#  Fixtures compartilhadas
# ─────────────────────────────────────────────
@pytest.fixture
def db_session():
    """Sessão SQLAlchemy sobre SQLite in-memory — mesmo schema real
    (Base.metadata), sem precisar de Postgres rodando."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = get_session_factory(engine)()
    yield session
    session.close()


@pytest.fixture
def tmp_data_dir(tmp_path, monkeypatch):
    """Roda o teste dentro de um diretório temporário — usado pelos
    módulos que ainda são baseados em arquivo (scraper, anomaly model)."""
    monkeypatch.chdir(tmp_path)
    os.makedirs("data", exist_ok=True)
    return tmp_path


def make_reading(asset_tag="MTR-001", temperature_c=60.0, vibration_mm_s=2.0,
                  current_load_pct=80.0, rpm_deviation_pct=1.0, power_factor=0.9,
                  health_score=95.0, raw_reading_id=1) -> NormalizedReading:
    now = datetime.utcnow()
    return NormalizedReading(
        asset_tag=asset_tag,
        raw_reading_id=raw_reading_id,
        collected_at=now,
        processed_at=now,
        temperature_c=temperature_c,
        vibration_mm_s=vibration_mm_s,
        current_a=30.0,
        voltage_v=380.0,
        rpm=1780,
        power_factor=power_factor,
        operating_hours=1000.0,
        active_power_kw=15.0,
        temp_deviation_pct=(temperature_c - 40.0) / 40.0 * 100,
        current_load_pct=current_load_pct,
        rpm_deviation_pct=rpm_deviation_pct,
        health_score=health_score,
    )


# ─────────────────────────────────────────────
#  TESTE INTEGRADO — pipeline completo (CS02 + CS03), com banco real
# ─────────────────────────────────────────────
def test_pipeline_completo_collect_transform_validate_load_ml_rules(db_session):
    """Smoke test de ponta a ponta: roda o pipeline real (collect → transform
    → validate → load em SQLite) e o trecho da CS03 (deteccao de anomalia +
    motor de regras), verificando o que fica gravado no banco."""
    logger.info("=" * 60)
    logger.info("  TEST: Pipeline completo (CS02 + CS03), com SQLAlchemy")
    logger.info("=" * 60)

    loader = DataLoader(session=db_session)

    # ── 1. COLLECT ──────────────────────────────────────────
    logger.info("[1/6] COLLECT")
    collector = DataCollector()
    raw_readings = collector.iot.collect()
    assert len(raw_readings) == len(MOTOR_CATALOG), f"Esperado {len(MOTOR_CATALOG)} leituras"

    # ── 2. TRANSFORM ─────────────────────────────────────────
    logger.info("[2/6] TRANSFORM")
    transformer = DataTransformer()
    normalized = transformer.transform_batch(raw_readings)
    assert len(normalized) == len(raw_readings), "Transformação perdeu leituras"
    for n in normalized:
        assert -10 <= n.temperature_c <= 200, f"Temperatura inválida: {n.temperature_c}"
        assert 0 <= n.vibration_mm_s <= 50, f"Vibração inválida: {n.vibration_mm_s}"
        assert 0 <= n.health_score <= 100, f"Health Score inválido: {n.health_score}"
        assert n.active_power_kw > 0, "Potência ativa deve ser positiva"

    # ── 3. VALIDATE ──────────────────────────────────────────
    logger.info("[3/6] VALIDATE")
    validator = DataValidator()
    valid, invalid = validator.validate_batch(normalized)
    base_readings = valid if valid else normalized

    # ── 4. LOAD (Postgres/SQLAlchemy — SQLite in-memory no teste) ──
    logger.info("[4/6] LOAD")
    run_id = str(uuid.uuid4())
    raw_ids = loader.insert_raw_readings(raw_readings)
    assert len(raw_ids) == len(raw_readings), "Inserção de leituras brutas falhou"
    assert db_session.query(SensorReading).count() == len(raw_readings)
    assert db_session.query(Asset).count() == len(MOTOR_CATALOG)

    for n, rid in zip(normalized, raw_ids):
        n.raw_reading_id = rid

    loaded_count = loader.insert_processed_readings(normalized)
    assert loaded_count == len(normalized)
    assert db_session.query(ProcessedReading).count() == len(normalized)

    loader.generate_snapshot(base_readings)
    assert db_session.query(AssetSnapshot).count() == len(base_readings)

    # ── 5. ANOMALY DETECTION (CS03) ────────────────────────────
    logger.info("[5/6] ML — Anomaly detection")
    detector = AnomalyDetector()
    signals = detector.predict_batch(base_readings)
    assert len(signals) == len(base_readings)
    assert all(isinstance(s, AnomalySignal) for s in signals)
    assert all(s.source in ("isolation_forest", "rule_fallback") for s in signals)

    # ── 6. RULES ENGINE (CS03) — eventos + status ───────────────
    logger.info("[6/6] RULES — eventos e status do ativo")
    rules_engine = RulesEngine({
        "temperature_tolerance_c": {"warning_c": 90.0, "critical_c": 105.0},
        "troubleshooting_guide": [],
    })
    events = rules_engine.process_batch(signals)
    assert len(events) == len(signals)

    loader.log_events(events)
    assert db_session.query(AssetEvent).count() == len(events)

    status_updates = [
        {"asset_tag": e.asset_tag, "status": rules_engine.status_for(e)}
        for e in events
    ]
    loader.update_asset_status(status_updates)

    updated_assets = db_session.query(Asset).all()
    assert len(updated_assets) == len(set(e.asset_tag for e in events))
    for asset in updated_assets:
        assert asset.status is not None

    loader.close()
    logger.info("=" * 60)
    logger.info("  ✓ PIPELINE COMPLETO (CS02 + CS03) — TODOS OS TESTES PASSARAM!")
    logger.info("=" * 60)


# ─────────────────────────────────────────────
#  AnomalyDetector — fallback baseado em regra
# ─────────────────────────────────────────────
class TestAnomalyDetectorFallback:
    def test_sem_modelo_treinado_usa_fallback_de_regra(self, tmp_data_dir):
        detector = AnomalyDetector()
        assert detector.model is None  # nenhum data/models/anomaly_model.joblib ainda

        leitura_normal = make_reading(health_score=95.0)
        signal = detector.predict(leitura_normal)
        assert signal.source == "rule_fallback"
        assert signal.is_anomaly is False

    def test_health_score_baixo_marca_anomalia_no_fallback(self, tmp_data_dir):
        detector = AnomalyDetector()
        leitura_ruim = make_reading(health_score=30.0, temperature_c=95.0)
        signal = detector.predict(leitura_ruim)
        assert signal.is_anomaly is True
        assert signal.anomaly_score > 0

    def test_retrain_sem_historico_suficiente_retorna_false(self, tmp_data_dir):
        detector = AnomalyDetector()
        assert detector.retrain() is False  # sem processed_readings.csv / poucas amostras

    def test_metrica_dominante_aponta_temperatura_quando_e_o_pior_desvio(self, tmp_data_dir):
        detector = AnomalyDetector()
        leitura = make_reading(temperature_c=120.0, vibration_mm_s=1.0, current_load_pct=80.0)
        signal = detector.predict(leitura)
        assert signal.metric == "temperature"


# ─────────────────────────────────────────────
#  RulesEngine — severidade e ação sugerida
# ─────────────────────────────────────────────
class TestRulesEngine:
    @pytest.fixture
    def technical_context(self):
        return {
            "temperature_tolerance_c": {"warning_c": 90.0, "critical_c": 105.0},
            "troubleshooting_guide": [
                {"metric": "temperature", "likely_cause": "Sobrecarga", "action": "Reduzir carga"},
                {"metric": "vibration", "likely_cause": "Desalinhamento", "action": "Inspecionar acoplamento"},
            ],
        }

    def test_sem_anomalia_e_severidade_info_e_status_operational(self, technical_context):
        engine = RulesEngine(technical_context)
        signal = AnomalySignal(asset_tag="MTR-001", metric="temperature", value=60.0,
                                is_anomaly=False, anomaly_score=0.1)
        event = engine.process(signal)
        assert event.severity == Severity.INFO.value
        assert event.event_type == "NORMAL_READING"   # leitura normal não é "mudança de status"
        assert engine.status_for(event) == AssetStatus.OPERATIONAL.value
        assert event.suggested_action is None

    def test_temperatura_acima_do_critico_scraped_vira_critico(self, technical_context):
        engine = RulesEngine(technical_context)
        signal = AnomalySignal(asset_tag="MTR-001", metric="temperature", value=110.0,
                                is_anomaly=True, anomaly_score=0.9)
        event = engine.process(signal)
        assert event.severity == Severity.CRITICO.value
        assert engine.status_for(event) == AssetStatus.CRITICAL.value
        assert "Reduzir carga" in event.suggested_action

    def test_temperatura_entre_warning_e_critical_vira_alerta(self, technical_context):
        engine = RulesEngine(technical_context)
        signal = AnomalySignal(asset_tag="MTR-001", metric="temperature", value=95.0,
                                is_anomaly=True, anomaly_score=0.6)
        event = engine.process(signal)
        assert event.severity == Severity.ALERTA.value

    def test_vibracao_acima_do_limite_iso_vira_critico(self, technical_context):
        engine = RulesEngine(technical_context)
        signal = AnomalySignal(asset_tag="MTR-001", metric="vibration", value=9.0,
                                is_anomaly=True, anomaly_score=0.3)
        event = engine.process(signal)
        assert event.severity == Severity.CRITICO.value
        assert "Inspecionar acoplamento" in event.suggested_action

    def test_corrente_acima_do_limite_de_carga_vira_alerta(self, technical_context):
        engine = RulesEngine(technical_context)
        signal = AnomalySignal(asset_tag="MTR-001", metric="current_load", value=105.0,
                                is_anomaly=True, anomaly_score=0.2)
        event = engine.process(signal)
        assert event.severity == Severity.ALERTA.value

    def test_rpm_desvio_acima_de_10_por_cento_vira_critico(self, technical_context):
        engine = RulesEngine(technical_context)
        signal = AnomalySignal(asset_tag="MTR-001", metric="rpm", value=12.0,
                                is_anomaly=True, anomaly_score=0.2)
        event = engine.process(signal)
        assert event.severity == Severity.CRITICO.value

    def test_anomalia_sem_metrica_cruzando_limiar_usa_anomaly_score(self, technical_context):
        # metrica "rpm" mas desvio pequeno (não cruza os 5%/10%) — a
        # severidade cai no fallback baseado no anomaly_score do modelo.
        engine = RulesEngine(technical_context)
        signal = AnomalySignal(asset_tag="MTR-001", metric="rpm", value=2.0,
                                is_anomaly=True, anomaly_score=0.35)
        event = engine.process(signal)
        assert event.severity == Severity.CRITICO.value

    def test_metrica_sem_entrada_no_guia_usa_acao_generica(self, technical_context):
        engine = RulesEngine(technical_context)
        signal = AnomalySignal(asset_tag="MTR-001", metric="power_factor", value=0.5,
                                is_anomaly=True, anomaly_score=0.6)
        event = engine.process(signal)
        assert event.suggested_action == "Inspecionar ativo e abrir ordem de manutencao preventiva"

    def test_process_batch_processa_todos_os_sinais(self, technical_context):
        engine = RulesEngine(technical_context)
        signals = [
            AnomalySignal(asset_tag="MTR-001", metric="temperature", value=60.0, is_anomaly=False, anomaly_score=0.1),
            AnomalySignal(asset_tag="MTR-002", metric="temperature", value=110.0, is_anomaly=True, anomaly_score=0.9),
        ]
        events = engine.process_batch(signals)
        assert len(events) == 2
        assert events[1].severity == Severity.CRITICO.value


# ─────────────────────────────────────────────
#  DataLoader — persistência de eventos e status (CS03, via SQLAlchemy)
# ─────────────────────────────────────────────
class TestDataLoaderCS03:
    def test_log_events_grava_no_banco(self, db_session):
        loader = DataLoader(session=db_session)
        engine = RulesEngine({"temperature_tolerance_c": {}, "troubleshooting_guide": []})
        signal = AnomalySignal(asset_tag="MTR-001", metric="temperature", value=110.0,
                                is_anomaly=True, anomaly_score=0.9)
        event = engine.process(signal)

        count = loader.log_events([event])
        assert count == 1
        assert db_session.query(AssetEvent).count() == 1

        row = db_session.query(AssetEvent).first()
        assert row.asset.asset_tag == "MTR-001"
        assert row.severity.value == "CRITICO"

    def test_update_asset_status_faz_upsert_por_asset_tag(self, db_session):
        loader = DataLoader(session=db_session)

        loader.update_asset_status([{"asset_tag": "MTR-001", "status": "WARNING"}])
        loader.update_asset_status([{"asset_tag": "MTR-002", "status": "OPERATIONAL"}])
        # atualiza o MTR-001 de novo — deve substituir, não duplicar o Asset
        loader.update_asset_status([{"asset_tag": "MTR-001", "status": "CRITICAL"}])

        assets = {a.asset_tag: a for a in db_session.query(Asset).all()}
        assert len(assets) == 2  # sem duplicar MTR-001
        assert assets["MTR-001"].status.value == "CRITICAL"
        assert assets["MTR-002"].status.value == "OPERATIONAL"

    def test_log_events_com_lista_vazia_nao_grava_nada(self, db_session):
        loader = DataLoader(session=db_session)
        count = loader.log_events([])
        assert count == 0
        assert db_session.query(AssetEvent).count() == 0

    def test_insert_processed_readings_cria_asset_automaticamente(self, db_session):
        loader = DataLoader(session=db_session)
        reading = make_reading(asset_tag="MTR-001", raw_reading_id=1)
        loaded = loader.insert_processed_readings([reading])
        assert loaded == 1
        asset = db_session.query(Asset).filter_by(asset_tag="MTR-001").first()
        assert asset is not None
        nominal = {c["asset_tag"]: c for c in MOTOR_CATALOG}["MTR-001"]
        assert asset.rated_current_a == nominal["rated_current_a"]  # veio do MOTOR_CATALOG


# ─────────────────────────────────────────────
#  Scraper — fallback nunca deixa o contexto técnico vazio
# ─────────────────────────────────────────────
class TestScraperFallback:
    def test_apply_fallback_preenche_todos_os_campos(self):
        scraper = WegCatalogScraper()
        ctx = MotorTechnicalContext(collected_at="2026-01-01T00:00:00")
        scraper._apply_fallback(ctx)

        assert ctx.temperature_tolerance_c["warning_c"] == 90.0
        assert ctx.temperature_tolerance_c["critical_c"] == 105.0
        assert len(ctx.efficiency_curve) == 4
        assert len(ctx.troubleshooting_guide) == 5
        assert {"temperature", "vibration", "current_load", "rpm", "power_factor"} == {
            e["metric"] for e in ctx.troubleshooting_guide
        }



class TestScraperProveniencia:
    """O scraper nunca pode afirmar que um dado veio da pagina quando veio da referencia."""

    PAGINA_COMPLETA = """
        Motor trifásico W22 — Dados técnicos
        Classe de isolamento: F
        Rendimento (%)  25% de carga 88,5   50% de carga 92,1   75% de carga 93,4   100% de carga 93,0
    """

    def test_parse_da_classe_de_isolamento(self):
        assert parse_insulation_class("Classe de isolamento: F (155 °C)") == "F"
        assert parse_insulation_class("CLASSE TÉRMICA\nB") == "B"
        assert parse_insulation_class("Classe de isolamento a seco") is None   # 'a' minúsculo é artigo, não classe
        assert parse_insulation_class("nada relevante aqui") is None

    def test_limites_derivados_da_classe(self):
        assert limits_for_class("F") == {"warning_c": 90.0, "critical_c": 105.0, "insulation_class": "F"}
        assert limits_for_class("B")["critical_c"] == 80.0
        assert limits_for_class("H")["warning_c"] == 110.0

    def test_parse_da_curva_de_rendimento(self):
        curva = parse_efficiency_curve(self.PAGINA_COMPLETA)
        assert [p["load_pct"] for p in curva] == [25, 50, 75, 100]
        assert curva[1]["efficiency_pct"] == 92.1
        assert parse_efficiency_curve("100% de carga 93,0 e mais nada") is None   # incompleta

    def test_pagina_completa_marca_success_e_origem_pagina(self):
        ctx = WegCatalogScraper().build_context(self.PAGINA_COMPLETA, "W22")
        assert ctx.scrape_status == "success" and ctx.page_title == "W22"
        assert ctx.field_sources["temperature_tolerance_c"] == "pagina"
        assert ctx.field_sources["efficiency_curve"] == "pagina"
        assert ctx.field_sources["troubleshooting_guide"] == "base_interna"   # nunca vem da página

    def test_pagina_parcial_marca_partial(self):
        ctx = WegCatalogScraper().build_context("Classe de isolamento: B", "W22")
        assert ctx.scrape_status == "partial"
        assert ctx.temperature_tolerance_c["critical_c"] == 80.0               # veio da página
        assert ctx.field_sources["efficiency_curve"] == "referencia_IE3"       # completado

    def test_pagina_sem_dados_reconhecidos_nao_diz_success(self):
        ctx = WegCatalogScraper().build_context("Catálogo de motores — selecione a linha", "Catálogo")
        assert ctx.scrape_status == "reference_only"
        assert ctx.field_sources["temperature_tolerance_c"] == "referencia_normativa_IEC_60034-1"
        assert ctx.temperature_tolerance_c["insulation_class"] == "F"

    def test_falha_de_acesso_usa_referencias_e_registra_o_erro(self):
        ctx = WegCatalogScraper()._failed("timeout_fallback", TimeoutError("lento"), "Timeout")
        assert ctx.scrape_status == "timeout_fallback" and "lento" in ctx.error_detail
        assert ctx.field_sources["efficiency_curve"] == "referencia_IE3"

    def test_evidencia_csv_e_json_trazem_a_origem(self, tmp_data_dir):
        import json
        ctx = WegCatalogScraper().build_context("Catálogo", "x")
        json_path, csv_path = save_evidence(ctx)
        salvo = json.loads(open(json_path, encoding="utf-8").read())
        assert salvo["field_sources"]["temperature_tolerance_c"] == "referencia_normativa_IEC_60034-1"
        assert "reference_only" in open(csv_path, encoding="utf-8").read()

    def test_base_de_conhecimento_nao_atribui_ao_catalogo_dado_de_referencia(self):
        so_referencia = WegCatalogScraper().build_context("Catálogo", "x").to_dict()
        da_pagina = WegCatalogScraper().build_context(self.PAGINA_COMPLETA, "x").to_dict()
        rec_ref = KnowledgeBase(so_referencia).recommend("temperature", "CRITICO")
        rec_pag = KnowledgeBase(da_pagina).recommend("temperature", "CRITICO")
        assert "IEC 60034-1" in rec_ref.source and "catálogo WEG" not in rec_ref.source
        assert "catálogo WEG W22" in rec_pag.source
        doc_ref = next(d for d in KnowledgeBase(so_referencia).as_documents() if d["id"] == "kb-weg-w22-temperature-limits")
        assert "referência normativa" in doc_ref["text"]


# ═════════════════════════════════════════════════════════════════════
#  CS04 — helpers
# ═════════════════════════════════════════════════════════════════════
TECH_CONTEXT = {
    "temperature_tolerance_c": {"warning_c": 90.0, "critical_c": 105.0, "insulation_class": "F"},
    "efficiency_curve": [{"load_pct": 100, "efficiency_pct": 93.0}],
    "troubleshooting_guide": [
        {"metric": "temperature", "likely_cause": "Sobrecarga ou ventilacao obstruida", "action": "Reduzir carga e verificar ventilacao"},
        {"metric": "vibration", "likely_cause": "Desalinhamento", "action": "Inspecionar acoplamento e base"},
    ],
}


def rule_event(asset_tag="MTR-001", severity="CRITICO", metric="temperature", value=118.0):
    """Evento no formato do RulesEngine (dataclass), como o IncidentManager recebe."""
    return RuleEvent(
        asset_tag=asset_tag,
        event_type="ANOMALY_DETECTED" if severity != "INFO" else "NORMAL_READING",
        severity=severity, metric=metric, metric_value=value, threshold_used=None,
        anomaly_score=0.4, suggested_action=None, created_at=datetime.utcnow().isoformat(),
    )


@pytest.fixture
def manager(db_session):
    DataLoader(session=db_session)._get_or_create_asset("MTR-001")
    db_session.commit()
    return IncidentManager(db_session, KnowledgeBase(TECH_CONTEXT),
                           normal_cycles_to_resolve=3, escalate_after_occurrences=3)


def historico(db_session, incident_id):
    rows = (db_session.query(IncidentHistory).filter_by(incident_id=incident_id)
            .order_by(IncidentHistory.id).all())
    return [h.action for h in rows]


def processar_leitura(loader, transformer, nominal, temp=62.0, vib=2.0, carga=0.80, pf=0.90):
    from scripts.seed_65_readings import SyntheticRawReading
    raw = SyntheticRawReading(
        asset_tag=nominal["asset_tag"], collected_at=datetime.utcnow().isoformat(),
        raw_temperature=temp, raw_vibration=vib, raw_current=nominal["rated_current_a"] * carga,
        raw_voltage=nominal["rated_voltage_v"], raw_rpm=nominal["rated_rpm"],
        raw_power_factor=pf, raw_operating_hours=1000.0,
    )
    raw_ids = loader.insert_raw_readings([raw])
    normalizada = transformer.transform(raw, raw_ids[0])
    loader.insert_processed_readings([normalizada])
    return normalizada


# ═════════════════════════════════════════════════════════════════════
#  CS04 — KnowledgeBase (suporte à tomada de decisão)
# ═════════════════════════════════════════════════════════════════════
class TestKnowledgeBase:
    def test_critico_gera_procedimento_corretivo_p1(self):
        rec = KnowledgeBase(TECH_CONTEXT).recommend("temperature", "CRITICO", 118.0)
        assert rec.procedure_type == "CORRETIVO"
        assert rec.priority == "P1" and rec.sla_hours == 4
        assert rec.team == "Manutenção Elétrica"
        assert len(rec.steps) >= 3
        # cruza com o contexto técnico scraped (limites da classe de isolamento + guia)
        assert "classe de isolamento F" in rec.reference and "105.0" in rec.reference
        assert "Reduzir carga" in rec.reference
        assert "Passos:" in rec.to_text()

    def test_alerta_gera_procedimento_preventivo_p2(self):
        rec = KnowledgeBase(TECH_CONTEXT).recommend("vibration", "ALERTA", 5.0)
        assert rec.procedure_type == "PREVENTIVO"
        assert rec.priority == "P2" and rec.sla_hours == 48
        assert rec.team == "Manutenção Mecânica"

    def test_metrica_desconhecida_nao_quebra(self):
        rec = KnowledgeBase({}).recommend("metrica_inexistente", "CRITICO")
        assert rec.steps and rec.team == "Manutenção Geral"

    def test_documentos_para_rag_cobrem_todas_as_metricas(self):
        docs = KnowledgeBase(TECH_CONTEXT).as_documents()
        ids = {d["id"] for d in docs}
        for metric in ("temperature", "vibration", "current_load", "rpm", "power_factor"):
            assert f"kb-{metric}-corretivo" in ids and f"kb-{metric}-preventivo" in ids
        assert "kb-weg-w22-temperature-limits" in ids
        assert "kb-troubleshooting-temperature" in ids


# ═════════════════════════════════════════════════════════════════════
#  CS04 — IncidentManager (ciclo de vida + rastreabilidade)
# ═════════════════════════════════════════════════════════════════════
class TestIncidentManager:
    def test_alerta_critico_abre_ocorrencia_ja_encaminhada(self, manager, db_session):
        resumo = manager.process_events([rule_event(severity="CRITICO")])
        assert resumo.opened == 1 and resumo.escalated == 1 and not resumo.errors
        inc = db_session.query(Incident).one()
        assert inc.status == IncidentStatus.ESCALATED
        assert inc.procedure_type == "CORRETIVO" and inc.priority == "P1"
        assert "Passos:" in inc.recommendation                 # recomendação registrada
        assert historico(db_session, inc.id) == ["OPENED", "ESCALATED"]

    def test_alerta_abre_ocorrencia_preventiva_open(self, manager, db_session):
        manager.process_events([rule_event(severity="ALERTA", value=95.0)])
        inc = db_session.query(Incident).one()
        assert inc.status == IncidentStatus.OPEN
        assert inc.procedure_type == "PREVENTIVO" and inc.priority == "P2"
        assert historico(db_session, inc.id) == ["OPENED"]

    def test_mesma_metrica_nao_duplica_ocorrencia(self, manager, db_session):
        manager.process_events([rule_event(severity="ALERTA", value=95.0)])
        manager.process_events([rule_event(severity="ALERTA", value=96.0)])
        assert db_session.query(Incident).count() == 1
        assert db_session.query(Incident).one().occurrences_count == 2

    def test_reincidencia_encaminha_a_manutencao(self, manager, db_session):
        for valor in (95.0, 96.0, 97.0):
            manager.process_events([rule_event(severity="ALERTA", value=valor)])
        inc = db_session.query(Incident).one()
        assert inc.status == IncidentStatus.ESCALATED
        assert historico(db_session, inc.id) == ["OPENED", "ESCALATED"]

    def test_piora_de_severidade_atualiza_recomendacao_e_encaminha(self, manager, db_session):
        manager.process_events([rule_event(severity="ALERTA", value=95.0)])
        manager.process_events([rule_event(severity="CRITICO", value=118.0)])
        inc = db_session.query(Incident).one()
        assert inc.severity.value == "CRITICO" and inc.procedure_type == "CORRETIVO"
        assert inc.status == IncidentStatus.ESCALATED
        assert historico(db_session, inc.id) == ["OPENED", "SEVERITY_UPGRADED", "ESCALATED"]

    def test_normalizacao_sustentada_encerra_ocorrencia_aberta(self, manager, db_session):
        manager.process_events([rule_event(severity="ALERTA", value=95.0)])
        manager.process_events([rule_event(severity="INFO", value=60.0)])
        manager.process_events([rule_event(severity="INFO", value=60.0)])
        assert db_session.query(Incident).one().status == IncidentStatus.OPEN   # ainda não (2 de 3)
        resumo = manager.process_events([rule_event(severity="INFO", value=60.0)])
        inc = db_session.query(Incident).one()
        assert resumo.resolved == 1
        assert inc.status == IncidentStatus.RESOLVED and inc.resolution_type == "AUTO_NORMALIZED"
        assert inc.closed_at is not None
        assert historico(db_session, inc.id) == ["OPENED", "RESOLVED"]

    def test_ocorrencia_encaminhada_normalizada_registra_tipo_proprio(self, manager, db_session):
        manager.process_events([rule_event(severity="CRITICO")])
        for _ in range(3):
            manager.process_events([rule_event(severity="INFO", value=60.0)])
        inc = db_session.query(Incident).one()
        assert inc.resolution_type == "ESCALATED_THEN_NORMALIZED"
        assert "causa raiz" in inc.resolution_notes

    def test_nova_anomalia_zera_a_contagem_de_normalidade(self, manager, db_session):
        manager.process_events([rule_event(severity="ALERTA", value=95.0)])
        manager.process_events([rule_event(severity="INFO", value=60.0)])
        manager.process_events([rule_event(severity="INFO", value=60.0)])
        manager.process_events([rule_event(severity="ALERTA", value=95.0)])   # volta a falhar
        manager.process_events([rule_event(severity="INFO", value=60.0)])
        manager.process_events([rule_event(severity="INFO", value=60.0)])
        assert db_session.query(Incident).one().status == IncidentStatus.OPEN

    def test_resolucao_manual_registra_e_nao_repete(self, manager, db_session):
        manager.process_events([rule_event(severity="CRITICO")])
        inc_id = db_session.query(Incident).one().id
        assert manager.resolve_manually(inc_id, "Rolamento trocado", resolved_by="Manutenção") is True
        inc = db_session.query(Incident).one()
        assert inc.status == IncidentStatus.RESOLVED and inc.resolution_type == "MANUAL"
        assert "Rolamento trocado" in inc.resolution_notes
        assert historico(db_session, inc_id)[-1] == "RESOLVED"
        assert manager.resolve_manually(inc_id, "de novo") is False          # já encerrada
        assert manager.resolve_manually(9999) is False                        # não existe
        assert db_session.query(Asset).one().status == DbAssetStatus.OPERATIONAL

    def test_reconcilia_status_pelas_ocorrencias_e_registra_mudanca(self, manager, db_session):
        manager.process_events([rule_event(severity="CRITICO")])
        mudancas = manager.reconcile_status(["MTR-001"], {"MTR-001": DbAssetStatus.OPERATIONAL})
        assert mudancas == [{"asset_tag": "MTR-001", "from": "OPERATIONAL", "to": "CRITICAL"}]
        assert db_session.query(Asset).one().status == DbAssetStatus.CRITICAL
        ev = db_session.query(AssetEvent).filter_by(event_type="STATUS_CHANGE").one()
        assert ev.metric is None and "OPERATIONAL para CRITICAL" in ev.suggested_action
        # sem mudança real => sem novo evento
        assert manager.reconcile_status(["MTR-001"], {"MTR-001": DbAssetStatus.CRITICAL}) == []
        assert db_session.query(AssetEvent).filter_by(event_type="STATUS_CHANGE").count() == 1

    def test_status_manual_de_manutencao_nao_e_sobrescrito(self, manager, db_session):
        asset = db_session.query(Asset).one()
        asset.status = DbAssetStatus.MAINTENANCE
        db_session.commit()
        manager.process_events([rule_event(severity="CRITICO")])
        assert manager.reconcile_status(["MTR-001"]) == []
        assert db_session.query(Asset).one().status == DbAssetStatus.MAINTENANCE

    def test_falha_em_um_evento_nao_impede_os_demais(self, manager, db_session):
        resumo = manager.process_events([
            rule_event(asset_tag="ATIVO-INEXISTENTE", severity="CRITICO"),
            rule_event(asset_tag="MTR-001", severity="CRITICO"),
        ])
        assert len(resumo.errors) == 1 and "ATIVO-INEXISTENTE" in resumo.errors[0]
        assert resumo.opened == 1 and db_session.query(Incident).count() == 1


# ═════════════════════════════════════════════════════════════════════
#  CS04 — RagExporter (dados para o assistente)
# ═════════════════════════════════════════════════════════════════════
class TestRagExporter:
    def _preparar(self, manager, db_session):
        manager.process_events([rule_event(severity="CRITICO")])
        manager.reconcile_status(["MTR-001"], {"MTR-001": DbAssetStatus.OPERATIONAL})

    def test_exporta_jsonl_e_manifest(self, manager, db_session, tmp_path):
        import json
        self._preparar(manager, db_session)
        manifest = RagExporter(db_session, KnowledgeBase(TECH_CONTEXT), str(tmp_path)).export()

        jsonl = tmp_path / "operational_documents.jsonl"
        docs = [json.loads(l) for l in jsonl.read_text(encoding="utf-8").splitlines()]
        assert manifest["documents"] == len(docs) > 0
        assert not (tmp_path / "operational_documents.jsonl.tmp").exists()   # escrita atômica
        tipos = {d["type"] for d in docs}
        assert {"asset_status", "incident", "event", "knowledge_base"} <= tipos
        inc = next(d for d in docs if d["type"] == "incident")
        assert "Recomendação técnica" in inc["text"] and "ESCALATED" in inc["text"]
        assert inc["metadata"]["priority"] == "P1"
        assert all({"id", "type", "text", "metadata"} <= set(d) for d in docs)
        assert (tmp_path / "manifest.json").exists()

    def test_contexto_operacional_do_ativo(self, manager, db_session, tmp_path):
        self._preparar(manager, db_session)
        rag = RagExporter(db_session, KnowledgeBase(TECH_CONTEXT), str(tmp_path))
        ctx = rag.get_operational_context("MTR-001")
        assert ctx["found"] and ctx["status"] == "CRITICAL"
        assert ctx["open_incidents"][0]["priority"] == "P1"
        assert "Passos" in ctx["open_incidents"][0]["recommendation"]
        assert rag.get_operational_context("NAO-EXISTE") == {"asset_tag": "NAO-EXISTE", "found": False}


# ═════════════════════════════════════════════════════════════════════
#  CS04 — Resiliência
# ═════════════════════════════════════════════════════════════════════
class TestResiliencia:
    def test_retry_recupera_apos_falhas_temporarias(self):
        chamadas = {"n": 0}

        @retry(times=3, delay=0, backoff=1)
        def instavel():
            chamadas["n"] += 1
            if chamadas["n"] < 3:
                raise ConnectionError("banco fora do ar")
            return "ok"

        assert instavel() == "ok" and chamadas["n"] == 3

    def test_retry_relanca_quando_esgota_tentativas(self):
        @retry(times=2, delay=0, backoff=1)
        def sempre_falha():
            raise ConnectionError("indisponível")

        with pytest.raises(ConnectionError):
            sempre_falha()

    def test_contexto_ausente_e_considerado_velho(self, tmp_path):
        assert ContextRefresher(path=str(tmp_path / "x.json")).is_stale() is True

    def test_contexto_recente_nao_dispara_scraper(self, tmp_path):
        import json
        arq = tmp_path / "ctx.json"
        arq.write_text(json.dumps({"scrape_status": "success"}))
        chamadas = []
        ref = ContextRefresher(path=str(arq), scrape_fn=lambda: chamadas.append(1))
        assert ref.refresh_if_stale() is False and chamadas == []

    def test_coleta_em_fallback_e_refeita_mais_cedo(self, tmp_path):
        import json, os, time
        arq = tmp_path / "ctx.json"
        arq.write_text(json.dumps({"scrape_status": "error_fallback"}))
        duas_horas_atras = time.time() - 2 * 3600
        os.utime(arq, (duas_horas_atras, duas_horas_atras))
        ref = ContextRefresher(path=str(arq), max_age_hours=24, retry_after_fallback_hours=1)
        assert ref.is_stale() is True        # só 2h, mas era fallback => tenta de novo

    def test_pagina_parcial_so_e_refeita_apos_12_horas(self, tmp_path):
        import json, os, time
        arq = tmp_path / "ctx.json"
        arq.write_text(json.dumps({"scrape_status": "reference_only"}))
        def idade(horas):
            t = time.time() - horas * 3600
            os.utime(arq, (t, t))
        ref = ContextRefresher(path=str(arq), max_age_hours=24)
        idade(3);  assert ref.is_stale() is False    # não repete a coleta a cada hora
        idade(13); assert ref.is_stale() is True

    def test_scraper_indisponivel_nao_derruba(self, tmp_path):
        def quebra():
            raise RuntimeError("site fora do ar")
        ref = ContextRefresher(path=str(tmp_path / "ctx.json"), scrape_fn=quebra)
        assert ref.refresh_if_stale() is False   # não levanta exceção

    def test_scraper_ok_atualiza(self, tmp_path):
        chamadas = []
        ref = ContextRefresher(path=str(tmp_path / "ctx.json"), scrape_fn=lambda: chamadas.append(1))
        assert ref.refresh_if_stale() is True and chamadas == [1]


# ═════════════════════════════════════════════════════════════════════
#  CS04 — OperationalFlow (estágios 6-9) e isolamento de falhas
# ═════════════════════════════════════════════════════════════════════
class TestOperationalFlow:
    def _flow(self, tmp_path, **kw):
        return OperationalFlow(
            detector=kw.pop("detector", AnomalyDetector()),
            rules_engine=kw.pop("rules_engine", RulesEngine(TECH_CONTEXT)),
            knowledge_base=KnowledgeBase(TECH_CONTEXT), rag_dir=str(tmp_path / "rag"), **kw)

    def test_alerta_status_e_recomendacao_de_ponta_a_ponta(self, db_session, tmp_data_dir):
        loader, tr, nom = DataLoader(session=db_session), DataTransformer(), MOTOR_CATALOG[0]
        flow = self._flow(tmp_data_dir)

        r = flow.run(loader, [processar_leitura(loader, tr, nom, temp=118.0)], run_id="t1")
        assert r.anomalies == 1 and not r.errors
        assert r.events[0].severity == "CRITICO"                              # alerta detectado
        asset = db_session.query(Asset).filter_by(asset_tag=nom["asset_tag"]).one()
        assert asset.status == DbAssetStatus.CRITICAL                         # status atualizado
        inc = db_session.query(Incident).one()
        assert inc.status == IncidentStatus.ESCALATED and "Passos:" in inc.recommendation  # recomendação
        assert r.status_changes == [{"asset_tag": nom["asset_tag"], "from": "OPERATIONAL", "to": "CRITICAL"}]
        assert r.rag_manifest and r.rag_manifest["documents"] > 0             # dados p/ RAG
        assert db_session.query(AssetSnapshot).count() == 1

        for _ in range(3):                                                     # normaliza -> encerra
            flow.run(loader, [processar_leitura(loader, tr, nom)], run_id="t1")
        assert db_session.query(Incident).one().status == IncidentStatus.RESOLVED
        assert db_session.query(Asset).one().status == DbAssetStatus.OPERATIONAL

    def test_status_nao_oscila_enquanto_ocorrencia_esta_aberta(self, db_session, tmp_data_dir):
        loader, tr, nom = DataLoader(session=db_session), DataTransformer(), MOTOR_CATALOG[0]
        flow = self._flow(tmp_data_dir)
        flow.run(loader, [processar_leitura(loader, tr, nom, temp=118.0)], export_rag=False)
        flow.run(loader, [processar_leitura(loader, tr, nom)], export_rag=False)   # 1 leitura normal só
        assert db_session.query(Asset).one().status == DbAssetStatus.CRITICAL      # sincronizado com a ocorrência
        # e não gera evento STATUS_CHANGE a mais
        assert db_session.query(AssetEvent).filter_by(event_type="STATUS_CHANGE").count() == 1

    def test_logs_estruturados_por_estagio(self, db_session, tmp_data_dir):
        loader, tr, nom = DataLoader(session=db_session), DataTransformer(), MOTOR_CATALOG[0]
        self._flow(tmp_data_dir).run(loader, [processar_leitura(loader, tr, nom, temp=118.0)], run_id="run-x")
        logs = {l.stage: l for l in db_session.query(PipelineLog).filter_by(run_id="run-x")}
        assert set(logs) == {"anomaly_detection", "rules_engine", "incident_lifecycle", "snapshot_rag"}
        assert all(l.status == PipelineStatus.SUCCESS for l in logs.values())
        assert logs["incident_lifecycle"].extra_metadata["opened"] == 1

    def test_falha_no_detector_nao_derruba_o_fluxo(self, db_session, tmp_data_dir):
        class DetectorQuebrado:
            def predict_batch(self, readings):
                raise RuntimeError("modelo corrompido")

        loader, tr, nom = DataLoader(session=db_session), DataTransformer(), MOTOR_CATALOG[0]
        flow = self._flow(tmp_data_dir, detector=DetectorQuebrado())
        r = flow.run(loader, [processar_leitura(loader, tr, nom, temp=118.0)], run_id="run-f")
        assert any("anomaly_detection" in e for e in r.errors)
        assert db_session.query(AssetSnapshot).count() == 1                    # estágio 9 ainda roda
        falha = db_session.query(PipelineLog).filter_by(run_id="run-f", stage="anomaly_detection").one()
        assert falha.status == PipelineStatus.FAILED and "modelo corrompido" in falha.error_message

    def test_falha_nas_regras_pula_ocorrencias_mas_sessao_continua_utilizavel(self, db_session, tmp_data_dir):
        class RegrasQuebradas(RulesEngine):
            def process_batch(self, signals):
                raise RuntimeError("regra inválida")

        loader, tr, nom = DataLoader(session=db_session), DataTransformer(), MOTOR_CATALOG[0]
        flow = self._flow(tmp_data_dir, rules_engine=RegrasQuebradas(TECH_CONTEXT))
        r = flow.run(loader, [processar_leitura(loader, tr, nom, temp=118.0)], run_id="run-r")
        assert any("rules_engine" in e for e in r.errors)
        assert db_session.query(Incident).count() == 0
        assert db_session.query(AssetSnapshot).count() == 1
        assert db_session.query(Asset).count() == 1                            # sessão recuperada (rollback)

    def test_retreino_a_partir_do_banco_e_deteccao_hibrida(self, db_session, tmp_data_dir):
        loader, tr, nom = DataLoader(session=db_session), DataTransformer(), MOTOR_CATALOG[0]
        for i in range(40):
            processar_leitura(loader, tr, nom, temp=58.0 + (i % 8), vib=1.5 + (i % 5) * 0.2)
        detector = AnomalyDetector()
        assert detector.model is None
        assert detector.retrain(db_session) is True           # treinou com dados do BANCO (não do CSV)
        assert detector.model is not None

        critica = tr.transform(
            __import__("scripts.seed_65_readings", fromlist=["SyntheticRawReading"]).SyntheticRawReading(
                nom["asset_tag"], datetime.utcnow().isoformat(), 120.0, 2.0, nom["rated_current_a"] * 0.8,
                nom["rated_voltage_v"], nom["rated_rpm"], 0.9, 1000.0), 1)
        sinal = detector.predict(critica)
        assert sinal.is_anomaly and sinal.metric == "temperature"   # limiar físico é rede de segurança
        assert sinal.anomaly_score >= 0.3                           # ...e escala para CRITICO nas regras

    def test_retreino_sem_historico_suficiente_mantem_fallback(self, db_session, tmp_data_dir):
        assert AnomalyDetector().retrain(db_session) is False


# ═════════════════════════════════════════════════════════════════════
#  CS04 — Orquestrador (integração real dos estágios 1-9)
# ═════════════════════════════════════════════════════════════════════
class TestOrquestrador:
    @pytest.fixture
    def orquestrador(self, tmp_data_dir, monkeypatch):
        import src.loader.db_loader as db_loader_mod
        import src.pipeline.orchestrator as orch_mod

        engine = create_engine("sqlite:///" + str(tmp_data_dir / "teste.db"))
        Base.metadata.create_all(engine)
        monkeypatch.setattr(db_loader_mod, "_get_shared_engine", lambda: engine)
        monkeypatch.setattr(orch_mod.settings, "rag_export_dir", str(tmp_data_dir / "rag"))
        monkeypatch.setattr(orch_mod.settings, "db_connect_retries", 1)

        orq = orch_mod.PipelineOrchestrator()
        orq.context_refresher = ContextRefresher(path=str(tmp_data_dir / "ctx.json"), scrape_fn=lambda: None)
        leituras = DataCollector().iot
        orq.collector = type("ColetorFake", (), {"collect_all": lambda self: leituras.collect()})()
        return orq, engine

    def test_ciclo_completo_grava_tudo_no_banco(self, orquestrador):
        orq, engine = orquestrador
        orq.run_cycle()
        s = get_session_factory(engine)()
        assert s.query(Asset).count() == len(MOTOR_CATALOG)
        assert s.query(ProcessedReading).count() == len(MOTOR_CATALOG)
        assert s.query(AssetEvent).count() >= len(MOTOR_CATALOG)
        stages = {l.stage for l in s.query(PipelineLog)}
        assert {"collect", "load_raw", "transform", "validate", "load_processed",
                "anomaly_detection", "rules_engine", "incident_lifecycle", "snapshot_rag"} <= stages
        s.close()

    def test_banco_indisponivel_pula_o_ciclo_sem_derrubar_o_processo(self, orquestrador, monkeypatch):
        import src.loader.db_loader as db_loader_mod
        orq, _ = orquestrador

        def indisponivel():
            raise ConnectionError("banco fora do ar")

        monkeypatch.setattr(db_loader_mod, "_get_shared_engine", indisponivel)
        orq.run_cycle()          # não levanta exceção
        orq._safe_cycle()        # nem pelo wrapper do agendador

    def test_se_o_banco_volta_o_proximo_ciclo_se_recupera(self, orquestrador, monkeypatch):
        import src.loader.db_loader as db_loader_mod
        orq, engine = orquestrador
        monkeypatch.setattr(db_loader_mod, "_get_shared_engine",
                            lambda: (_ for _ in ()).throw(ConnectionError("fora")))
        orq.run_cycle()
        monkeypatch.setattr(db_loader_mod, "_get_shared_engine", lambda: engine)
        orq.run_cycle()
        s = get_session_factory(engine)()
        assert s.query(ProcessedReading).count() == len(MOTOR_CATALOG)
        s.close()


# ═════════════════════════════════════════════════════════════════════
#  CS04 — Evidência de execução ponta a ponta
# ═════════════════════════════════════════════════════════════════════
class TestEvidenciaE2E:
    def test_cenarios_comprovam_a_cadeia_alerta_status_recomendacao_encerramento(self, db_session, tmp_path):
        import json
        from scripts.run_e2e_demo import run_scenario

        ev = run_scenario(session=db_session, evidence_dir=str(tmp_path / "evid"),
                          rag_dir=str(tmp_path / "rag"), technical_context=TECH_CONTEXT)
        reprovadas = [nome for nome, ok in ev["checagens"].items() if not ok]
        assert ev["todas_aprovadas"], f"checagens reprovadas: {reprovadas}"

        pasta = tmp_path / "evid"
        assert (pasta / "evidencia_e2e.json").exists()
        assert (pasta / "evidencia_e2e.md").exists()
        assert (pasta / "rag_operational_documents.jsonl").exists()
        salvo = json.loads((pasta / "evidencia_e2e.json").read_text(encoding="utf-8"))
        assert len(salvo["ocorrencias"]) == 3
        assert {o["tipo_resolucao"] for o in salvo["ocorrencias"]} == {
            "ESCALATED_THEN_NORMALIZED", "AUTO_NORMALIZED", "MANUAL"}


if __name__ == "__main__":
    import pytest as _pytest
    raise SystemExit(_pytest.main([__file__, "-v"]))
