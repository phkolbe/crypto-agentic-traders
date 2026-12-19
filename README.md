# crypto-agentic-traders

Agentes autônomos de negociação de criptomoedas na **Binance** e na **Coinbase**, com **Risk
Manager como guardião obrigatório** de toda ordem, backend em Python e dashboard
em React + TypeScript.

> **O padrão de fábrica é simulação.** Sem nenhuma configuração, o sistema roda
> em `DRY_RUN`: nenhuma ordem sai da máquina. Operar com dinheiro real exige duas
> confirmações explícitas no `.env` (ver [Modos de operação](#modos-de-operação)).

---

## Arquitetura

```
Market Data ──► Strategy ──► Risk Manager ──► Execution ──► Portfolio
   Agent          Agent         (guardião)       Agent         Agent
     │              │               │              │             │
     └──────────────┴───── Event Bus ─────────────┴─────────────┘
                              │
                   Banco de dados + Audit Log
                              │
                     FastAPI  ──►  React + TS
```

Cada agente tem uma responsabilidade única e se comunica apenas pelo event bus.
A regra estrutural do sistema: **o Strategy Agent nunca executa ordens, e o
Execution Agent nunca decide** — entre os dois há sempre o Risk Manager, que
registra em banco toda decisão, aprovada ou rejeitada.

O diagrama esconde o caminho que mais importa: **o Portfolio Agent volta ao Risk
Manager.** A cada snapshot (60s) ele alimenta a comparação de stop-loss e a
reavaliação do circuit breaker — a proteção é um laço, não uma etapa da esteira.

Detalhamento em [`docs/ARQUITETURA.md`](docs/ARQUITETURA.md). Os três níveis do
C4 — contexto, contêineres e componentes — em diagramas que o GitHub renderiza:
[`docs/C4.md`](docs/C4.md).

### Estado atual, sem otimismo

- Roda em `dry_run`. **Nunca operou em `live`**: não há uma ordem de dinheiro real
  no histórico, e todo número de retorno neste repositório vem de backtest.
- Suíte verde com Postgres em **1212 passed, 1 skipped, 1 xfailed** (24/10/2026) —
  e o que o skip e o xfail escondem está em [Os limites conhecidos](#os-limites-conhecidos-em-uma-tela).
- Desde 24/10/2026 roda em **Docker** (Postgres 16, `restart: unless-stopped`),
  com traces, logs e métricas no Grafana da plataforma. As Tarefas Agendadas do
  Windows ficaram desabilitadas. No notebook a supervisão ainda depende de alguém
  abrir a sessão (o Docker Desktop só sobe no login); em produção, não.
- **Produção** está preparada neste repositório
  ([`implantacao/producao/`](implantacao/producao/README.md)): stack isolada com
  Postgres, nó Tailscale e backup próprios; só o login Tailscale do administrador
  passa pela API. Nasce em `dry_run` e vai a `live` trocando as duas travas do
  `crypto.env` no servidor.

### Onde está o quê

```
backend/src/crypto_traders/
├── agents/          um arquivo por agente + base.py (ciclo de vida, heartbeat,
│                    caixa de entrada durável) e orchestrator.py (watchdog,
│                    pausa/bloqueio, tarefas próprias)
├── risk/rules.py    RiskEngine: a lógica pura de risco, sem I/O
├── db/              models.py (schema, gatilhos, autorizador do driver),
│                    repositories.py, session.py
├── exchanges/       Broker (com credencial) e MarketDataSource (sem)
├── strategies/ indicators/    cálculo próprio, com teste contra referência
├── backtest/        dois motores, reusando Strategy, RiskEngine e PaperBroker
└── api/             FastAPI + WebSocket
backend/tests/       35 arquivos; os `test_critico_*` e `test_ataque_*` são os
                     grupos de contraprova do endurecimento
frontend/src/        telas, format.ts (funções puras) e checks/telas.check.ts
```

Se você vai mexer em uma proteção, leia **antes**
[`docs/SEGURANCA.md`](docs/SEGURANCA.md) §12 (escopo do stop) e §17 (o que não
foi provado). As duas existem porque este projeto já perdeu proteção por
documentação otimista.

## Escopo atual

Opera na **Binance** e, com a chave no `.env`, também na **Coinbase** (CRYP-118,
decisão D44 do cofre), as duas no mesmo processo:

- **Compra** vai para onde estiver melhor na hora: o menor preço corrente mais a
  taxa taker da conta, entre as exchanges que estão no ar, listam o par, têm
  caixa autorizado e aceitam o tamanho da ordem. **Aumento de posição** vai para
  a exchange onde a posição já está; se ela estiver fora do ar ou sem caixa, vale
  a regra da compra nova.
- **Venda, stop e alvo** saem da exchange onde o ativo está, decididos pelo preço
  de lá.
- **Capital autorizado e saldo de papel são por exchange** (telas Risco e
  Configurações). Circuit breaker, exposição por ativo, vagas e limites por ordem
  são globais, sobre a soma das contas.
- **Estratégias e Radar** usam os candles da Binance (a exchange de referência);
  o backtest não mudou.
- **A Coinbase só opera em `dry_run` nesta entrega:** preço, pares, filtros e taxa
  reais dela, broker de papel com saldo próprio, nenhuma ordem real. A chave é só
  de leitura e serve para ler a taxa da conta; sem ela, ou se a leitura falhar, a
  taxa é a de reserva (1,2%, a faixa mais cara da tabela pública). Sem a chave no
  `.env`, o sistema segue só com a Binance e a tela **Status** diz isso.

## Requisitos

- Docker (o jeito de rodar: [Docker](#docker-desenvolvimento-com-observabilidade))
- Para desenvolver fora do contêiner: Python 3.13+ (testado em 3.14) e Node.js 20+

## Instalação

```bash
uv venv --python 3.14
uv pip install -e ".[dev]"
cp .env.example .env
```

Frontend:

```bash
cd frontend && npm install
```

## Docker: desenvolvimento com observabilidade

```bash
docker compose up -d --build
```

Sobe o Postgres 16, roda o `crypto-traders migrar` (schema e gatilhos, com o
usuário **dono** do banco) e o sistema com o usuário da **aplicação**, que só lê e
grava linhas — o servidor recusa que ele derrube a trilha append-only. Tudo mora em
`http://127.0.0.1:8000/crypto-traders/` — telas, API em `/crypto-traders/api` e
tempo real em `/crypto-traders/ws`; o endereço sem caminho redireciona para lá (a
API serve as telas já montadas; nenhuma porta sai do `127.0.0.1`). O ambiente é o mesmo `.env` de sempre; banco, host da API e
telemetria vêm do `docker-compose.yml` e vencem o `.env`.

**Observabilidade:** traces, logs e métricas saem por OTLP para
`OTEL_EXPORTER_OTLP_ENDPOINT` — no compose, `host.docker.internal:4318`, o coletor
que estiver rodando na máquina (`OTEL_ENDPOINT` troca). Sem coletor o sistema roda
igual. O painel **Sistema Cripto** e os alertas são deste repositório
(`observabilidade/grafana/`) e entram em qualquer Grafana pela API:

```bash
GRAFANA_SENHA=... uv run python observabilidade/publicar_grafana.py --url http://localhost:8080/grafana
```

Detalhe em `backend/src/crypto_traders/observabilidade.py`.

Histórico de um SQLite antigo para o Postgres (uma vez, banco recém-migrado e
vazio; a cópia recusa destino com dados e confere tabela a tabela):

```bash
docker compose run --rm -v <pasta do .db>:/origem:ro migrar crypto-traders copiar-sqlite /origem/crypto_traders.db
```

Use uma cópia feita com a API de backup do SQLite (o arquivo em uso tem WAL).

## Como rodar fora do Docker

Backend (agentes + API):

```bash
uv run crypto-traders run
```

Dashboard:

```bash
cd frontend && npm run dev
```

O dashboard sobe em `http://localhost:5173/crypto-traders/` e a API em
`http://127.0.0.1:8000/crypto-traders/api` (apenas localhost — a porta nunca é
exposta na rede). A raiz `/crypto-traders` mora no `base` do `vite.config.ts` e em
`RAIZ` no `api/app.py`: muda nos dois juntos.

Outros comandos:

```bash
uv run crypto-traders check
```

```bash
uv run crypto-traders backtest --symbol BTC/USDT --strategy ma_crossover --days 90
```

```bash
uv run crypto-traders ensaio-testnet --par BTC/USDT --valor 20
```

No Docker, esses comandos rodam num contêiner **próprio** — nunca com
`docker exec` no contêiner do sistema: eles carregam o catálogo da exchange
(~200 MB) e o kernel mataria o contêiner inteiro, com o stop junto (medido em
04/11/2026). O próprio comando recusa rodar ali.

```bash
docker compose run --rm --no-deps crypto crypto-traders check
```

## Configuração: ambiente e negócio moram em lugares diferentes

Esta separação é uma regra do projeto, não uma preferência de organização.

| | **Ambiente** | **Negócio** |
|---|---|---|
| **Onde** | `.env` no servidor | banco de dados |
| **Como editar** | editar o arquivo e reiniciar | telas **Configurações** e **Risco** |
| **O quê** | credenciais, banco, event bus, host/porta da API, CORS, log, SMTP/WhatsApp, `EXCHANGE`, `TRADING_MODE` | pares, moeda de cotação, timeframe, estratégias, cadência, limites de risco, filtro MVRV, parâmetros de simulação |
| **Rastro** | nenhum | `audit_log`, com antes e depois |

Escrever uma variável de negócio no `.env` faz o sistema **recusar subir**,
listando as chaves. Isso é proposital: antes dessa trava, o `.env` pedia ordem
máxima de 7 USDT durante dias enquanto o sistema operava com 50 — o arquivo tinha
semeado o banco na primeira subida e nunca mais fora lido. Um valor que parece ter
efeito e não tem é pior que valor nenhum.

Duas fronteiras que não são óbvias, e por quê:

- **`TRADING_MODE` é ambiente.** Ligar dinheiro real exige editar um arquivo no
  servidor e reiniciar o processo — duas travas que um clique no navegador não
  alcança.
- **A chave da Coinbase é ambiente; o capital e o papel dela são negócio.**
  `COINBASE__API_KEY` liga a Coinbase; quanto ela pode usar
  (`authorized_capital_coinbase`) e o saldo de papel dela
  (`paper_initial_balance_coinbase`) ficam no banco, editados nas telas Risco e
  Configurações. Começam iguais aos da Binance.
- **`EXCHANGE` é ambiente, mas a moeda de cotação é negócio.** A exchange está
  amarrada a qual credencial existe no arquivo; a moeda define o universo de
  pares negociáveis.

## Pares negociados

Em **Configurações**, o campo de pares aceita duas formas:

- **lista preenchida** — negocia exatamente esses pares;
- **lista vazia** — descoberta automática ("mar aberto"): o sistema varre a
  exchange e escolhe os pares mais líquidos sozinho.

No modo automático a lista descoberta vira a **whitelist efetiva** do Risk
Manager, registrada no `audit_log` a cada mudança.

> Leia [`docs/SEGURANCA.md`](docs/SEGURANCA.md) antes de usar o modo automático:
> a whitelist deixa de ser uma lista aprovada por você e passa a ser um conjunto
> de critérios, o que torna o **máximo de posições abertas** e a exposição máxima
> por ativo as principais defesas.

## Alertas

E-mail (SMTP) e WhatsApp (Meta Cloud API), cada um com liga/desliga na tela
**Notificações**. Segredos ficam no `.env`; destinatários e toggles no banco.

**Alerta de silêncio do motor** (CRYP-104): quando nenhum candle novo, ou nenhuma
avaliação das estratégias, chega em um candle inteiro mais uma folga (26 h no 1d), o
sistema avisa uma vez, e outra quando o fluxo volta. Sai pelos canais acima e fica no
feed de atividade do Dashboard e em "Silêncios e alertas" da tela Radar. A folga é
negócio: tela **Configurações**, Cadência → "Folga do alerta de silêncio". Avaliar e
não ver entrada não é silêncio. Detalhes em [`docs/RADAR.md`](docs/RADAR.md).

## Modos de operação

| `TRADING_MODE` | Ordens saem da máquina? | Dinheiro | Quando usar |
|---|---|---|---|
| `dry_run` *(padrão)* | Não | Simulado | Sempre, no início |
| `testnet` | Sim, para a testnet | Fictício | Validar integração real com a exchange |
| `live` | **Sim** | **Real** | Só após semanas de paper trading |

`live` exige **duas** variáveis, propositalmente:

```dotenv
TRADING_MODE=live
LIVE_TRADING_CONFIRMED=true
```

Um caractere trocado no `.env` não é suficiente para começar a gastar dinheiro.

## Persistência

No Docker: **PostgreSQL 16** e o event bus **in-process** (um processo só). O
schema é do `crypto-traders migrar`, rodado com o usuário dono; o `run` só confere
que schema e gatilhos estão lá (`DB_MIGRAR_NA_SUBIDA=false`) e recusa subir se
faltar um. Fora do Docker, sem `DATABASE_URL`, continua o **SQLite** em `data/`,
que cria o próprio schema na subida.

> ⚠️ **TimescaleDB não é usado.** O Postgres da plataforma é o 16 puro; sem a
> extensão, candles e snapshots ficam em tabela comum (`criar_hypertables` só
> avisa). O teste de *hypertables* fica `skipped`. Redis Streams
> (`EVENT_BUS=redis`) continua implementado e **não exercitado**.

## Segurança

Resumo do que o sistema garante estruturalmente:

- Chaves de API **nunca** em código, banco ou arquivo versionado — só no `.env`
  (que está no `.gitignore`), carregadas como `SecretStr` e redigidas no log.
- Crie as chaves **sem permissão de saque** e com **whitelist de IP**.
- Toda ordem passa pelo Risk Manager: limite por operação, whitelist de ativos,
  exposição máxima por ativo, cooldown, e stop-loss/take-profit anexados a toda
  abertura — nenhuma abertura sem stop sai do Execution Agent.
- **O stop é executado em software**, pelo Risk Manager a cada snapshot, e **não
  pela exchange**: nenhuma OCO é enviada. Leia §12 antes de assumir cobertura.
- Circuit breaker de perda diária/semanal **bloqueia a abertura** de posição e
  **só rearma manualmente**. Nunca bloqueia o fechamento: pausar quem executa o
  stop desligaria o stop.
- Envio de ordem **sem reenvio às cegas**: o `client_order_id` sozinho não evita
  ordem dupla (na Binance ele é único só entre ordens abertas, e uma MARKET preenche
  na hora). Em desfecho incerto o sistema consulta a ordem pelo `client_order_id`;
  sem achar, ela fica `PENDING` com alerta e não é reenviada. Ver
  [`docs/SEGURANCA.md`](docs/SEGURANCA.md) §3.
- `audit_log` append-only, com gatilho no banco e autorizador no driver.
- API escuta apenas em `127.0.0.1`.

Detalhamento em [`docs/SEGURANCA.md`](docs/SEGURANCA.md).

### Os limites conhecidos, em uma tela

Um engenheiro novo deve sair desta seção sabendo o que o sistema **não** garante:

| Limite | Onde está escrito |
|---|---|
| **Sete** situações em que uma posição aberta fica sem stop — inclusive posição sem preço médio, poeira abaixo do mínimo da exchange e exchange sem preço corrente do par (com alerta) | [`SEGURANCA.md` §12](docs/SEGURANCA.md) |
| TimescaleDB e Redis Streams **nunca rodaram** (o PostgreSQL 16 roda desde 24/10/2026) | [`SEGURANCA.md` §17](docs/SEGURANCA.md) |
| **Nunca houve teste de integração contra a testnet.** Nenhuma ordem deste sistema chegou a um servidor da Binance; o ensaio (`crypto-traders ensaio-testnet`) está pronto e espera a chave da testnet | [`SEGURANCA.md` §17](docs/SEGURANCA.md) |
| No notebook, o Docker Desktop só sobe com o **logon do operador** (em produção, no boot) | [`SEGURANCA.md` §17](docs/SEGURANCA.md) |
| Aporte menor que a perda ainda mascara parte dela no circuit breaker (`xfail` estrito) | [`SEGURANCA.md` §17](docs/SEGURANCA.md) |
| A trilha append-only **não** resiste a código hostil dentro do próprio processo | [`SEGURANCA.md` §5](docs/SEGURANCA.md) |
| Três filtros de regime medidos e desligados; nenhum replicou fora da janela | [`SEGURANCA.md` §11](docs/SEGURANCA.md) |
| **Nunca operou em `live`.** Todo número de retorno vem de backtest | [`SEGURANCA.md` §17](docs/SEGURANCA.md) |

## Testes

> ⚠️ **Rode de dentro de `backend/`.** Um teste do grupo de ataques lê arquivos
> de `src/` por caminho relativo, então a suíte só passa com esse diretório de
> trabalho. Da raiz do repositório, 1 deles falha com `FileNotFoundError`.

Os testes de Postgres rodam contra um Postgres **descartável**, nunca contra o do
compose: aquele guarda o histórico do ensaio (preço médio e stop), e `trades` e
`audit_log` são append-only — o que a suíte gravar lá não sai mais. Suba um
servidor só para a suíte (o `--rm` o apaga ao parar):

```bash
docker run --rm -d --name crypto-pg-teste -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=postgres postgres:16
cd backend && POSTGRES_TEST_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:55432/postgres uv run --extra dev pytest -q
docker stop crypto-pg-teste
```

Cada teste de Postgres cria e apaga o próprio database nesse servidor. A suíte
**recusa subir** se `DATABASE_URL` ou `POSTGRES_TEST_URL` apontarem para o banco
do sistema (database `crypto`, porta 5433 ou host `crypto-postgres`/`postgres`);
forçar exige `CRYPTO_TESTES_ACEITAM_BANCO_DO_SISTEMA=1`, e não há caso de uso do
dia a dia para isso. Cada teste tem limite de 120 s (`pytest-timeout`): um
`await` pendurado falha com o nome do teste em vez de travar o CI.

Verde em 24/10/2026: **1212 passed, 1 skipped, 1 xfailed** (é também o que o CI
roda). Os três números importam:

- o **1 skip** é o das *hypertables*: o Postgres da plataforma não tem a extensão
  TimescaleDB, então essa otimização segue **não exercitada**. Sem
  `POSTGRES_TEST_URL` (só SQLite) os testes de Postgres também viram skip;
- o **1 xfail** é `strict=True` com motivo escrito. É limitação documentada, não
  teste adiado — o caso do aporte menor que a perda no circuit breaker
  ([`SEGURANCA.md` §17](docs/SEGURANCA.md)).

Lint e frontend:

```bash
cd backend && uv run ruff check src tests
cd frontend && npx tsc -b && npx vite build && npm run check
```

`npm run check` roda 198 verificações de tela (`src/checks/telas.check.ts`) que
chamam as funções puras de formatação com os dados reais do sistema — existem
porque `tsc` passa limpo com a tela errada na frente do usuário.

O Risk Manager é o componente com cobertura mais alta — é ele que separa
"autônomo" de "descontrolado".

### A disciplina de teste deste projeto

A suíte foi de 419 para 1.118 testes numa rodada de endurecimento com
implementador e crítico dedicados por item. Ela encontrou dez defeitos graves, e
os dez eram da mesma família: **configurado e inerte.** O campo estava preenchido,
o dashboard mostrava o número, a suíte passava, e a proteção não agia.

Quatro regras saíram disso, e valem para todo teste novo:

1. **Medir, nunca supor.** Cinco desses defeitos pareciam corretos lendo o código.
2. **Um número numa janela não prova nada.** Três filtros de regime foram medidos
   e os três desligados por não replicarem fora da janela onde foram escolhidos.
3. **O estado seguro não é "arrisca menos", é "não arrisca".**
4. **Provar que a proteção AGE.** Teste que confere que o campo está preenchido
   não vale; o teste tem que ver a proteção disparar — e a contraprova é desligar
   a correção e ver o ataque voltar a funcionar.

Detalhe de cada defeito e da medição que o provou em
[`SEGURANCA.md` §16](docs/SEGURANCA.md).

## Aviso

Este projeto não é aconselhamento financeiro. Negociação de criptomoedas envolve
risco real de perda. Opere em `dry_run` até entender exatamente o que cada
estratégia faz, e comece com valores pequenos.
