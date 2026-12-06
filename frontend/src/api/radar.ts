/**
 * Radar (CRYP-103): tipos e as decisoes de exibicao da tela Radar.
 *
 * Contrato campo a campo em `docs/RADAR.md`. Em arquivo proprio para nao
 * disputar `types.ts` e `client.ts` com o card "pulso do motor" (CRYP-102); o
 * cliente HTTP esta em `radarCliente.ts`, porque este arquivo e carregado pelas
 * verificacoes no Node (`checks/telas.check.ts`), que chamam as funcoes puras
 * daqui com dados medidos no sistema.
 */

import type { Money } from './types'

// ---------------------------------------------------------------------------
// Tipos (espelham `api/schemas.py`)
// ---------------------------------------------------------------------------

export type Resultado =
  | 'aquecendo'
  | 'sem_gatilho'
  | 'perto'
  | 'janela_estreita'
  | 'sinal'
  | 'janela_recusada'
  | 'erro'

export interface Avaliacao {
  exchange: string
  symbol: string
  timeframe: string
  strategy: string
  candle_time: string
  evaluated_at: string
  result: Resultado | string
  trigger_side: 'compra' | 'venda' | null
  distance: number | null
  threshold: number | null
  distance_unit: 'pct_preco' | 'pontos_rsi' | 'percent_b' | null
  proximity: number | null
  detail: string | null
  signal_id: string | null
  indicators: Record<string, number | null>
}

export interface Contagens {
  avaliacoes: number
  por_resultado: Record<string, number>
  gatilhos_tocados: number
  recusas: Record<string, number>
  sinais: number
  sinais_por_direcao: Record<string, number>
  risco: { aprovados: number; rejeitados: number; motivos: { motivo: string; total: number; exemplo: string }[] }
  ordens_executadas: number
  ordens_por_lado: Record<string, number>
}

export interface Funil {
  inicio: string
  fim: string
  symbol: string | null
  strategy: string | null
  etapas: { etapa: string; rotulo: string; total: number }[]
  contagens: Contagens
  por_par_estrategia: { symbol: string; strategy: string; result: string; total: number }[]
}

export interface Matriz {
  timeframe: string
  estrategias: string[]
  celulas: Avaliacao[]
}

export interface CandleRadar {
  open_time: string
  open: Money
  high: Money
  low: Money
  close: Money
}

export interface AvaliacoesPar {
  symbol: string
  timeframe: string
  inicio: string
  fim: string
  truncado: boolean
  avaliacoes: Avaliacao[]
  candles: CandleRadar[]
}

export interface ResumoESe {
  grupo: 'janela_estreita' | 'risco' | 'perto' | string
  rotulo: string
  total: number
  encerradas: number
  em_aberto: number
  sem_candles: number
  positivas: number
  negativas: number
  por_saida: Record<string, number>
  media_pct: number | null
  media_em_aberto_pct: number | null
  melhor_pct: number | null
  pior_pct: number | null
}

export interface EntradaESe {
  grupo: string
  symbol: string
  strategy: string
  candle_time: string
  preco_gatilho: Money
  preco_entrada: Money
  preco_saida: Money | null
  saida: 'stop' | 'alvo' | 'teto' | 'em_aberto' | 'sem_candles' | string
  candle_saida: string | null
  candles: number
  resultado_pct: number | null
  motivo: string | null
}

export interface ESe {
  inicio: string
  fim: string
  timeframe: string
  symbol: string | null
  strategy: string | null
  premissas: { taxa: number; deslizamento: number; stop: number; alvo: number; horizonte: number }
  grupos: ResumoESe[]
  entradas: EntradaESe[]
  truncado: boolean
}

export interface Silencio {
  tipo: 'dado' | 'motor' | string
  inicio: string
  fim: string
  candles: number
  em_curso: boolean
}

export interface Silencios {
  inicio: string
  fim: string
  timeframe: string
  registro_desde: string | null
  ultimo_candle: string | null
  silencios: Silencio[]
  alertas: { criado_em: string; tipo: string; detalhe: string }[]
}

// ---------------------------------------------------------------------------
// Decisoes de exibicao (puras)
// ---------------------------------------------------------------------------

const LOCALE = 'pt-BR'

function numero(valor: number, casas = 1): string {
  return valor.toLocaleString(LOCALE, { minimumFractionDigits: casas, maximumFractionDigits: casas })
}

/** Nome e tom de cada resultado, como a tela os mostra. */
export const RESULTADOS: Record<string, { rotulo: string; tom: string; cor: string }> = {
  sinal: { rotulo: 'sinal', tom: 'badge-positive', cor: '#3fb950' },
  janela_estreita: { rotulo: 'janela estreita', tom: 'badge-warning', cor: '#d29922' },
  perto: { rotulo: 'perto', tom: 'badge-accent', cor: '#58a6ff' },
  sem_gatilho: { rotulo: 'sem gatilho', tom: 'badge-neutral', cor: '#8b949e' },
  aquecendo: { rotulo: 'aquecendo', tom: 'badge-neutral', cor: '#8b949e' },
  janela_recusada: { rotulo: 'janela recusada', tom: 'badge-negative', cor: '#f85149' },
  erro: { rotulo: 'erro', tom: 'badge-negative', cor: '#f85149' },
}

export function rotuloDoResultado(resultado: string): string {
  return RESULTADOS[resultado]?.rotulo ?? resultado.replace(/_/g, ' ')
}

export function tomDoResultado(resultado: string): string {
  return RESULTADOS[resultado]?.tom ?? 'badge-neutral'
}

/**
 * Quanto falta para o gatilho, na unidade da estrategia.
 *
 * `pct_preco` sai com sinal (a direcao do movimento que dispara: a compra de
 * cruzamento precisa de alta); RSI em pontos; %B sem unidade. Gatilho de venda
 * diz que o proximo e venda: sem posicao, venda nao vira ordem.
 */
export function faltaParaGatilho(av: Pick<Avaliacao, 'result' | 'distance' | 'distance_unit' | 'trigger_side' | 'indicators'>): string {
  if (av.result === 'sinal' || av.result === 'janela_estreita') return 'no gatilho'
  if (av.distance === null || av.distance_unit === null) return '—'
  const lado = av.trigger_side === 'venda' ? ' (venda)' : ''
  if (av.distance_unit === 'pct_preco') {
    const fechamento = av.indicators?.close
    const alvo = av.indicators?.preco_gatilho
    // A distancia e |alvo - fechamento|; o sinal vem do lado em que o alvo esta.
    const sinal = fechamento != null && alvo != null && alvo < fechamento ? '−' : '+'
    return `${sinal}${numero(Math.abs(av.distance))}%${lado}`
  }
  if (av.distance_unit === 'pontos_rsi') return `${numero(av.distance)} pts de RSI${lado}`
  return `${numero(av.distance, 2)} de %B${lado}`
}

/** A proximidade em candles tipicos: "7,5 candles típicos" (≤ 1 e "perto"). */
export function proximidadeEmCandles(proximity: number | null): string {
  if (proximity === null) return ''
  if (proximity <= 1) return 'dentro de um candle típico'
  return `${numero(proximity)} candles típicos`
}

/** Linhas (pares) e colunas (estrategias) da matriz, com as ativas primeiro. */
export function gradeDaMatriz(matriz: Matriz): {
  pares: string[]
  estrategias: string[]
  celula: (par: string, estrategia: string) => Avaliacao | undefined
} {
  const mapa = new Map(matriz.celulas.map((c) => [`${c.symbol}|${c.strategy}`, c]))
  const extras = [...new Set(matriz.celulas.map((c) => c.strategy))]
    .filter((e) => !matriz.estrategias.includes(e))
    .sort()
  const pares = [...new Set(matriz.celulas.map((c) => c.symbol))].sort((a, b) => {
    // Mais perto do gatilho de compra primeiro; sem proximidade, no fim.
    const perto = (par: string) =>
      Math.min(
        ...matriz.celulas
          .filter((c) => c.symbol === par && matriz.estrategias.includes(c.strategy))
          .map((c) => c.proximity ?? Number.POSITIVE_INFINITY),
      )
    return perto(a) - perto(b) || a.localeCompare(b)
  })
  return {
    pares,
    estrategias: [...matriz.estrategias, ...extras],
    celula: (par, estrategia) => mapa.get(`${par}|${estrategia}`),
  }
}

/** Duracao de um timeframe em ms ("15m", "1h", "1d"); 0 se nao reconhecer. */
export function msDoTimeframe(timeframe: string): number {
  const m = /^(\d+)([mhdw])$/.exec(timeframe)
  if (!m) return 0
  const unidade = { m: 60_000, h: 3_600_000, d: 86_400_000, w: 604_800_000 }[m[2] as 'm' | 'h' | 'd' | 'w']
  return Number(m[1]) * unidade
}

/**
 * O instante de um candle como a tela o mostra.
 *
 * Candle de 1 dia ou mais abre a 00:00 UTC: em hora local (Brasil) virava
 * "04/12, 21:00" para o candle de 05/12. Nesses timeframes vale a DATA em UTC;
 * nos menores, data e hora locais.
 */
export function instanteDoCandle(instante: string, timeframe: string): string {
  const data = new Date(instante)
  if (msDoTimeframe(timeframe) >= 86_400_000) {
    return data.toLocaleDateString(LOCALE, { timeZone: 'UTC', day: '2-digit', month: '2-digit', year: '2-digit' })
  }
  return data.toLocaleString(LOCALE, {
    day: '2-digit',
    month: '2-digit',
    year: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

/**
 * A celula esta defasada? A ultima avaliacao devia ser do candle que fechou por
 * ultimo; mais de dois candles atras quer dizer que o motor nao avalia esse par.
 */
export function celulaDefasada(candleTime: string, timeframe: string, agora: Date): boolean {
  const passo = msDoTimeframe(timeframe)
  if (passo === 0) return false
  return agora.getTime() - Date.parse(candleTime) > 3 * passo
}

/** Indicadores na escala do preco, por estrategia, com o nome e a cor da serie. */
export const INDICADORES_DE_PRECO: Record<string, { chave: string; nome: string; cor: string }[]> = {
  ma_crossover: [
    { chave: 'ma_fast', nome: 'Média rápida', cor: '#d29922' },
    { chave: 'ma_slow', nome: 'Média lenta', cor: '#bc8cff' },
  ],
  macd_trend: [{ chave: 'ema_trend', nome: 'EMA de tendência', cor: '#bc8cff' }],
  bollinger_reversion: [
    { chave: 'bb_upper', nome: 'Banda superior', cor: '#bc8cff' },
    { chave: 'bb_middle', nome: 'Banda média', cor: '#d29922' },
    { chave: 'bb_lower', nome: 'Banda inferior', cor: '#39c5cf' },
  ],
  rsi_reversion: [],
}

export type Marca = { indice: number; cor: string; rotulo: string; detalhe: string }

/**
 * As series e as marcas do grafico de um par, para uma estrategia.
 *
 * O eixo e o dos candles. A linha de gatilho (`preco_gatilho`) e o fechamento
 * que dispararia a compra NO PROXIMO candle: fica no instante seguinte ao da
 * avaliacao, onde se compara com o fechamento que de fato veio. Depois do
 * ultimo candle entra um instante a mais, so com o gatilho: o que o proximo
 * fechamento precisa passar. Marcas: todo resultado que nao e "sem gatilho".
 */
export function graficoDoPar(
  dados: AvaliacoesPar,
  estrategia: string,
): {
  instantes: string[]
  fechamento: (number | null)[]
  gatilho: (number | null)[]
  indicadores: { nome: string; cor: string; valores: (number | null)[] }[]
  marcas: Marca[]
} {
  const passo = msDoTimeframe(dados.timeframe)
  const instantes = dados.candles.map((c) => c.open_time)
  const indiceDe = new Map(instantes.map((t, i) => [Date.parse(t), i]))
  const avaliacoes = dados.avaliacoes.filter((a) => a.strategy === estrategia)
  const ultima = avaliacoes[avaliacoes.length - 1]
  const ultimoCandle = instantes.length ? Date.parse(instantes[instantes.length - 1]!) : null
  if (
    ultima &&
    passo > 0 &&
    ultimoCandle !== null &&
    Date.parse(ultima.candle_time) === ultimoCandle &&
    ultima.indicators?.preco_gatilho != null
  ) {
    instantes.push(new Date(ultimoCandle + passo).toISOString().replace('.000Z', 'Z'))
  }
  const n = instantes.length
  const fechamento: (number | null)[] = instantes.map((_, i) =>
    i < dados.candles.length ? Number(dados.candles[i]!.close) : null,
  )
  const gatilho: (number | null)[] = new Array(n).fill(null)
  const extras = INDICADORES_DE_PRECO[estrategia] ?? []
  const indicadores = extras.map((x) => ({ ...x, valores: new Array<number | null>(n).fill(null) }))
  const marcas: Marca[] = []

  for (const av of avaliacoes) {
    const i = indiceDe.get(Date.parse(av.candle_time))
    if (i === undefined) continue
    const alvo = av.indicators?.preco_gatilho
    if (alvo != null && av.trigger_side === 'compra' && i + 1 < n) gatilho[i + 1] = alvo
    for (const ind of indicadores) {
      const v = av.indicators?.[ind.chave]
      if (v != null) ind.valores[i] = v
    }
    if (av.result !== 'sem_gatilho') {
      marcas.push({
        indice: i,
        cor: RESULTADOS[av.result]?.cor ?? '#8b949e',
        rotulo: rotuloDoResultado(av.result),
        detalhe: av.detail ?? '',
      })
    }
  }
  return {
    instantes,
    fechamento,
    gatilho,
    indicadores: indicadores.map(({ nome, cor, valores }) => ({ nome, cor, valores })),
    marcas,
  }
}

/** Nome da saida de uma entrada simulada. */
export function rotuloDaSaida(saida: string): string {
  return (
    {
      stop: 'stop',
      alvo: 'alvo',
      teto: 'teto de candles',
      em_aberto: 'em aberto',
      sem_candles: 'sem candles depois',
    } as Record<string, string>
  )[saida] ?? saida
}

/** Resultado em % (ja vem em %, nao em fracao): "+5,84%", "−0,30%". */
export function resultadoPct(valor: number | null, casas = 2): string {
  if (valor === null) return '—'
  const texto = numero(Math.abs(valor), casas)
  if (valor > 0) return `+${texto}%`
  if (valor < 0) return `−${texto}%`
  return `${texto}%`
}

/**
 * A frase do grupo: o que teria acontecido, sem esconder o que ainda esta em
 * aberto. Nenhuma encerrada nao e "zero de resultado": e "nada a medir ainda".
 */
export function fraseDoGrupo(g: ResumoESe): string {
  if (g.total === 0) return 'nenhuma no período'
  const partes: string[] = []
  if (g.encerradas > 0) {
    partes.push(
      `${g.encerradas} encerrada${g.encerradas > 1 ? 's' : ''}: média ${resultadoPct(g.media_pct)} ` +
        `(${g.positivas} com ganho, ${g.negativas} com perda)`,
    )
  }
  if (g.em_aberto > 0) {
    partes.push(`${g.em_aberto} em aberto (${resultadoPct(g.media_em_aberto_pct)} até agora)`)
  }
  if (g.sem_candles > 0) partes.push(`${g.sem_candles} sem candle depois do gatilho`)
  return partes.join('; ')
}

/** Duracao legivel de um silencio: "2 d 4 h", "3 h 15 min", "45 min". */
export function duracao(inicio: string, fim: string): string {
  const total = Math.max(0, Math.round((Date.parse(fim) - Date.parse(inicio)) / 60_000))
  const dias = Math.floor(total / 1440)
  const horas = Math.floor((total % 1440) / 60)
  const minutos = total % 60
  if (dias > 0) return horas > 0 ? `${dias} d ${horas} h` : `${dias} d`
  if (horas > 0) return minutos > 0 ? `${horas} h ${minutos} min` : `${horas} h`
  return `${minutos} min`
}

/** O que um silencio quer dizer, em uma frase. */
export function fraseDoSilencio(s: Silencio): string {
  const n = `${s.candles} candle${s.candles > 1 ? 's' : ''}`
  if (s.tipo === 'dado') {
    return s.em_curso
      ? `nenhum candle novo há ${n} — o coletor de mercado parou ou o sistema está desligado`
      : `${n} sem dado de mercado — coletor parado ou sistema desligado`
  }
  return s.em_curso
    ? `${n} gravado${s.candles > 1 ? 's' : ''} sem avaliação, até agora — o agente de estratégia parou`
    : `${n} gravado${s.candles > 1 ? 's' : ''} que nenhuma estratégia avaliou`
}
