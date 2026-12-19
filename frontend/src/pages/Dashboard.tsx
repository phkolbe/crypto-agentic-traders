import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  chaveDoEvento,
  descreverEvento,
  horaDoFeed,
  juntarAtividade,
  type ItemDoFeed,
} from '../api/atividade'
import { api } from '../api/client'
import {
  comparacaoAtravessaTroca,
  dateTime,
  fronteiraDaMoeda,
  money,
  parDoEvento,
  percent,
  exchangesDaPosicao,
  posicoesAbertas,
  price,
  quantity,
  rotuloDeDecisao,
  serieNaMoedaAtual,
  toNumber,
  unidadeDoEvento,
} from '../api/format'
import { chaveDoPeriodo, parametrosDoPeriodo, rotuloDoPeriodo } from '../api/periodo'
import type { AuditEntry, EquityPoint, PortfolioSummary, RiskEvent } from '../api/types'
import { CompositionBar, DonutChart, TimeSeriesChart } from '../components/Charts'
import { SeletorDePeriodo, usePeriodo } from '../components/Periodo'
import { PulsoDoMotor } from '../components/PulsoDoMotor'
import {
  Card,
  CircuitBreakerBanner,
  Empty,
  ErroDeCarga,
  Loading,
  mensagemDeErro,
  SizingBanner,
  Stat,
  useHealth,
  useQuoteCurrency,
} from '../components/Shared'

/** Paleta das fatias de alocacao; cores repetem se houver muitos ativos. */
const SLICE_COLORS = ['#58a6ff', '#3fb950', '#d29922', '#bc8cff', '#f85149', '#39c5cf']

/** Quantas entradas de auditoria pedir para localizar a troca de moeda. */
const AUDIT_LIMITE = 50

/** Itens do feed "Atividade em tempo real" (historico + tempo real). */
const LIMITE_DO_FEED = 50

export default function Dashboard({ feed }: { feed: ItemDoFeed[] }) {
  const [periodo, setPeriodo] = usePeriodo('dashboard', { tipo: 'atalho', dias: 30 })
  const queryClient = useQueryClient()
  const health = useHealth()
  const moeda = useQuoteCurrency()

  const portfolio = useQuery<PortfolioSummary>({ queryKey: ['portfolio'], queryFn: api.portfolio })
  const history = useQuery<EquityPoint[]>({
    queryKey: ['portfolioHistory', chaveDoPeriodo(periodo)],
    // A serie cobre a janela INTEIRA (ultimo retrato de cada faixa, ate 500
    // pontos). Antes vinham os 5.000 retratos mais recentes -- ~3,5 dias --, e
    // 7d, 30d e 90d desenhavam a mesma curva.
    queryFn: () => api.portfolioHistory(parametrosDoPeriodo(periodo, new Date())),
  })
  const riskEvents = useQuery<RiskEvent[]>({
    queryKey: ['riskEvents'],
    queryFn: () => api.riskEvents(15),
  })
  // O que aconteceu antes de a tela abrir (ou durante uma queda do WebSocket):
  // sem isto o feed comecava vazio a cada recarga. O tempo real (`feed`) vai por
  // cima, sem repetir o que os dois caminhos trazem (`juntarAtividade`).
  const historico = useQuery<ItemDoFeed[]>({
    queryKey: ['atividade', LIMITE_DO_FEED],
    queryFn: () => api.atividade(LIMITE_DO_FEED),
  })
  const atividade = juntarAtividade(historico.data ?? [], feed, LIMITE_DO_FEED)
  const agora = new Date()
  // O log de auditoria e append-only e registra a troca de moeda de cotacao com
  // `before.quote_currency`/`after.quote_currency`. E a unica fonte que permite
  // ao frontend saber ATE QUANDO a serie de patrimonio esta em outra unidade —
  // o `EquityPoint` da API traz so timestamp e valor.
  const audit = useQuery<AuditEntry[]>({
    queryKey: ['audit', AUDIT_LIMITE],
    queryFn: () => api.audit(AUDIT_LIMITE),
  })

  const reset = useMutation({
    mutationFn: api.resetCircuitBreaker,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['health'] })
      queryClient.invalidateQueries({ queryKey: ['riskConfig'] })
    },
  })

  const current = portfolio.data?.current

  const pontos = history.data ?? []
  const entradas = audit.data ?? []
  const fronteira = fronteiraDaMoeda(
    entradas,
    moeda,
    pontos[0]?.timestamp ?? null,
    entradas.length < AUDIT_LIMITE,
  )
  const serie = serieNaMoedaAtual(pontos, fronteira)
  const omitidos = pontos.length - serie.length
  // A unidade so e afirmada quando se PROVA que a serie inteira esta nela.
  // Sem prova, o grafico mostra numero sem unidade — regra 3 do projeto: diante
  // de duvida, nao arrisca. Medido antes: o tooltip lia "150,00 USDC" sobre um
  // ponto de 150 BRL e "19,29 USDC" sobre um ponto da epoca do USDT.
  const moedaDaSerie = fronteira.tipo === 'desconhecida' ? '' : moeda
  // `toNumber` e a fronteira de renderizacao: dinheiro chega como string e so
  // vira `number` aqui, porque o SVG desenha em pixels. Nenhuma conta e feita
  // sobre esses numeros — a serie e plotada como veio do backend.
  const curve = serie.map((point) => ({
    time: point.timestamp,
    value: toNumber(point.total_value),
  }))

  // O "+51,84% em 24h" verde vinha do backend comparando 19,29 (era USDT) com
  // 29,29 (USDC) — dois numeros de unidades diferentes — ao lado de um grafico
  // que desenhava uma queda. Razao entre unidades diferentes nao e percentual.
  const travessia24h = comparacaoAtravessaTroca(fronteira, Date.now(), 24)

  const allocations = Object.entries(current?.allocations ?? {})
    .map(([asset, share]) => ({ asset, share }))
    .sort((a, b) => b.share - a.share)
  const fatias = allocations.map((entry, index) => ({
    label: entry.asset,
    value: entry.share,
    color: SLICE_COLORS[index % SLICE_COLORS.length]!,
  }))

  const posicoes = posicoesAbertas(current?.positions ?? [], moeda)
  const observados = health.data?.symbols ?? []
  const carregandoGrafico = history.isLoading || audit.isLoading

  return (
    <>
      <div className="page-header">
        <div>
          <h1>Dashboard</h1>
          <p>Patrimônio, alocação e o que os agentes decidiram.</p>
        </div>
      </div>

      <SizingBanner health={health.data} />
      <CircuitBreakerBanner
        active={health.data?.circuit_breaker_active ?? false}
        onReset={() => reset.mutate()}
        resetting={reset.isPending}
        // Sem isto, um rearme recusado nao aparecia em lugar nenhum desta tela.
        erro={reset.isError ? mensagemDeErro(reset.error) : null}
      />

      {/* Falha dita como falha: sem isto os cartoes mostravam "—" e "0" como se
          o sistema nao tivesse patrimonio nem operacoes. */}
      {portfolio.isError && <ErroDeCarga error={portfolio.error} oQue="o patrimônio" />}

      <div className="grid grid-4" style={{ marginBottom: 14 }}>
        <Stat
          label="Patrimônio total"
          value={current ? money(current.total_value, moeda) : '—'}
          change={travessia24h ? undefined : portfolio.data?.change_24h_pct}
          hint={
            travessia24h
              ? fronteira.tipo === 'trocada'
                ? `sem 24h comparável: a cotação virou ${moeda} em ${dateTime(fronteira.desde)}`
                : 'sem 24h comparável: a unidade da série antiga não é conhecida'
              : 'em 24h'
          }
        />
        <Stat
          label="Caixa disponível"
          value={current ? money(current.cash_value, moeda) : '—'}
          hint={current ? `${money(current.positions_value, moeda)} em posições` : undefined}
        />
        <Stat
          label="PnL realizado"
          value={current ? money(current.realized_pnl, moeda) : '—'}
          hint={current ? `${money(current.unrealized_pnl, moeda)} não realizado` : undefined}
        />
        <Stat
          label="Operações hoje"
          value={String(portfolio.data?.trades_today ?? 0)}
          // Sem `change`: pendurar a variacao do PATRIMONIO em 7 dias embaixo de
          // uma CONTAGEM de operacoes do dia lia como se a contagem tivesse
          // variado — e com historico curto o campo vinha nulo e a tela
          // mostrava "— em 7 dias".
          hint={
            (portfolio.data?.trades_today ?? 0) === 0
              ? 'nenhuma desde a meia-noite'
              : 'desde a meia-noite'
          }
        />
      </div>

      {/* "Sem entrada que pague as taxas" ou defeito? (CRYP-102) */}
      <div style={{ marginBottom: 14 }}>
        <PulsoDoMotor />
      </div>

      <div className="grid grid-2" style={{ marginBottom: 14 }}>
        <Card
          title="Evolução do patrimônio"
          subtitle={`Período: ${rotuloDoPeriodo(periodo)}`}
          action={<SeletorDePeriodo periodo={periodo} onChange={setPeriodo} />}
        >
          {carregandoGrafico ? (
            <Loading />
          ) : history.isError && !history.data ? (
            <ErroDeCarga error={history.error} oQue="o histórico de patrimônio" />
          ) : curve.length < 2 ? (
            <Empty>
              Ainda não há histórico suficiente para o gráfico.
              <br />O Portfolio Agent grava um ponto por minuto enquanto o sistema roda.
              {omitidos > 0 && fronteira.tipo === 'trocada' && (
                <>
                  <br />
                  {omitidos} ponto(s) desta faixa são anteriores à troca de moeda e estão em{' '}
                  {fronteira.anterior}.
                </>
              )}
            </Empty>
          ) : (
            <>
              <TimeSeriesChart
                data={curve}
                height={260}
                fill
                formatValue={(value) => money(value, moedaDaSerie)}
                valueLabel="patrimônio"
              />
              {fronteira.tipo === 'trocada' && omitidos > 0 && (
                <div className="chart-note">
                  Série cortada em <strong>{dateTime(fronteira.desde)}</strong>, quando a cotação
                  passou a {moeda}. Ficaram fora {omitidos}{' '}
                  {omitidos === 1 ? 'ponto anterior' : 'pontos anteriores'}, medidos em{' '}
                  {fronteira.anterior}: patrimônio em unidades diferentes não forma uma curva.
                </div>
              )}
              {audit.isError && (
                <ErroDeCarga error={audit.error} oQue="o log de auditoria (moeda da série)" />
              )}
              {fronteira.tipo === 'desconhecida' && (
                <div className="chart-note">
                  Valores <strong>sem unidade</strong> de propósito. O log de auditoria consultado
                  não cobre o início desta série, então não há como provar em que moeda os pontos
                  antigos foram medidos — e afirmar a moeda de hoje sobre eles seria mentir.
                </div>
              )}
            </>
          )}
        </Card>

        <Card
          title="Alocação por ativo"
          subtitle={`Sobre o patrimônio total, incluindo o caixa${moeda ? ` em ${moeda}` : ''}.`}
        >
          {portfolio.isError && !portfolio.data ? (
            <ErroDeCarga error={portfolio.error} oQue="a alocação" />
          ) : fatias.length === 0 ? (
            <Empty>Sem patrimônio apurado ainda.</Empty>
          ) : fatias.length === 1 ? (
            // Fatia unica: um anel de 180 px para dizer "100,00%" gasta um quarto
            // do card e nao informa nada. E o estado real de hoje — carteira toda
            // em caixa — entao ele precisa ser o estado BEM resolvido, nao a
            // degeneracao de um grafico feito para varios ativos.
            <div className="stack" style={{ gap: 12 }}>
              <CompositionBar data={fatias} />
              <div className="row-tight" style={{ justifyContent: 'space-between' }}>
                <span className="row-tight" style={{ gap: 7 }}>
                  <span className="dot" style={{ background: fatias[0]!.color }} />
                  <strong>{fatias[0]!.label}</strong>
                </span>
                <span className="num muted">{percent(fatias[0]!.value)}</span>
              </div>
              <div className="hint">
                Um único ativo no patrimônio: nada comprado ainda.
                {health.data?.sizing_detail && (
                  <>
                    {' '}
                    Quando o primeiro sinal for aprovado, {health.data.sizing_detail}.
                  </>
                )}
              </div>
            </div>
          ) : (
            <div className="row" style={{ alignItems: 'center', gap: 18 }}>
              {/* Tamanho fixo, nao medido: dentro de um flex um container
                  responsivo mede 0 na primeira renderizacao e o donut some. */}
              <div style={{ flexShrink: 0 }}>
                <DonutChart data={fatias} formatValue={(value) => percent(value)} />
              </div>

              <div style={{ flex: 1, minWidth: 160 }}>
                {fatias.map((fatia) => (
                  <div
                    key={fatia.label}
                    className="row-tight"
                    style={{ justifyContent: 'space-between', padding: '4px 0' }}
                  >
                    <span className="row-tight" style={{ gap: 7 }}>
                      <span className="dot" style={{ background: fatia.color }} />
                      {fatia.label}
                    </span>
                    <span className="num muted">{percent(fatia.value)}</span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </Card>
      </div>

      <div className="grid grid-2">
        <Card title="Posições">
          {portfolio.isError && !portfolio.data ? (
            <ErroDeCarga error={portfolio.error} oQue="as posições" />
          ) : posicoes.length === 0 ? (
            // O estado vazio de HOJE, e o que o dono vai olhar por dias. Ele
            // responde a pergunta seguinte — "esperando o quê, em quê?" — em vez
            // de so constatar a ausencia.
            <Empty>
              Nenhuma posição aberta.
              <br />
              {moeda
                ? `O patrimônio está todo em caixa (${moeda}) esperando o primeiro sinal aprovado.`
                : 'O patrimônio está todo em caixa esperando o primeiro sinal aprovado.'}
              {observados.length > 0 && (
                <div className="watchlist">
                  <div className="card-title" style={{ marginBottom: 8 }}>
                    Observando {observados.length} {observados.length === 1 ? 'par' : 'pares'}
                  </div>
                  <div className="chip-row">
                    {observados.map((par) => (
                      <span key={par} className="chip">{par}</span>
                    ))}
                  </div>
                </div>
              )}
            </Empty>
          ) : (
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Ativo</th>
                    <th className="right">Quantidade</th>
                    <th className="right">Preço médio{moeda && ` (${moeda})`}</th>
                    <th className="right">Atual{moeda && ` (${moeda})`}</th>
                    <th className="right">PnL{moeda && ` (${moeda})`}</th>
                  </tr>
                </thead>
                <tbody>
                  {posicoes.map((position) => {
                    // `toNumber` so decide a COR; o valor exibido continua vindo
                    // da string original, sem passar por float.
                    const pnl = toNumber(position.unrealized_pnl)
                    const onde = exchangesDaPosicao(position)
                    return (
                      <tr key={position.asset}>
                        <td>
                          <strong>{position.asset}</strong>
                          {onde && <div className="hint">{onde}</div>}
                        </td>
                        <td className="right">{quantity(position.quantity)}</td>
                        {/* `price`, nao `money`: com 2 casas, PEPE a 0,0000095
                            aparecia como "Preço médio 0,00 · Atual 0,00". */}
                        <td className="right muted">
                          {position.average_price ? price(position.average_price) : '—'}
                        </td>
                        <td className="right">
                          {position.current_price ? price(position.current_price) : '—'}
                        </td>
                        <td className={`right ${pnl > 0 ? 'positive' : pnl < 0 ? 'negative' : 'muted'}`}>
                          {money(position.unrealized_pnl, '')}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>

        <Card title="Atividade em tempo real">
          {atividade.length === 0 && historico.isLoading ? (
            <Loading />
          ) : atividade.length === 0 && historico.isError ? (
            <ErroDeCarga error={historico.error} oQue="a atividade recente" />
          ) : atividade.length === 0 ? (
            <Empty>
              Nenhum evento registrado ainda.
              <br />
              Sinais, decisões de risco, execuções, alertas e subidas do sistema aparecem aqui.
            </Empty>
          ) : (
            <div className="feed">
              {atividade.map((item) => (
                // A chave do evento, e nao o indice: os itens entram no topo, e
                // com `key={index}` o React reaproveitava cada linha para o
                // evento seguinte.
                <div key={chaveDoEvento(item)} className={`feed-item ${item.event}`}>
                  <span className="feed-time">{horaDoFeed(item.at, agora)}</span>
                  <span>{descreverEvento(item.event, item.data, moeda)}</span>
                </div>
              ))}
            </div>
          )}
        </Card>
      </div>

      <div style={{ marginTop: 14 }}>
        <Card title="Decisões recentes do Risk Manager">
          {riskEvents.isLoading ? (
            <Loading />
          ) : riskEvents.isError && !riskEvents.data ? (
            <ErroDeCarga error={riskEvents.error} oQue="as decisões do Risk Manager" />
          ) : (riskEvents.data ?? []).length === 0 ? (
            <Empty>Nenhuma decisão registrada ainda.</Empty>
          ) : (
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Quando</th>
                    <th>Par</th>
                    <th>Decisão</th>
                    <th>Motivo</th>
                    <th className="right">Valor</th>
                  </tr>
                </thead>
                <tbody>
                  {(riskEvents.data ?? []).map((event) => {
                    const par = parDoEvento(event)
                    const decisao = rotuloDeDecisao(event)
                    return (
                      <tr key={event.id}>
                        <td className="muted nowrap">{dateTime(event.created_at)}</td>
                        <td>{par || '—'}</td>
                        <td>
                          <span className={`badge ${decisao.classe}`}>{decisao.texto}</span>
                        </td>
                        <td className="muted" style={{ maxWidth: 420 }}>
                          {event.reasons.length > 0
                            ? event.reasons.join(' · ')
                            : event.decision === 'approved'
                              ? 'dentro de todos os limites'
                              : '—'}
                        </td>
                        <td className="right">
                          {event.approved_notional
                            ? money(event.approved_notional, unidadeDoEvento(event))
                            : '—'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </div>
    </>
  )
}
