/**
 * Status (CRYP-119): o sistema esta de pe, com que versao, e o que esta errado agora.
 *
 * Aberta a quem entra no app (o Crypto nao tem papeis; em producao a porta do Tailscale
 * so deixa passar o dono). Atualiza sozinha: o status a cada 15 s, a disponibilidade de
 * 90 dias a cada 5 min. O modo de operacao fica em destaque no topo, alem da faixa do
 * layout: e a primeira pergunta de quem abre uma status page de um robo de trading.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState, type ReactNode } from 'react'

import { api } from '../api/client'
import { dateTime, MODE_LABEL, relativeTime } from '../api/format'
import {
  classeDoDia,
  classeDoEstado,
  commitCurto,
  INTERVALO_DISPONIBILIDADE_MS,
  INTERVALO_STATUS_MS,
  janelaDoFormulario,
  notaEmDestaque,
  ROTULO_DO_ESTADO,
  type Checagem,
  type Disponibilidade,
  type EstadoDeItem,
  type Evento,
  type Manutencao,
  type Servico,
  type Status as StatusDoSistema,
} from '../api/status'
import { Card, Empty, ErroDeCarga, Loading, mensagemDeErro } from '../components/Shared'

const REPOSITORIO = 'https://github.com/phkolbe/crypto-agentic-traders'

function Selo({ estado }: { estado: EstadoDeItem }) {
  return <span className={`badge ${classeDoEstado(estado)}`}>{ROTULO_DO_ESTADO[estado]}</span>
}

function quando(valor: string | null): string {
  return valor ? dateTime(valor) : '—'
}

function FaixaGeral({ status, atualizadoEm }: { status: StatusDoSistema; atualizadoEm: number }) {
  const modo = status.modo
  const classeDoModo =
    modo === 'live' ? 'mode-live' : modo === 'testnet' ? 'mode-testnet' : 'mode-simulated'
  return (
    <div className={`status-faixa status-${status.estado}`} role="status">
      <div>
        <div className="status-faixa-titulo">
          {status.estado === 'operacional'
            ? 'Sistema operacional'
            : status.estado === 'degradado'
              ? 'Sistema degradado'
              : 'Sistema fora'}
        </div>
        <div className="status-faixa-resumo">{status.resumo}</div>
      </div>
      <div className="status-faixa-lado">
        <span className={`status-modo ${classeDoModo}`}>
          {modo ? (MODE_LABEL[modo] ?? modo) : 'Modo desconhecido'}
        </span>
        <span className="hint">
          atualizado {relativeTime(new Date(atualizadoEm).toISOString())} · a cada 15 s
        </span>
      </div>
    </div>
  )
}

function CartaoVersao({ status }: { status: StatusDoSistema }) {
  const v = status.versao
  const curto = commitCurto(v.commit)
  const linhas: [string, ReactNode][] = [
    [
      'Versão',
      v.versao === 'local' ? (
        <>
          local <span className="faint">(código {status.versao_codigo})</span>
        </>
      ) : (
        v.versao
      ),
    ],
    [
      'Commit',
      curto ? (
        <a className="mono" href={`${REPOSITORIO}/commit/${v.commit}`} target="_blank" rel="noreferrer">
          {curto}
        </a>
      ) : (
        '—'
      ),
    ],
    ['Release (build)', quando(v.data_build)],
    ['No ar desde (deploy)', quando(v.no_ar_desde)],
    ['Processo de pé desde', quando(status.processo_no_ar_desde)],
    ['Ambiente', v.ambiente],
    ['Exchange', status.exchange],
  ]
  return (
    <Card title="Versão">
      <dl className="status-dl">
        {linhas.map(([rotulo, valor]) => (
          <div key={rotulo}>
            <dt>{rotulo}</dt>
            <dd>{valor}</dd>
          </div>
        ))}
      </dl>
    </Card>
  )
}

function TabelaServicos({ servicos }: { servicos: Servico[] }) {
  if (servicos.length === 0) return <Empty>Agentes parados: nenhum serviço interno de pé.</Empty>
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Serviço</th>
            <th>Estado</th>
            <th>Detalhe</th>
            <th>Último sinal</th>
            <th>Checado</th>
          </tr>
        </thead>
        <tbody>
          {servicos.map((s) => (
            <tr key={`${s.tipo}-${s.nome}`}>
              <td>
                {s.rotulo}
                {s.critico && <span className="faint" title="Protege a carteira: sem ele o sistema está fora"> · crítico</span>}
              </td>
              <td>
                <Selo estado={s.estado} />
              </td>
              <td className="muted">{s.detalhe}</td>
              <td className="nowrap">{s.ultimo_sinal ? relativeTime(s.ultimo_sinal) : '—'}</td>
              <td className="nowrap faint">{quando(s.verificado_em)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function TabelaDependencias({ dependencias }: { dependencias: Checagem[] }) {
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Dependência</th>
            <th>Estado</th>
            <th className="right">Latência</th>
            <th>Detalhe</th>
            <th>Checada</th>
          </tr>
        </thead>
        <tbody>
          {dependencias.map((d) => (
            <tr key={d.nome}>
              <td>
                {d.rotulo}
                {!d.conta_no_geral && d.estado !== 'nao_configurado' && (
                  <span className="faint" title="Não muda o estado geral"> · opcional</span>
                )}
              </td>
              <td>
                <Selo estado={d.estado} />
              </td>
              <td className="right nowrap">
                {d.latencia_ms === null ? '—' : `${Math.round(d.latencia_ms)} ms`}
              </td>
              <td className="muted">{d.detalhe}</td>
              <td className="nowrap faint">{quando(d.verificado_em)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="hint" style={{ marginTop: 8 }}>
        Checadas no máximo a cada 30 s, sem efeito colateral: o relógio público da exchange, a
        saudação do SMTP, a leitura do próprio número no WhatsApp e só a conexão TLS da Coin
        Metrics, fonte do MVRV (a série inteira só é baixada a cada 12 h). Os timers do host (vigia e backup) ficam fora
        do alcance do app e avisam pelo dead-man's switch.
      </p>
    </div>
  )
}

function ListaIncidentes({ status }: { status: StatusDoSistema }) {
  if (status.incidentes.length === 0) return <Empty>Nenhum incidente em andamento.</Empty>
  return (
    <ul className="status-lista">
      {status.incidentes.map((i) => (
        <li key={i.tipo} className={`status-item status-item-${i.severidade}`}>
          <div className="row-tight" style={{ justifyContent: 'space-between' }}>
            <strong>{i.titulo}</strong>
            {i.desde && <span className="hint nowrap">desde {dateTime(i.desde)}</span>}
          </div>
          {i.detalhe && <div className="muted">{i.detalhe}</div>}
        </li>
      ))}
    </ul>
  )
}

const ROTULO_DO_EVENTO: Record<Evento['severidade'], string> = {
  critico: 'crítico',
  aviso: 'aviso',
  resolvido: 'resolvido',
  info: 'info',
}

function Historico({ eventos }: { eventos: Evento[] }) {
  if (eventos.length === 0) return <Empty>Nada registrado nos últimos 30 dias.</Empty>
  return (
    <ul className="status-lista">
      {eventos.map((e, n) => (
        <li key={`${e.quando}-${n}`} className={`status-item status-item-${e.severidade}`}>
          <div className="row-tight" style={{ justifyContent: 'space-between' }}>
            <span>
              <strong>{e.titulo}</strong>{' '}
              <span className="faint">· {ROTULO_DO_EVENTO[e.severidade]}</span>
            </span>
            <span className="hint nowrap">{dateTime(e.quando)}</span>
          </div>
          {e.detalhe && <div className="muted">{e.detalhe}</div>}
        </li>
      ))}
    </ul>
  )
}

function Manutencoes({ manutencoes }: { manutencoes: Manutencao[] }) {
  const queryClient = useQueryClient()
  const [form, setForm] = useState({ inicio: '', fim: '', descricao: '' })
  const [confirmando, setConfirmando] = useState(false)
  const [cancelando, setCancelando] = useState<number | null>(null)
  const [mensagem, setMensagem] = useState<string | null>(null)
  const janela = janelaDoFormulario(form)
  const recarregar = () => queryClient.invalidateQueries({ queryKey: ['status'] })

  const agendar = useMutation({
    mutationFn: api.agendarManutencao,
    onSuccess: () => {
      setForm({ inicio: '', fim: '', descricao: '' })
      setConfirmando(false)
      setMensagem('Manutenção agendada.')
      recarregar()
    },
    onError: (erro) => {
      setConfirmando(false)
      setMensagem(mensagemDeErro(erro))
    },
  })
  const cancelar = useMutation({
    mutationFn: api.cancelarManutencao,
    onSuccess: () => {
      setCancelando(null)
      setMensagem('Manutenção cancelada.')
      recarregar()
    },
    onError: (erro) => setMensagem(mensagemDeErro(erro)),
  })

  return (
    <>
      {manutencoes.length === 0 ? (
        <Empty>Nenhuma manutenção programada.</Empty>
      ) : (
        <ul className="status-lista">
          {manutencoes.map((m) => (
            <li key={m.id} className={`status-item ${m.em_andamento ? 'status-item-aviso' : 'status-item-info'}`}>
              <div className="row-tight" style={{ justifyContent: 'space-between' }}>
                <span>
                  <strong>{m.descricao}</strong>
                  {m.em_andamento && <span className="badge badge-warning" style={{ marginLeft: 8 }}>em andamento</span>}
                </span>
                {cancelando === m.id ? (
                  <span className="row-tight">
                    <span className="hint">Cancelar este aviso?</span>
                    <button className="small danger" disabled={cancelar.isPending} onClick={() => cancelar.mutate(m.id)}>
                      Sim, cancelar
                    </button>
                    <button className="small" onClick={() => setCancelando(null)}>
                      Não
                    </button>
                  </span>
                ) : (
                  <button className="small" onClick={() => setCancelando(m.id)}>
                    Cancelar
                  </button>
                )}
              </div>
              <div className="muted">
                {dateTime(m.inicio)} até {dateTime(m.fim)}
              </div>
            </li>
          ))}
        </ul>
      )}

      <div className="form-grid status-form" style={{ marginTop: 14 }}>
        <label className="field">
          <span>Início</span>
          <input
            type="datetime-local"
            value={form.inicio}
            onChange={(e) => setForm({ ...form, inicio: e.target.value })}
          />
        </label>
        <label className="field">
          <span>Fim</span>
          <input
            type="datetime-local"
            value={form.fim}
            onChange={(e) => setForm({ ...form, fim: e.target.value })}
          />
        </label>
        <label className="field status-form-descricao">
          <span>O que vai acontecer</span>
          <input
            type="text"
            maxLength={500}
            placeholder="Ex.: atualizar para a versão 0.6.0"
            value={form.descricao}
            onChange={(e) => setForm({ ...form, descricao: e.target.value })}
          />
        </label>
      </div>
      <div className="row-tight" style={{ marginTop: 10 }}>
        {confirmando && janela ? (
          <>
            <span className="hint">
              Anunciar de {dateTime(janela.inicio)} até {dateTime(janela.fim)} para quem abrir esta tela?
            </span>
            <button className="primary small" disabled={agendar.isPending} onClick={() => agendar.mutate(janela)}>
              Sim, agendar
            </button>
            <button className="small" onClick={() => setConfirmando(false)}>
              Voltar
            </button>
          </>
        ) : (
          <button className="small" disabled={!janela} onClick={() => { setMensagem(null); setConfirmando(true) }}>
            Agendar manutenção
          </button>
        )}
        {mensagem && <span className="hint">{mensagem}</span>}
      </div>
    </>
  )
}

function BarrasDisponibilidade({ dados }: { dados: Disponibilidade }) {
  if (dados.erro) {
    return (
      <div className="form-message err" role="alert">
        O Prometheus não respondeu: {dados.erro}
      </div>
    )
  }
  return (
    <>
      <div className="status-barras" role="img" aria-label="Disponibilidade diária dos últimos 90 dias">
        {dados.dias.map((d) => (
          <span
            key={d.dia}
            className={`status-barra ${classeDoDia(d.pct)}`}
            title={`${new Date(`${d.dia}T12:00:00`).toLocaleDateString('pt-BR')}: ${
              d.pct === null ? 'sem histórico' : `${d.pct.toFixed(2)}%`
            }`}
          />
        ))}
      </div>
      <div className="row-tight hint" style={{ justifyContent: 'space-between', marginTop: 6 }}>
        <span>90 dias atrás</span>
        <span>
          {dados.media_pct === null ? 'sem histórico' : `${dados.media_pct.toFixed(2)}% no período com dados`}
        </span>
        <span>hoje</span>
      </div>
      <p className="hint" style={{ marginTop: 8 }}>
        Disponível = os quatro agentes críticos (coleta, risco, execução e carteira) saudáveis, em
        passos de 5 min. Dia cinza: o Prometheus ainda não tinha histórico.
      </p>
    </>
  )
}

function NotasDaVersao({ status }: { status: StatusDoSistema }) {
  if (status.notas.length === 0) return <Empty>Sem notas: o CHANGELOG.md não está nesta instalação.</Empty>
  const destaque = notaEmDestaque(status.notas, status.versao, status.versao_codigo)
  return (
    <div className="stack">
      {status.notas.map((nota, i) => (
        <details key={nota.versao} open={i === destaque} className="expandable">
          <summary>
            <strong>{nota.versao}</strong>
            {nota.data && <span className="faint"> · {new Date(`${nota.data}T12:00:00`).toLocaleDateString('pt-BR')}</span>}
            {i === destaque && <span className="badge badge-accent" style={{ marginLeft: 8 }}>esta versão</span>}
          </summary>
          <ul className="status-notas">
            {nota.itens.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </details>
      ))}
    </div>
  )
}

export default function Status() {
  const status = useQuery<StatusDoSistema>({
    queryKey: ['status'],
    queryFn: api.status,
    refetchInterval: INTERVALO_STATUS_MS,
    refetchIntervalInBackground: false,
  })
  const configurada = status.data?.disponibilidade_configurada ?? false
  const disponibilidade = useQuery<Disponibilidade>({
    queryKey: ['status', 'disponibilidade'],
    queryFn: api.disponibilidade,
    enabled: configurada,
    refetchInterval: INTERVALO_DISPONIBILIDADE_MS,
  })

  if (status.isLoading) return <Loading />
  if (!status.data) return <ErroDeCarga error={status.error} oQue="o status do sistema" />
  const dados = status.data

  return (
    <>
      <div className="page-header">
        <div>
          <h1>Status</h1>
          <p>Saúde dos agentes e das dependências, versão no ar, incidentes e manutenção.</p>
        </div>
      </div>

      {status.isError && (
        <div className="form-message err" role="alert">
          A última atualização falhou ({mensagemDeErro(status.error)}); mostrando a anterior.
        </div>
      )}

      <FaixaGeral status={dados} atualizadoEm={status.dataUpdatedAt} />

      <div className="grid grid-2">
        <Card title="Incidentes em andamento">
          <ListaIncidentes status={dados} />
        </Card>
        <CartaoVersao status={dados} />
      </div>

      <Card title="Serviços" subtitle="Agentes e tarefas internas do orquestrador">
        <TabelaServicos servicos={dados.servicos} />
      </Card>

      <Card title="Dependências externas">
        <TabelaDependencias dependencias={dados.dependencias} />
      </Card>

      {configurada && (
        <Card title="Disponibilidade — 90 dias" subtitle="Lida do Prometheus">
          {disponibilidade.data ? (
            <BarrasDisponibilidade dados={disponibilidade.data} />
          ) : disponibilidade.isError ? (
            <ErroDeCarga error={disponibilidade.error} oQue="a disponibilidade" />
          ) : (
            <Loading />
          )}
        </Card>
      )}

      <div className="grid grid-2">
        <Card title="Manutenção programada">
          <Manutencoes manutencoes={dados.manutencoes} />
        </Card>
        <Card title="Histórico recente" subtitle="Últimos 30 dias, do registro de auditoria">
          <Historico eventos={dados.historico} />
        </Card>
      </div>

      <Card title="Notas da versão">
        <NotasDaVersao status={dados} />
      </Card>
    </>
  )
}
