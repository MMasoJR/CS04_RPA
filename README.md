# CS04_RPA — Digital Twin: Monitoramento Preditivo de Motores Elétricos

> Challenge Sprints (FIAP — Programação e Ciência da Computação) · RPA
> **CS02** coleta e registro · **CS03** web scraping + ML + eventos · **CS04** integração e suporte operacional

Pipeline de automação RPA que coleta dados de sensores, detecta anomalias com
um modelo de ML, atualiza o status dos motores, abre ocorrências com a
**recomendação técnica de manutenção**, acompanha cada falha até o
encerramento (com trilha de auditoria) e deixa os dados prontos para um
assistente conversacional (RAG) — tudo sem intervenção manual.

```
COLLECT → LOAD RAW → TRANSFORM → VALIDATE → LOAD PROCESSED
   → ANOMALY DETECTION → RULES ENGINE → INCIDENT LIFECYCLE → SNAPSHOT + RAG
                  ▲
   Scraper WEG W22 (contexto técnico externo)        Persistência: PostgreSQL (Supabase)
```

## Estrutura

```
config/            settings.py (pydantic-settings, lê o .env)
src/
├── collector/     sensores simulados (IoT + CSV legado)
├── transformer/   normalização de unidades, health score
├── validator/     limites físicos e consistência
├── loader/        persistência SQLAlchemy/PostgreSQL
├── models/        tabelas (assets, leituras, eventos, ocorrências, histórico...)
├── scraper/       robô Playwright — catálogo técnico WEG W22 (CS03)
├── intelligence/  detector de anomalias (Isolation Forest + limiares físicos)
├── automations/   regras, base de conhecimento, ocorrências, RAG, RPA de cadastro
├── pipeline/      orchestrator.py (estágios 1-5) + operational_flow.py (6-9)
├── dashboard/     painel Streamlit
└── utils/         logger, retry/resiliência
scripts/           seed de leituras, evidência E2E, retreino do modelo
tests/             test_pipeline_local.py (arquivo único, 55 testes)
evidencias/        evidência de execução ponta a ponta (CS04)
docs/              documentos técnicos
```

## Como rodar

Passo a passo completo em **`GUIA_EXECUCAO_CS04.txt`**. Resumo:

```bash
pip install -r requirements.txt -r requirements_cs03.txt
playwright install chromium

python -m src.pipeline.orchestrator        # pipeline integrado
python -m scripts.run_e2e_demo             # evidência ponta a ponta -> evidencias/
streamlit run src/dashboard/app.py         # painel
pytest tests/test_pipeline_local.py -v     # testes
```

Requer um `.env` com as credenciais do banco (`DB_HOST`, `DB_PORT`,
`DB_USER`, `DB_PASSWORD`, `DB_NAME`) — nunca versionado.

## Documentação

- `docs/technical_document_cs04.md` — arquitetura, decisões, resiliência e rastreabilidade exigência → código
- `evidencias/evidencia_e2e.md` — evidência: alerta → status atualizado → recomendação → encerramento
