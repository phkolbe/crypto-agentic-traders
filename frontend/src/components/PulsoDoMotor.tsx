import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'

import { dateTime } from '../api/format'
import { chaveDoPeriodo, parametrosDoPeriodo, rotuloDoPeriodo } from '../api/periodo'
import {
  CAMINHO_DO_RADAR,
  CLASSE_DO_NIVEL,
  fechamentoDoCandle,
  frasePertoDoGatilho,
  haQuanto,
  recusasDoPeriodo,
  resumoDosResultados,
  ROTULO_DO_NIVEL,
  ROTULO_DO_RESULTADO,
  rotuloDaDirecao,
  vereditoDoPulso,
} from '../api/pulso'
import { radarApi, type PulsoRadar } from '../api/radar'
import { SeletorDePeriodo, usePeriodo } from './Periodo'
import { ErroDeCarga, Loading } from './Shared'

/** Ate tres marcos por linha; em tela estreita, um embaixo do outro. */
const GRADE = { gridTemplateColumns: 'repeat(auto-fit, minmax(min(190px, 100%), 1fr))' }

/** Um marco do card: rotulo, valor e a linha de baixo. */
function Marco({ rotulo, valor, sub }: { rotulo: string; valor: string; sub?: string }) {
  return (
    <div>
      <div className="card-title" style={{ marginBottom: 4 }}>{rotulo}</div>
      <div style={{ fontSize: 16, fontWeight: 600 }} className="num">{valor}</div>
      {sub && <div className="stat-sub">{sub}</div>}
    </div>
  )
}

/**
 * Card "pulso do motor" (CRYP-102): o motor esta vivo, avaliando, e quao perto
 * esta de operar? Le so `GET /api/radar/pulso`; as regras do veredito moram em
 * `api/pulso.ts`.
 */
export function PulsoDoMotor() {
  // Periodo proprio (padrao 24h, decisao do Paulo): o do grafico de patrimonio
  // e de outra pergunta, e 30 dias deixaria uma falha antiga amarelando o card.
  const [periodo, setPeriodo] = usePeriodo('pulso', { tipo: 'atalho', dias: 1 })
  const pulso = useQuery<PulsoRadar>({
    queryKey: ['radarPulso', chaveDoPeriodo(periodo)],
    queryFn: () => radarApi.pulso(parametrosDoPeriodo(periodo, new Date())),
    // O veredito depende do relogio (candle atrasado): reler a cada minuto.
    refetchInterval: 60_000,
  })
  const agora = new Date()
  const p = pulso.data

  return (
    <div className="card">
      <div className="row-tight" style={{ justifyContent: 'space-between', marginBottom: 10 }}>
        <div>
          <div className="card-title" style={{ marginBottom: 0 }}>Pulso do motor</div>
          <div className="hint" style={{ marginTop: 3 }}>
            Período: {rotuloDoPeriodo(periodo)}
            {p && ` · timeframe ${p.timeframe} · ${p.estrategias.join(', ') || 'nenhuma estratégia'}`}
          </div>
        </div>
        <div className="row-tight">
          <SeletorDePeriodo periodo={periodo} onChange={setPeriodo} />
          <Link to={CAMINHO_DO_RADAR}>Abrir o Radar →</Link>
        </div>
      </div>

      {pulso.isLoading ? (
        <Loading />
      ) : pulso.isError && !p ? (
        <ErroDeCarga error={pulso.error} oQue="o pulso do motor" />
      ) : p ? (
        <ConteudoDoPulso pulso={p} agora={agora} />
      ) : null}
    </div>
  )
}

function ConteudoDoPulso({ pulso, agora }: { pulso: PulsoRadar; agora: Date }) {
  const veredito = vereditoDoPulso(pulso, agora)
  const { ultimo_candle: candle, ultima_avaliacao: avaliacao, ultimo_sinal: sinal } = pulso
  const c = pulso.contagens
  const recusas = recusasDoPeriodo(c.recusas)
  const fechou = candle ? fechamentoDoCandle(candle.open_time, candle.timeframe) : null
  const direcoes = Object.entries(c.sinais_por_direcao)
    .filter(([, n]) => n > 0)
    .map(([direcao, n]) => `${n} ${rotuloDaDirecao(direcao)}`)
    .join(' · ')
  const perto = pulso.mais_perto
  const frasePerto = perto ? frasePertoDoGatilho(perto) : null

  return (
    <div className="stack">
      <div className="row-tight" role="status">
        <span className={`badge ${CLASSE_DO_NIVEL[veredito.nivel]}`}>
          {ROTULO_DO_NIVEL[veredito.nivel]}
        </span>
        <strong style={{ fontSize: 16 }}>{veredito.frase}</strong>
      </div>

      {/* Duas linhas de tres: quando (candle, avaliacao, sinal) e quanto (no periodo). */}
      <div className="grid" style={GRADE}>
        <Marco
          rotulo="Último candle"
          valor={fechou ? dateTime(fechou) : candle ? dateTime(candle.open_time) : '—'}
          sub={
            candle
              ? `${fechou ? `fechou ${haQuanto(fechou, agora)}` : 'abertura'} · ${candle.symbol} ${candle.timeframe}`
              : 'nenhum gravado'
          }
        />
        <Marco
          rotulo="Última avaliação"
          valor={avaliacao ? dateTime(avaliacao.evaluated_at) : '—'}
          sub={
            avaliacao
              ? `${haQuanto(avaliacao.evaluated_at, agora)} · ${avaliacao.symbol} · ${ROTULO_DO_RESULTADO[avaliacao.result] ?? avaliacao.result}`
              : 'nenhuma ainda'
          }
        />
        <Marco
          rotulo="Último sinal"
          valor={sinal ? dateTime(sinal.created_at) : '—'}
          sub={
            sinal
              ? `${haQuanto(sinal.created_at, agora)} · ${rotuloDaDirecao(sinal.direction)} ${sinal.symbol}`
              : 'nenhum ainda'
          }
        />
      </div>
      <div className="grid" style={GRADE}>
        <Marco
          rotulo="Avaliações no período"
          valor={String(c.avaliacoes)}
          sub={resumoDosResultados(c.por_resultado)}
        />
        <Marco rotulo="Sinais no período" valor={String(c.sinais)} sub={direcoes || 'nenhum'} />
        <Marco rotulo="Recusas no período" valor={String(recusas.total)} sub={recusas.resumo} />
      </div>

      <div className="hint">
        <strong>Mais perto do gatilho de compra:</strong>{' '}
        {perto ? (
          <>
            {perto.symbol} ({perto.strategy}) — {frasePerto ?? perto.detail ?? 'sem distância medida'}
          </>
        ) : (
          'nenhuma avaliação com distância até a compra ainda'
        )}
      </div>
    </div>
  )
}
