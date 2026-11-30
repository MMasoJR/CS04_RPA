"""
scripts/run_e2e_demo.py

CS04 - Evidência de Execução de Ponta a Ponta
-----------------------------------------------
Roda cenários controlados pelo fluxo REAL do projeto (transformação →
carga → detecção de anomalia → regras → ocorrência com recomendação técnica
→ status → snapshot → dados para RAG) e comprova a cadeia exigida pela
sprint:

    alerta detectado  →  status atualizado  →  recomendação técnica registrada
                      →  ocorrência encerrada/encaminhada (com rastreabilidade)

Cenários:
  A) MTR (1º ativo) — temperatura CRÍTICA: ocorrência nasce encaminhada à
     manutenção (P1, corretiva); o motor normaliza e a ocorrência é
     encerrada automaticamente (ESCALATED_THEN_NORMALIZED).
  B) MTR (2º ativo) — temperatura em ALERTA: ocorrência preventiva (P2)
     fica OPEN; normaliza e é encerrada automaticamente (AUTO_NORMALIZED).
  C) MTR (3º ativo) — vibração CRÍTICA: ocorrência encaminhada; a equipe de
     manutenção registra a resolução (MANUAL).

Saída (pasta evidencias/, versionada no Git):
  - evidencia_e2e.json           : evidência completa (passo a passo, ocorrências, histórico, checagens)
  - evidencia_e2e.md             : relatório legível
  - rag_operational_documents.jsonl : cópia dos dados enviados ao assistente/RAG

Uso:
    python -m scripts.run_e2e_demo
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from datetime import datetime

from src.automations.incident_manager import IncidentManager
from src.automations.knowledge_base import KnowledgeBase
from src.automations.rag_exporter import RagExporter
from src.automations.rules_engine import RulesEngine, load_technical_context
from src.collector.sensor_simulator import MOTOR_CATALOG
from src.intelligence.anomaly_model import AnomalyDetector
from src.loader.db_loader import DataLoader
from src.models.database import Asset, Incident, PipelineLog
from src.pipeline.operational_flow import OperationalFlow
from src.transformer.normalizer import DataTransformer
from src.utils.logger import get_logger
from scripts.seed_65_readings import SyntheticRawReading

logger = get_logger("e2e_demo")

NORMAL_CYCLES = 3  # leituras normais seguidas para encerrar automaticamente


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


def run_scenario(session=None, evidence_dir: str = "evidencias", rag_dir: str = os.path.join("data", "rag"),
                 technical_context: dict | None = None) -> dict:
    """Executa os cenários e devolve a evidência (dict). Aceita uma sessão
    pronta (testes com SQLite); sem sessão, usa o banco configurado no .env."""
    technical_context = technical_context if technical_context is not None else load_technical_context()
    loader = DataLoader(session=session) if session is not None else DataLoader()
    run_id = str(uuid.uuid4())

    kb = KnowledgeBase(technical_context)
    flow = OperationalFlow(
        detector=AnomalyDetector(), rules_engine=RulesEngine(technical_context), knowledge_base=kb,
        rag_dir=rag_dir, normal_cycles_to_resolve=NORMAL_CYCLES, retrain_every_cycles=0,
    )
    transformer = DataTransformer()
    manager = IncidentManager(loader.session, kb, normal_cycles_to_resolve=NORMAL_CYCLES)

    catalogo = list(MOTOR_CATALOG)
    ativos = [catalogo[i % len(catalogo)] for i in range(3)]
    steps: list[dict] = []

    def leitura(nominal, temp=62.0, vib=2.0, carga=0.80, pf=0.90):
        return SyntheticRawReading(
            asset_tag=nominal["asset_tag"], collected_at=datetime.utcnow().isoformat(),
            raw_temperature=temp, raw_vibration=vib, raw_current=nominal["rated_current_a"] * carga,
            raw_voltage=nominal["rated_voltage_v"], raw_rpm=nominal["rated_rpm"],
            raw_power_factor=pf, raw_operating_hours=1000.0,
        )

    def executar(cenario, descricao, nominal, **kw):
        raw = leitura(nominal, **kw)
        raw_ids = loader.insert_raw_readings([raw])
        normalizada = transformer.transform(raw, raw_ids[0])
        loader.insert_processed_readings([normalizada])
        resultado = flow.run(loader, [normalizada], run_id=run_id, export_rag=False)
        tag = nominal["asset_tag"]
        asset = loader.session.query(Asset).filter_by(asset_tag=tag).first()
        loader.session.refresh(asset)
        evento = resultado.events[0] if resultado.events else None
        inc = (loader.session.query(Incident).filter_by(asset_id=asset.id)
               .order_by(Incident.id.desc()).first())
        steps.append({
            "cenario": cenario, "descricao": descricao, "asset_tag": tag,
            "leitura": {"temperatura_c": raw.raw_temperature, "vibracao_mm_s": raw.raw_vibration,
                        "carga_corrente_pct": round(carga_pct(nominal, raw), 1),
                        "health_score": normalizada.health_score},
            "anomalia_detectada": bool(resultado.anomalies),
            "evento": None if evento is None else {
                "severidade": evento.severity, "metrica": evento.metric, "valor": evento.metric_value,
                "limiar": evento.threshold_used, "acao_sugerida": evento.suggested_action},
            "status_ativo": asset.status.value,
            "mudancas_de_status": resultado.status_changes,
            "ocorrencia": None if inc is None else {
                "id": inc.id, "status": inc.status.value, "severidade": inc.severity.value,
                "ocorrencias": inc.occurrences_count},
            "falhas": resultado.errors,
        })
        logger.info(f"[{cenario}] {descricao} → evento={evento.severity if evento else '-'} "
                    f"status={asset.status.value} ocorrência={'#%d %s' % (inc.id, inc.status.value) if inc else '-'}")
        return inc

    def carga_pct(nominal, raw):
        return raw.raw_current / nominal["rated_current_a"] * 100

    # ── Cenário A: temperatura crítica -> encaminhada -> normaliza -> encerra ──
    a = ativos[0]
    executar("A", "Leitura normal (baseline)", a)
    executar("A", "Leitura normal (baseline)", a)
    inc_a = executar("A", "Temperatura crítica (118 °C)", a, temp=118.0)
    executar("A", "Temperatura crítica persiste (119 °C)", a, temp=119.0)
    for n in range(NORMAL_CYCLES):
        executar("A", f"Motor normalizado ({n + 1}/{NORMAL_CYCLES})", a)

    # ── Cenário B: alerta de temperatura -> aberta -> normaliza -> encerra ─────
    b = ativos[1]
    executar("B", "Leitura normal (baseline)", b)
    inc_b = executar("B", "Temperatura em alerta (95 °C)", b, temp=95.0)
    executar("B", "Temperatura em alerta persiste (96 °C)", b, temp=96.0)
    for n in range(NORMAL_CYCLES):
        executar("B", f"Motor normalizado ({n + 1}/{NORMAL_CYCLES})", b)

    # ── Cenário C: vibração crítica -> encaminhada -> resolução manual ─────────
    c = ativos[2]
    executar("C", "Leitura normal (baseline)", c)
    inc_c = executar("C", "Vibração crítica (9,5 mm/s)", c, vib=9.5)
    resolvida = manager.resolve_manually(
        inc_c.id, notes="Rolamento do lado acoplado substituído e alinhamento refeito; vibração normalizada.",
        resolved_by="Manutenção Mecânica")
    steps.append({
        "cenario": "C", "descricao": "Equipe de manutenção registra a resolução", "asset_tag": c["asset_tag"],
        "resolucao_manual_registrada": resolvida,
        "status_ativo": loader.session.query(Asset).filter_by(asset_tag=c["asset_tag"]).first().status.value,
    })

    # ── Dados para o assistente/RAG ──────────────────────────────────────────
    rag = RagExporter(loader.session, kb, rag_dir)
    manifest = rag.export()
    contexto_assistente = rag.get_operational_context(a["asset_tag"])

    # ── Estado final no banco (ocorrências + histórico + logs) ────────────────
    ocorrencias = []
    for inc in loader.session.query(Incident).order_by(Incident.id).all():
        asset = loader.session.get(Asset, inc.asset_id)
        ocorrencias.append({
            "id": inc.id, "asset_tag": asset.asset_tag, "metrica": inc.metric,
            "severidade": inc.severity.value, "status": inc.status.value,
            "aberta_em": _fmt(inc.opened_at), "encerrada_em": _fmt(inc.closed_at),
            "tipo_procedimento": inc.procedure_type, "prioridade": inc.priority,
            "sla_horas": inc.sla_hours, "equipe": inc.responsible_team,
            "recomendacao": inc.recommendation,
            "tipo_resolucao": inc.resolution_type, "notas_resolucao": inc.resolution_notes,
            "historico": [{"em": _fmt(h.changed_at), "acao": h.action, "de": h.from_status,
                           "para": h.to_status, "detalhes": h.details} for h in inc.history],
        })
    logs = [{"estagio": l.stage, "status": l.status.value, "entrada": l.records_input,
             "saida": l.records_output, "falhas": l.records_failed}
            for l in loader.session.query(PipelineLog).filter_by(run_id=run_id).order_by(PipelineLog.id)]

    # ── Checagens da cadeia exigida pela sprint ──────────────────────────────
    por_id = {o["id"]: o for o in ocorrencias}
    oa, ob, oc = por_id[inc_a.id], por_id[inc_b.id], por_id[inc_c.id]
    acoes = lambda o: [h["acao"] for h in o["historico"]]
    status_a = [s["status_ativo"] for s in steps if s["cenario"] == "A"]
    rag_path = manifest["file"]
    rag_texto = open(rag_path, encoding="utf-8").read() if os.path.exists(rag_path) else ""
    checks = {
        "A: alerta CRITICO detectado": any(s.get("evento") and s["evento"]["severidade"] == "CRITICO"
                                            for s in steps if s["cenario"] == "A"),
        "A: status do ativo foi para CRITICAL e voltou a OPERATIONAL": "CRITICAL" in status_a and status_a[-1] == "OPERATIONAL",
        "A: recomendação CORRETIVA (P1) registrada na ocorrência": oa["tipo_procedimento"] == "CORRETIVO" and oa["prioridade"] == "P1" and bool(oa["recomendacao"]),
        "A: ocorrência encaminhada e depois encerrada (rastreável)": acoes(oa) == ["OPENED", "ESCALATED", "RESOLVED"] and oa["tipo_resolucao"] == "ESCALATED_THEN_NORMALIZED",
        "B: alerta preventivo (P2) abriu ocorrência OPEN e encerrou sozinha": ob["tipo_procedimento"] == "PREVENTIVO" and acoes(ob) == ["OPENED", "RESOLVED"] and ob["tipo_resolucao"] == "AUTO_NORMALIZED",
        "C: vibração crítica encaminhada e resolução manual registrada": acoes(oc) == ["OPENED", "ESCALATED", "RESOLVED"] and oc["tipo_resolucao"] == "MANUAL" and resolvida,
        "Todos os ativos terminaram OPERATIONAL": all(s["status_ativo"] == "OPERATIONAL"
                                                    for s in (steps[-1], [x for x in steps if x["cenario"] == "A"][-1],
                                                              [x for x in steps if x["cenario"] == "B"][-1])),
        "Dados para RAG exportados (inclui as ocorrências)": manifest["documents"] > 0 and f"incident-{inc_a.id}" in rag_texto,
        "Nenhuma falha de estágio durante a execução": not any(s.get("falhas") for s in steps),
    }

    evidencia = {
        "gerado_em": datetime.utcnow().isoformat(), "run_id": run_id,
        "passos": steps, "ocorrencias": ocorrencias, "pipeline_logs": logs,
        "rag": manifest, "contexto_para_assistente": contexto_assistente,
        "checagens": checks, "todas_aprovadas": all(checks.values()),
    }
    _escrever_evidencia(evidencia, evidence_dir, rag_path)
    if session is None:
        loader.close()
    return evidencia


def _escrever_evidencia(ev: dict, pasta: str, rag_path: str) -> None:
    os.makedirs(pasta, exist_ok=True)
    with open(os.path.join(pasta, "evidencia_e2e.json"), "w", encoding="utf-8") as fh:
        json.dump(ev, fh, indent=2, ensure_ascii=False)
    if os.path.exists(rag_path):
        shutil.copyfile(rag_path, os.path.join(pasta, "rag_operational_documents.jsonl"))

    linhas = [
        "# Evidência de Execução de Ponta a Ponta — CS04", "",
        f"Gerado em {ev['gerado_em']} (run_id `{ev['run_id']}`).", "",
        "Cadeia comprovada: **alerta detectado → status atualizado → recomendação técnica registrada → "
        "ocorrência encaminhada/encerrada com rastreabilidade**.", "",
        "## Checagens", "",
    ]
    linhas += [f"- {'✅' if ok else '❌'} {nome}" for nome, ok in ev["checagens"].items()]
    linhas += ["", "## Passo a passo", "",
               "| Cenário | Ativo | Passo | Severidade | Métrica | Status do ativo | Ocorrência |",
               "|---|---|---|---|---|---|---|"]
    for s in ev["passos"]:
        evt = s.get("evento") or {}
        inc = s.get("ocorrencia") or {}
        linhas.append(
            f"| {s['cenario']} | {s['asset_tag']} | {s['descricao']} | {evt.get('severidade', '-')} | "
            f"{evt.get('metrica', '-')} | {s['status_ativo']} | "
            f"{('#%s %s' % (inc['id'], inc['status'])) if inc else '-'} |")
    linhas += ["", "## Ocorrências (ciclo de vida e recomendação registrada)", ""]
    for o in ev["ocorrencias"]:
        linhas += [
            f"### Ocorrência #{o['id']} — {o['asset_tag']} / {o['metrica']} ({o['severidade']})", "",
            f"- Status final: **{o['status']}** ({o['tipo_resolucao']})",
            f"- Procedimento: {o['tipo_procedimento']} — prioridade {o['prioridade']}, SLA {o['sla_horas']}h, equipe {o['equipe']}",
            f"- Aberta em {o['aberta_em']} — encerrada em {o['encerrada_em']}", "",
            "Recomendação registrada:", "", "```", o["recomendacao"], "```", "",
            "Histórico (rastreabilidade):", "",
        ]
        linhas += [f"- {h['em']} · **{h['acao']}** ({h['de']} → {h['para']}): {h['detalhes']}" for h in o["historico"]]
        linhas.append("")
    linhas += ["## Dados disponibilizados ao assistente/RAG", "",
               f"- {ev['rag']['documents']} documentos em `{ev['rag']['file']}` — por tipo: {ev['rag']['by_type']}",
               "- Cópia em `evidencias/rag_operational_documents.jsonl`", ""]
    with open(os.path.join(pasta, "evidencia_e2e.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(linhas))


def main():
    logger.info("=" * 70)
    logger.info("  EVIDÊNCIA E2E — cenários A (crítico), B (alerta) e C (resolução manual)")
    logger.info("=" * 70)
    ev = run_scenario()
    logger.info("=" * 70)
    for nome, ok in ev["checagens"].items():
        logger.info(f"  {'OK   ' if ok else 'FALHA'} | {nome}")
    logger.info("=" * 70)
    logger.info("  Relatório: evidencias/evidencia_e2e.md  |  Dados completos: evidencias/evidencia_e2e.json")
    sys.exit(0 if ev["todas_aprovadas"] else 1)


if __name__ == "__main__":
    main()
