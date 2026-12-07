/**
 * Radar (CRYP-101): tipos do contrato das rotas `/api/radar/*` e o cliente delas.
 *
 * Contrato campo a campo em `docs/RADAR.md`. Os tipos COMPARTILHADOS (Avaliacao,
 * Contagens, ResultadoAvaliacao) ficam aqui; o card "pulso do motor" (CRYP-102)
 * usa `PulsoRadar`, e a tela Radar (CRYP-103) acrescenta os dela.
 */

import { request } from './client'

/** Os sete resultados de uma avaliacao, na ordem do funil. */
export const RESULTADOS = [
  'aquecendo',
  'sem_gatilho',
  'perto',
  'janela_estreita',
  'sinal',
  'janela_recusada',
  'erro',
] as const

export type ResultadoAvaliacao = (typeof RESULTADOS)[number]

/** Uma linha de `strategy_evaluations`: um par × estrategia × candle fechado. */
export interface Avaliacao {
  exchange: string
  symbol: string
  timeframe: string
  strategy: string
  /** `open_time` do candle fechado avaliado. */
  candle_time: string
  evaluated_at: string
  result: ResultadoAvaliacao
  trigger_side: 'compra' | 'venda' | null
  /** O que falta para o gatilho, na unidade `distance_unit`. */
  distance: number | null
  /** O movimento de um candle tipico, na mesma unidade. */
  threshold: number | null
  distance_unit: 'pct_preco' | 'pontos_rsi' | 'percent_b' | null
  /** `max(0, distance) / threshold`, so para gatilho de compra; <= 1 e "perto". */
  proximity: number | null
  detail: string | null
  signal_id: string | null
  /** Indicadores da estrategia no candle; `preco_gatilho` (MA/MACD) e a linha do gatilho. */
  indicators: Record<string, number>
}

/** As contagens de um periodo (avaliacoes, sinais, risco e ordens). */
export interface Contagens {
  avaliacoes: number
  por_resultado: Record<ResultadoAvaliacao, number>
  gatilhos_tocados: number
  recusas: {
    janela_estreita: number
    janela_recusada: number
    aquecendo: number
    erro: number
    risco: number
  }
  sinais: number
  sinais_por_direcao: Record<string, number>
  risco: {
    aprovados: number
    rejeitados: number
    motivos: { motivo: string; total: number; exemplo: string }[]
  }
  ordens_executadas: number
  ordens_por_lado: Record<string, number>
}

/** `GET /api/radar/pulso` — o card do Dashboard (CRYP-102). */
export interface PulsoRadar {
  inicio: string
  fim: string
  timeframe: string
  estrategias: string[]
  ultimo_candle: { symbol: string; timeframe: string; open_time: string } | null
  ultima_avaliacao: Avaliacao | null
  ultimo_sinal: {
    id: string
    created_at: string
    symbol: string
    strategy: string
    direction: string
    confidence: number
    reason: string
  } | null
  contagens: Contagens
  mais_perto: Avaliacao | null
  /** Folga do alerta de silencio no timeframe, em segundos (CRYP-104). */
  folga_alerta_segundos: number
}

export const radarApi = {
  pulso: (periodo: { start: string; end: string }) =>
    request<PulsoRadar>(`/radar/pulso?${new URLSearchParams(periodo)}`),
}
