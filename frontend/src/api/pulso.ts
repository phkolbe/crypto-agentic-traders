/**
 * Card "pulso do motor" (CRYP-102): o veredito em uma frase e os textos do card.
 *
 * Por que existe: o sistema em `dry_run` passou semanas sem operar, e pela tela
 * "o motor avaliou e nao viu entrada" era indistinguivel de "o motor parou". O
 * veredito separa os dois a partir de `GET /api/radar/pulso` (`docs/RADAR.md`).
 *
 * Funcoes puras, verificadas em `checks/telas.check.ts` com a resposta medida no
 * sistema. As regras foram decididas pelo Paulo em 06/12/2026:
 *
 * - **Candle atrasado** = passou do fechamento esperado do proximo candle mais
 *   a folga do alerta de silencio (`folga_alerta_segundos`, da rota). Era 5% do
 *   timeframe (1h12 no 1d); desde 07/12/2026 (decisao do Paulo, CRYP-104) e a
 *   mesma folga do alerta, editada em Configuracoes: 2 h no 1d, piso de 15 min.
 *   O card fica vermelho no mesmo instante em que o alerta sai.
 * - Ordem de prioridade (a primeira que valer e a mostrada): sem candle,
 *   candle atrasado, candle sem avaliacao (defeito); erro ou janela recusada no
 *   periodo, tudo aquecendo (atencao); sinal, perto, sem entrada (ok).
 * - As regras de defeito olham AGORA; as de atencao e de ok, o periodo do card.
 */

import { dateTime, percent } from './format'
import type { Avaliacao, PulsoRadar, ResultadoAvaliacao } from './radar'

/** Caminho da tela Radar (CRYP-103), para onde o card leva. */
export const CAMINHO_DO_RADAR = '/radar'

const MINUTO_MS = 60 * 1000
const UNIDADE_MS: Record<string, number> = {
  m: MINUTO_MS,
  h: 60 * MINUTO_MS,
  d: 24 * 60 * MINUTO_MS,
  w: 7 * 24 * 60 * MINUTO_MS,
}

/** Duracao do timeframe (`1m`, `15m`, `4h`, `1d`, `1w`) em ms, ou `null` se desconhecido. */
export function duracaoDoTimeframe(timeframe: string): number | null {
  const casado = /^(\d+)([mhdw])$/.exec(timeframe.trim())
  if (!casado) return null
  const n = Number(casado[1])
  return n > 0 ? n * UNIDADE_MS[casado[2]!]! : null
}

export type NivelDoVeredito = 'defeito' | 'atencao' | 'ok' | 'neutro'

export interface Veredito {
  nivel: NivelDoVeredito
  frase: string
}

function plural(n: number, um: string, varios: string): string {
  return `${n} ${n === 1 ? um : varios}`
}

/** "2 erros e 1 janela recusada" — so o que nao e zero. */
function listaDeFalhas(erros: number, janelas: number): string {
  const partes = [
    erros > 0 ? plural(erros, 'erro', 'erros') : '',
    janelas > 0 ? plural(janelas, 'janela recusada', 'janelas recusadas') : '',
  ].filter(Boolean)
  return partes.join(' e ')
}

/**
 * O veredito em uma frase.
 *
 * `agora` vem de fora para a funcao ser pura (e verificavel com o instante em
 * que a resposta foi medida).
 */
export function vereditoDoPulso(pulso: PulsoRadar, agora: Date): Veredito {
  const duracao = duracaoDoTimeframe(pulso.timeframe)
  const candle = pulso.ultimo_candle
  const avaliacao = pulso.ultima_avaliacao
  const c = pulso.contagens

  // --- Defeito: o motor deixou de receber ou de avaliar candles (olha AGORA).
  if (!candle) {
    return { nivel: 'defeito', frase: `Motor sem dados: nenhum candle ${pulso.timeframe} gravado` }
  }
  if (duracao !== null) {
    // A mesma folga do alerta de silencio: card e alerta acusam juntos.
    const folga = pulso.folga_alerta_segundos * 1000
    const abertura = new Date(candle.open_time).getTime()
    const fechamento = abertura + duracao
    const proximoFechamento = fechamento + duracao
    if (agora.getTime() > proximoFechamento + folga) {
      return {
        nivel: 'defeito',
        frase:
          `Motor parado? Nenhum candle novo desde ${dateTime(new Date(fechamento).toISOString())}; ` +
          `o próximo devia ter chegado às ${dateTime(new Date(proximoFechamento).toISOString())}`,
      }
    }
    // O candle chegou, mas a avaliacao mais nova e de um candle anterior (ou de
    // outro timeframe). Sem avaliacao nenhuma nao da para acusar: o registro
    // pode ter acabado de nascer (cai no neutro abaixo).
    const avaliouOCandle =
      avaliacao !== null &&
      avaliacao.timeframe === pulso.timeframe &&
      new Date(avaliacao.candle_time).getTime() >= abertura
    if (avaliacao !== null && !avaliouOCandle && agora.getTime() > fechamento + folga) {
      return {
        nivel: 'defeito',
        frase: `Candles chegando, mas o motor não avalia desde ${dateTime(avaliacao.evaluated_at)}`,
      }
    }
  }

  // --- Sem avaliacao: registro novo, ou periodo sem rodada.
  if (c.avaliacoes === 0) {
    return {
      nivel: 'neutro',
      frase: avaliacao
        ? 'Nenhuma avaliação no período escolhido'
        : 'Radar sem avaliações ainda: a primeira sai no próximo candle fechado',
    }
  }

  // --- Atencao: o motor roda, mas falha ou ainda nao consegue avaliar.
  const erros = c.por_resultado.erro ?? 0
  const janelas = c.por_resultado.janela_recusada ?? 0
  if (erros + janelas > 0) {
    return {
      nivel: 'atencao',
      frase: `Motor funcionando com falhas: ${listaDeFalhas(erros, janelas)} no período`,
    }
  }
  if ((c.por_resultado.aquecendo ?? 0) === c.avaliacoes) {
    return { nivel: 'atencao', frase: 'Motor aquecendo: as estratégias ainda juntam candles' }
  }

  // --- Ok: o motor avalia; a frase diz quao perto esta de operar.
  if (c.sinais > 0) {
    const recusados = c.risco.rejeitados
    return {
      nivel: 'ok',
      frase:
        `Motor funcionando: ${plural(c.sinais, 'sinal', 'sinais')} no período` +
        (recusados > 0 ? `; o Risco recusou ${recusados}` : ''),
    }
  }
  const perto = (c.por_resultado.perto ?? 0) + (c.por_resultado.janela_estreita ?? 0)
  if (perto > 0) {
    return {
      nivel: 'ok',
      frase:
        `Motor funcionando, perto de entrar: ${plural(perto, 'avaliação', 'avaliações')} ` +
        'a um candle típico do gatilho',
    }
  }
  return { nivel: 'ok', frase: 'Motor funcionando, sem entrada que valha a pena' }
}

/** A classe do selo de cada nivel (cores que o tema ja tem). */
export const CLASSE_DO_NIVEL: Record<NivelDoVeredito, string> = {
  defeito: 'badge-negative',
  atencao: 'badge-warning',
  ok: 'badge-positive',
  neutro: 'badge-neutral',
}

export const ROTULO_DO_NIVEL: Record<NivelDoVeredito, string> = {
  defeito: 'defeito',
  atencao: 'atenção',
  ok: 'funcionando',
  neutro: 'sem dados',
}

export const ROTULO_DO_RESULTADO: Record<ResultadoAvaliacao, string> = {
  aquecendo: 'aquecendo',
  sem_gatilho: 'sem gatilho',
  perto: 'perto',
  janela_estreita: 'janela estreita',
  sinal: 'sinal',
  janela_recusada: 'janela recusada',
  erro: 'erro',
}

/** "16 sem gatilho · 2 perto" — os resultados que aconteceram, na ordem do funil. */
export function resumoDosResultados(porResultado: Partial<Record<ResultadoAvaliacao, number>>): string {
  const partes = (Object.keys(ROTULO_DO_RESULTADO) as ResultadoAvaliacao[])
    .filter((r) => (porResultado[r] ?? 0) > 0)
    .map((r) => `${porResultado[r]} ${ROTULO_DO_RESULTADO[r]}`)
  return partes.length > 0 ? partes.join(' · ') : 'nenhuma'
}

const ROTULO_DA_RECUSA: Record<string, string> = {
  janela_estreita: 'janela estreita',
  janela_recusada: 'janela recusada',
  aquecendo: 'aquecendo',
  erro: 'erro',
  risco: 'no Risco',
}

/** O total de recusas do periodo e o resumo por motivo ("1 no Risco"). */
export function recusasDoPeriodo(recusas: Record<string, number>): { total: number; resumo: string } {
  const presentes = Object.entries(recusas).filter(([, n]) => n > 0)
  return {
    total: presentes.reduce((soma, [, n]) => soma + n, 0),
    resumo:
      presentes.length > 0
        ? presentes.map(([motivo, n]) => `${n} ${ROTULO_DA_RECUSA[motivo] ?? motivo}`).join(' · ')
        : 'nenhuma',
  }
}

/** "há 5 min", "há 3 h", "há 2 dias" (ou "agora"). */
export function haQuanto(iso: string, agora: Date): string {
  const minutos = Math.floor((agora.getTime() - new Date(iso).getTime()) / MINUTO_MS)
  if (minutos < 1) return 'agora'
  if (minutos < 60) return `há ${minutos} min`
  const horas = Math.floor(minutos / 60)
  if (horas < 48) return `há ${horas} h`
  return `há ${Math.floor(horas / 24)} dias`
}

/** O instante em que o candle FECHOU (o `open_time` mais um timeframe). */
export function fechamentoDoCandle(openTime: string, timeframe: string): string | null {
  const duracao = duracaoDoTimeframe(timeframe)
  if (duracao === null) return null
  return new Date(new Date(openTime).getTime() + duracao).toISOString()
}

/** Direcao do sinal em palavras: `long` compra; `flat` fecha a posicao. */
export function rotuloDaDirecao(direcao: string): string {
  if (direcao === 'long') return 'compra'
  if (direcao === 'flat') return 'venda (fechar posição)'
  return direcao
}

function numeroBr(valor: number, casas: number): string {
  return valor.toLocaleString('pt-BR', { minimumFractionDigits: casas, maximumFractionDigits: casas })
}

/** A distancia na unidade dela: "+41,74%", "12,3 pontos de RSI", "0,18 de %B". */
export function distanciaNaUnidade(valor: number, unidade: Avaliacao['distance_unit']): string {
  if (unidade === 'pct_preco') return `${valor > 0 ? '+' : ''}${percent(valor / 100)}`
  if (unidade === 'pontos_rsi') return `${numeroBr(valor, 1)} pontos de RSI`
  if (unidade === 'percent_b') return `${numeroBr(valor, 2)} de %B`
  return numeroBr(valor, 2)
}

/**
 * A frase do par mais perto do gatilho de compra.
 *
 * Ex.: "falta +41,74% para a compra; um candle típico anda 5,59% (7,5 candles
 * típicos)". `null` quando a avaliacao nao traz a distancia.
 */
export function frasePertoDoGatilho(a: Avaliacao): string | null {
  if (a.distance === null || a.threshold === null || a.proximity === null) return null
  if (a.result === 'sinal' || a.result === 'janela_estreita') return 'o gatilho de compra disparou'
  const tipico = distanciaNaUnidade(a.threshold, a.distance_unit).replace(/^\+/, '')
  const vezes =
    a.proximity <= 1
      ? 'basta um candle típico'
      : `${numeroBr(a.proximity, 1)} candles típicos`
  return `falta ${distanciaNaUnidade(a.distance, a.distance_unit)} para a compra; um candle típico anda ${tipico} (${vezes})`
}
