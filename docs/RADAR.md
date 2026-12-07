# Radar — o registro das avaliações e as rotas de leitura

> CRYP-101 (06/12/2026). Base do card "pulso do motor" no Dashboard (CRYP-102), da tela
> Radar (CRYP-103) e do alerta de silêncio (CRYP-104). CRYP-103 acrescentou `/radar/e-se`,
> `/radar/silencios` e a tela; CRYP-104, o alerta (seção no fim).

## Por quê

O sistema em `dry_run` ficou semanas sem operar e não havia como saber, pela tela, se era
defeito. Só o **sinal** ia para o banco: quando uma estratégia avaliava um par e não via
entrada, recusava por janela estreita ou ficava muda por aquecimento, o rastro ficava só no
log estruturado (Grafana). "O motor avaliou e não viu entrada" era indistinguível de "o motor
parou".

## O registro: `strategy_evaluations`

O agente de estratégia grava **uma linha por par × estratégia × candle fechado**, para cada
estratégia configurada — inclusive a que ainda não aqueceu, a janela recusada e a estratégia
que levantou exceção. Chave primária natural `(exchange, symbol, timeframe, strategy,
candle_time)`: o mesmo candle republicado sobrescreve a avaliação anterior.

| Coluna | O que é |
|---|---|
| `candle_time` | `open_time` do candle fechado avaliado |
| `evaluated_at` | quando o motor avaliou |
| `result` | ver a tabela de resultados abaixo |
| `trigger_side` | `compra` ou `venda`: o lado do próximo gatilho que `distance` mede |
| `distance` | o que falta para esse gatilho, na unidade `distance_unit` (0 em `sinal` e `janela_estreita`) |
| `threshold` | o movimento de **um candle típico**, na mesma unidade |
| `distance_unit` | `pct_preco` (% do fechamento), `pontos_rsi` ou `percent_b` |
| `proximity` | `max(0, distance) / threshold`, só para gatilho de compra; ≤ 1 é "perto" |
| `indicators` | os indicadores da estratégia naquele candle (JSON), mais os da distância (`preco_gatilho`, `rsi_alvo`, `percent_b_alvo`, `largura`/`piso`, `barrado_pela_tendencia`) |
| `detail` | a frase que explica o resultado |
| `signal_id` | o sinal que a avaliação gerou (e dele, `risk_events` e `orders`) |

### Resultados

| `result` | Quando |
|---|---|
| `aquecendo` | candles insuficientes para o aquecimento da estratégia, ou indicador ainda sem valor |
| `sem_gatilho` | avaliou e o gatilho de compra está longe, ou o próximo gatilho é de venda |
| `perto` | sem sinal, mas um candle típico basta para o gatilho de compra |
| `janela_estreita` | o gatilho de compra disparou e o piso `MIN_WINDOW_WIDTH` recusou |
| `sinal` | saiu sinal (compra ou venda); `signal_id` preenchido |
| `janela_recusada` | a janela de candles foi recusada antes de avaliar (hoje: `open_time` repetido) |
| `erro` | a estratégia levantou exceção |

O MACD que cruza para cima com o preço abaixo da EMA de tendência fica em `sem_gatilho`, com
`indicators.barrado_pela_tendencia = 1` e o motivo em `detail`.

### O que é "perto" (decisão do Paulo, 06/12/2026)

**Um candle típico basta.** A distância até o gatilho de **compra** é comparada com o
movimento médio de **um** candle da própria grandeza, no próprio par e timeframe. Só a compra
conta: a venda só fecha posição e, sem posição, nunca vira ordem.

| Estratégia | Distância até a compra | Um candle típico |
|---|---|---|
| `ma_crossover` | o fechamento do próximo candle que cruza a média rápida sobre a lenta, em % do fechamento atual | `relative_move(close, slow)` em % (média de Wilder de \|Δ\|/preço) |
| `macd_trend` | o fechamento do próximo candle que cruza o MACD sobre a linha de sinal **e** fica acima da EMA de tendência, em % | idem |
| `rsi_reversion` | \|RSI − `oversold`\| em pontos (na sobrevenda: falta voltar acima de 30; fora: falta cair até 30) | média de \|ΔRSI\| nos últimos `period` candles |
| `bollinger_reversion` | \|%B\| (até a banda inferior) | média de \|Δ%B\| nos últimos `period` candles |

Nas duas de cruzamento o fechamento-alvo sai em forma fechada, porque a EMA (e a SMA) do
próximo candle é linear no próximo fechamento; o teste confere que um tico acima do alvo
compra e um tico abaixo não. Com as médias já cruzadas para cima não existe compra antes de
uma venda: a distância medida é a da venda, e a avaliação nunca é "perto".

### Paridade com o backtest

`Strategy.evaluate` (o caminho do backtest) é `diagnose(..., medir_distancia=False).signal`:
a decisão é o mesmo código, e a distância não é calculada. `test_radar.py` compara
`evaluate` e `diagnose` sinal a sinal nas quatro estratégias; `test_paridade_backtest.py` e
`test_backtest_fiel.py` seguem verdes sem números mudados. O backtest não grava avaliações.

### Retenção

`TradingSettings.radar_retention_days` — configuração de **negócio**, no banco, editável na
tela de Configuração (Cadência → "Histórico do Radar"). Padrão **366 dias** (o período máximo
das telas). O agente poda uma vez por dia (a primeira no primeiro candle depois de subir),
apagando os candles mais velhos que a retenção. Volume com 16 pares × 4 estratégias: ~23 mil
linhas/ano em 1d, ~2,2 milhões em 15m, ~34 milhões em 1m.

A tabela **não** é append-only (é diagnóstico, e a poda apaga). O usuário da aplicação recebe
SELECT/INSERT/UPDATE/DELETE pelo `migrar`, como nas demais tabelas. Migração 3.

## As rotas (contrato)

Todas `GET`, só leitura, sob `/api`. **Período** como nas outras telas
(`frontend/src/api/periodo.ts`): `days` até agora, ou `start`/`end` em ISO-8601 (sem fuso =
UTC), no máximo 1 ano; janela invertida ou maior que 1 ano é **422**. As contagens de
avaliações usam `evaluated_at`; o recorte de um par usa `candle_time`. Datas saem em ISO-8601
com fuso; dinheiro (preços de candle) sai como string.

Objeto **Avaliacao** (usado em várias respostas): `exchange`, `symbol`, `timeframe`,
`strategy`, `candle_time`, `evaluated_at`, `result`, `trigger_side`, `distance`, `threshold`,
`distance_unit`, `proximity`, `detail`, `signal_id`, `indicators`.

Objeto **Contagens**:

| Campo | O que é |
|---|---|
| `avaliacoes` | total de avaliações no período |
| `por_resultado` | `{resultado: total}`, com as sete chaves sempre presentes |
| `gatilhos_tocados` | `sinal` + `janela_estreita` |
| `recusas` | `{janela_estreita, janela_recusada, aquecendo, erro, risco}` (`risco` = sinais rejeitados pelo Risco) |
| `sinais`, `sinais_por_direcao` | de `signals`, `{long: n, flat: n}` |
| `risco` | `{aprovados, rejeitados, motivos: [{motivo, total, exemplo}]}` (motivo canônico, até 10) |
| `ordens_executadas`, `ordens_por_lado` | de `orders` com status `filled` ou `partially_filled`, `{buy: n, sell: n}` |

### `GET /api/radar/pulso` — o card do Dashboard (CRYP-102)

Parâmetros: `days` (padrão **1**), `start`, `end`.

| Campo | O que é |
|---|---|
| `inicio`, `fim` | o período das contagens |
| `timeframe`, `estrategias` | a configuração vigente |
| `ultimo_candle` | `{symbol, timeframe, open_time}` do candle fechado mais novo no timeframe, ou `null` |
| `ultima_avaliacao` | a Avaliacao mais nova (qualquer par), ou `null` |
| `ultimo_sinal` | `{id, created_at, symbol, strategy, direction, confidence, reason}`, ou `null` |
| `contagens` | Contagens do período |
| `mais_perto` | da matriz atual, a Avaliacao de menor `proximity` (gatilho de compra), ou `null` |
| `folga_alerta_segundos` | a folga do alerta de silêncio no timeframe (CRYP-104), que o veredito usa |

#### O veredito do card (CRYP-102, decisão do Paulo, 06/12/2026)

O card "Pulso do motor" do Dashboard diz numa frase se o motor está parado ou só sem entrada.
Período próprio, padrão **24h** (em 1d, a última rodada). As regras moram em
`frontend/src/api/pulso.ts` e valem na ordem abaixo (a primeira que casar é a mostrada):

| Nível | Quando | Frase |
|---|---|---|
| defeito | `ultimo_candle` nulo | "Motor sem dados: nenhum candle 1d gravado" |
| defeito | agora > fechamento esperado do próximo candle + **folga** | "Motor parado? Nenhum candle novo desde …; o próximo devia ter chegado às …" |
| defeito | o candle mais novo fechou há mais que a folga e a última avaliação é de candle anterior (ou de outro timeframe) | "Candles chegando, mas o motor não avalia desde …" |
| neutro | nenhuma avaliação no período | "Radar sem avaliações ainda: a primeira sai no próximo candle fechado" (sem registro) ou "Nenhuma avaliação no período escolhido" |
| atenção | `erro` ou `janela_recusada` no período | "Motor funcionando com falhas: 2 erros e 1 janela recusada no período" |
| atenção | todas as avaliações em `aquecendo` | "Motor aquecendo: as estratégias ainda juntam candles" |
| ok | saiu sinal | "Motor funcionando: N sinais no período" (+ "; o Risco recusou K") |
| ok | `perto` ou `janela_estreita`, sem sinal | "Motor funcionando, perto de entrar: N avaliações a um candle típico do gatilho" |
| ok | o resto | "Motor funcionando, sem entrada que valha a pena" |

**Folga** = a do alerta de silêncio (`folga_alerta_segundos`, CRYP-104): % do candle editada em
Configurações, padrão 2 h no 1d, piso de 15 min (4h: 20 min; 1h: 15 min). Era 5% do timeframe
(1h12 no 1d) até 07/12/2026, quando o Paulo decidiu alinhar o card ao alerta: o card fica
vermelho no mesmo instante em que o alerta sai. O candle de 1d fecha à 0h UTC (21h em
Brasília): às 23h sem candle novo, o card fica vermelho e o alerta sai.
As regras de defeito olham o relógio; as de atenção e ok, o período do card.

### `GET /api/radar/funil` — o funil das decisões (CRYP-103)

Parâmetros: `days` (padrão **30**), `start`, `end`, `symbol`, `strategy` (os filtros valem
para as quatro fontes).

| Campo | O que é |
|---|---|
| `inicio`, `fim`, `symbol`, `strategy` | o recorte |
| `etapas` | `[{etapa, rotulo, total}]`, cada uma contida na anterior: `avaliacoes`, `avaliadas` (sem aquecendo, janela recusada nem erro), `perto_ou_gatilho`, `gatilhos_tocados`, `sinais`, `aprovados_risco`, `ordens_executadas` |
| `contagens` | Contagens do período |
| `por_par_estrategia` | `[{symbol, strategy, result, total}]` |

As três últimas etapas vêm de `signals`, `risk_events` e `orders`, e por isso contam também o
que aconteceu antes de o registro existir.

### `GET /api/radar/matriz` — par × estratégia agora (CRYP-103)

Parâmetro: `timeframe` (padrão: o configurado).

Resposta: `{timeframe, estrategias, celulas: [Avaliacao]}` — a última avaliação de cada par ×
estratégia. Pode trazer par ou estratégia que saiu da configuração (a linha fica até a
retenção); `estrategias` diz as ativas e `candle_time` diz se a célula é de hoje.

### `GET /api/radar/avaliacoes` — o gráfico de um par (CRYP-103)

Parâmetros: `symbol` (**obrigatório**, ex.: `BTC/USDC`), `days` (padrão 30), `start`, `end`,
`timeframe` (padrão: o configurado), `strategy`, `limite` (padrão 5000, máximo 20000).

Resposta: `{symbol, timeframe, inicio, fim, truncado, avaliacoes: [Avaliacao], candles:
[{open_time, open, high, low, close}]}`, em ordem cronológica. Acima de `limite` vêm os mais
novos e `truncado` é `true`. `indicators.preco_gatilho` (MA e MACD) é o preço que dispararia o
gatilho no próximo candle — a linha de gatilho do gráfico.

### `GET /api/radar/e-se` — "E se tivesse comprado?" (CRYP-103)

**Decisão do Paulo (06/12/2026).** Entram três tipos de entrada recusada, cada um no seu
grupo: o gatilho de compra tocado e recusado pelo piso de janela (`janela_estreita`), o
sinal de **compra** rejeitado pelo Risco (`risco`) e as avaliações `perto` (`perto`: ali o
gatilho **não** disparou; o grupo fica à parte para não misturar recusa com quase-gatilho).
A saída segue a regra do backtest: stop e alvo do Risco, com teto em candles.

Como cada entrada é simulada (`crypto_traders/radar.py`, `simular_entrada`):

- **Entrada:** no fechamento do candle do gatilho (a convenção do backtest), mais o
  deslizamento; o custo por unidade inclui a taxa de compra. Sinal rejeitado sem avaliação
  (anterior ao registro) usa o candle mais novo já fechado na hora do sinal.
- **Saída:** `backtest.protecao.saida_de_protecao`, a regra única dos dois motores de
  backtest, com as folgas calibradas; stop e alvo saem do custo por unidade
  (`RiskSettings.stop_loss_pct` e `take_profit_pct`, os vigentes). Sem disparo em
  `horizonte` candles, vende no fechamento do último (`teto`).
- **Custos:** `TradingSettings.paper_fee_pct` e `paper_slippage_pct` (os do paper trading,
  no banco), nas duas pontas.
- **Em aberto:** com menos candles que o horizonte e nenhum disparo, `em_aberto`, com o
  resultado até o último fechamento; sem nenhum candle depois do gatilho, `sem_candles`.

Parâmetros: `days` (padrão 30), `start`, `end`, `timeframe` (padrão: o configurado),
`symbol`, `strategy`, `horizonte` (padrão **30** candles, até 365), `limite` (entradas na
lista, padrão 500, máximo 5000). Recorte pelo instante do candle do gatilho (no sinal
rejeitado, pelo instante do sinal). Simula até as 5000 mais novas de cada fonte.

| Campo | O que é |
|---|---|
| `inicio`, `fim`, `timeframe`, `symbol`, `strategy` | o recorte |
| `premissas` | `{taxa, deslizamento, stop, alvo, horizonte}`, em fração (0.001 = 0,1%) |
| `grupos` | `[{grupo, rotulo, total, encerradas, em_aberto, sem_candles, positivas, negativas, por_saida: {stop, alvo, teto}, media_pct, media_em_aberto_pct, melhor_pct, pior_pct}]`, sempre os três, na ordem `janela_estreita`, `risco`, `perto`; médias, melhor e pior só das encerradas |
| `entradas` | `[{grupo, symbol, strategy, candle_time, preco_gatilho, preco_entrada, preco_saida, saida, candle_saida, candles, resultado_pct, motivo}]`, as mais novas primeiro; preços como string; `saida` = `stop`, `alvo`, `teto`, `em_aberto` ou `sem_candles`; `resultado_pct` líquido de taxa e deslizamento; `motivo` = o `detail` da avaliação ou os motivos do Risco |
| `truncado` | havia mais entradas que `limite` (ou que o teto de 5000 por fonte) |

### `GET /api/radar/silencios` — histórico de silêncios e alertas (CRYP-103)

**Decisão do Paulo (06/12/2026):** derivado do próprio registro agora; o alerta de
silêncio (CRYP-104) acrescenta os alertas que mandou, o prazo dele e o episódio em curso.

- `dado`: candles que deviam ter fechado e **nenhum par** gravou (`open_time` faltando
  entre dois gravados, ou depois do último): o coletor parou ou o sistema estava
  desligado. Um buraco antes do primeiro candle conhecido não é medido.
- `motor`: candle gravado que **nenhuma estratégia** avaliou, contado só a partir do
  primeiro candle avaliado (`registro_desde`) — antes dele o registro não existia. Um
  buraco de dado separa trechos.
- Folga de chegada: o candle tem até `min(timeframe, 15 min)` depois de fechar para chegar e
  ser avaliado antes de virar silêncio.
- Alertas: `risk_events` de circuit breaker armado e rearmado no período, e os
  registros `silence_*` do alerta de silêncio (CRYP-104) no `audit_log`, pelo instante do
  aviso.

Parâmetros: `days` (padrão 30), `start`, `end`, `timeframe` (padrão: o configurado).

| Campo | O que é |
|---|---|
| `inicio`, `fim`, `timeframe` | o recorte |
| `registro_desde` | o candle avaliado mais velho no timeframe, ou `null` |
| `ultimo_candle` | o `open_time` mais novo gravado (qualquer par), ou `null` |
| `silencios` | `[{tipo, inicio, fim, candles, em_curso}]`, do mais novo ao mais velho; `inicio` = `open_time` do primeiro candle do trecho, `fim` = fechamento do último (no `dado` em curso, o fim do período) |
| `alertas` | `[{criado_em, tipo, detalhe}]`, do mais novo ao mais velho; `tipo` = `circuit_breaker_tripped`, `circuit_breaker_reset`, `silence_no_candles`, `silence_no_evaluations` ou `silence_resolved` |
| `prazo_alerta_segundos` | o prazo do alerta de silêncio no timeframe (um candle + a folga) |
| `alerta_aberto` | o último alerta de silêncio, se o episódio está em curso (não foi o da volta), ou `null` |

Custo: lê os `open_time` distintos do timeframe no período (um por instante, não por par:
366 linhas por ano em 1d, ~35 mil em 15m).

## A tela Radar (CRYP-103)

`/radar` no menu lateral, com o período das outras telas (padrão 30 dias). Blocos:

1. **Funil das decisões** (`/radar/funil`): da avaliação à ordem, com as recusas por motivo
   e os motivos do Risco.
2. **Matriz par × estratégia** (`/radar/matriz`): o estado de cada célula e o % que falta até
   o gatilho de compra, com a proximidade em candles típicos; clicar escolhe o par do gráfico.
3. **Gráfico do par** (`/radar/avaliacoes`): fechamento, médias da estratégia e a linha de
   gatilho (`indicators.preco_gatilho`), com as avaliações marcadas por resultado e o
   `detail` (o porquê) no tooltip.
4. **E se tivesse comprado?** (`/radar/e-se`): os três grupos com as premissas à vista, e as
   entradas.
5. **Silêncios e alertas** (`/radar/silencios`), com o prazo do alerta de silêncio, o
   episódio em curso em destaque e os alertas nomeados.

## O alerta de silêncio (CRYP-104)

Aviso **só quando o silêncio é defeito**: nenhum candle novo no timeframe (qualquer par),
ou candles chegando e nenhuma avaliação, dentro do prazo. Avaliar e não ver gatilho não é
alerta. Código em `backend/src/crypto_traders/silencio.py`; roda no ciclo do watchdog do
orquestrador (`Orchestrator._conferir_silencio`, a cada 60 s, com teto de 15 s).

**Prazo (decisão do Paulo, 07/12/2026):** um candle inteiro mais uma folga, contados do
fechamento do último candle gravado (ou do último avaliado). A folga é
`TradingSettings.radar_silence_slack_pct` do candle, padrão **8,34%** (2 h no 1d), com
**piso de 15 min**; negócio, no banco, editada na tela Configurações (Cadência → "Folga do
alerta de silêncio", que mostra o prazo resultante antes de aplicar), com rastro no
`audit_log`.

| Timeframe | Prazo com a folga padrão |
|---|---|
| 1d | 26 h |
| 4h | 4 h 20 min |
| 1h | 1 h 15 min |
| 15m | 30 min |
| 1m | 16 min |

**Um aviso por episódio.** O alerta é transição de estado (`ok`, `sem_candle`,
`sem_avaliacao`), não condição: avisa quando o silêncio começa ou muda de tipo, e quando o
fluxo volta. Cada transição grava no `audit_log` (`silence_no_candles`,
`silence_no_evaluations`, `silence_resolved`; ator `radar`, alvo o timeframe; `after` com
estado, prazo, último candle e último avaliado; `detail` com a mensagem) e publica em
`Topics.ALERTS` (e-mail e WhatsApp quando ligados, e o WebSocket), com o mesmo `type` e
título que o feed de atividade lê do `audit_log` (`ALERTAS_DO_AUDIT`). O último registro é
o estado: um reinício no meio do episódio não repete o aviso e ainda avisa a volta.

**Quando não julga (decisões do Paulo, 07/12/2026):**
- **carência de 10 min** depois de o sistema subir, de a máquina voltar da suspensão (o
  watchdog avisa a suspensão), de o timeframe mudar e de um agente ser retomado: o
  coletor busca o atrasado no primeiro ciclo;
- **agente pausado**: com o `market_data` pausado o candle não é julgado; com o `strategy`
  pausado (o circuit breaker o pausa), a avaliação não é julgada. Pausa é escolha;
- **agente desistido pelo watchdog**: o watchdog já avisou a desistência.

**A fronteira com os outros vigias.** O watchdog cuida da vida dos agentes (batida em 10
min, tarefa morta, surdez, reinício, desistência) e da suspensão da máquina; o
`crypto-vigia`, do contêiner `unhealthy` e do processo inteiro fora do ar, de fora. O
alerta de silêncio cuida do resultado no banco: agente vivo que não grava candle ou não
avalia. Por rodar dentro do processo, não cobre processo parado nem notebook dormindo.

**Para provocar** (em `dry_run`): no 1d o prazo é de 26 h, longo demais para um teste. O
caminho rápido é trocar, na tela Configurações, o timeframe para `1m` (prazo de 16 min com
a folga padrão; em `dry_run` só muda o papel), esperar a carência de 10 min e cortar a
internet do notebook por uns 20 min: sai "Motor sem candle novo" no feed e no Radar, e ao
voltar a rede, "Fluxo do motor voltou". Pausar o coletor não serve (pausa não alerta).
Depois, volte o timeframe para `1d`.
