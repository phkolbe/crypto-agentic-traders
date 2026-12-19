# Segurança

Segurança aqui é tratada em camadas independentes. A premissa é que **qualquer
uma delas pode falhar** — por bug, descuido de configuração ou comportamento
inesperado do mercado — e as demais precisam segurar o prejuízo.

A premissa mais dura veio da experiência, e organiza o resto do documento: neste
projeto, **toda proteção perdida estava configurada**. O stop-loss era calculado,
gravado, exposto na API e nunca comparado com preço nenhum. O `.env` pedia ordem
máxima de 7 USDT enquanto o sistema operava com 50. O circuit breaker pausava o
agente que executaria o stop. Nos três casos o campo estava preenchido, o
dashboard mostrava o número, e a suíte passava.

Por isso duas regras valem para este documento inteiro:

1. **"Está configurado" não é "está agindo".** Onde há afirmação de proteção,
   deve haver a medição que a viu agir.
2. **Limitação omitida é tão ruim quanto limitação inventada.** A seção 12
   registra o escopo exato do stop, a seção 16 como cada correção foi provada, e a
   **[seção 17](#17-o-que-o-endurecimento-não-provou)** o que continua sem
   medição. Leia a 17 antes de confiar em qualquer número daqui.

---

## 1. Credenciais

### Ao criar as chaves na exchange

1. **Permissão de leitura + negociação apenas. NUNCA habilite saque/withdraw.**
   Esta é a única camada que a aplicação não consegue impor sozinha — e é a que
   limita o pior cenário possível de "perda total" para "perda do que estava na
   conta de trading".
2. **Whitelist de IP**, restrita ao IP desta máquina.
3. **Rotação periódica**, e imediata a qualquer suspeita de exposição.

### Whitelist de IP: o detalhe que mais morde

Restringir a chave a um IP é a segunda camada mais valiosa depois de negar
saque. Mas num IP **residencial e dinâmico** — o caso típico no Brasil — ele
muda sozinho: reinício do modem, renovação da concessão do provedor, ou nada
aparente.

Quando isso acontece, a falha é silenciosa e assimétrica:

- Os dados de mercado são **públicos** e continuam chegando. O dashboard segue
  atualizando preços, os agentes continuam com heartbeat verde, e nada na tela
  indica problema.
- Nenhuma ordem consegue mais sair. Se houver **posição aberta**, o sinal de
  fechamento é aprovado pelo Risk Manager e a ordem morre na exchange —
  **stop-loss e take-profit deixam de existir na prática.**

Ou seja: a proteção contra chave vazada cria uma janela em que a proteção contra
prejuízo não funciona. Por isso o sistema tem duas defesas específicas:

1. **`crypto-traders check` valida contra um endpoint autenticado.** A checagem
   de conectividade usa endpoints públicos, que funcionam mesmo com a chave
   bloqueada; sem a sonda autenticada o diagnóstico diria "tudo pronto" para um
   sistema incapaz de enviar uma ordem. Quando o acesso é negado, o comando
   imprime o IP de saída atual da máquina, que é o que resolve o caso na maioria
   das vezes.

2. **O Execution Agent reconhece esse erro especificamente** (`ApiAccessDenied`)
   e dispara alerta imediato dizendo que há risco de posição sem stop — em vez
   de registrar "ordem falhou" junto com um timeout de rede qualquer. O alerta
   sai **uma vez por incidente**, não por ordem: com o IP fora da whitelist toda
   ordem falha, e spam faz o operador ignorar justamente o aviso que importa. A
   recuperação também é anunciada.

Note que `-2015` na Binance ("Invalid API-key, IP, or permissions") é ambíguo por
natureza — cobre chave, IP e permissão na mesma mensagem. O sistema aponta o IP
como causa provável nesse código, mas não em `-2014` (formato da chave) nem em
`-1022` (assinatura), que são problemas da credencial e mandariam investigar o
lugar errado.

O `-2015` é reconhecido **pelo código**, não só pela classe de erro do ccxt
(auditoria de 09/11/2026): no ccxt 4.5.78, depois da primeira chamada autenticada
que deu certo, ele chega como `DDoSProtection` — que era tratado como limite de
taxa, retentado três vezes e registrado como falha comum, sem o alerta acima.

**A solução real é um IP de saída estável**: VPN pessoal com *exit node*
(Tailscale), IP fixo contratado, ou rodar numa VPS. Whitelist do bloco inteiro do
provedor não serve — autoriza milhares de clientes e esvazia a proteção.

### No sistema

- Chaves vivem apenas no `.env`, que está no `.gitignore`.
- São carregadas como `SecretStr` do Pydantic: o valor não aparece em `repr()`,
  em tracebacks nem em dumps de configuração.
- O logger tem um processador (`_redact_secrets`) que substitui por `***`
  qualquer campo cujo nome seja ou termine num nome de credencial (`password`,
  `_token`, `_secret`, `_api_key`, `database_url`, `dsn`…), inclusive dentro de
  dicts aninhados. É uma última linha de defesa: se um agente logar um dict de
  credenciais por descuido, nada vaza para o disco. O texto livre de exceções não
  é redigido.
- A chave da Coinbase (`COINBASE__API_KEY`, `COINBASE__API_SECRET`, CRYP-118) é
  criada **só com leitura**: nesta entrega ela lê a taxa da conta e nada mais, e a
  Coinbase opera só em `dry_run`, com broker de papel. Nenhuma ordem sai para a
  Coinbase; ligar ordem real lá é o caminho dos CRYP-106 a 112.
- A credencial da exchange só entra pelo nome **com prefixo** (`BINANCE__API_KEY`,
  `BINANCE_TESTNET__API_KEY`). Até 10/11/2026 o modelo da credencial lia o
  ambiente sozinho, sem prefixo: um `API_SECRET` de qualquer outra ferramenta
  preenchia ao mesmo tempo a chave real e a da testnet.
- Nenhuma chave é gravada no banco.

> **Nunca cole suas chaves em um chat, e-mail ou issue** — nem para configurar
> este sistema. Elas devem ser digitadas apenas no `.env` local.

---

### Modo "mar aberto": o que ele custa em segurança

Com `SYMBOLS` em branco o sistema **descobre os pares sozinho**, varrendo a
exchange e escolhendo os mais líquidos. É conveniente, e tem um preço que
precisa estar claro.

A **whitelist de ativos** era uma das camadas de proteção do plano original: uma
lista curta, aprovada por uma pessoa, que impedia o sistema de tocar em token
ilíquido ou desconhecido. No modo automático ela deixa de ser uma lista aprovada
a mão e passa a ser um **conjunto de critérios**. Isso é uma proteção mais fraca.

As compensações, todas objetivas:

| Filtro | Por quê |
|---|---|
| Volume mínimo em 24h | Dos 487 pares USDT da Binance, **312 movimentam menos de 1M/dia**. Neles a própria ordem move o preço. |
| Teto de pares | Sem teto, "mar aberto" vira dezenas de posições simultâneas. |
| Exclusão de stablecoins | USDC/USDT é o **maior volume** da Binance e o pior par possível aqui: o preço não anda, então todo sinal é ruído e toda operação é taxa. |
| Só mercados spot e ativos | Evita par deslistado ou de outro tipo. |

E o mais importante: **a lista descoberta vira a whitelist efetiva** e vai para
o `audit_log` a cada mudança. Em qualquer instante existe uma lista concreta e
inspecionável do que o sistema pode negociar — ela apenas deixou de ser digitada
a mão.

Com isso, as defesas que passam a carregar o peso são `RISK_MAX_OPEN_POSITIONS`,
`RISK_MAX_ASSET_EXPOSURE_PCT` e o tamanho máximo por ordem. **Revise esses três
antes de usar o modo automático.**

Não há filtro de "token alavancado" por sufixo, de propósito: procurar
`UP`/`DOWN`/`BULL`/`BEAR` no nome marca JUP (Jupiter), SYRUP e SUPER como
alavancados. Para excluir um ativo específico use **Ativos excluídos** em Configurações,
que é explícito e não erra.

---

## 2. Controle operacional (o Risk Manager)

Toda ordem passa por ele. As regras são cumulativas — basta uma violação para
rejeitar:

| Regra | Protege contra |
|---|---|
| Notional máximo por ordem (absoluto **e** % do portfólio) | Um bug de cálculo apostar o portfólio inteiro em uma operação |
| Notional mínimo | Ordens tão pequenas que a taxa consome o resultado |
| Whitelist de símbolo e de ativo | Operar um token ilíquido ou desconhecido |
| Exposição máxima por ativo | Concentração acidental depois de vários sinais na mesma direção |
| Máximo de posições abertas | Pulverização e perda de controle |
| Confiança mínima do sinal | Ruído da estratégia virando ordem |
| Cooldown por par | *Overtrading* — o mesmo sinal disparando repetidamente |
| Circuit breaker diário/semanal | Um dia ruim virar um mês ruim |

O circuit breaker mede **resultado de negociação** (`realized_pnl` +
`unrealized_pnl`), não patrimônio bruto, e a diferença não é teórica: comparando
patrimônio, um **saque** da conta é indistinguível de uma perda catastrófica —
tirar R$100 de uma conta de R$150 dispararia "perda diária de 67%" e pausaria
tudo, culpando um prejuízo que não existiu. O ensaio em `dry_run` encontrou isso
em três minutos, quando mudar o saldo simulado de 1000 para 150 disparou "perda
de 85%". O **depósito** de um ativo que já está na carteira também não move a
trava desde 09/11/2026: o excedente sem base de custo no histórico fica fora do
não realizado (antes, 1 BTC depositado sobre 1 BTC comprado dobrava a perda
contada). E a sustentação do realizado depois de excluir um lançamento manual só
vale para exclusão feita pela API (com o lançamento inteiro no `audit_log`) e só
até o que a venda apagada produzia.

A base do percentual é o **capital autorizado**, não o saldo total: com o portão
em R$150 sobre uma conta de R$650, medir contra 650 tornaria a trava quatro vezes
mais frouxa do que o configurado.

**Stop-loss e take-profit são calculados pelo Risk Manager**, não pela
estratégia. Uma estratégia nova, escrita meses depois, não tem como esquecer de
definir stop: ela nem participa dessa etapa.

> ⚠️ **Executados pelo sistema, não pela exchange.** O Risk Manager compara os
> níveis a cada snapshot e fecha a posição — ver [seção 12](#12-o-stop-loss-que-não-existia)
> para o escopo exato do que essa escolha cobre e do que não cobre. Até a
> descoberta do defeito, este documento afirmava que os níveis eram "anexados a
> toda posição": eram calculados e nunca comparados com preço nenhum. É o tipo de
> erro que um leitor não teria como pegar, porque o número aparecia no dashboard.

### Patrimônio pequeno demais para os limites

Uma combinação silenciosa e enganosa: carteira pequena com limites conservadores
faz o Risk Manager rejeitar **todo** sinal, e o sistema fica de pé com heartbeat
verde, dashboard atualizando e nenhuma operação — parecendo saudável.

Números reais: R$100 (~19 USDT) com os padrões de fábrica dá 2% = **39 centavos**
por ordem, abaixo do mínimo de 10 USDT e do próprio mínimo da Binance (5 USDT).
Nenhuma ordem sairia jamais. O menor patrimônio que funciona sem mexer em limite
é ~500 USDT (R$2.600).

Por isso `assess_sizing_feasibility` avalia o **melhor cenário possível** (carteira
toda em caixa, sem posição no ativo). Se nem assim uma ordem passa, nenhuma
passará, e isso aparece em três lugares: o `check` falha com código 1, o
orquestrador dispara alerta no primeiro snapshot, e o dashboard mostra uma faixa
vermelha no topo.

O alerta sai **uma vez por transição**, não a cada snapshot — o Portfolio Agent
produz um por minuto, e avisar sempre viraria ruído.

Detalhe que importa no diagnóstico: o gargalo nem sempre é o percentual por
ordem. Em R$100, mesmo subindo o **percentual máximo por ordem** para 55%, quem
travava era a **exposição máxima por ativo** (30%). A mensagem nomeia o limite
que de fato está travando, porque apontar o errado manda investigar em vão.

### Circuit breaker: o que ele pausa, e o que ele nunca pausa

Se o resultado de negociação cair além do limite configurado (diário ou semanal),
a trava dispara e um alerta é enviado. **O rearme é sempre manual**, nunca
automático por tempo: se o sistema perdeu dinheiro rápido o suficiente para
disparar a trava, a causa precisa ser entendida por uma pessoa antes de voltar.

**Este documento afirmava que "todos os agentes são pausados". Isso era verdade e
era um defeito grave.** `pause_all` pausava o Execution Agent, e é `pause_all`
que o circuit breaker chama — então a venda de proteção emitida pelo Risk Manager
ficava na fila do agente pausado, sem ninguém para executá-la, exatamente no
momento em que o mercado está caindo e o stop mais precisa sair. A trava de
proteção virava amplificador de prejuízo, e contrariava a assimetria de D4
("bloqueia abertura, nunca fechamento") no ponto onde ela mais importa.

Medido: com a execução ativa, uma posição 20% abaixo do preço médio produz **1
ordem `sell`**; com a execução pausada, **0 ordens** — a saída ficava na fila até
alguém retomar à mão.

O que `pause_all` faz hoje:

| Agente | Sob a trava | Por quê |
|---|---|---|
| Strategy | **pausado** | é a fonte de sinal novo; sem sinal não há abertura nova |
| Risk Manager | **pausado** (o laço de avaliação de sinal) | não avalia sinal novo, mas o caminho de proteção continua sendo chamado pelo orquestrador a cada snapshot |
| Execution | **continua rodando**, recusando `BUY` e aceitando `SELL` | pausá-lo desliga o stop-loss; a trava desce como *bloqueio de abertura*, não como pausa |
| Market Data | **continua rodando** | sem preço atualizado o dashboard congela e a trava perde a referência para saber quando seria seguro voltar |
| Portfolio | **continua rodando** | é ele que produz o snapshot que alimenta stop-loss e reavaliação da trava |

Pausar apenas o laço do Risk Manager não bastaria: ele impede que sinal **novo**
vire ordem, mas não alcança o pedido que **já foi publicado**. A caixa de entrada
da execução guarda esses pedidos de propósito, e o agente consome um por vez, com
ida ao banco e à exchange. Medido com broker lento e sem pausar nada à mão: uma
compra publicada ANTES da trava terminou preenchida DEPOIS dela. Por isso a trava
desce até a execução — como recusa de `Side.BUY`, nunca como pausa.

E a recusa é lida **duas vezes**, não uma. A primeira versão do bloqueio tinha
esse furo: `_execute` lia a trava e depois passava por dois `await` (gravar o
`PENDING` e enviar) antes de gastar dinheiro, e `pause_all` roda no MESMO event
loop — a trava podia armar durante a gravação e a compra saía. Medido em
2026-09-09, com a trava armada como último ato de `create_pending`: sequência
`['trava armada', 'ordem enviada']`, saldo com 0,001 BTC comprado **depois** do
disparo. A segunda leitura fica colada no `place_order`.

No dashboard, a execução sob trava aparece com `openings_blocked` preenchido, e
não como "pausada": `paused` seria sempre `False` e o operador não teria como ver
que a compra está barrada.

---

## 3. Execução

- **Idempotência**: cada ordem tem um `client_order_id` único, com constraint
  `UNIQUE` no banco e enviado à exchange. **O `clientOrderId` sozinho não impede a
  ordem dupla**: na Binance ele é único só entre ordens *abertas*, e uma MARKET
  preenche na hora. Até 09/11/2026 o envio passava pelo mesmo retry das leituras, e
  um timeout depois de a Binance aceitar reenviava a ordem — a segunda compra
  preenchia de novo. Hoje o envio **não é reenviado às cegas**: em desfecho incerto
  (timeout, `-1006`, 5xx, conexão caída) o adaptador consulta a ordem pelo
  `clientOrderId`; achou, registra o estado real; não achou ou não conseguiu
  consultar, a ordem fica `PENDING` com o alerta *desfecho desconhecido* e
  **não** é reenviada. Só se reenvia o que a Binance recusou na porta sem processar
  (429 com espera curta, e `-1021` depois de ressincronizar o relógio); **418 (IP
  banido) e 429 com `Retry-After` acima de 30 s não são reenviados**, porque
  reincidir alonga o ban, que derruba também a venda do stop. Prova:
  `tests/test_ordem_real_binance.py`, contra uma Binance dublada que deduplica só
  ordens abertas.
- **Grava antes de enviar**: a ordem nasce `PENDING` no banco *antes* da chamada
  à exchange. Se o processo morrer no meio, resta o rastro para reconciliar — em
  vez de uma ordem existindo na exchange e em lugar nenhum aqui.
- **Retry só no que faz sentido**: timeout e rate limit são retentados com
  backoff exponencial, respeitando o `Retry-After` (ban e espera longa não são
  retentados). Saldo insuficiente e ordem inválida sobem na hora —
  repetir não muda o resultado e só atrasa o diagnóstico.

### Os portões do último metro

Quatro recusas acontecem **dentro** do Execution Agent, depois de o Risk Manager
já ter aprovado. Existem porque garantia a montante não é portão: basta um
caminho novo publicando `OrderRequest` para a garantia deixar de valer, e os
quatro casos abaixo foram medidos como alcançáveis.

| Portão | Recusa | Assimétrico? |
|---|---|---|
| Ordem sem `risk_event_id` | não passou pelo guardião — não pode ser enviada | não |
| Abertura sem `stop_loss` | uma abertura desprotegida não sai | **sim** — fechamento não tem stop por construção, e barrar venda aqui mataria o próprio stop |
| Abertura com a trava armada | `BUY` recusado, `SELL` passa | **sim** — ver seção 2 |
| Ordem abaixo dos filtros da exchange | recusada **antes** de gravar `PENDING` | não |

As três primeiras recusas registram em `audit_log`. A quarta é a que mais importa
quando é uma **venda**: valor abaixo do `MIN_NOTIONAL` da Binance não é ordem
recusada, é **posição presa** — a saída de proteção não passa hoje nem nunca. Ela
gera um alerta próprio (`position_trapped`), e o alerta sai **uma vez por
episódio e por par**, não por ciclo: sem esse freio, poeira abaixo do mínimo
produzia um alerta por snapshot no aviso que menos pode ser ignorado. O registro
em `audit_log` continua a cada ciclo — o freio é do alerta, nunca do registro.

### Execução indisponível: para de proteger, então para de abrir

Antes do endurecimento, o estado mais incoerente do sistema era possível: no
MESMO ciclo em que ele declarava não conseguir **fechar** posição, seguia
deixando **abrir**. O Risk Manager aprovava compras, que se empilhavam na caixa
de entrada da execução para serem executadas quando ela voltasse — e, no estado
`ERROR` com a tarefa viva, executadas na hora. Medido no ciclo seguinte ao aviso
de posição exposta: `execution.filled side=buy quantity=0.001`.

A cada snapshot o orquestrador pergunta se a execução vai executar algo, e a
pergunta é "está agindo?", não "está configurada?". Cinco estados respondem que
não: agente ausente, watchdog desistiu dele, não está rodando, perdeu a
assinatura do tópico, está pausado, ou está em estado de erro. O caso `pausado`
foi o buraco medido — é o único que um clique produz, e um agente pausado tem
`is_running=True`, `deaf_topics=[]`, `last_error=None` e não está na lista de
desistidos. Parece saudável por todos os indicadores.

Havendo qualquer um desses estados, a abertura é bloqueada e um alerta de
posições desprotegidas é enviado. E a saída de proteção **não é emitida**: emitir
para uma fila que ninguém drena é pior que não emitir, porque o Risk Manager
trava o ativo para não vender duas vezes, o log registra `risk.protective_exit`
como se o stop tivesse agido, e a posição segue aberta e desprotegida em
silêncio.

O estado seguro não é "arrisca menos", é "não arrisca".

---

## 4. Modos de operação

O padrão de fábrica é `dry_run`: **nenhuma ordem sai da máquina**. Esquecer de
configurar algo resulta em simulação, nunca numa ordem real inesperada.

Ir para dinheiro real exige **duas** variáveis:

```dotenv
TRADING_MODE=live
LIVE_TRADING_CONFIRMED=true
```

Se só a primeira estiver ligada, a aplicação **se recusa a subir** com um erro
explicativo. Um caractere trocado não basta para começar a gastar.

O modo em vigor é gravado **em cada ordem e em cada trade** (coluna `mode`), então
o histórico nunca fica ambíguo sobre o que foi simulado e o que foi real.

### A coluna `mode` não bastava: ela precisa ser LIDA

O ensaio em `dry_run` roda contra o **mesmo banco** que será usado em LIVE. A
apuração do Portfolio Agent percorria todos os trades sem olhar a coluna `mode`,
e o efeito foi medido: uma compra de papel a 100 somada a uma compra real a 50 dá
preço médio 75. Como o preço médio é a **única** entrada do nível de stop, o Risk
Manager emitia venda a mercado — de dinheiro real — numa posição que não havia
perdido nada. Medido em `TRADING_MODE=live`: `medio=75 nivel=72.75 preco=50`.

Hoje a apuração considera **os trades do modo corrente, mais os `manual`**. As
duas metades importam:

- **Não é "ignorar papel".** Excluir `dry_run` sempre deixaria o ensaio — que
  roda AGORA — com toda posição sem preço médio, ou seja **sem stop nenhum**. O
  filtro é por modo corrente: em `dry_run` valem os trades de `dry_run`, em
  `live` valem os de `live`.
- **`manual` vale em todo modo.** Lançamento digitado em Operações não é um modo
  de execução: é operação **real** feita fora do sistema, pelo app da exchange. É
  justamente o caminho oferecido para dar base de custo — e portanto stop — a uma
  posição herdada. Se tivesse modo próprio, ficaria fora de toda apuração.

O trade descartado por modo **aparece** no `audit_log`
(`portfolio_trade_de_outro_modo`). A consulta que alimenta a apuração é
deliberadamente sem filtro: quem apura precisa VER o que vai descartar para
registrar o descarte. Filtrar na consulta deixaria o descarte invisível, que é
como este projeto perde proteção.

O mesmo vale para o retrato: `PortfolioSnapshotRepository.latest(mode)` recorta
por modo, porque usar o retrato do ensaio como referência do modo real seria a
contaminação do papel por outro caminho.

---

## 5. Auditoria

- `risk_events` guarda **toda** decisão do Risk Manager, com o motivo de cada
  rejeição. É a resposta a "por que o agente não operou?" — pergunta tão
  importante quanto a inversa.
- `signals` guarda os valores dos indicadores no instante da decisão, então
  qualquer trade pode ser explicado depois sem recalcular nada.
- `audit_log` é **append-only por contrato**: o repositório não expõe `update`
  nem `delete`. Mudança de limite de risco, pausa de agente e ativação de LIVE
  passam obrigatoriamente por lá.
- Log estruturado em JSON (`LOG_JSON=true`) para indexação e busca.

### "Append-only por contrato" não era append-only

Dois furos medidos, e a correção de cada um:

**1. `INSERT OR REPLACE` adulterava linha existente.** Não é `UPDATE`, então
passava pelo contrato do repositório e pelo gatilho de `UPDATE`. Hoje há gatilho
no banco, não só disciplina no repositório: `audit_log` recusa `UPDATE` e
`DELETE`, e `trades` recusa `UPDATE` e só aceita `DELETE` de lançamento manual.
Lançar e excluir mexem no preço médio, e portanto no stop: desde 09/11/2026 os dois
exigem `confirm` (a tela pede confirmação antes), o lançamento é conferido contra o
preço corrente do par (fora de ±20% devolve 409 e só passa com o campo explícito
`aceitar_preco_fora_do_mercado`), a data precisa de fuso e não pode estar no
futuro, e a exclusão guarda no `audit_log` o lançamento inteiro.

**2. A barreira que protegia os gatilhos era regex sobre o texto do comando** — e
regex perde essa corrida sempre, porque a próxima grafia sempre existe. Medido,
três grafias que passavam: comentário no meio (`DROP/**/TRIGGER x` e
`DROP--x\nTRIGGER x`, que são espaço em branco para o parser e não para a regex)
e pragma qualificado por schema (`PRAGMA main.writable_schema=ON`, que apaga o
gatilho sem escrever a palavra TRIGGER em lugar nenhum).

A defesa saiu do texto e desceu para o **driver**: o autorizador do SQLite
(`sqlite3_set_authorizer`) é consultado ao PREPARAR cada comando, depois do
parser, e recebe o que o comando **faz** — ação, objeto, valor. As três grafias
de `DROP TRIGGER` acima chegam **idênticas**
(`SQLITE_DROP_TRIGGER, 'audit_log_sem_update', 'audit_log'`), e
`PRAGMA main.writable_schema=ON` chega igual a `PRAGMA writable_schema=ON`.
Deixou de haver grafia a adivinhar.

> **Limitação conhecida, e ela é grande: não há trilha à prova de código hostil
> dentro deste processo.** Medido, em uma linha e sem SQL nenhum:
> `conexao.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)` desliga os
> gatilhos e o `UPDATE` em tabela protegida passa. Não há comando para casar nem
> ação para o autorizador ver — `setconfig` não é SQL. O mesmo vale para
> `set_authorizer(None)` e para abrir uma conexão própria com o arquivo.
>
> Isso é escolha de arquitetura, não descuido: enquanto o banco for um arquivo
> SQLite aberto por este processo, **quem roda dentro dele é dono do schema**.
> Fechar exigiria separação de privilégio — usuário de banco sem DDL, que só o
> PostgreSQL oferece, ou append remoto fora deste processo.
>
> O que o autorizador fecha, e fecha de verdade, é o que estava aberto: SQL cru
> vindo da aplicação por acidente ou por caminho esquecido, **em qualquer
> grafia**.

---

## 6. Canais de alerta

Dois canais, cada um com liga/desliga próprio na tela **Notificações**: e-mail
(SMTP) e WhatsApp (Meta Cloud API).

A divisão entre os dois lugares de configuração é deliberada:

- **Segredos ficam só no `.env`** — senha de SMTP e token da Meta. Credencial em
  banco contraria a premissa do projeto: um backup do banco é um arquivo que
  circula, e se ele carregasse credenciais, um histórico de negociações vazado
  viraria também um acesso vazado ao seu e-mail e ao seu WhatsApp.
- **Preferências ficam no banco** e são editáveis pela interface — ligar cada
  canal e para onde enviar. A API nunca devolve segredo: informa apenas se está
  presente e, quando não, quais variáveis faltam.

Ligar um canal sem destinatário é recusado. Um canal "ligado" que nunca entrega
é pior que um desligado, porque cria a impressão de cobertura.

**Sobre o WhatsApp:** alertas são mensagens proativas e raras, então nunca existe
uma sessão de 24h aberta — e sem sessão o WhatsApp só aceita **template
aprovado**, nunca texto livre. É preciso criar no Meta for Developers um template
de categoria "utility" com dois parâmetros no corpo. A aplicação limpa quebras de
linha e tabs antes de enviar, porque a Meta rejeita parâmetros com eles — e um
alerta bem escrito tem exatamente isso.

Use o botão **Enviar teste** depois de configurar. O objetivo é não descobrir que
a notificação não funciona justamente no dia em que o circuit breaker dispara.

Desde 09/11/2026:

- o SMTP **verifica o certificado** do servidor (STARTTLS com contexto padrão; porta
  465 usa TLS desde o início) — antes a senha podia ir para um intermediário;
- canal ligado sem segredo ou sem destinatário deixa erro no log
  (`notification.sem_entrega`), e toda falha de entrega vira ERROR
  `orchestrator.alert_delivery_failed` e aparece em `/api/health` (`alert_delivery`);
- **sem banco o alerta ainda sai**: os destinatários são lidos com prazo de 5 s; se
  o Postgres não responde, vale a última configuração lida, e se o processo nunca
  leu, `ALERTA_EMAIL_RESERVA`/`ALERTA_WHATSAPP_RESERVA` do ambiente. Antes, banco
  fora = nenhum aviso, justamente quando mais se precisa dele.

---

## 7. Infraestrutura local

- No desenvolvimento a API escuta **apenas em `127.0.0.1`**. O default nunca é
  `0.0.0.0`.
- Em produção (`implantacao/producao/`) ela escuta na rede interna `crypto-prd`, e
  o portão aceita o cabeçalho `Tailscale-User-Login` **só de conexões vindas do
  contêiner do Tailscale** (`ACESSO_PROXY_TAILSCALE`). Até 09/11/2026 o portão
  conferia só o cabeçalho, e qualquer processo do host ou contêiner dessa rede o
  forjava. Os contêineres rodam sem `NET_RAW` (não forjam pacote com o IP de
  outro), o uvicorn ignora `X-Forwarded-For` (`proxy_headers=False`), e o
  `implantar.sh` confere o 403 com login forjado de dentro do contêiner.
- Os serviços do `docker-compose.yml` publicam portas com prefixo `127.0.0.1:`,
  então nem o Postgres nem o Redis ficam acessíveis na rede local.
- CORS restrito à origem do dashboard. Com o portão ligado, a trava de origem
  aceita **só** `CORS_ORIGINS` — sem a exceção de loopback do desenvolvimento.
- Para acessar o dashboard remotamente, use **VPN pessoal (Tailscale)** — nunca
  abra portas no roteador.
- **Backup do banco**: o histórico de negociações é dado sensível e é o que
  sustenta a apuração fiscal. Em produção, `backup.sh` diário (dumps 0600, pasta
  0700), falha avisada pelo journal e por `VIGIA_URL/fail`; **cópia fora do
  servidor (restic) é passo obrigatório antes do `live`**; e a restauração tem
  ensaio (`restaurar.sh --ensaio`, num database descartável) e procedimento real
  (`--confirmar`, numa transação, com o estado anterior guardado).

---

## 8. Rodar LIVE com carteira pequena

É possível, mas exige entender dois mínimos que se somam.

**O seu**, `RISK_MIN_ORDER_NOTIONAL`, e **o da exchange**, que na Binance são
dois: um valor mínimo por ordem (5 USDT na maioria dos pares spot) e um passo de
lote (`stepSize`) para o qual a quantidade é **truncada** antes do envio.

A armadilha está na ordem em que isso acontece. O ccxt trunca a quantidade, e só
então a Binance aplica o valor mínimo sobre o resultado. Em BTC/USDT o passo é
0,00001 e, a 79 mil, cada passo vale ~0,79 USDT — uma ordem mirando 5,50 vira
0,00006 BTC = **4,74 USDT** e é recusada. O mesmo valor passa tranquilo em ETH,
SOL ou DOGE, cujos passos são finos em relação ao preço.

Por isso o `check` simula a ordem contra os filtros reais de cada par:

```
Filtros da exchange (ordem de 5.50 USDT):
  NAO BTC/USDT          5.50 ->    4.75 USDT   (minimo da exchange: 5.0)
  OK  ETH/USDT          5.50 ->    5.47 USDT   (minimo da exchange: 5.0)
```

E falha com código 1, sugerindo o valor que funcionaria — com uma folga de um
passo, porque o preço se move entre a decisão e o envio, e uma ordem exatamente
na fronteira é rejeitada por qualquer variação contrária.

### Configuração validada para ~R$100 (19 USDT)

Na tela **Risco** (não no `.env` — ver seção 14):

| Limite | Valor |
|---|---|
| Valor máximo por ordem | 7 USDT |
| Máximo por ordem (% do portfólio) | 0,35 |
| Exposição máxima por ativo | 0,40 |
| Máximo de posições abertas | 2 |
| Valor mínimo por ordem | 6 USDT |
| Circuit breaker diário | 0,08 |

Ordem resultante: 6,75 USDT, que sobrevive ao arredondamento em BTC (6,33), ETH
(6,71) e SOL (6,73). O limite diário sobe para 8% porque, com ~70% da carteira
aplicada, uma queda normal do mercado dispararia o circuit breaker quase todo dia
em 5%.

### O que essa configuração custa

Não é pouco, e precisa estar explícito:

- **Concentração.** 35% da carteira num único ativo por operação, no máximo 2
  posições. A diversificação deixa de existir.
- **As taxas passam a pesar.** 0,1% por lado. Numa ordem de 6,75 são ~0,0135 USDT
  por ida e volta; a ~40 operações no mês, isso é **~2,8% do patrimônio só em
  taxa**, antes de qualquer resultado.
- **O resultado não significa nada estatisticamente.** Poucas operações medem a
  direção do mercado e sorte, não a qualidade da estratégia. O risco real não é
  perder o valor — é ter um ganho por acaso e concluir que o sistema funciona.

O que R$100 em live realmente valida é a **integração**: chave, IP, filtros da
exchange e preenchimento real. O **testnet** entrega exatamente isso de graça —
se o objetivo é validar o encanamento, use testnet primeiro.

---

## 9. Seleção de sinais: mecanismo pronto, desligado por evidência

Com muitos pares monitorados, sinais concorrem pelas mesmas vagas de posição.
Atender por ordem de chegada é arbitrário — num teste de 16 pares em 15m, **369
sinais foram rejeitados por "posições abertas (3/3)"**, descartados sem qualquer
comparação de qualidade.

`RiskEngine.evaluate_batch` resolve isso: junta os sinais concorrentes, avalia
**fechamentos primeiro** (fechar libera caixa e vaga, e travar a saída é a
armadilha que o sistema evita em todas as camadas) e depois as **aberturas por
confiança decrescente**, simulando cada aprovação para que a próxima veja o
caixa já consumido. **Entre lotes** — e com a janela em 0, o padrão, cada sinal é
um lote — o Risk Manager reserva as compras **e as vendas** que publicou até o
retrato da carteira mostrá-las (ou a ordem terminar sem preencher); a venda reserva
só a quantidade, para um segundo FLAT não vender o mesmo saldo, e o cooldown vale
para cada par do lote (até 10/11/2026, só para o primeiro). Até 09/11/2026 isso não existia:
três compras no mesmo fechamento enxergavam o mesmo caixa e estouravam o capital
autorizado e a exposição por ativo.

**E a medição não sustentou o ganho.** Ligado, o resultado piorou em 8 de 10
combinações testadas (4h, 5 e 16 pares BRL). A causa aparece ao correlacionar a
confiança de entrada com o PnL realizado:

| Estratégia | Correlação | Operações |
|---|---|---|
| ma_crossover | −0,09 | 92 |
| rsi_reversion | **−0,65** | 15 |
| macd_trend | +0,06 | 121 |
| todas as 4 | +0,05 | 198 |

A `confidence` das estratégias é heurística inventada — separação das médias,
profundidade do RSI, momento do MACD — e nunca foi validada como preditiva.
Ordenar por ela ordena por ruído.

O `rsi_reversion` é o caso instrutivo: a confiança cresce com a profundidade da
sobrevenda, mas cair mais fundo indica tendência de baixa mais forte.
Economicamente o sinal do coeficiente está invertido. Com 15 operações a
amostra é pequena para afirmar, mas é forte o suficiente para não usar.

Por isso `SIGNAL_BATCH_WINDOW_SECONDS=0` é o padrão: **o mecanismo existe, a
métrica que ele ordena não.** Ligá-lo faz sentido depois de construir uma medida
de qualidade validada contra resultado — não antes.

---

## 10. Filtro de regime por MVRV Z-Score

> **Todos os números desta seção foram refeitos** depois da descoberta de que o
> backtest não executava stop-loss. Ver seção 12.

**MVRV** = Market Value to Realized Value. O Z-Score normaliza a diferença entre
a capitalização e o preço médio que o mercado pagou, pelo desvio da
capitalização. Alto = lucro não realizado grande (historicamente perto de topo);
negativo = mercado agregado no prejuízo (historicamente fundo).

Três diferenças em relação aos indicadores de preço, e todas mudam o uso:

1. **É do Bitcoin.** Não existe MVRV por par. Serve como leitura do regime do
   mercado inteiro, apostando na correlação do resto com o BTC.
2. **É lento.** Move-se em meses. Em 4h é praticamente constante, então não gera
   sinal de entrada — serve de filtro.
3. **Não vem da exchange.** Depende de provedor externo, cacheado em
   `onchain_metrics`. Desde 13/12/2026 (CRYP-120) é a **Coin Metrics Community API**
   (gratuita, sem chave, uso não comercial com atribuição): capitalização de mercado
   e MVRV diários desde 2010, de onde o sistema calcula o Z-Score (realizada =
   mercado ÷ MVRV; desvio expansivo). Guarda os dias a partir de 08/09/2022, a
   janela em que o percentil foi calibrado. A fonte anterior, o `bitcoin-data.com`,
   passou em 11/09/2026 a entregar a série com 7 dias de atraso no plano gratuito,
   e com o limite de 3 dias abaixo a série estava sempre velha. O Z-Score calculado
   da Coin Metrics bate com o dele (correlação 1,0 em 1455 dias).

### Por que percentil e não o limiar clássico

A literatura cita `z > 7` como topo. Nos 4 anos de série disponíveis o **máximo
foi 3,35**, e não houve um único dia acima de 4. Um filtro no limiar clássico
ficaria inerte para sempre. O sistema usa **percentil da história observada**.

O custo dessa escolha: percentil é relativo à amostra. Se a série cobrisse só um
mercado de baixa, "caro" ali poderia ser barato em termos absolutos.

### O que a medição mostra, com stop funcionando

1d, 16 pares BRL, 998 dias, stop 3% / alvo 6%. Comprar e segurar: **−37,37%**.

| Estratégia | MVRV desligado | MVRV ≤ 40% | Queda desligado | Queda ≤ 40% |
|---|---|---|---|---|
| rsi_reversion | −16,39% | −5,40% | 20,5% | 10,1% |
| ma_crossover | **+6,91%** | +5,15% | 7,7% | **4,7%** |
| macd_trend | −6,07% | −0,24% | 11,2% | 2,4% |
| as três juntas | −16,66% | −4,62% | 23,8% | 11,2% |

Olhando só esta tabela, o filtro melhora quase tudo. **Mas a tabela engana**, e o
teste por janelas mostra por quê:

| Estratégia | MVRV | Janela 1 (2023-12→2024-11) | Janela 2 | Janela 3 |
|---|---|---|---|---|
| ma_crossover | desligado | +4,39% | +2,03% | +4,80% |
| ma_crossover | ≤ 40% | **0,00%** | **0,00%** | +4,80% |
| as três | desligado | −2,60% | −1,04% | −1,17% |
| as três | ≤ 40% | **0,00%** | **0,00%** | −1,94% |

**Zero por cento com zero de queda significa que o filtro bloqueou TODAS as
entradas.** Em dois terços do período o sistema não operou nenhuma vez. O
percentil é calculado só com o passado, e em 2024 o MVRV subia — ficava quase
sempre acima do percentil 40.

Ou seja: o ganho aparente do filtro na janela inteira é, em boa parte, **o ganho
de não ter operado**. Isso não é uma estratégia melhor; é abstenção. E na janela 1
custou caro: o mercado deu +24,2% e o sistema ficou de fora inteiro.

Em 4h (166 dias) o filtro quase não age e nada fica positivo, exceto
`macd_trend` com +1,67% — contra +13,3% do comprar e segurar.

`RISK_MVRV_MAX_PERCENTILE=1.0` (desligado) é o padrão. Ligá-lo em 0,40 nesta
configuração equivale, na prática, a **desligar o sistema** na maior parte do
tempo. Se é isso que se quer, desligar é mais honesto e mais barato.

Nunca bloqueia fechamento: o indicador diz "está caro", não "fique preso".
E dado ausente não bloqueia nada — sem o provedor, o sistema volta ao
comportamento sem filtro, que é o estado conhecido e testado. **Dado velho conta
como ausente** desde 09/11/2026: com o último ponto mais antigo que 3 dias, a
leitura vira `None` e sai o alerta `mvrv_stale` (uma vez por episódio, só com o
filtro ligado). Com o filtro desligado não há notificação, mas a tela **Status** abre
um aviso "Série MVRV parada" com a data do último ponto (CRYP-120). Antes, com o provedor fora do ar, o último percentil seguia valendo
por semanas.

### A série não pode congelar

O dado é buscado no start e atualizado a cada 12h por uma tarefa própria do
orquestrador. Sem essa tarefa a série parava no dia da subida e o filtro seguiria
respondendo com o percentil daquele dia por semanas. Dado velho que parece atual é
pior que dado nenhum: o `None` ao menos desliga o filtro de forma visível no log.

---

## 11. Três filtros de regime medidos, três desligados

O projeto testou três formas de "não operar quando o mercado está errado". Nenhuma
sobreviveu ao teste fora da janela. O padrão vale mais que os três resultados
somados, e está aqui para não ser refeito.

| Filtro | O que prometia | O que a medição deu |
|---|---|---|
| Seleção por confiança | escolher o melhor sinal da rajada | pior em 8 de 10 janelas |
| MVRV Z-Score | não comprar mercado caro | bloqueou **tudo** em 2 de 3 janelas |
| Fear & Greed | não comprar em euforia (ou em pânico) | ver abaixo |

### Fear & Greed: por que não entrou

O índice (alternative.me, o mesmo que a Binance exibe) tem 3.139 dias de
histórico, faixa completa de 5 a 95, e move 4,2 pontos por dia — 3,4× mais rápido
que o MVRV em fração da faixa. Isso o tornava promissor: ao contrário do MVRV, ele
não ficaria inerte por anos, e a escala 0–100 é absoluta e interpretável.

Testado nas **duas** direções sobre `ma_crossover`, 1d, 998 dias (base sem filtro:
+9,84%):

| Limiar | Não compre na ganância | Não compre no medo |
|---|---|---|
| percentil 90 | +9,89% | +6,80% |
| **percentil 80** | **+13,40%** | **+15,45%** |
| percentil 70 | +2,69% | +11,81% |
| percentil 60 | +8,91% | +5,03% |
| percentil 50 | +1,64% | +7,61% |
| percentil 40 | +3,99% | +0,32% |
| percentil 30 | −1,74% | +6,53% |

**Duas coisas condenam o resultado, e nenhuma delas é o valor de um número.**

**Primeiro: as duas regras opostas "funcionam" no mesmo limiar.** "Não compre
quando há ganância" dá +13,40% e "não compre quando há medo" dá +15,45%, ambas no
percentil 80. Regras contraditórias não podem estar capturando o mesmo efeito
real. O que variou foi *quais* operações específicas saíram — por sorte, não por
regime.

**Segundo: a resposta não é monótona.** Apertando o filtro: +9,89%, +13,40%,
+2,69%, +8,91%, +1,64%, +3,99%, −1,74%. Um efeito de regime seria aproximadamente
monótono — protegeria progressivamente mais, custando progressivamente mais
retorno. Este pula 12 pontos percentuais sem padrão.

E o teste fora da janela fecha:

| Configuração | Janela 1 | Janela 2 | Janela 3 | Soma |
|---|---|---|---|---|
| Sem filtro | +3,72% | +1,34% | +9,30% | 14,36% |
| Não compre na ganância (>73) | +1,43% | +1,83% | +10,34% | 13,60% |
| Não compre no medo (<30) | **+3,72%** | **+1,34%** | +12,65% | 17,70% |

"Não compre no medo" é **idêntico à base nas janelas 1 e 2** — o filtro nunca
disparou. Todo o ganho aparente vem da janela 3. É o mesmo desenho do MVRV: parece
melhorar no agregado porque agiu uma vez, e não agiu nas outras duas.

Uma ressalva honesta: na janela 3 (mercado caindo 20,8%) esse filtro cortou a
queda de 6,0% para 3,0% e metade das operações. Pode ser proteção real em mercado
de baixa — mas com uma única janela de baixa não há como distinguir isso de ter
bloqueado as operações certas por acaso. Testar essa hipótese exigiria mais
períodos de baixa do que a série disponível oferece.

### O que o padrão sugere

Três indicadores, três direções, sempre o mesmo desfecho: o filtro melhora a
janela onde foi escolhido e não replica. O que **de fato** reduziu queda de forma
consistente nas três janelas foi o stop-loss — que não é filtro de regime, é
limite por operação. Vale registrar para a próxima vez que um índice novo
parecer promissor.

---

## 12. O stop-loss que não existia

Durante todo o desenvolvimento, `stop_loss` e `take_profit` foram calculados pelo
Risk Manager, gravados na ordem, persistidos no banco e expostos na API — e
**nunca comparados com preço nenhum**.

Nem no backtest, nem em produção.

### Como isso passou

Um parâmetro inerte não falha. A suíte inteira passava. O `check` dizia "tudo
pronto". O dashboard mostrava os níveis. A única coisa que denunciou foi uma
varredura de 768 combinações para responder outra pergunta, em que mudar
`stop_loss_pct` não alterou **um único** resultado: 480 de 480 pares idênticos.

Testar que um valor é gravado não testa que ele é usado.

### O que isso invalidou

Todas as quedas máximas já medidas eram o retrato de um sistema **sem** stop —
justamente o número que o stop existe para limitar. Com a execução funcionando,
os mesmos dados dão outra resposta:

| Estratégia | Retorno antes → depois | Queda antes → depois |
|---|---|---|
| rsi_reversion | +40,55% → **−16,39%** | 40,5% → **20,5%** |
| ma_crossover | −5,24% → **+6,91%** | 44,3% → **7,7%** |
| macd_trend | +39,53% → **−6,07%** | 26,8% → **11,2%** |
| as três juntas | −8,95% → −16,66% | 46,4% → **23,8%** |

O stop corta a queda pela metade ou mais em todos os casos — e destrói os dois
resultados que pareciam bons. O `+40,55%` do `rsi_reversion` vinha de atravessar
quedas de 40% até a recuperação. Com stop, você sai no fundo e não participa da
volta. Essa troca é real, não é bug: **o stop compra menos queda com menos
retorno**, e os `+40%` nunca foram alcançáveis por quem usa stop.

Só o `ma_crossover` melhorou, e é hoje o único resultado consistente do projeto:
+4,39%, +2,03% e +4,80% nas três janelas, com quedas de 3,5%, 3,8% e 4,4%.

### Abrir a carteira: o que custa aplicar 100% em vez de 45%

A configuração medida acima usava 3 posições de 15% — no máximo 45% do capital
aplicado, com 55% sempre em caixa. Com o limite de posições removido (D19), o
caixa passa a ser o único freio e a carteira enche em 7 posições.

Medido, `ma_crossover` em 1d sobre a janela inteira:

| Posições | Retorno | Queda máxima | Oper/mês | Taxa/mês |
|---|---|---|---|---|
| 3 | +6,91% | **7,7%** | 12 | 0,18% |
| 5 | **+10,80%** | 8,0% | 15 | 0,23% |
| 7 | +9,84% | 8,9% | 16 | 0,24% |
| sem limite | +9,84% | 8,9% | 16 | 0,24% |

Duas confirmações mecânicas: "sem limite" dá exatamente o mesmo que 7 posições,
porque é onde o caixa acaba; e 3 posições com teto de R$25 dá exatamente o mesmo
que 3 posições sem teto, porque em R$150 os 15% valem R$22,50 e o teto nunca
chegava a limitar.

**O que as três janelas mostram, e a janela inteira esconde:**

| Janela | 3 posições | Sem limite | Comprar e segurar |
|---|---|---|---|
| 1 (2023-12→2024-11) | +4,39% (queda 3,5%) | +3,72% (**6,2%**) | +24,2% |
| 2 (2024-11→2025-10) | +2,03% (3,8%) | +1,34% (**5,6%**) | −1,8% |
| 3 (2025-10→2026-09) | +4,80% (4,4%) | **+9,30%** (6,0%) | −20,8% |

Abrir a carteira **aumenta a queda máxima nas três janelas** — de 3,5–4,4% para
5,6–6,2%, cerca de 50% mais. O retorno melhora em **uma** das três, e o ganho de
+2,9 pp na janela inteira vem inteiro dessa janela.

Ambas as configurações seguem positivas nas três janelas, o que é o resultado
robusto e vale para as duas. A escolha entre elas é sobre quanto capital ocioso
se aceita: mais aplicado rendeu mais no agregado, e oscilou mais sempre.

Nota de disciplina: **5 posições foi o melhor número da janela inteira**, com
retorno maior e queda menor que "sem limite". Não é motivo para configurar 5 — é
uma janela, e este projeto já registrou duas vezes o custo de escolher parâmetro
pelo melhor resultado de uma janela (seção 11). O único efeito consistente
nas três é que mais posições aumentam a queda.

### As outras estratégias, na configuração vigente

| Estratégia | Retorno | Queda | Acerto |
|---|---|---|---|
| ma_crossover | **+9,84%** | 8,9% | 38% |
| macd_trend | −4,21% | 12,4% | 33% |
| rsi_reversion | −20,16% | 24,9% | 26% |
| as três juntas | −15,90% | 24,5% | 33% |

`ma_crossover` isolado continua sendo a única escolha que a medição sustenta.

### Stop mais apertado foi melhor, não pior

Contraintuitivo e consistente nas três estratégias medidas:

| Estratégia | stop 2% | stop 5% | stop 15% |
|---|---|---|---|
| rsi_reversion | −13,39% | −24,17% | −36,91% |
| macd_trend | −6,09% | −11,34% | −21,08% |
| as três juntas | −19,31% | −34,87% | −34,84% |

Stop largo deixa a perda correr e ainda aumenta a queda máxima. Piora nos dois
eixos ao mesmo tempo.

### Em produção: o escopo exato do stop em software

Esta é a seção mais importante do documento, e a que mais mudou. Ela responde uma
pergunta só: **em que situações uma posição aberta fica sem stop?**

> Este documento já esteve errado sobre isso duas vezes, e as duas custaram. Da
> primeira, afirmava que os níveis eram "anexados a toda posição" — eram
> calculados e nunca comparados com preço nenhum. Da segunda, a lista de
> limitações abaixo estava **incompleta**: faltava justamente o caso em que a
> trava de proteção bloqueava o fechamento (ver seção 2). Documentação errada
> sobre proteção é pior que ausência de documentação, porque ela encerra a
> investigação.

**O que existe.** O Risk Manager compara cada posição aberta contra os níveis a
cada snapshot do portfólio (60s por padrão) e emite o fechamento a mercado quando
rompem. O nível vem do **preço médio** da posição, reconstruído do histórico de
trades — o que inclui lançamentos manuais. Uma posição comprada fora do sistema
também passa a ser protegida: o Risk Manager guarda a carteira, não apenas as
ordens que ele originou. Toda saída de proteção grava uma linha em `risk_events`
**antes** de a ordem ser publicada; enquanto o `risk_event_id` era um texto
montado na hora (`"protecao-stop_loss-BTC"`), dinheiro real saía da posição sem
nenhum registro de risco.

`ccxt_adapter.place_order` continua sem enviar `stopPrice` nem OCO: a proteção é
inteiramente do lado do sistema. Não há trava impedindo o LIVE — a decisão de
subir com as limitações abaixo é do operador, e este é o registro dela.

#### Contra qual preço o stop é comparado (corrigido em 04/11/2026)

**Até 04/11/2026 o "a cada 60s" acima era falso.** O preço comparado com o stop
era o fechamento do último candle **fechado** do timeframe da estratégia — com
`1d`, ele andava uma vez por dia. O stop de 3% só podia agir no fechamento
diário, e o broker de papel executava no mesmo preço velho: o dry_run comprou XRP
a 1,2957 (fechamento da véspera) com o mercado a 1,3962 e registrou um "take
profit" de +7,7% 38 segundos depois, que nunca existiu. O histórico do dry_run até
essa data foi arquivado por isso (`data/arquivo/`, ver `andamento` no cofre).

Como funciona agora:

- O Market Data lê o **ticker** de todos os pares a cada ciclo (60s), numa chamada
  só; se o lote falhar (um par deslistado derruba o lote inteiro no ccxt), lê par a
  par, para um símbolo ruim não cegar os outros. Também lê, par a par, o ticker
  das **posições com preço médio cujo par saiu da lista** (revarredura ou edição
  de `SYMBOLS`): a lista define o que se pode abrir, não o que se protege. Até
  09/11/2026 esses ativos ficavam sem stop e sem aviso.
- **Stop, alvo e dimensionamento da ordem** usam só o preço corrente **recente**
  (até 3 ciclos, mínimo 3 min). Sem ele, o par fica **sem avaliação** e o operador
  recebe o alerta *"Sem preço corrente"* (do Market Data) e *"Stop-loss sem
  avaliação"* (do Risk Manager, uma vez por transição). Uma **compra** sem preço
  recente é recusada; a saída da estratégia ainda usa o preço do sinal. Nunca se
  volta ao fechamento do candle para stop, alvo ou tamanho de compra:
  o preço médio veio de uma execução no mercado, e comparar com o fechamento diário
  vendia por engano (o crítico mediu: médio 1,3969, fechamento 1,2957 abaixo do
  stop 1,3550, venda fantasma após 4 min sem ticker).
- Salto de mais de 3× numa leitura só fica **suspeito** e só vale se uma leitura
  seguinte, dentro da idade máxima do preço, ficar a menos de 3× da suspeita (o
  suspeito mais velho expira): um decimal trocado não dispara stop, e um colapso
  de verdade (que persiste) entra um ciclo depois em vez de ser mascarado. A idade
  do preço é medida pelo **carimbo da exchange** no ticker, não pela hora de
  recebimento (desde 10/11/2026).
- A valorização da carteira e o broker de papel usam o último preço de mercado
  aceito (mesmo velho); o fechamento do candle só quando nunca houve ticker.
- O candle continua sendo o que a **estratégia** lê.

Provas: `tests/test_preco_corrente.py` (cada defeito, com contraprova) e
`tests/test_cenarios.py` (o sistema inteiro contra um mercado simulado).

#### As limitações, conferidas uma por uma

| Cenário | Stop em software | OCO na exchange | Estado |
|---|---|---|---|
| Oscilação de mercado dentro do horizonte de 60s | ✔ | ✔ | cobre, e é o caso para o qual foi feito |
| Pavio que rompe e volta **dentro** do intervalo de 60s | ✘ | ✔ | continua valendo |
| Processo morre / máquina suspende ou reinicia | ✘ | ✔ | continua valendo — agora **visível** na subida seguinte |
| Perda de acesso à API (IP mudou) | ✘ | ✔ | continua valendo — agora **não emite** saída fantasma e bloqueia abertura |
| Circuit breaker disparado | ~~✘~~ **✔** | ✔ | **corrigido**: era o caso mais grave e não estava listado |
| Posição sem preço médio | ✘ | ✘ | limitação nova nesta lista (não é nova no sistema) |
| Poeira abaixo do mínimo da exchange | ✘ | ✘ | limitação nova nesta lista |
| Ordem de proteção emitida e sem desfecho | ✘ | — | limitação nova nesta lista |
| Exchange sem preço corrente do par por mais de 3 min | ✘ | ✔ | sem avaliação **e com alerta** (antes: comparava com o fechamento diário) |

**Contagem, para não haver dúvida: sete limitações valem hoje** (linhas 2 a 4 e 6
a 9). A primeira linha é o que o stop cobre; a quinta é a que foi fechada.

Uma que **deixou** de ser limitação e vale registrar, porque o botão continua na
tela: **pausar o agente de execução pela interface** não desliga mais o stop.
Aquele clique é redirecionado para o bloqueio de abertura, exatamente como a trava
do circuit breaker.

Medido antes dessa conversão, pausando pela própria rota da interface e entregando
um snapshot com posição 20% abaixo do preço médio: **zero ordens enviadas**, a
trava de saída presa em `{'BTC'}` para sempre, e o alerta ao dono dizendo
*"Stop-loss acionado… Posição fechada"*. O sistema afirmava ter protegido uma
posição que seguia aberta. É o que o operador pede ao pausar a execução — parar de
operar — entregue de uma forma que ninguém pediria: uma carteira sem stop.

E retomar a execução **não** desarma o circuit breaker por porta lateral: com a
trava armada, liberar a abertura aqui seria o mesmo desarme com outro nome, e é
recusado com registro no log. A abertura só volta com o rearme manual. Desde
09/11/2026 o "retomar tudo" também recusa com a trava armada — a regra está no
orquestrador, não só na rota —, e a tela desabilita o retomar mostrando o motivo.

O detalhe de cada linha que não é óbvia:

**Pavio dentro do intervalo.** Uma queda que desce abaixo do stop e volta antes do
próximo snapshot passa batida. O backtest lê a mínima do candle, mas desde
09/11/2026 só dispara o stop se o pavio passar 0,15% do nível, o que reproduz o
ticker de 60 s na média medida (ver "As convenções do backtest").

**Processo morre.** Proteção que depende do processo estar vivo cobre mercado, não
infraestrutura. O que mudou não é a proteção, é a **visibilidade**: se o último
registro de ciclo de vida no `audit_log` é uma subida sem parada correspondente, a
subida seguinte denuncia que a execução anterior foi derrubada e envia alerta. Um
processo que morre em silêncio era indistinguível de um que nunca subiu. Manter a
árvore de processos viva é trabalho de sistema operacional, e **não existe
ainda** — ver seção 17.

**Perda de acesso à API.** A seção 1 descreve o cenário: IP residencial troca, os
dados públicos continuam chegando, os heartbeats seguem verdes, e nenhuma ordem
sai. Antes, o Risk Manager emitia a saída de proteção nesse estado, travava o
ativo para não vender duas vezes, e o log registrava `risk.protective_exit` como
se o stop tivesse agido — a trava só caía quando o ativo saísse da carteira, ou
seja, nunca. Hoje, com a execução indisponível, o sistema **não emite** a saída,
avisa que há posição exposta, e bloqueia a abertura (ver seção 3). A posição
continua sem stop: o que deixou de existir é a aparência de que ela tinha um.

**Circuit breaker.** A linha corrigida, e a razão de a seção 12 ter sido
reescrita. Detalhe medido na seção 2.

**Posição sem preço médio não tem nível, e portanto não tem stop.** Não é escolha,
é consequência: o preço médio é reconstruído do histórico de trades **na moeda de
cotação corrente**. Três casos concretos caem aqui — posição herdada da cotação
anterior (a troca BRL → USDC de D24, cujo histórico em BRL não entra no custo
médio em USDC), ativo chegado por transferência ou airdrop sem compra
correspondente, e posição de outro modo de execução (seção 4). Chutar um nível
seria pior que não agir, mas ficar em silêncio é pior que os dois: o ativo entra
num aviso próprio de posição sem base de custo, uma vez por transição. **O
caminho para dar stop a essas posições é digitar a compra em Operações** — é para
isso que o lançamento manual existe.

**Poeira abaixo do mínimo da exchange.** Valor abaixo do `MIN_NOTIONAL` não vende
hoje nem nunca: a venda de proteção é recusada pelos filtros da própria exchange.
O sistema tenta 3 vezes — recusa transitória (IP, rede, credencial que voltou)
passa em uma ou duas — e depois **desiste dizendo que desistiu**, com alerta
nomeando a causa típica e a ação necessária. Insistir a cada snapshot daria uma
ordem recusada e um alerta por minuto, 1.440 por dia, no aviso que menos pode ser
ignorado. Ao desistir, a trava fica **armada** — e até 09/11/2026 ficava para
sempre: o texto prometia que ela caía "quando o saldo do ativo mudar", e nada fazia
isso, então uma recompra do ativo nascia sem stop. Hoje a trava cai quando a
posição cresce acima da quantidade tentada (ou, se valia menos que o mínimo ao
desistir, quando passa a valer acima dele), com o alerta *"voltou a ter
stop-loss"*.

A poeira propriamente dita — o resto que a exchange não aceitaria vender (truncado
ao passo dá zero, ou abaixo do `MIN_NOTIONAL`) e que vale menos que metade do
mínimo de ordem — **não recebe stop nem gera tentativas ou alertas** até a posição
crescer. Ela é comum: sem BNB, a taxa da compra sai do próprio ativo e a venda é
truncada ao passo, então toda venda do saldo inteiro deixa um resto. O `dry_run`
passou a produzir essa poeira também (o broker de papel imita a Binance desde
09/11/2026).

**Ordem de proteção emitida e sem desfecho.** Se a ordem de proteção existe em
`orders` e não tem desfecho, a trava é mantida de propósito — revender por cima
de uma ordem viva duplicaria a venda. Passados 10 minutos sem desfecho, sai um
aviso (uma vez por transição, pelo mesmo motivo acima) dizendo que a posição pode
estar sem proteção. O caso oposto — o pedido não aparecer em `orders` em 2
minutos — significa que nada foi enviado, então não há venda para duplicar, e a
trava **cai** para o stop ser tentado de novo.

#### O que ler no log, e o que ele não diz

`risk.protective_exit` diz que a saída foi **emitida**, não que a posição fechou.
A confirmação é a ordem `filled` na tabela `orders`. Confundir os dois é a forma
mais fácil de acreditar que o stop agiu quando ele não agiu.

### Por que o stop vai para caixa, e não para outro ativo

Pergunta que aparece naturalmente: em vez de vender para BRL, o stop não deveria
trocar a posição por USDC ou BTC? Medido, e as duas ideias têm respostas
diferentes.

**Para BTC: não.** O que o BTC/BRL fez depois de cada um dos 160 stops de uma
janela, comparado com um dia qualquer da mesma série:

| Depois de | BTC após um stop | BTC em dia qualquer |
|---|---|---|
| 1 dia | **−0,42%** (negativo em 58%) | +0,06% (49%) |
| 5 dias | **−0,62%** (57%) | +0,11% (49%) |
| 10 dias | **−1,42%** (54%) | +0,58% (47%) |
| 20 dias | +0,24% (49%) | +0,40% (48%) |

Stops disparam quando o mercado cai, e o BTC continua caindo por cerca de dez
dias com mais frequência do que num dia normal. Trocar para BTC converteria uma
perda **encerrada** em uma perda que **continua** — mediana de −1,42% adicionais,
em cima dos 3% do stop.

A razão é estrutural: os 16 pares são todos cripto e caem junto com o BTC. Parar
a perda em SOL e entrar em BTC encerra a parte específica do SOL e mantém a parte
de mercado, que é a maior. **Um stop que mantém a exposição que o disparou não é
um stop.**

**Para USDC: é aposta de câmbio, não medida de risco.** O USDC/BRL é
descorrelacionado do evento (mediana +0,03% em 5 dias após um stop). Ele não
ajuda nem prejudica a saída — apenas troca exposição em real por exposição em
dólar. Na janela com histórico disponível isso teria custado **−4,47%**, porque o
real se fortaleceu.

**E o mecanismo cobraria caro:** duas operações por saída em vez de uma (~0,6% em
vez de ~0,3%), quatro pernas por ciclo de saída e reentrada, três dos dezesseis
ativos sem par direto líquido em USDC — e uma colisão concreta de contabilidade,
porque USDC guardado seria visto pelo Risk Manager como posição, com preço médio
e, portanto, com stop próprio: uma oscilação de 3% no câmbio "stoparia" o caixa.

Se em algum momento o objetivo for não ficar em real, o caminho limpo não é o
swap: é **trocar a moeda de cotação para USDC** e negociar pares em USDC. Aí o
caixa já é dólar por natureza, sem perna extra, sem taxa a mais e sem colisão. A
Binance tem 45 pares USDC líquidos, contra 43 em BRL.

### As convenções do backtest

Até 09/11/2026 esta seção se chamava "as três convenções, todas pessimistas", e
duas delas não eram: o stop executava **exatamente** no nível (a produção só vende
no primeiro ticker de 60 s abaixo dele) e o alvo disparava quando o **pavio** do
candle diário tocava o nível (a produção não vê pavio entre duas leituras). Hoje,
calibrado com candles de 1 minuto da Binance (BTC, ETH, SOL, DOGE, XRP; 20
pares-mês; medição registrada em `backtest/protecao.py`):

1. **Stop e alvo no mesmo candle: o stop vence.**
2. **Gap conta contra.** Candle que abre abaixo do stop executa na abertura.
3. **Stop preenche 0,13% além do nível** (a primeira leitura de minuto abaixo do
   stop ficou, em média, 0,13% além dele), nunca abaixo da mínima do candle.
4. **Stop e alvo só disparam se o pavio passar 0,15% do nível** — 7% dos
   rompimentos diários foram só pavio, que a produção não veria.
5. **Alvo preenche no nível**, sem crédito (a produção vende em média 0,17% acima).
6. **Deslizamento nas duas pontas.**

Medido contra a caminhada de minuto, o conjunto fica levemente **pessimista** por
operação (−0,15% a −0,19%), e nenhuma convenção isolada é otimista **na média**;
caso a caso, o pavio de alvo maior que a folga e o salto de preço dentro de uma
leitura de 60 s ainda favorecem o backtest. `SEM_FOLGA` desliga as folgas. Desde
10/11/2026, `tests/test_paridade_backtest.py` roda o sistema real e o motor nos
mesmos candles: entradas, saídas, quantidades e níveis coincidem, e stop e alvo
diferem dentro da leitura de 60 s.

Também desde 09/11/2026 o backtest de carteira escolhe os sinais **como a produção**
(janela 0 = cada sinal na ordem de chegada, contra o estado já atualizado; a ordem
de chegada é a de `SYMBOLS`), mede a queda máxima em **todo** instante (antes,
1 em 4), conta o período a partir do fim do aquecimento e aceita pares que começam
depois. As medições anteriores a essa data mediam outro sistema: com a seleção por
confiança, a queda máxima do último ano saía em ~10%; com a da produção, ~20%. O
resultado declara **viés de sobrevivência** (`vies_de_sobrevivencia`) quando a
lista de pares é a de hoje, e lista os pares cuja série acaba antes do fim
(`pares_encerrados`).

**Seleção por confiança, medida de novo em 10/11/2026** no motor corrigido (7.304
backtests, 30 meses, anos móveis, semestres e trimestres, 30 permutações da ordem
dos pares): na `ma_crossover` ela **não** é melhor — em 30 meses, +25,7% contra
+41,9% da ordem de chegada, abaixo de todas as permutações — e a correlação entre
confiança e PnL fica entre −0,07 e +0,04. A conclusão da seção 9 vale no motor
novo. Só a ordem dos pares move o resultado anual em 10 a 25 pontos: comparar
configurações exige repetir com permutações, não uma execução só.

Os níveis protegem a **posição**, não o lote: ao reforçar uma posição são
recalculados sobre o preço médio. Manter o stop do primeiro lote deixaria a parte
nova descoberta, e dois pares de níveis exigiriam fatiar a posição na venda — o
que a exchange não faz em spot.

---

## 13. O portão de capital: auto-ajuste com aval humano

O sistema acompanha o saldo sozinho, e não usa saldo que ninguém autorizou. As
duas coisas ao mesmo tempo, porque resolvem problemas opostos.

### O que travava o auto-ajuste

Dois limites não escalavam com a carteira:

- **Teto absoluto por ordem** (era R$25 fixo). Acima de ~R$167 de patrimônio ele
  passava a mandar, e a ordem parava de crescer. Em R$5.000 o sistema operaria
  1,5% da carteira.
- **Número de posições** (era 3). O capital aplicado travava em 3 × teto,
  independente do saldo.

Os dois passaram a aceitar **ausência de limite**:

| Campo | Vazio significa |
|---|---|
| Valor máximo por ordem | sem teto — o percentual manda e a ordem acompanha o saldo |
| Máximo de posições abertas | sem limite — o caixa limita, porque cada ordem consome dinheiro |

Com 15% por ordem e sem esses tetos, a carteira enche em **7 posições, 100% do
capital autorizado**, em qualquer escala:

| Autorizado | Ordem | Posições | Aplicado |
|---|---|---|---|
| R$150 | R$22,50 | 7 | R$150 (100%) |
| R$650 | R$97,50 | 7 | R$650 (100%) |
| R$2.650 | R$397,50 | 7 | R$2.650 (100%) |

A última ordem é menor que as outras (limitada pelo caixa restante), e é isso que
fecha os 100% sem sobra.

### Por que existe um portão, se o objetivo é usar o saldo

**Um depósito não é uma ordem.** Dinheiro entra numa conta de exchange por muitos
motivos — venda de outro ativo, transferência que ia para outra finalidade,
reserva temporária. Nenhum deles significa "aumente minha exposição em cripto".

O campo **capital autorizado** é o teto de dinheiro que o sistema pode pôr para
trabalhar. Saldo acima dele:

- **não é usado** — nem para dimensionar ordens, nem para financiá-las;
- **gera notificação** pedindo autorização, uma vez por transição.

Autorizar grava um **número**, não desliga o portão. Desligar autorizaria também
todo depósito futuro, que é exatamente o que o portão existe para impedir.
Autorizar é um ato sobre o saldo de hoje, e vai para o `audit_log`.

### Duas armadilhas que o desenho fecha

**Reciclagem.** Se o portão olhasse apenas o caixa livre, vender uma posição e
recomprar outra manteria exposição acima do autorizado. Por isso as posições
abertas **consomem** a autorização: o que pode ser gasto é o autorizado menos o
que já está aplicado.

**Ruído no alerta.** Posição valorizando move o patrimônio para cima sem ninguém
depositar nada. O alerta só sai quando o saldo não autorizado passa da ordem
mínima, e uma vez por transição — a cada 60s o mesmo saldo geraria 1.440
mensagens por dia, e um alerta que chega sempre deixa de ser lido.

### O outro lado: dinheiro parado também é problema

O aviso é ativo, e não uma linha no `check`, justamente porque o modo de falha
silenciosa aqui é o mesmo que já apareceu duas vezes neste projeto: o sistema de
pé, heartbeat verde, dashboard atualizando, e nada acontecendo por um motivo que
ninguém vê. Saldo parado por falta de autorização seria indistinguível de "não há
oportunidade".

Por isso o `check` também imprime o portão, e a tela de Risco mostra uma faixa
com o valor parado e um botão para liberar.

---

## 14. Ambiente e negócio: a fronteira, e por que ela é rígida

O `.env` descreve **a instalação**. O banco guarda **o que negociar e com quanto
risco**. Nenhuma variável mora nos dois lugares, e escrever uma variável de
negócio no `.env` faz o sistema **recusar subir**, listando as chaves.

| | **Ambiente — `.env`** | **Negócio — banco** |
|---|---|---|
| Credenciais da exchange, SMTP, token da Meta | ✔ | |
| `TRADING_MODE`, `LIVE_TRADING_CONFIRMED` | ✔ | |
| `EXCHANGE` | ✔ | |
| Banco, event bus, host/porta da API, CORS, log | ✔ | |
| Moeda de cotação, pares, timeframe, estratégias | | ✔ |
| Cadência de coleta, histórico por par, janela de sinais | | ✔ |
| Critérios de descoberta automática | | ✔ |
| Todos os limites de risco, incluindo o filtro MVRV | | ✔ |
| Parâmetros de simulação (saldo, taxa, slippage) | | ✔ |

### O episódio que tornou isso uma regra

Antes da separação, os limites de risco viviam nos dois lugares: o `.env`
semeava o banco na primeira subida e, daí em diante, o banco vencia — em
silêncio. O `.env` desta instalação pedia ordem máxima de **7 USDT** e no máximo
**2 posições**; o banco, semeado dias antes com os padrões da época, mandava
**50** e **5**. Sete campos divergiam, incluindo os dois circuit breakers. E o
`check` imprimia os números do arquivo, não os que valiam.

Ninguém tinha errado. A configuração é que admitia duas verdades sobre a mesma
quantia de dinheiro real. Configuração duplicada não é redundância.

### Como isso é imposto no código

`RiskSettings` e `TradingSettings` são `BaseModel` puros — não `BaseSettings`.
Não leem ambiente nem por acidente: não existe caminho de código do `.env` até
eles. E `Settings` carrega uma lista das chaves de negócio aposentadas
(`RETIRED_ENV_KEYS`), varre o ambiente e o próprio arquivo, e falha com a lista
do que precisa sair — e, desde 10/11/2026, também os blocos aninhados
(`TRADING__*`, `RISK__*`, `TRADING`/`RISK` em JSON), que o `env_nested_delimiter`
levaria a `settings.trading`/`risk` como uma segunda fonte de verdade.

Um teste garante que a lista não fica atrás do código: adicionar um campo a
qualquer um dos dois modelos sem registrá-lo na trava quebra a suíte. Sem isso, a
próxima variável de negócio voltaria a passar batida pelo `.env`.

### As duas fronteiras que exigiram decisão

**`TRADING_MODE` é ambiente.** Poderia ser negócio — é a decisão mais de negócio
que existe. Mas ligar dinheiro real deve exigir acesso ao servidor, editar um
arquivo e reiniciar o processo: três coisas que um clique no navegador não
alcança. A dupla confirmação (`TRADING_MODE=live` **e**
`LIVE_TRADING_CONFIRMED=true`) só protege enquanto mora fora da aplicação.

**`EXCHANGE` é ambiente; a moeda de cotação é negócio.** A exchange está amarrada
a qual credencial existe no arquivo — apontar para uma sem chave é erro de
instalação. A moeda de cotação define o universo de pares e é escolha de quem
opera.

### Como mudar cada coisa

- **Negócio** → telas **Configurações** e **Risco**. Exigem `confirm`, validam o
  resultado do merge (um campo isolado pode ser válido e tornar o conjunto
  incoerente), valem imediatamente sem reiniciar, e vão ao `audit_log` com o
  antes e o depois **completos**. `PUT /trading/config` recusa timeframe que o
  sistema não busca e pares fora da moeda de cotação (422). Os botões que mexem
  em dinheiro (rearmar a trava, autorizar capital, lançar e excluir) pedem
  confirmação na tela antes de mandar o `confirm` — até 09/11/2026 "Rearmar" e
  "Autorizar capital" mandavam o pedido sem corpo e recebiam 400 sempre. O
  "Aplicar" de Configurações também tem um segundo passo, que lista campo a campo
  o que muda e em que modo vale. A faixa Simulação/Dinheiro real está em todas as
  telas. O `POST /backtest` roda um por vez (o segundo recebe 429) e fora do laço
  de eventos do sistema, para não atrasar o stop; o histórico é paginado na
  exchange, e acima de 20.000 candles (teto por memória) a rota devolve 422 em vez
  de cortar calada. A exportação CSV recusa acima de 100.000 linhas e protege o
  texto livre contra fórmula de planilha; o destinatário de notificação é
  validado no formato. O feed "Atividade em tempo real" carrega o histórico do
  banco ao abrir (`GET /api/atividade`).
- **Configuração gravada que deixou de validar** (um campo saiu ou entrou no
  modelo numa atualização): campo desconhecido é ignorado com aviso e campo novo
  recebe o padrão, preservando o resto. Se mesmo assim não valida, o sistema
  **recusa subir**. Até 09/11/2026 ele voltava em silêncio aos padrões do código
  (USDT, 15 min, duas estratégias) — operando outra moeda, com o stop das posições
  em USDC sem preço.
- **Ambiente** → editar o `.env` e reiniciar. Sem rastro, por natureza: é por isso
  que só ambiente mora lá.

O `check` imprime `negocio : banco` quando leu a linha existente, e avisa quando
acabou de criá-la com os padrões de fábrica.

---

## 15. Antes de ligar o LIVE

> ⚠️ **Leia a seção 12 antes, inteira.** O stop-loss existe em software, no Risk
> Manager, e **não** na exchange. A seção 12 lista, uma por uma, as **seis**
> situações em que uma posição aberta fica sem stop — mais uma sétima (o circuit
> breaker) que só deixou de valer depois do endurecimento. Subir em LIVE com essas
> limitações é uma decisão consciente, não um esquecimento.
>
> ⚠️ **Leia a seção 17 também.** Ela lista o que a medição NÃO cobre. Em
> particular: nunca houve teste de integração contra a testnet, e a supervisão do
> processo cobre o logon do operador, não a máquina sem usuário conectado — então
> o passo 2 desta lista ("`dry_run` por semanas") depende de a sessão ficar aberta.

Uma sequência, não uma escolha:

1. Backtest da estratégia com dados históricos.
2. `dry_run` por **semanas**, com o dashboard acompanhado de perto.
3. `testnet`, para validar a integração real com a API da exchange. Primeiro o
   ensaio automático, que envia compra, venda, `clientOrderId` repetido e ordem
   abaixo do mínimo, consulta a ordem pelo `clientOrderId` e confere cada resposta
   (chave **separada** da real, `BINANCE_TESTNET__API_KEY`/`_SECRET`, criada em
   testnet.binance.vision). O `clientOrderId` repetido **aceito** é o comportamento
   documentado da Binance e sai como AVISO; quem reprova é a consulta pelo
   `clientOrderId`, porque é dela que o envio depende para não comprar duas vezes:

   ```bash
   docker compose run --rm --no-deps crypto crypto-traders ensaio-testnet --par BTC/USDT --valor 20
   ```

   Depois o sistema inteiro em `TRADING_MODE=testnet` por alguns dias. O mesmo
   caminho de ponta a ponta já roda contra um mercado simulado na suíte
   (`tests/test_cenarios.py`: stop intradiário, alvo, circuit breaker, stop durante
   a trava, queda do ticker) — a testnet acrescenta o que só a exchange responde.
4. **Teste deliberado do circuit breaker** — force o cenário de perda e confirme
   que a paralisação acontece de verdade.
5. **Teste deliberado do stop-loss** — abra uma posição em `testnet` e confirme
   que ela fecha sozinha ao romper o nível. Este passo não existia, e é por isso
   que o defeito da seção 12 sobreviveu ao desenvolvimento inteiro.
6. **Teste deliberado do stop DURANTE a trava** — dispare o circuit breaker com
   posição aberta e confirme que a venda de proteção ainda sai. Este é o passo
   que a rodada de endurecimento tornou obrigatório: a suíte prova o
   comportamento, mas em processo único e com broker de papel, nunca contra uma
   exchange.
7. Chaves da exchange sem permissão de saque, com whitelist de IP.
8. `live` com limites conservadores e valores pequenos.

Os passos 4 a 6 são os mais fáceis de pular e os mais caros de ter pulado. Os
três têm a mesma forma: **provocar a proteção e verificar que ela agiu.** Ler que
ela está configurada não é a mesma coisa — foi exatamente essa diferença que
deixou o stop inerte por todo o projeto, e que deixou o circuit breaker
desligando o stop por mais tempo ainda.

---

## 16. Como o endurecimento foi provado

Uma rodada de endurecimento de 11 itens percorreu o backend e o frontend com
**implementador e crítico dedicados por item** — nunca o mesmo agente revisando o
próprio trabalho. A suíte foi de **419 para 1.118 testes**.

O estado verificável de hoje, com o comando que o produz:

```
cd backend && uv run pytest -q
  → 1118 passed, 6 skipped, 1 xfailed
cd backend && uv run ruff check src tests
  → All checks passed!
cd frontend && npx tsc -b && npx vite build && npm run check
  → limpo, limpo, 174/174
```

`cd backend` não é decoração: um teste do grupo de ataques lê arquivos de `src/`
por caminho relativo, e da raiz do repositório 1 dos 1.118 falha com
`FileNotFoundError`. O que os `skipped` e o `xfailed` significam está na seção 17
— eles são a parte da suíte que **não** prova nada.

O método vale mais que a contagem, e é o que dá peso ao resto deste documento:
**cada correção foi provada por contraprova.** Desligar a correção e ver o ataque
voltar a funcionar. Um teste que confere que um campo está preenchido não prova
nada — os dez defeitos abaixo tinham todos o campo preenchido.

Os dez defeitos graves, todos da mesma família — **"configurado e inerte"** — e a
medição que provou cada um:

| # | Defeito | Medição |
|---|---|---|
| 1 | O circuit breaker desligava o stop-loss (§2) | execução ativa: 1 ordem `sell`; execução pausada: **0** |
| 2 | Trade de `dry_run` contaminava o preço médio do dinheiro real (§4) | papel a 100 + real a 50 → `medio=75 nivel=72.75 preco=50`, em `TRADING_MODE=live` |
| 3 | O PnL realizado somava uma coluna quase nunca preenchida (§17) | BUY 1@100 + BUY 3@200 + SELL 2@500 publicava **0** onde o histórico diz **650** |
| 4 | Âncora de tempo inflava o realizado e desarmava a trava | trade datado em 2027 somava o mesmo lucro **1.440×/dia**; a trava não disparou diante de **31%** de prejuízo real |
| 5 | O watchdog confundia agente ocioso com agente travado | **17 reinícios em 16 minutos**, um alerta em cada |
| 6 | Reinício de agente perdia candle em silêncio | caminho antigo: **16 de 16** perdidos na rajada; novo: **16 recebidos** |
| 7 | Execução indisponível parava de PROTEGER e continuava deixando ABRIR (§3) | no ciclo seguinte ao aviso de posição exposta: `execution.filled side=buy quantity=0.001` |
| 8 | `audit_log` adulterável, e a barreira era regex sobre texto (§5) | 3 grafias passavam: `DROP/**/TRIGGER`, `DROP--x\nTRIGGER`, `PRAGMA main.writable_schema` |
| 9 | Depósito no mesmo dia silenciava o circuit breaker | **50 perdidos sobre 100 autorizados** — dez vezes o limite diário — em silêncio, por um aporte de 200 |
| 10 | `BTC/USDC` e `BTC/USDT` compartilhavam a chave do ativo base | o último par da rajada vencia, em silêncio, avaliando a posição de um mercado com o preço do outro |

Duas coisas que a rodada mudou no **modo de testar**, e que valem para qualquer
teste novo daqui em diante:

1. **Nenhum teste construía configuração de dinheiro real.** Todos rodavam em
   `dry_run`, e o defeito 2 só existe em `live`. Hoje há um grupo que roda o
   cenário em `TRADING_MODE=live` de verdade, com as duas travas de D6
   satisfeitas no objeto e **nunca** no `.env`, `PaperBroker` e banco isolado.
2. **Verificação que casa string de código-fonte não prova quase nada.** No
   frontend, um regex sobre `event.decision === null ?` passa com qualquer lógica
   atrás do ternário. As decisões de exibição foram extraídas para funções puras
   e o harness (`npm run check`, 174 verificações) as **chama** com os dados
   reais do sistema. Cada bloco tem par: "o defeito existe" e "o conserto age".

---

## 17. O que o endurecimento NÃO provou

Escrito com a mesma clareza da seção anterior, e pelo mesmo motivo. Um relatório
que sugere mais confiança do que a medição sustenta é pior que relatório nenhum —
foi lendo "stop-loss configurado" que o defeito da seção 12 sobreviveu.

**1. PostgreSQL e TimescaleDB nunca rodaram nesta máquina.** Não há servidor
instalado. Os 6 testes de Postgres da suíte aparecem como `skipped`, não como
`passed`: eles são condicionados a `POSTGRES_TEST_URL`, que não existe aqui. Todo
o schema, os gatilhos de append-only e as *hypertables* do Timescale estão
implementados e **não foram exercitados**. A frase "migrar é trocar duas linhas
no `.env`" descreve o desenho, não uma migração observada.

Consequência direta para a seção 5: a separação de privilégio que fecharia a
trilha append-only contra código hostil no processo depende justamente do
PostgreSQL. Enquanto ele não rodar, essa limitação continua aberta.

**Atualização em 24/10/2026 — o PostgreSQL rodou.** Com a ida para o Docker, a
suíte passou a rodar contra um PostgreSQL 16 de verdade (`POSTGRES_TEST_URL`, no
CI e — até 09/11/2026 — no compose de desenvolvimento, que é o banco do `dry_run`;
hoje a suíte **recusa** o banco do sistema e o README manda usar um Postgres
descartável): os testes de Postgres passam, menos o das
*hypertables*, que fica `skipped` porque o Postgres da plataforma não tem a
extensão TimescaleDB — as séries ficam em tabela comum, e o Timescale continua
**não exercitado**. A separação de privilégio da seção 5 agora existe: o dono do
banco (`crypto_dono`) cria schema e gatilhos pelo `crypto-traders migrar`, a
aplicação roda como `crypto`, só com leitura e escrita de linhas, e o **servidor**
recusa o `DROP TRIGGER` e o `CREATE TABLE` dela (medido em
`test_docker_e_observabilidade.py` e na stack de produção). Um teste antigo desta
classe, que nunca tinha rodado, falhou na primeira vez por ler "a última trade"
num banco compartilhado; foi corrigido para ler a própria.

*(09/11/2026)* O `REVOKE TRIGGER` sozinho **não** basta: `DROP TRIGGER` e
`DISABLE TRIGGER` exigem posse da tabela, e a sonda antiga só perguntava pelo
privilégio. Hoje ela pega dono e superusuário, e em `live` a aplicação rodando
assim **recusa subir** (em `dry_run` e `testnet`, erro no log). Gatilho desligado
conta como ausente, e o `migrar` o religa. O esquema passou a ter **migrações
versionadas** (`db/migracoes.py`, tabela `schema_versao`), aplicadas pelo `migrar`
numa transação; a subida compara o banco com o modelo e recusa divergência que
quebraria a gravação (antes, uma coluna nova deixaria um fill da exchange `PENDING`
e sem trade). `trades` ganhou índice único de trade de agente por ordem (um
duplicado seria irremovível, por ser só de inserção) e `CHECK` de domínio em
`origin`, `side` e `mode`. Se a gravação do resultado falhar depois do envio, sai o
alerta `order_record_lost` com a ordem inteira no log.

**2. Não houve teste de integração contra a testnet.** Nenhuma ordem deste
sistema jamais chegou a um servidor da Binance. *(04/11/2026: o ensaio existe —
`crypto-traders ensaio-testnet` — e espera a chave da testnet do operador. Ele
mede, entre outras coisas, se a Binance recusa um `clientOrderId` repetido de uma
ordem já executada: se aceitar, o retry de rede de `_with_retry` pode comprar duas
vezes, e isso vira defeito a corrigir antes do live.)* *(09/11/2026: a auditoria
confirmou pela documentação da Binance que ela aceita — o id é único só entre
ordens abertas — e o envio foi corrigido para não depender disso: ver seção 3,
"Idempotência". O ensaio ganhou a etapa que prova o mecanismo novo, a consulta da
ordem pelo `clientOrderId` no servidor real.)* Tudo o que a suíte prova sobre
execução, idempotência, reconciliação e stop-loss foi provado com `PaperBroker`
em processo único. Os filtros reais de cada par são consultados pelo
`crypto-traders check` (que fala com a exchange), mas isso é leitura de metadados
— não é uma ordem enviada, preenchida e reconciliada.

Por isso os passos 3 a 6 da seção 15 não são formalidade: eles são a única
evidência que este sistema **não tem**.

**3. A supervisão do processo existe, e cobre menos do que o nome sugere.**

Correção de uma causa que este documento afirmou errado. O achado 3 de D25 dizia
que a suspensão da máquina derrubava a árvore de processos. **Não era isso.** A
segunda morte, em 10/09 às 23:12, foi medida no log de eventos do Windows em vez
de suposta, e a suspensão só veio à **00:19 — uma hora e sete minutos depois**. O
que matou está no mesmo segundo da morte:

```
Application Hang 1002   conhost.exe travou e foi fechado
CoworkVMService         "stopped" e "starting" as 23:12:42
AppXDeploymentServer    evento de servicing de pacote
```

O serviço do aplicativo que hospedava a sessão reiniciou por atualização e levou
junto o console host ao qual o processo estava amarrado. Isso é **pior** que
suspensão, porque acontece sem aviso e se repete a cada atualização — e nenhuma
robustez de código evita, porque o processo não é dono da própria árvore.

**O que existe hoje:** Tarefa Agendada com gatilho repetitivo de 2 minutos e
`IgnoreNew` — a cada 2 min tenta subir; se já roda, a tentativa é descartada; se
morreu, sobe. Medido: processo derrubado à força às 12:51:20, de volta às
12:53:21.

Vale registrar o que **não** funcionou, porque é a opção óbvia: a configuração
"reiniciar se a tarefa falhar" **não age**. O `LastTaskResult` registrou a falha
(`4294967295`) e nada reiniciou em 4 minutos de observação. Quem ressuscita é o
gatilho repetitivo, não o reinício-em-falha.

**Atualização em 24/10/2026 — a supervisão passou ao Docker.** No notebook, o
sistema roda no compose de desenvolvimento com `restart: unless-stopped`, e as
duas Tarefas Agendadas ficaram desabilitadas (não apagadas). A lacuna de logon
**continua no notebook**: o Docker Desktop só abre quando alguém entra na conta.
Em produção (`vm-prd`, Linux) o Docker é serviço do sistema e sobe no boot sem
ninguém conectado — lá a lacuna fecha. O texto abaixo é o registro da fase da
Tarefa Agendada.

**Correção em 09/11/2026 — "a lacuna fecha" valia só para o processo que morre.**
O Docker reinicia contêiner que **sai**, não contêiner **travado**: o healthcheck
conferia só se o objeto do orquestrador existia, e o Docker não age sobre
`unhealthy`. Um laço preso em `live` parava o stop sem aviso, porque os avisos
saem do mesmo processo. Hoje:

- o healthcheck usa `GET /api/health?sonda=1`, que responde 503 quando um agente
  crítico (market_data, risk_manager, execution, portfolio) está parado,
  desistido ou sem batida há mais de 10 min, ou quando o laço do vigia interno
  parou de girar (pausa pedida pelo operador não conta);
- no servidor, o `crypto-vigia.timer` (a cada minuto) reinicia o contêiner depois
  de 3 verificações `unhealthy` seguidas, no máximo 3 vezes por hora; desde
  10/11/2026 vigia também o `crypto-prd-tailscale` (healthcheck `/healthz`) e pinga
  `/fail` quando o nó sai do tailnet;
- com `VIGIA_URL` no `/opt/crypto/.env`, o vigia faz um ping de "estou vivo" a um
  serviço externo de *dead-man's switch* (a conta é do operador): se o servidor
  inteiro cair, quem avisa é esse serviço. **Sem `VIGIA_URL`, ninguém de fora
  avisa.**

Também desde 09/11/2026: retomar pela interface reabilita um agente que o vigia
interno tinha desistido (antes ele seguia desistido, e a execução retomada
continuava barrando o stop); a parada drena por até 20 s e registra no log e no
`system_stopped` o que ficou cortado; e só um `crypto-traders run` sobe por banco
Postgres (bloqueio consultivo) — o que não cobre dois bancos diferentes operando a
mesma conta da Binance. Desde 10/11/2026 o vigia interno confere essa trava a cada
ciclo (`pg_locks` da própria sessão): se a conexão cai, ela é retomada com alerta;
sem retomar, a abertura fica barrada até voltar.

**Implantação (10/11/2026):** imagens de terceiros fixadas por digest; a CI constrói
a imagem em todo PR; e o `implantar.sh` volta sozinho para a versão anterior se a
nova não fica saudável ou deixa a trava aberta — em `live`, com migração aplicada,
a volta é manual, porque restaurar o dump apagaria ordens reais gravadas depois dele.

**Atualização em 07/12/2026 — o alerta de silêncio do motor (CRYP-104).** O watchdog
olha a vida dos agentes, e o vigia, o contêiner; nenhum dos dois olhava o **resultado**:
um coletor vivo e batendo que não grava candle (exchange fora, rede, limite de
requisições) ou uma estratégia viva que não avalia passavam por saudáveis. Hoje o
ciclo do watchdog confere no banco o candle mais novo e o último candle avaliado e
avisa quando um dos dois passa de **um candle mais a folga** (26 h no 1d; a folga é
negócio, `TradingSettings.radar_silence_slack_pct`, na tela Configurações). Um aviso
quando o silêncio começa e outro quando o fluxo volta, com o estado no `audit_log`
(reinício no meio não repete); carência de 10 min depois de subir, de voltar da
suspensão, de trocar o timeframe e de retomar um agente; agente pausado ou desistido
não alerta (a pausa é escolha; a desistência, o watchdog já avisou). Contrato em
[`RADAR.md`](RADAR.md), desenho em `silencio.py`. **O limite não muda:** o alerta roda
dentro do processo. Processo travado, contêiner parado ou notebook dormindo não avisam
nada por aqui — isso continua sendo do `crypto-vigia` e do `VIGIA_URL`, e com os canais
de e-mail e WhatsApp desligados (CRYP-109) o aviso só aparece no feed e no Radar.

**O que continua descoberto:** a tarefa roda no **logon do operador**. Cobrir a
máquina sem usuário conectado exige marcar "executar mesmo sem usuário conectado"
e digitar a senha no Agendador — decisão do dono da conta. Até lá, logoff ou
reinício sem login interrompem o ensaio, e o passo 2 da seção 15 (`dry_run` por
semanas) depende de o operador manter a sessão aberta.

**4. Uma limitação conhecida do circuit breaker, registrada em `xfail`.** É o
único `xfail` do repositório, e é `strict=True` com motivo escrito — não é teste
adiado, é limitação documentada com prova de que ela existe.

O caso: **aporte MENOR que a perda ainda mascara a parte que ele cobre.** Com um
aporte de 8 contra uma perda de 10, a trava só considera a diferença.

Por que não foi fechado, e não é preguiça: o sistema tem **duas** séries
temporais — patrimônio e resultado de negociação — e com duas séries um aporte de
8 é **aritmeticamente idêntico** a um artefato de contabilidade de 8 (ordem em
voo, lançamento manual apagado). O artefato tem de continuar protegido, senão o
falso disparo volta pela porta da frente. Fechar exige uma terceira série: um
**livro de fluxos** com depósitos e saques registrados, que o sistema não tem.

O que está fechado é o caso maior: aporte **maior ou igual** à perda não mascara
mais nada (defeito 9 da seção 16).

**5. Não existe imunidade por corte de tempo — e a que existe é indireta.** O PnL realizado
publicado no retrato é reapurado do **histórico inteiro** por custo médio móvel, e
não somado da coluna `trades.realized_pnl` — aquela coluna só é preenchida pelo
Execution Agent quando ele mesmo fecha a posição que abriu, e lançamento manual,
venda parcial e posição herdada a deixam vazia.

Isso tem um custo que precisa estar claro: **não há imunidade por corte de tempo.**
A tentação era cortar por `executed_at > ancora.timestamp`, e isso é pior, não
melhor: `executed_at` não é monotônico — vem do preenchimento ou da digitação — e
um lançamento com data no futuro fica "posterior" a toda âncora seguinte. Um
relógio corrigido para trás produz o mesmo efeito sem que ninguém digite nada
errado.

A imunidade a edição retroativa vem de outro lugar, o **razão de fantasmas**:
saldo e histórico são de instantes diferentes (a exchange responde o saldo de
agora, a tabela `trades` recebe a linha depois), e a quantidade que já saiu do
saldo mas ainda consta no histórico é um fantasma. O razão sabe distinguir "o
histórico perdeu uma venda" (sobra fantasma) de "o histórico ganhou uma venda" (o
fantasma some), reconcilia uma única vez, desfaz o crédito quando o fantasma
deixa de existir, e mora no `audit_log` porque precisa de três propriedades ao
mesmo tempo: durar entre reinícios, ser append-only e ser auditável por uma
pessoa.

**6. As 174 verificações de tela não abrem um navegador.** Elas chamam as funções
puras de formatação com os dados reais do sistema, o que pega a classe de defeito
que o `tsc` não pega (rótulo repetido, moeda errada, contraste abaixo de AA). O
que elas **não** cobrem: renderização real, interação, e o comportamento do
WebSocket na tela. Não há teste ponta a ponta.

**7. Ninguém nunca operou este sistema em `live`.** Não há uma única ordem de
dinheiro real no histórico. Todos os números de retorno e queda deste documento
vêm de backtest sobre dados históricos, com as convenções da seção 12 (calibradas
em 09/11/2026; os números anteriores a essa data mediam seleção por confiança e
queda amostrada) — e o próprio documento registra, na seção 8, que resultado de poucas
operações mede sorte, não qualidade de estratégia.

**8. A suíte depende do diretório de trabalho.** Um teste do grupo de ataques lê
arquivos de `src/` por caminho relativo, então `uv run pytest` da raiz do
repositório falha com `FileNotFoundError` num teste dos 1.118. Rodar de dentro de
`backend/` dá o verde. É fragilidade de arnês, não de produto — mas é do tipo que
faz alguém concluir "a suíte está vermelha" e investigar a coisa errada.

---

## 18. Duas exchanges: o que muda no risco (CRYP-118)

Com a chave da Coinbase no `.env`, Binance e Coinbase operam no mesmo processo
(decisão D44). O guardião continua um só; o que muda é **de que conta** sai cada
ordem.

- **Limites globais, sobre a soma.** Circuit breaker, perda diária e semanal,
  exposição por ativo, vagas de posição e teto por ordem olham o patrimônio das
  duas contas somado. Uma queda na Coinbase arma a mesma trava que uma queda na
  Binance.
- **Capital autorizado por conta.** Cada exchange tem o seu teto
  (`authorized_capital` para a Binance, `authorized_capital_coinbase` para a
  Coinbase). O capital de trabalho é a soma dos dois tetos, e uma compra só gasta
  o caixa autorizado **da conta que a paga**: sobra na Binance não financia compra
  na Coinbase. O alerta de saldo não autorizado sai por exchange.
- **Compra roteada pelo motor de risco, não pela execução.** A escolha da
  exchange muda o tamanho da ordem (o caixa de uma conta paga) e o lote precisa
  ver o caixa já gasto por uma aprovação anterior; por isso ela mora no
  `RiskEngine` (`risk/roteamento.py`) e vai para `risk_events` com o custo de cada
  exchange e o motivo de quem ficou de fora.
- **Stop e alvo pelo preço de onde o ativo está.** Uma posição na Coinbase é
  comparada com o preço corrente da Coinbase, que é o preço que a venda vai pegar.
  Sem preço recente da Coinbase, a posição fica sem avaliação naquele retrato,
  como já acontecia com a Binance (§12), e com o mesmo alerta.

As arestas conhecidas, conferidas uma por uma:

1. **O preço médio é um só por ativo.** O custo vem do histórico de trades, que não
   separa por exchange. Uma posição dividida entre as duas contas (o que a regra
   de aumento evita, mas um depósito externo produz) tem o stop comparado com o
   médio combinado. Com a regra da âncora, o caso normal é a posição inteira numa
   conta só.
2. **Posição dividida sai em partes.** A venda de um sinal sai em uma ordem por
   exchange. A saída de proteção sai pela exchange de maior saldo; o resto é outra
   posição no retrato seguinte e passa pelo mesmo teste.
3. **Coinbase fora do ar não recebe compra e não vende.** Três leituras de preço
   seguidas com erro, ou o último preço com mais de 3 minutos, tiram a Coinbase da
   escolha; a compra vai para a Binance. Uma venda para a Coinbase fora do ar
   termina `failed` sem ordem criada, e a proteção tenta de novo no retrato
   seguinte (o fluxo de §12 para saída recusada, com alerta).
4. **Taxa de reserva.** Sem leitura da taxa da conta (chave ausente, erro), a
   Coinbase entra com 1,2%, a faixa mais cara da tabela pública: errar para o lado
   que tira compras da Coinbase, não para o que as atrai. A tela Status mostra de
   onde veio a taxa e fica em "degradado" enquanto ela for a de reserva.
5. **Taxa na cotação.** A Coinbase cobra a taxa em USDC, também na compra (compra
   0,1 BTC, recebe 0,1 BTC e paga o valor mais a taxa); a Binance spot sem BNB
   cobra a da compra no ativo recebido. O broker de papel de cada uma imita a sua.
6. **Só `dry_run`.** O broker da Coinbase é de papel; a chave só lê. Em `testnet`
   e `live` a Coinbase fica de fora com o motivo na tela Status. A consulta de
   ordem por `clientOrderId` não existe na Coinbase pelo ccxt: o dia em que ela
   enviar ordem real, uma ordem sem resposta vira desfecho desconhecido, nunca um
   reenvio às cegas.
7. **O papel recomeça a cada reinício**, nas duas contas, como já era na Binance.

---

## Aviso legal

Negociação de criptomoedas tem implicações fiscais no Brasil (ganho de capital e
declaração à Receita Federal acima de certos limites de venda mensal). O histórico
completo e exportável em CSV existe para facilitar essa apuração, mas isto não é
aconselhamento jurídico, fiscal ou financeiro — consulte um contador especializado
em criptoativos.
