import streamlit as st
import pandas as pd
import json
import os
import sys
import time

# Streamlit não roda com "-m", então a raiz do projeto não entra
# automaticamente no sys.path (diferente de "python -m src.pipeline...").
# Adiciona a raiz manualmente pra "config" e "src" serem importáveis.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from config.settings import settings
from src.models.database import Base, get_engine, get_session_factory
from src.automations.incident_manager import IncidentManager
from src.automations.knowledge_base import KnowledgeBase

# Configuração da página
st.set_page_config(page_title="Digital Twin Operacional", layout="wide")

st.title("🏭 Digital Twin - Painel Operacional")

STATUS_COLOR = {
    "OPERATIONAL": "🟢",
    "WARNING": "🟡",
    "CRITICAL": "🔴",
    "OFFLINE": "⚪",
    "MAINTENANCE": "🔧",
}

SEVERITY_COLOR = {
    "INFO": "🟢",
    "ALERTA": "🟡",
    "CRITICO": "🔴",
}

INCIDENT_COLOR = {
    "OPEN": "🟡 Aberta",
    "ESCALATED": "🟠 Encaminhada à manutenção",
    "RESOLVED": "✅ Encerrada",
}

REFRESH_SECONDS = 30


@st.cache_resource
def get_db_engine():
    engine = get_engine(settings.database_url)
    # garante que as tabelas (inclusive as de ocorrências, CS04) existem
    Base.metadata.create_all(engine)
    return engine


def resolver_ocorrencia(incident_id: int, notas: str) -> bool:
    """Registro de resolução feito por uma pessoa (CS04 — encerramento do evento)."""
    session = get_session_factory(get_db_engine())()
    try:
        return IncidentManager(session, KnowledgeBase()).resolve_manually(
            incident_id, notas, resolved_by="operador (dashboard)"
        )
    finally:
        session.close()


# Função para carregar os dados (cache curto: a tela acompanha o banco)
@st.cache_data(ttl=REFRESH_SECONDS)
def carregar_dados():
    caminho_cadastro = "data/cadastro_ativos.csv"
    if not os.path.exists(caminho_cadastro):
        st.error("data/cadastro_ativos.csv não encontrado! Rode o RPA de cadastro (rpa_cadastro.py) antes.")
        st.stop()
    df_cad = pd.read_csv(caminho_cadastro)

    engine = get_db_engine()

    # Histórico de leituras processadas, já com o asset_tag (join com assets)
    df_hist = pd.read_sql(
        """
        SELECT a.asset_tag, pr.processed_at AS collected_at, pr.temperature_c,
               pr.vibration_mm_s, pr.current_a, pr.voltage_v, pr.rpm, pr.health_score
        FROM processed_readings pr
        JOIN assets a ON a.id = pr.asset_id
        ORDER BY pr.processed_at
        """,
        engine,
    )

    # Snapshot mais recente por ativo
    df_snap = pd.read_sql(
        """
        SELECT a.asset_tag, s.snapshot_at, s.status,
               s.avg_temperature_c, s.avg_vibration_mm_s, s.avg_current_a,
               s.avg_voltage_v, s.avg_rpm, s.avg_health_score
        FROM asset_snapshots s
        JOIN assets a ON a.id = s.asset_id
        JOIN (SELECT asset_id, MAX(snapshot_at) AS mx
              FROM asset_snapshots GROUP BY asset_id) m
          ON m.asset_id = s.asset_id AND m.mx = s.snapshot_at
        ORDER BY a.asset_tag
        """,
        engine,
    )

    # Status atual de cada ativo (campo Asset.status — fonte única da verdade)
    df_status = pd.read_sql("SELECT asset_tag, status, updated_at FROM assets", engine)

    # Log de eventos/alertas (CS03)
    df_eventos = pd.read_sql(
        """
        SELECT a.asset_tag, e.event_type, e.severity, e.metric, e.metric_value,
               e.threshold_used, e.anomaly_score, e.suggested_action, e.created_at
        FROM asset_events e
        JOIN assets a ON a.id = e.asset_id
        ORDER BY e.created_at DESC
        """,
        engine,
    )

    # Ocorrências e trilha de auditoria (CS04)
    df_inc = pd.read_sql(
        """
        SELECT i.id, a.asset_tag, i.metric, i.severity, i.status, i.opened_at,
               i.last_seen_at, i.closed_at, i.occurrences_count, i.procedure_type,
               i.priority, i.sla_hours, i.responsible_team, i.recommendation,
               i.resolution_type, i.resolution_notes
        FROM incidents i
        JOIN assets a ON a.id = i.asset_id
        ORDER BY i.opened_at DESC
        """,
        engine,
    )
    df_inc_hist = pd.read_sql(
        """
        SELECT incident_id, changed_at, action, from_status, to_status, details
        FROM incident_history
        ORDER BY changed_at, id
        """,
        engine,
    )

    return df_cad, df_snap, df_hist, df_status, df_eventos, df_inc, df_inc_hist


df_cadastro, df_snapshot, df_historico, df_status, df_eventos, df_incidentes, df_inc_hist = carregar_dados()

# BARRA LATERAL (Navegação Hierárquica)
st.sidebar.header("🔍 Estrutura de Navegação")

plantas = df_cadastro['PLANTA'].unique()
planta_selecionada = st.sidebar.selectbox("1. Selecione a Planta", plantas)

areas = df_cadastro[df_cadastro['PLANTA'] == planta_selecionada]['AREA'].unique()
area_selecionada = st.sidebar.selectbox("2. Selecione a Área", areas)

tags = df_cadastro[(df_cadastro['PLANTA'] == planta_selecionada) &
                   (df_cadastro['AREA'] == area_selecionada)]['TAG'].unique()
tag_selecionada = st.sidebar.selectbox("3. Selecione o Equipamento (TAG)", tags)

# Resumo de status na sidebar (visão geral de todos os ativos)
if not df_status.empty:
    st.sidebar.divider()
    st.sidebar.subheader("📟 Status geral dos ativos")
    for _, row in df_status.iterrows():
        emoji = STATUS_COLOR.get(row["status"], "⚪")
        st.sidebar.markdown(f"{emoji} `{row['asset_tag']}` — {row['status']}")

# CS04: ocorrências abertas no total
abertas_total = df_incidentes[df_incidentes["status"] != "RESOLVED"] if not df_incidentes.empty else df_incidentes
st.sidebar.metric("Ocorrências em aberto", 0 if abertas_total is None else len(abertas_total))

# CS04: situação da base entregue ao assistente/RAG
manifest_path = os.path.join(settings.rag_export_dir, "manifest.json")
if os.path.exists(manifest_path):
    try:
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        st.sidebar.divider()
        st.sidebar.subheader("🤖 Dados para o assistente (RAG)")
        st.sidebar.caption(
            f"{manifest.get('documents', 0)} documentos · atualizado em "
            f"{str(manifest.get('generated_at', ''))[:19]}"
        )
    except (OSError, ValueError):
        pass

# CS04: atualização automática da tela
st.sidebar.divider()
auto_refresh = st.sidebar.checkbox(f"🔄 Atualizar automaticamente ({REFRESH_SECONDS}s)", value=False)
if st.sidebar.button("Atualizar agora"):
    st.cache_data.clear()
    st.rerun()

# PAINEL PRINCIPAL
st.header(f"Monitoramento: Ativo `{tag_selecionada}`")
st.markdown(f"**Localização Técnica:** `{planta_selecionada} > {area_selecionada}`")

# Status operacional atual, em destaque no topo
status_ativo = df_status[df_status["asset_tag"] == tag_selecionada]
incidentes_ativo = df_incidentes[df_incidentes["asset_tag"] == tag_selecionada] if not df_incidentes.empty else df_incidentes
abertas_ativo = incidentes_ativo[incidentes_ativo["status"] != "RESOLVED"] if not incidentes_ativo.empty else incidentes_ativo

if not status_ativo.empty:
    row = status_ativo.iloc[0]
    snap_row = df_snapshot[df_snapshot["asset_tag"] == tag_selecionada]
    health = snap_row.iloc[0]["avg_health_score"] if not snap_row.empty else "—"
    emoji = STATUS_COLOR.get(row["status"], "⚪")
    col_a, col_b, col_c, col_d = st.columns(4)
    col_a.metric("Status operacional", f"{emoji} {row['status']}")
    col_b.metric("Health Score", health)
    col_c.metric("Ocorrências abertas", len(abertas_ativo))
    col_d.metric("Última atualização", str(row.get("updated_at", "—"))[:19])
else:
    st.info("Este ativo ainda não passou pelo pipeline — rode o orquestrador pelo menos uma vez.")

st.divider()

# CS04: SUPORTE OPERACIONAL — ocorrência ativa + procedimento recomendado
st.subheader("🛠️ Suporte Operacional — Ocorrências e Procedimento Recomendado")

if not abertas_ativo.empty:
    for _, inc in abertas_ativo.iterrows():
        titulo = (f"{INCIDENT_COLOR.get(inc['status'], inc['status'])} — #{inc['id']} · {inc['metric']} "
                  f"({inc['severity']}) · {inc['procedure_type']} {inc['priority']}")
        with st.expander(titulo, expanded=True):
            c1, c2, c3 = st.columns(3)
            c1.markdown(f"**Equipe responsável:** {inc['responsible_team']}")
            c2.markdown(f"**SLA:** {inc['sla_hours']}h")
            c3.markdown(f"**Reincidências:** {inc['occurrences_count']}")
            st.markdown("**Recomendação técnica registrada:**")
            st.code(inc["recommendation"], language=None)

            hist = df_inc_hist[df_inc_hist["incident_id"] == inc["id"]]
            if not hist.empty:
                st.markdown("**Histórico (rastreabilidade):**")
                for _, h in hist.iterrows():
                    st.markdown(f"- `{str(h['changed_at'])[:19]}` · **{h['action']}** "
                                f"({h['from_status'] or '—'} → {h['to_status']}): {h['details']}")

            with st.form(key=f"resolver_{inc['id']}"):
                notas = st.text_input("Notas da resolução (o que foi feito)", key=f"notas_{inc['id']}")
                if st.form_submit_button("✅ Registrar resolução"):
                    if resolver_ocorrencia(int(inc["id"]), notas):
                        st.cache_data.clear()
                        st.success("Resolução registrada.")
                        st.rerun()
                    else:
                        st.error("Não foi possível registrar a resolução (ocorrência já encerrada?).")
else:
    st.success("Nenhuma ocorrência aberta para este ativo — operação dentro do esperado.")

encerradas_ativo = incidentes_ativo[incidentes_ativo["status"] == "RESOLVED"] if not incidentes_ativo.empty else incidentes_ativo
if not encerradas_ativo.empty:
    with st.expander(f"📁 Histórico de ocorrências encerradas ({len(encerradas_ativo)})"):
        st.dataframe(
            encerradas_ativo[["id", "metric", "severity", "procedure_type", "opened_at",
                              "closed_at", "resolution_type", "resolution_notes"]]
        )

st.divider()

# GRÁFICOS TEMPORAIS (HISTÓRICO)
historico_ativo = df_historico[df_historico['asset_tag'] == tag_selecionada].copy()

if not historico_ativo.empty:
    historico_ativo['collected_at'] = pd.to_datetime(historico_ativo['collected_at'], format='mixed')
    historico_ativo = historico_ativo.sort_values(by='collected_at')
    historico_ativo.set_index('collected_at', inplace=True)

    st.subheader("📈 Análise de Tendências (Histórico)")

    aba1, aba2, aba3 = st.tabs(["⚡ Elétrica (Tensão/Corrente)", "🌡️ Temperatura", "⚙️ Mecânica (RPM/Vibração)"])

    with aba1:
        st.markdown("**Evolução de Corrente (A) e Tensão (V)**")
        st.line_chart(historico_ativo[['current_a', 'voltage_v']])

    with aba2:
        st.markdown("**Evolução de Temperatura (°C)**")
        st.line_chart(historico_ativo[['temperature_c']], color="#ff4b4b")

    with aba3:
        st.markdown("**Rotação (RPM) e Vibração (mm/s)**")
        col1, col2 = st.columns(2)
        with col1:
            st.markdown("*Rotação (RPM)*")
            st.line_chart(historico_ativo[['rpm']], color="#ffa500")
        with col2:
            st.markdown("*Vibração (mm/s)*")
            st.line_chart(historico_ativo[['vibration_mm_s']], color="#8a2be2")
else:
    st.warning(f"Ainda não há dados históricos para o ativo {tag_selecionada}.")

st.divider()

# SNAPSHOT (FOTO ATUAL)
st.subheader("📊 Última Leitura (Snapshot)")
snapshot_ativo = df_snapshot[df_snapshot['asset_tag'] == tag_selecionada]
if not snapshot_ativo.empty:
    st.dataframe(snapshot_ativo)
else:
    st.info("O ativo ainda não possui snapshot gerado.")

st.divider()

# LOG DE EVENTOS/ALERTAS
st.subheader("🚨 Eventos e Alertas (Histórico)")
eventos_ativo = df_eventos[df_eventos["asset_tag"] == tag_selecionada].copy()

if not eventos_ativo.empty:
    eventos_ativo["created_at"] = pd.to_datetime(eventos_ativo["created_at"], format="mixed")
    eventos_ativo = eventos_ativo.sort_values(by="created_at", ascending=False)

    # alertas (ALERTA/CRITICO) + mudanças de status reais (STATUS_CHANGE sem métrica)
    eventos_relevantes = eventos_ativo[
        (eventos_ativo["severity"] != "INFO")
        | ((eventos_ativo["event_type"] == "STATUS_CHANGE") & eventos_ativo["metric"].isna())
    ]

    if not eventos_relevantes.empty:
        for _, ev in eventos_relevantes.head(20).iterrows():
            emoji = SEVERITY_COLOR.get(ev["severity"], "⚪")
            if ev["event_type"] == "STATUS_CHANGE":
                titulo = f"🔁 Mudança de status — {ev['suggested_action']} ({str(ev['created_at'])[:19]})"
            else:
                titulo = (f"{emoji} {ev['severity']} — {ev['metric']} = {ev['metric_value']:.2f} "
                          f"({str(ev['created_at'])[:19]})")
            with st.expander(titulo):
                if ev["event_type"] != "STATUS_CHANGE":
                    st.markdown(f"**Ação sugerida:** {ev.get('suggested_action', '—')}")
                    st.markdown(f"**Score de anomalia:** {ev.get('anomaly_score', '—')}")
                    if pd.notna(ev.get("threshold_used")):
                        st.markdown(f"**Limiar técnico usado:** {ev['threshold_used']}")
    else:
        st.success("Nenhum alerta registrado para este ativo — operação dentro do esperado.")
else:
    st.info("Ainda não há eventos registrados para este ativo — rode o pipeline.")

# CS04: atualização automática (status em tempo real na interface)
if auto_refresh:
    time.sleep(REFRESH_SECONDS)
    st.cache_data.clear()
    st.rerun()
