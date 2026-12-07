import { useQuery } from '@tanstack/react-query'
import { useId, useState } from 'react'

import { dateTime, price } from '../api/format'
import { chaveDoPeriodo, parametrosDoPeriodo, rotuloDoPeriodo, type Periodo } from '../api/periodo'
import {
  celulaDefasada,
  classeDoAlerta,
  duracao,
  duracaoDoPrazo,
  faltaParaGatilho,
  fraseDoGrupo,
  fraseDoSilencio,
  rotuloDoAlerta,
  gradeDaMatriz,
  graficoDoPar,
  instanteDoCandle,
  proximidadeEmCandles,
  resultadoPct,
  rotuloDaSaida,
  rotuloDoResultado,
  tomDoResultado,
  type AvaliacoesPar,
  type ESe,
  type Funil,
  type Matriz,
  type Silencios,
} from '../api/radarTela'
import { telaRadarApi } from '../api/radarCliente'
import { HorizontalBars, MultiSeriesChart } from '../components/Charts'
import { SeletorDePeriodo, usePeriodo } from '../components/Periodo'
import { Card, Empty, ErroDeCarga, Loading } from '../components/Shared'

/** Quantas entradas do "E se" a tabela mostra (o resumo conta todas). */
const ENTRADAS_NA_TABELA = 50

/**
 * Radar: por que o sistema (nao) opera.
 *
 * Pedido do Paulo (06/12/2026): semanas sem operacao em `dry_run` pareciam
 * defeito. Esta tela separa "o motor avaliou e nao viu entrada que pague as
 * taxas" de "o motor parou", e mostra o que as recusas teriam dado.
 */
export default function Radar() {
  const [periodo, setPeriodo] = usePeriodo('radar', { tipo: 'atalho', dias: 30 })
  const chave = chaveDoPeriodo(periodo)
  const [escolhido, setEscolhido] = useState<{ par: string; estrategia: string } | null>(null)

  const funil = useQuery<Funil>({
    queryKey: ['radarFunil', chave],
    queryFn: () => telaRadarApi.funil(parametrosDoPeriodo(periodo, new Date())),
    refetchInterval: 60_000,
  })
  const matriz = useQuery<Matriz>({
    queryKey: ['radarMatriz'],
    queryFn: telaRadarApi.matriz,
    refetchInterval: 60_000,
  })
  const grade = matriz.data ? gradeDaMatriz(matriz.data) : null
  // Sem escolha, o grafico abre no par mais perto do gatilho de compra.
  const alvo =
    escolhido ??
    (grade && grade.pares.length > 0 && grade.estrategias.length > 0
      ? { par: grade.pares[0]!, estrategia: grade.estrategias[0]! }
      : null)

  const avaliacoes = useQuery<AvaliacoesPar>({
    queryKey: ['radarAvaliacoes', chave, alvo?.par],
    queryFn: () => telaRadarApi.avaliacoes(parametrosDoPeriodo(periodo, new Date()), alvo!.par),
    enabled: alvo !== null,
  })
  const eSe = useQuery<ESe>({
    queryKey: ['radarESe', chave],
    queryFn: () => telaRadarApi.eSe(parametrosDoPeriodo(periodo, new Date())),
  })
  const silencios = useQuery<Silencios>({
    queryKey: ['radarSilencios', chave],
    queryFn: () => telaRadarApi.silencios(parametrosDoPeriodo(periodo, new Date())),
    refetchInterval: 60_000,
  })

  return (
    <>
      <Cabecalho periodo={periodo} onChange={setPeriodo} />
      <div className="stack">
        <Card
          title="Funil das decisões"
          subtitle={`Da avaliação de cada candle à ordem executada — ${rotuloDoPeriodo(periodo)}`}
        >
          {funil.isLoading ? (
            <Loading />
          ) : funil.isError || !funil.data ? (
            <ErroDeCarga error={funil.error} oQue="o funil das decisões" />
          ) : (
            <BlocoFunil funil={funil.data} />
          )}
        </Card>

        <Card
          title="Par × estratégia agora"
          subtitle="A última avaliação de cada par e quanto falta para o gatilho de compra. Clique para ver o gráfico."
        >
          {matriz.isLoading ? (
            <Loading />
          ) : matriz.isError || !matriz.data || !grade ? (
            <ErroDeCarga error={matriz.error} oQue="a matriz par × estratégia" />
          ) : grade.pares.length === 0 ? (
            <Empty>
              <div className="empty-title">Nenhuma avaliação registrada ainda</div>
              <div className="empty-text">
                O registro começa no primeiro candle fechado depois que o sistema sobe com o
                Radar.
              </div>
            </Empty>
          ) : (
            <BlocoMatriz matriz={matriz.data} alvo={alvo} onEscolher={setEscolhido} />
          )}
        </Card>

        <Card
          title={alvo ? `Gráfico — ${alvo.par} · ${alvo.estrategia}` : 'Gráfico do par'}
          subtitle="Fechamento, indicadores e a linha de gatilho: o fechamento que dispararia a compra no candle seguinte. Os pontos marcam onde o gatilho foi tocado ou chegou perto, e o porquê."
        >
          {alvo === null ? (
            <Empty>
              <div className="empty-text">Sem par avaliado para desenhar.</div>
            </Empty>
          ) : avaliacoes.isLoading ? (
            <Loading />
          ) : avaliacoes.isError || !avaliacoes.data ? (
            <ErroDeCarga error={avaliacoes.error} oQue={`as avaliações de ${alvo.par}`} />
          ) : (
            <BlocoGrafico dados={avaliacoes.data} estrategia={alvo.estrategia} />
          )}
        </Card>

        <Card
          title="E se tivesse comprado?"
          subtitle="O resultado, depois das taxas, das entradas recusadas no período, com os candles que vieram depois."
        >
          {eSe.isLoading ? (
            <Loading />
          ) : eSe.isError || !eSe.data ? (
            <ErroDeCarga error={eSe.error} oQue="a simulação das entradas recusadas" />
          ) : (
            <BlocoESe dados={eSe.data} />
          )}
        </Card>

        <Card
          title="Silêncios e alertas"
          subtitle="Trechos em que não chegou candle ou em que nenhuma estratégia avaliou, e os alertas do período."
        >
          {silencios.isLoading ? (
            <Loading />
          ) : silencios.isError || !silencios.data ? (
            <ErroDeCarga error={silencios.error} oQue="o histórico de silêncios" />
          ) : (
            <BlocoSilencios dados={silencios.data} />
          )}
        </Card>
      </div>
    </>
  )
}

function Cabecalho({ periodo, onChange }: { periodo: Periodo; onChange: (p: Periodo) => void }) {
  return (
    <div className="page-header">
      <div>
        <h1>Radar</h1>
        <p>
          Por que o sistema opera ou não: o que o motor avaliou, quão perto chegou e o que as
          recusas teriam dado — {rotuloDoPeriodo(periodo)}.
        </p>
      </div>
      <SeletorDePeriodo periodo={periodo} onChange={onChange} />
    </div>
  )
}

// ---------------------------------------------------------------------------
// Funil
// ---------------------------------------------------------------------------
const MOTIVOS_DE_RECUSA: Record<string, string> = {
  janela_estreita: 'janela estreita (piso de largura)',
  risco: 'rejeitados pelo Risco',
  aquecendo: 'aquecendo (candles insuficientes)',
  janela_recusada: 'janela de candles recusada',
  erro: 'erro na estratégia',
}

function BlocoFunil({ funil }: { funil: Funil }) {
  const c = funil.contagens
  const recusas = Object.entries(c.recusas).filter(([, total]) => total > 0)
  return (
    <div className="grid grid-2">
      <div>
        <HorizontalBars
          itens={funil.etapas.map((e) => ({ rotulo: e.rotulo, valor: e.total }))}
          formatValue={(v) => v.toLocaleString('pt-BR')}
          corNeutra="var(--accent)"
        />
        <div className="chart-note">
          Sinais, aprovações e ordens vêm das próprias tabelas e contam também o que aconteceu
          antes de o registro das avaliações existir.
        </div>
      </div>
      <div className="stack" style={{ gap: 10 }}>
        <div>
          <div className="card-title">Recusas por motivo</div>
          {recusas.length === 0 ? (
            <div className="hint">Nenhuma recusa no período.</div>
          ) : (
            <HorizontalBars
              itens={recusas.map(([motivo, total]) => ({
                rotulo: MOTIVOS_DE_RECUSA[motivo] ?? motivo,
                valor: total,
              }))}
              formatValue={(v) => v.toLocaleString('pt-BR')}
              corNeutra="var(--warning)"
            />
          )}
        </div>
        {c.risco.motivos.length > 0 && (
          <div>
            <div className="card-title">O que o Risco recusou</div>
            <HorizontalBars
              itens={c.risco.motivos.map((m) => ({
                rotulo: m.motivo,
                valor: m.total,
                detalhe: `ex.: ${m.exemplo}`,
              }))}
              formatValue={(v) => v.toLocaleString('pt-BR')}
              corNeutra="var(--negative)"
              rotulosLongos
            />
          </div>
        )}
        <div className="hint">
          {Object.entries(c.por_resultado)
            .filter(([, total]) => total > 0)
            .map(([resultado, total]) => `${rotuloDoResultado(resultado)}: ${total}`)
            .join(' · ') || 'Nenhuma avaliação no período.'}
        </div>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Matriz
// ---------------------------------------------------------------------------
function BlocoMatriz({
  matriz,
  alvo,
  onEscolher,
}: {
  matriz: Matriz
  alvo: { par: string; estrategia: string } | null
  onEscolher: (escolha: { par: string; estrategia: string }) => void
}) {
  const grade = gradeDaMatriz(matriz)
  const agora = new Date()
  return (
    <>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Par</th>
              {grade.estrategias.map((e) => (
                <th key={e}>
                  {e}
                  {!matriz.estrategias.includes(e) && <span className="faint"> (inativa)</span>}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {grade.pares.map((par) => (
              <tr key={par}>
                <td className="nowrap">
                  <strong>{par}</strong>
                </td>
                {grade.estrategias.map((estrategia) => {
                  const av = grade.celula(par, estrategia)
                  if (!av) {
                    return (
                      <td key={estrategia} className="faint">
                        —
                      </td>
                    )
                  }
                  const selecionada = alvo?.par === par && alvo?.estrategia === estrategia
                  const defasada = celulaDefasada(av.candle_time, matriz.timeframe, agora)
                  return (
                    <td key={estrategia}>
                      <button
                        className={`radar-celula ${selecionada ? 'selecionada' : ''} ${defasada ? 'radar-defasada' : ''}`}
                        onClick={() => onEscolher({ par, estrategia })}
                        aria-pressed={selecionada}
                        title={av.detail ?? undefined}
                      >
                        <span className={`badge ${tomDoResultado(av.result)}`}>
                          {rotuloDoResultado(av.result)}
                        </span>
                        <span className="num">{faltaParaGatilho(av)}</span>
                        <span className="faint">
                          {proximidadeEmCandles(av.proximity) || ' '}
                          {defasada ? ` · última em ${instanteDoCandle(av.candle_time, matriz.timeframe)}` : ''}
                        </span>
                      </button>
                    </td>
                  )
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="chart-note">
        Timeframe {matriz.timeframe}. "Candles típicos" compara o que falta com o movimento médio
        de um candle do próprio par: até 1 é "perto". Só a compra conta — sem posição, a venda
        não vira ordem. Célula apagada: avaliação de mais de dois candles atrás.
      </div>
    </>
  )
}

// ---------------------------------------------------------------------------
// Grafico do par
// ---------------------------------------------------------------------------
function BlocoGrafico({ dados, estrategia }: { dados: AvaliacoesPar; estrategia: string }) {
  if (dados.candles.length === 0) {
    return (
      <Empty>
        <div className="empty-text">Nenhum candle de {dados.symbol} no período.</div>
      </Empty>
    )
  }
  const g = graficoDoPar(dados, estrategia)
  const series = [
    { nome: 'Fechamento', cor: '#58a6ff', valores: g.fechamento },
    ...g.indicadores,
    { nome: 'Gatilho de compra', cor: '#3fb950', valores: g.gatilho },
  ]
  const avaliacoesDaEstrategia = dados.avaliacoes.filter((a) => a.strategy === estrategia)
  const marcadas = avaliacoesDaEstrategia.filter((a) => a.result !== 'sem_gatilho').reverse()
  return (
    <>
      <MultiSeriesChart
        instantes={g.instantes}
        series={series}
        height={280}
        formatValue={price}
        formatY={price}
        marcas={g.marcas}
      />
      <div className="chart-note">
        {avaliacoesDaEstrategia.length} avaliação(ões) de {estrategia} no período
        {dados.truncado ? ' (cortado: vieram as mais novas)' : ''}. O registro das avaliações
        começou no CRYP-101; antes dele há só o preço.
      </div>
      {marcadas.length > 0 && (
        <div className="table-wrap" style={{ marginTop: 10 }}>
          <table>
            <thead>
              <tr>
                <th>Candle</th>
                <th>Resultado</th>
                <th>Por quê</th>
              </tr>
            </thead>
            <tbody>
              {marcadas.slice(0, 30).map((a) => (
                <tr key={a.candle_time}>
                  <td className="nowrap">{instanteDoCandle(a.candle_time, dados.timeframe)}</td>
                  <td>
                    <span className={`badge ${tomDoResultado(a.result)}`}>
                      {rotuloDoResultado(a.result)}
                    </span>
                  </td>
                  <td>{a.detail ?? '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  )
}

// ---------------------------------------------------------------------------
// E se tivesse comprado?
// ---------------------------------------------------------------------------
function BlocoESe({ dados }: { dados: ESe }) {
  const p = dados.premissas
  const pct = (fracao: number) =>
    `${(fracao * 100).toLocaleString('pt-BR', { maximumFractionDigits: 2 })}%`
  const entradas = dados.entradas.slice(0, ENTRADAS_NA_TABELA)
  return (
    <>
      <div className="grid grid-4">
        {dados.grupos.map((g) => (
          <div key={g.grupo} className="card">
            <div className="card-title">{g.rotulo}</div>
            <div className={`stat-value ${(g.media_pct ?? 0) > 0 ? 'positive' : (g.media_pct ?? 0) < 0 ? 'negative' : ''}`}>
              {g.encerradas > 0 ? resultadoPct(g.media_pct) : g.total}
            </div>
            <div className="stat-sub">
              {g.encerradas > 0 ? `média de ${g.total} entrada(s)` : 'entrada(s)'} — {fraseDoGrupo(g)}
            </div>
            {g.encerradas > 0 && (
              <div className="stat-sub faint">
                melhor {resultadoPct(g.melhor_pct)}, pior {resultadoPct(g.pior_pct)}; saídas: stop{' '}
                {g.por_saida.stop ?? 0}, alvo {g.por_saida.alvo ?? 0}, teto {g.por_saida.teto ?? 0}
              </div>
            )}
          </div>
        ))}
      </div>
      <div className="chart-note">
        Premissas: compra no fechamento do candle do gatilho; sai no stop de {pct(p.stop)} ou no
        alvo de {pct(p.alvo)} do Risco (a regra do backtest) ou no fechamento do {p.horizonte}º
        candle; taxa de {pct(p.taxa)} e deslizamento de {pct(p.deslizamento)} em cada ponta (os do
        paper trading). "Perto" não disparou o gatilho: é o que teria dado comprar ali mesmo assim.
      </div>
      {entradas.length > 0 && (
        <div className="table-wrap" style={{ marginTop: 10 }}>
          <table>
            <thead>
              <tr>
                <th>Gatilho</th>
                <th>Par</th>
                <th>Por que não comprou</th>
                <th className="right">Entrada</th>
                <th>Saída</th>
                <th className="right">Resultado</th>
              </tr>
            </thead>
            <tbody>
              {entradas.map((e) => (
                <tr key={`${e.grupo}-${e.symbol}-${e.strategy}-${e.candle_time}`}>
                  <td className="nowrap">{instanteDoCandle(e.candle_time, dados.timeframe)}</td>
                  <td className="nowrap">
                    {e.symbol} <span className="faint">{e.strategy}</span>
                  </td>
                  <td>{e.motivo ?? rotuloDoResultado(e.grupo)}</td>
                  <td className="right">{price(e.preco_entrada)}</td>
                  <td className="nowrap">
                    {rotuloDaSaida(e.saida)}
                    {e.candles > 0 && <span className="faint"> · {e.candles} candle(s)</span>}
                  </td>
                  <td
                    className={`right ${(e.resultado_pct ?? 0) > 0 ? 'positive' : (e.resultado_pct ?? 0) < 0 ? 'negative' : ''}`}
                  >
                    {resultadoPct(e.resultado_pct)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {(dados.truncado || dados.entradas.length > entradas.length) && (
            <div className="chart-note">
              Mostrando as {entradas.length} mais novas; o resumo acima conta todas
              {dados.truncado ? ' as simuladas (havia mais que o teto da consulta)' : ''}.
            </div>
          )}
        </div>
      )}
    </>
  )
}

// ---------------------------------------------------------------------------
// Silencios e alertas
// ---------------------------------------------------------------------------
function BlocoSilencios({ dados }: { dados: Silencios }) {
  const idTipo = useId()
  const [tipo, setTipo] = useState('')
  const lista = dados.silencios.filter((s) => !tipo || s.tipo === tipo)
  return (
    <>
      <div className="row" style={{ justifyContent: 'space-between', marginBottom: 10 }}>
        <div className="hint">
          Timeframe {dados.timeframe}. Último candle gravado:{' '}
          {dados.ultimo_candle ? instanteDoCandle(dados.ultimo_candle, dados.timeframe) : 'nenhum'}. Registro das avaliações
          desde: {dados.registro_desde ? instanteDoCandle(dados.registro_desde, dados.timeframe) : 'ainda sem avaliação'}{' '}
          (antes disso não há como medir o motor). O alerta de silêncio avisa depois de{' '}
          <strong>{duracaoDoPrazo(dados.prazo_alerta_segundos * 1000)}</strong> sem candle novo ou
          sem avaliação no {dados.timeframe} (ajuste a folga em Configurações).
        </div>
        <div className="field" style={{ maxWidth: 180 }}>
          <label htmlFor={idTipo}>Tipo</label>
          <select id={idTipo} value={tipo} onChange={(e) => setTipo(e.target.value)}>
            <option value="">Todos</option>
            <option value="dado">Sem dado de mercado</option>
            <option value="motor">Sem avaliação</option>
          </select>
        </div>
      </div>
      {dados.alerta_aberto && (
        <div className="alert-banner" style={{ marginBottom: 10 }} role="alert">
          <div>
            <strong>
              Silêncio em curso desde {dateTime(dados.alerta_aberto.criado_em)}:{' '}
              {rotuloDoAlerta(dados.alerta_aberto.tipo)}.
            </strong>{' '}
            <span className="muted">{dados.alerta_aberto.detalhe}</span>
          </div>
        </div>
      )}
      {lista.length === 0 ? (
        <Empty>
          <div className="empty-title">Nenhum silêncio no período</div>
          <div className="empty-text">
            Os candles chegaram e foram avaliados. Sem operação, a causa está no funil e na matriz
            acima: o mercado não chegou ao gatilho.
          </div>
        </Empty>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>De</th>
                <th>Até</th>
                <th>Duração</th>
                <th>O que houve</th>
              </tr>
            </thead>
            <tbody>
              {lista.map((s) => (
                <tr key={`${s.tipo}-${s.inicio}`}>
                  <td className="nowrap">{instanteDoCandle(s.inicio, dados.timeframe)}</td>
                  <td className="nowrap">{s.em_curso ? 'agora' : instanteDoCandle(s.fim, dados.timeframe)}</td>
                  <td className="nowrap">{duracao(s.inicio, s.fim)}</td>
                  <td>
                    <span className={`badge ${s.tipo === 'dado' ? 'badge-warning' : 'badge-negative'}`}>
                      {s.tipo === 'dado' ? 'sem dado' : 'sem avaliação'}
                    </span>{' '}
                    {fraseDoSilencio(s)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="card-title" style={{ marginTop: 14 }}>
        Alertas
      </div>
      {dados.alertas.length === 0 ? (
        <div className="hint">
          Nenhum alerta no período: nem silêncio do motor fora do prazo, nem circuit breaker.
        </div>
      ) : (
        <div className="feed">
          {dados.alertas.map((a) => (
            <div key={`${a.tipo}-${a.criado_em}`} className={classeDoAlerta(a.tipo)}>
              <span className="feed-time">{dateTime(a.criado_em)}</span>
              <span>
                <strong>{rotuloDoAlerta(a.tipo)}</strong>: {a.detalhe}
              </span>
            </div>
          ))}
        </div>
      )}
    </>
  )
}
