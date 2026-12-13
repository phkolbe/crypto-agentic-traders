/**
 * Tela Status (CRYP-119): tipos de `GET /api/status`, `/api/status/disponibilidade` e
 * `/api/versao`, e as regras puras da tela (conferidas no `npm run check`).
 */

import type { Health } from './types'

export type EstadoGeral = 'operacional' | 'degradado' | 'fora'
export type EstadoDeItem = EstadoGeral | 'pausado' | 'nao_configurado'

/** Contrato comum de versao dos produtos. `versao` e `local` no desenvolvimento. */
export interface Versao {
  servico: string
  versao: string
  commit: string | null
  data_build: string | null
  no_ar_desde: string | null
  ambiente: string
}

export interface Checagem {
  nome: string
  rotulo: string
  estado: Exclude<EstadoDeItem, 'pausado'>
  detalhe: string
  latencia_ms: number | null
  verificado_em: string
  /** Falso para canal nao configurado ou filtro desligado: nao mexe no estado geral. */
  conta_no_geral: boolean
}

export interface Servico {
  nome: string
  rotulo: string
  tipo: 'agente' | 'tarefa'
  critico: boolean
  estado: Exclude<EstadoDeItem, 'nao_configurado'>
  detalhe: string
  ultimo_sinal: string | null
  verificado_em: string
}

export interface Incidente {
  tipo: string
  titulo: string
  severidade: 'critico' | 'aviso'
  detalhe: string | null
  desde: string | null
}

export interface Evento {
  quando: string
  acao: string
  titulo: string
  severidade: 'critico' | 'aviso' | 'resolvido' | 'info'
  detalhe: string | null
}

export interface Manutencao {
  id: number
  inicio: string
  fim: string
  descricao: string
  em_andamento: boolean
}

export interface NotaDaVersao {
  versao: string
  data: string | null
  itens: string[]
}

export interface Status {
  gerado_em: string
  estado: EstadoGeral
  resumo: string
  modo: 'dry_run' | 'testnet' | 'live' | null
  exchange: string
  versao: Versao
  versao_codigo: string
  processo_no_ar_desde: string | null
  servicos: Servico[]
  dependencias: Checagem[]
  incidentes: Incidente[]
  historico: Evento[]
  manutencoes: Manutencao[]
  notas: NotaDaVersao[]
  disponibilidade_configurada: boolean
  saude: Health | null
}

export interface DiaDisponivel {
  dia: string
  /** Percentual do dia com os agentes criticos saudaveis; null antes do historico. */
  pct: number | null
}

export interface Disponibilidade {
  configurada: boolean
  fonte: string | null
  dias: DiaDisponivel[]
  media_pct: number | null
  erro: string | null
}

/** A tela relê o status a cada 15 s; a API guarda as sondas por 30 s. */
export const INTERVALO_STATUS_MS = 15_000
export const INTERVALO_DISPONIBILIDADE_MS = 5 * 60_000

export const ROTULO_DO_ESTADO: Record<EstadoDeItem, string> = {
  operacional: 'Operacional',
  degradado: 'Degradado',
  fora: 'Fora',
  pausado: 'Pausado',
  nao_configurado: 'Não configurado',
}

/** Classe do selo: verde, amarelo, vermelho; pausa e "não configurado" em cinza. */
export function classeDoEstado(estado: EstadoDeItem): string {
  switch (estado) {
    case 'operacional':
      return 'badge-positive'
    case 'degradado':
      return 'badge-warning'
    case 'fora':
      return 'badge-negative'
    default:
      return 'badge-neutral'
  }
}

/**
 * Cor da barra de um dia na disponibilidade de 90 dias.
 *
 * `null` e "sem historico" (antes do primeiro dado no Prometheus), e nao 0%: pintar de
 * vermelho os dias em que o Prometheus ainda nao existia diria que o sistema esteve fora.
 */
export function classeDoDia(pct: number | null): string {
  if (pct === null) return 'dia-sem-dado'
  if (pct >= 99.5) return 'dia-ok'
  if (pct >= 95) return 'dia-parcial'
  return 'dia-fora'
}

/** Commit curto, como no GitHub. */
export function commitCurto(commit: string | null): string | null {
  return commit ? commit.slice(0, 7) : null
}

/**
 * Qual nota da versao fica em destaque: a da versao no ar ou, em desenvolvimento
 * (`local`), a do codigo; sem secao com esse numero, a primeira (`Não publicado`).
 */
export function notaEmDestaque(notas: NotaDaVersao[], versao: Versao, versaoCodigo: string): number {
  const alvo = versao.versao === 'local' ? versaoCodigo : versao.versao
  const indice = notas.findIndex((nota) => nota.versao === alvo)
  return indice >= 0 ? indice : 0
}

/** O formulario de manutencao, como o usuario o deixou (`datetime-local` sem fuso). */
export interface FormularioDeManutencao {
  inicio: string
  fim: string
  descricao: string
}

export interface JanelaDeManutencao {
  inicio: string
  fim: string
  descricao: string
}

/**
 * Formulario -> corpo da API. O `datetime-local` e horario LOCAL sem fuso; a API recusa
 * data sem fuso, entao sai em UTC com `Z` (o mesmo cuidado do Lancar manual).
 * `null` quando falta algo ou o fim nao vem depois do inicio.
 */
export function janelaDoFormulario(form: FormularioDeManutencao): JanelaDeManutencao | null {
  const descricao = form.descricao.trim()
  if (!form.inicio || !form.fim || descricao.length < 3) return null
  const inicio = new Date(form.inicio)
  const fim = new Date(form.fim)
  if (Number.isNaN(inicio.getTime()) || Number.isNaN(fim.getTime())) return null
  if (fim <= inicio) return null
  return { inicio: inicio.toISOString(), fim: fim.toISOString(), descricao }
}
