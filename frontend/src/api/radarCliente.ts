/** Cliente HTTP das rotas do Radar (`docs/RADAR.md`). */

import { request } from './client'
import type { AvaliacoesPar, ESe, Funil, Matriz, Silencios } from './radarTela'

type Periodo = { start: string; end: string }

function consulta(parametros: Record<string, string | number | null | undefined>): string {
  const q = new URLSearchParams()
  for (const [chave, valor] of Object.entries(parametros)) {
    if (valor !== undefined && valor !== null && valor !== '') q.set(chave, String(valor))
  }
  return q.toString()
}

export const telaRadarApi = {
  funil: (periodo: Periodo, filtro: { symbol?: string; strategy?: string } = {}) =>
    request<Funil>(`/radar/funil?${consulta({ ...periodo, ...filtro })}`),
  matriz: () => request<Matriz>('/radar/matriz'),
  avaliacoes: (periodo: Periodo, symbol: string, strategy?: string) =>
    request<AvaliacoesPar>(`/radar/avaliacoes?${consulta({ ...periodo, symbol, strategy })}`),
  eSe: (periodo: Periodo, filtro: { symbol?: string; horizonte?: number } = {}) =>
    request<ESe>(`/radar/e-se?${consulta({ ...periodo, ...filtro })}`),
  silencios: (periodo: Periodo) => request<Silencios>(`/radar/silencios?${consulta(periodo)}`),
}
