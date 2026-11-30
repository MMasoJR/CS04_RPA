# CS04 — Integração da Solução e Suporte Operacional

## 1. Visão geral

Na Sprint 4 consolidei tudo o que foi construído nas sprints anteriores em
um único pipeline de RPA ponta a ponta. O fluxo parte da leitura dos
sensores, passa pelas regras de negócio e pelo modelo de detecção de
anomalias e chega até o suporte operacional: a cada alerta, o sistema
atualiza o status do motor, registra uma ocorrência com o procedimento
recomendado, acompanha essa ocorrência até o encerramento e deixa os dados
prontos para o assistente conversacional (RAG).

```
[1] COLLECT → [2] LOAD RAW → [3] TRANSFORM → [4] VALIDATE → [5] LOAD PROCESSED
      → [6] ANOMALY DETECTION  (Isolation Forest + limiares físicos)
      → [7] RULES ENGINE       (severidade, evento no log, status do ativo)
      → [8] INCIDENT LIFECYCLE (ocorrência + recomendação técnica + status reconciliado)
      → [9] SNAPSHOT + RAG     (foto do estado + dados para o assistente)

   Scraper WEG W22 (contexto técnico) ──► regras (6-7) e base de conhecimento (8)
   Tudo persistido em PostgreSQL (Supabase) via SQLAlchemy
```

Os estágios 1 a 5 continuam no `orchestrator.py`. Os estágios 6 a 9 ficaram
em `src/pipeline/operational_flow.py`, uma classe única usada tanto pelo
orquestrador quanto pelos scripts de simulação e de evidência — assim o que
eu testo é exatamente o que roda de verdade, sem lógica duplicada.

## 2. Pilar 1 — Consolidação do fluxo de automação (end-to-end)

### Sincronização contínua

- **Contexto técnico sempre atualizado.** O `ContextRefresher`
  (`src/automations/context_refresher.py`) verifica, a cada ciclo, a idade do
  arquivo gerado pelo scraper. Se estiver ausente ou com mais de 24 horas, o
  robô roda de novo e o novo contexto é recarregado nas regras e na base de
  conhecimento sem reiniciar o pipeline. Se a última coleta tiver caído no
  fallback (site fora do ar), ele tenta de novo em 1 hora, em vez de esperar
  um dia inteiro.
- **Modelo de ML sincronizado com o histórico.** Na CS03 o treino lia um CSV
  que o loader deixou de gerar quando passei a persistir no banco — na
  prática o modelo nunca saía do fallback. Agora o `AnomalyDetector.retrain()`
  treina direto a partir da tabela `processed_readings`, e o fluxo operacional
  retreina sozinho a cada N ciclos (`RETRAIN_EVERY_CYCLES`, padrão 20).
- **Detecção híbrida.** O Isolation Forest sinaliza combinações incomuns de
  variáveis, mas os limiares físicos (ISO 10816-3, limites da classe de
  isolamento do motor) continuam como rede de segurança: uma leitura
  criticamente fora do limite nunca passa despercebida só porque o modelo a
  considerou "normal" para o histórico. Por outro lado, o modelo sozinho nunca
  escala um alerta para crítico.
- **Conexão com o banco reaproveitada.** O `DataLoader` criava um engine novo a
  cada ciclo, deixando pools de conexão órfãos no modo batch. Agora existe um
  engine compartilhado.

### Atualização de status em tempo real

O status do motor (`assets.status`) é a fonte única da verdade e é
reconciliado ao final de cada ciclo a partir das ocorrências abertas: com
alguma ocorrência crítica aberta o motor fica `CRITICAL`; com apenas
ocorrências de alerta, `WARNING`; sem ocorrências, `OPERATIONAL`. Isso evita
que uma única leitura normal "limpe" o status enquanto a falha ainda não foi
encerrada. Toda mudança real de status gera um evento `STATUS_CHANGE` no log
histórico, então banco, histórico de eventos e dashboard sempre contam a mesma
história. O dashboard consulta o banco direto e tem opção de atualização
automática a cada 30 segundos.

## 3. Pilar 2 — Automação de suporte operacional e troubleshooting

### Suporte à tomada de decisão (`knowledge_base.py`)

A `KnowledgeBase` cruza o alerta (métrica + severidade) com o contexto técnico
coletado pelo scraper (limites de temperatura, guia de troubleshooting) e com
procedimentos padrão de manutenção por métrica. O resultado é uma
recomendação estruturada: tipo de procedimento (**corretivo** para crítico,
**preventivo** para alerta), prioridade (P1/P2), SLA (4h/48h), equipe
responsável (Manutenção Elétrica, Mecânica ou Engenharia Elétrica) e o passo a
passo. Se a métrica não for conhecida, devolve um procedimento genérico em vez
de falhar.

### Encerramento e rastreabilidade (`incident_manager.py`)

Cada falha vira uma ocorrência com ciclo de vida completo:

```
alerta ──► OPEN ──► ESCALATED ──► RESOLVED
             │                       ▲
             └───────────────────────┘
```

- Alerta **crítico** abre a ocorrência já **encaminhada** à manutenção.
  Alerta de nível **ALERTA** abre como `OPEN` (preventiva); se o problema
  persistir por 3 leituras ou piorar para crítico, é encaminhada.
- Com 3 leituras normais seguidas, a ocorrência é **encerrada
  automaticamente**, registrando o tipo de resolução: `AUTO_NORMALIZED` ou
  `ESCALATED_THEN_NORMALIZED` (nesse caso a nota recomenda confirmar a causa
  raiz com a manutenção).
- A equipe também pode **registrar a resolução manualmente** (botão no
  dashboard ou `resolve_manually()`), com notas do que foi feito.
- Toda transição vira uma linha em `incident_history` (ação, status anterior,
  status novo, detalhes e horário) — essa é a trilha de auditoria da
  governança do ciclo de vida da falha.

### Dados para o assistente/RAG (`rag_exporter.py`)

A cada ciclo, o pipeline gera `data/rag/operational_documents.jsonl`, com um
documento por linha, em linguagem natural e com metadados, pronto para
chunking e indexação: estado de cada motor, cada ocorrência (com recomendação,
passos e histórico), alertas e mudanças de status recentes, e a base de
conhecimento técnica. O `manifest.json` informa data/hora e contagem por tipo,
e a escrita é atômica (o assistente nunca lê um arquivo pela metade). Para
consulta direta, `RagExporter.get_operational_context(asset_tag)` devolve o
contexto operacional do motor como dicionário (status, última leitura,
ocorrências abertas com recomendação e alertas recentes).

## 4. Modelo de dados

Mantive as tabelas existentes e acrescentei duas, criadas automaticamente na
primeira execução (`create_all`), sem alterar nenhuma tabela anterior:

| Tabela | Função |
|---|---|
| `incidents` | ocorrência: ativo, métrica, severidade, status, datas, reincidências, recomendação (tipo, prioridade, SLA, equipe, texto), tipo e notas da resolução, evento de origem |
| `incident_history` | trilha de auditoria de cada transição da ocorrência |

Também separei os tipos de evento: leitura normal agora é `NORMAL_READING`
(antes era gravada como `STATUS_CHANGE`, o que se confundia com mudança real
de status), `ANOMALY_DETECTED` para alertas e `STATUS_CHANGE` apenas para
mudanças reais de status.

## 5. Autonomia e resiliência (tratamento de exceções)

| Falha | Comportamento |
|---|---|
| Banco indisponível no início do ciclo | retry com espera crescente (`@retry`); se continuar fora, o ciclo é pulado e registrado em log — o processo não cai e o próximo ciclo se recupera sozinho |
| Falha em um estágio (6 a 9) | o estágio registra `FAILED` em `pipeline_logs`, a sessão do banco é recuperada (rollback) e os estágios seguintes que não dependem dele continuam |
| Falha em um evento específico | o `IncidentManager` trata cada evento em transação própria: um erro não impede os demais |
| Site da WEG fora do ar / Playwright ausente | o scraper cai em referências normativas (IEC 60034-1) e registra a origem; o `ContextRefresher` nunca levanta exceção, tenta de novo em 1 hora (falha de acesso) ou 12 horas (página só parcialmente reconhecida) |
| Arquivo de contexto ausente | regras usam limiares normativos padrão |
| Recomendação para métrica desconhecida | procedimento genérico |
| Erro inesperado no ciclo | `_safe_cycle()` captura tudo para o agendador seguir rodando; o `run_cycle()` ainda registra `FAILED` |

O modo batch usa `max_instances=1` no APScheduler, então um ciclo lento não
gera execuções sobrepostas.

## 6. Evidência de execução de ponta a ponta

O script `scripts/run_e2e_demo.py` executa três cenários controlados pelo
fluxo real e gera a pasta `evidencias/`:

- **A — temperatura crítica (118 °C):** alerta crítico → status `CRITICAL` →
  ocorrência encaminhada (corretiva, P1, 4h) → motor normaliza → ocorrência
  encerrada (`ESCALATED_THEN_NORMALIZED`) → status volta a `OPERATIONAL`.
- **B — temperatura em alerta (95 °C):** ocorrência preventiva (P2) aberta →
  normaliza → encerrada sozinha (`AUTO_NORMALIZED`).
- **C — vibração crítica (9,5 mm/s):** ocorrência encaminhada → a equipe de
  manutenção registra a resolução (`MANUAL`).

Arquivos gerados: `evidencia_e2e.md` (relatório legível, com a recomendação
registrada e o histórico de cada ocorrência), `evidencia_e2e.json` (dados
completos, inclusive os logs por estágio de `pipeline_logs`) e
`rag_operational_documents.jsonl` (cópia dos dados entregues ao assistente).
O script também verifica 9 condições (alerta detectado, status atualizado,
recomendação registrada, ocorrência encerrada e rastreável, dados de RAG
exportados, ausência de falhas) e sai com código de erro se alguma falhar.

## 7. Testes

Tudo está em um único arquivo, `tests/test_pipeline_local.py` (65 testes, sem
depender do Supabase — usam SQLite em memória): smoke test do pipeline;
detector de anomalias (fallback, retreino a partir do banco, detecção
híbrida); motor de regras; base de conhecimento; ciclo de vida das
ocorrências (abertura, reincidência, piora de severidade, encerramento
automático e manual, reconciliação de status); exportação para RAG; retry e
`ContextRefresher`; isolamento de falhas entre estágios; o orquestrador real
rodando um ciclo completo, pulando ciclo com o banco fora do ar e se
recuperando quando ele volta; e a evidência de ponta a ponta.

```bash
pytest tests/test_pipeline_local.py -v
```

## 8. Como rodar

```bash
pip install -r requirements.txt -r requirements_cs03.txt
playwright install chromium

python -m src.scraper.weg_catalog_scraper      # (opcional) o pipeline já atualiza o contexto sozinho
python -m src.pipeline.orchestrator             # pipeline integrado (PIPELINE_MODE=once|batch)
python -m scripts.run_e2e_demo                  # gera a evidência ponta a ponta em evidencias/
python -m scripts.seed_65_readings              # simula 65 leituras com anomalias
streamlit run src/dashboard/app.py              # painel
pytest tests/test_pipeline_local.py -v
```

Parâmetros opcionais no `.env` (todos têm padrão): `INCIDENT_NORMAL_CYCLES_TO_RESOLVE`,
`INCIDENT_ESCALATE_AFTER_OCCURRENCES`, `CONTEXT_MAX_AGE_HOURS`,
`RAG_EXPORT_DIR`, `RETRAIN_EVERY_CYCLES`, `DB_CONNECT_RETRIES`.

## 9. Decisões de projeto e limitações

- Os sensores são simulados (`sensor_simulator.py`); o fluxo está pronto para
  receber dados reais trocando apenas o coletor.
- O assistente conversacional em si pertence a outro módulo do projeto: nesta
  sprint o meu papel é estruturar e automatizar o fornecimento dos dados
  (arquivo JSONL, manifesto e consulta direta), não implementar o RAG.
- **Origem dos dados técnicos.** O scraper lê o texto da página do catálogo e
  extrai a classe de isolamento (dela derivo os limites de temperatura, pela
  elevação admissível da IEC 60034-1) e a curva de rendimento, quando os
  reconhece. O que não reconhece é completado com referências normativas, e o
  JSON de evidência registra a origem de cada dado em `field_sources`
  (`pagina`, `referencia_normativa_IEC_60034-1`, `referencia_IE3`,
  `base_interna`), com o `scrape_status` correspondente (`success`, `partial`,
  `reference_only` ou falha de acesso). Assim a evidência nunca afirma que um
  valor veio do site quando veio da referência. Não consegui validar os
  padrões de leitura contra a estrutura atual da página; por isso o
  comportamento esperado em caso de página não reconhecida é justamente o
  `reference_only`, que não compromete o restante do pipeline.
- O scraper extrai dados genéricos da linha W22, não por número de série; uma
  evolução natural é cruzar pelo campo `model` de cada ativo.
- As recomendações de manutenção são procedimentos genéricos de apoio à
  decisão e não substituem a análise do responsável técnico e os
  procedimentos de segurança da planta.

## 10. Rastreabilidade: exigência da sprint → código

| Exigência | Onde está |
|---|---|
| Sincronização contínua das automações | `orchestrator.py`, `context_refresher.py`, `operational_flow.py` (retreino automático) |
| Status em tempo real entre banco, histórico e interface | `incident_manager.reconcile_status()`, `db_loader.update_asset_status()`, `dashboard/app.py` |
| Direcionar procedimentos a partir da anomalia + base técnica | `knowledge_base.py`, `incident_manager._open_incident()` |
| Dados para assistente/RAG | `rag_exporter.py` |
| Encerramento e rastreabilidade do evento | `incident_manager.py`, tabelas `incidents` e `incident_history` |
| Evidência: alerta → status → recomendação | `scripts/run_e2e_demo.py`, pasta `evidencias/` |
| Integração de ponta a ponta | `orchestrator.py` + `operational_flow.py` |
| Autonomia e resiliência (try/except) | `utils/resilience.py`, isolamento por estágio, `_safe_cycle()` |
| Qualidade e organização do código | módulos por responsabilidade, 65 testes automatizados |
