"""Alerta de silencio do motor (CRYP-104): candle que nao chega, avaliacao que nao sai.

O sistema em `dry_run` ficou semanas sem operar e nao havia como saber se era
defeito. O Radar (CRYP-101 a 103) passou a mostrar por que o motor nao entra --
mas so para quem abre a tela. Este modulo avisa sozinho, e **so quando o
silencio e defeito**:

- `sem_candle`: nenhum candle novo no timeframe (qualquer par) dentro do prazo;
- `sem_avaliacao`: os candles chegam, mas nenhuma estrategia avalia dentro do prazo.

Avaliar e nao ver gatilho NAO e alerta: e o motor funcionando, e o Radar ja
mostra o quao perto chegou.

## O prazo (decisao do Paulo, 07/12/2026)

Um candle inteiro mais uma folga, contados do fechamento do ultimo candle
gravado (ou do ultimo avaliado): o seguinte fecha um candle depois, e a folga e o
quanto ele pode atrasar. A folga e `TradingSettings.radar_silence_slack_pct` do
candle (padrao 8,34% = 2 h no 1d, prazo de 26 h), com piso de 15 min -- o mesmo
da folga de chegada do historico de silencios (`radar.folga_de_chegada`), que
evita alarme por soluco da exchange nos timeframes curtos. Negocio: mora no banco
e e editado na tela Configuracoes, com rastro no `audit_log`.

## Sem ruido

O watchdog ja alertou 1.440 vezes por dia sobre o mesmo agente. Aqui o alerta e
uma transicao de estado, nao uma condicao: um aviso quando o silencio comeca (ou
muda de tipo) e outro quando o fluxo volta. O estado mora no `audit_log` (o
ultimo registro `silence_*`), entao um reinicio no meio do episodio nao repete o
aviso, e a volta depois de um reinicio ainda e avisada.

Carencia de 10 min (decisao do Paulo) antes de julgar: depois de o sistema
subir, de a maquina voltar da suspensao, de o timeframe mudar e de um agente ser
retomado, o coletor busca os candles atrasados no primeiro ciclo (~1 min). Sem
ela, cada subida depois do prazo daria um par "parou"/"voltou".

Agente pausado nao gera alerta (decisao do Paulo: pausa e escolha): com o
`market_data` pausado o candle nao e julgado; com o `strategy` pausado (o circuit
breaker faz isso), a avaliacao nao e julgada.

## A fronteira com os outros vigias

- **Watchdog do orquestrador** (`Orchestrator._watch_health`): cuida da VIDA dos
  agentes -- batida em 10 min, tarefa morta, assinatura surda, reinicio e
  desistencia -- e da maquina suspensa (`host_suspended`). Um agente vivo e
  batendo pode ainda assim nao gravar candle (exchange fora, rede, par fora do
  ar) ou nao avaliar (assinatura que nao entrega, gravacao falhando): o watchdog
  nao ve isso, porque olha o processo, nao o resultado. Este vigia olha o
  resultado no banco. Agente que o watchdog desistiu fica de fora daqui: o
  watchdog ja avisou ("O watchdog parou de tentar"), e o silencio que vem depois
  e consequencia daquele aviso.
- **`crypto-vigia`** (servidor, fora do processo): reinicia o conteiner
  `unhealthy` e pinga o `VIGIA_URL`. Cobre o processo travado e a maquina fora
  do ar -- o que este vigia, rodando DENTRO do processo, nunca vai cobrir:
  processo parado nao avisa nada. Com o notebook dormindo, quem conta e o aviso
  de suspensao do watchdog na volta, e o historico de silencios do Radar.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any

from .bus import EventBus, Topics
from .config import Settings
from .db.repositories import AuditLogRepository, RadarRepository
from .db.session import session_scope
from .exchanges.base import timeframe_seconds
from .logging_setup import get_logger

log = get_logger(__name__)

#: Piso da folga: o mesmo de `radar.folga_de_chegada` para o candle de 15m ou mais.
PISO_DA_FOLGA = timedelta(minutes=15)

#: Espera antes de julgar, depois de subir, voltar da suspensao, trocar o
#: timeframe ou retomar um agente (decisao do Paulo, 07/12/2026).
CARENCIA = timedelta(minutes=10)

#: Quem assina o registro no `audit_log`.
ATOR = "radar"

#: Brasilia nao tem horario de verao desde 2019: o deslocamento fixo dispensa o
#: banco de fusos (que o Windows nao traz) e e o horario em que o Paulo le.
BRASILIA = timezone(timedelta(hours=-3))


class Estado(StrEnum):
    OK = "ok"
    SEM_CANDLE = "sem_candle"
    SEM_AVALIACAO = "sem_avaliacao"


#: A acao do `audit_log` de cada transicao, que e tambem o `type` do alerta no
#: barramento (o feed reconhece o mesmo episodio pelos dois caminhos).
ACAO = {
    Estado.SEM_CANDLE: "silence_no_candles",
    Estado.SEM_AVALIACAO: "silence_no_evaluations",
    Estado.OK: "silence_resolved",
}
ESTADO_DA_ACAO = {acao: estado for estado, acao in ACAO.items()}
ACOES = tuple(ACAO.values())

TITULO = {
    "silence_no_candles": "Motor sem candle novo",
    "silence_no_evaluations": "Candles chegando, motor sem avaliar",
    "silence_resolved": "Fluxo do motor voltou",
}


def folga_do_alerta(passo: timedelta, folga_pct: Decimal) -> timedelta:
    """A folga do candle: `folga_pct`% dele, no minimo `PISO_DA_FOLGA`."""
    proporcional = Decimal(str(passo.total_seconds())) * Decimal(folga_pct) / 100
    return max(timedelta(seconds=float(proporcional)), PISO_DA_FOLGA)


def prazo_do_alerta(passo: timedelta, folga_pct: Decimal) -> timedelta:
    """Um candle inteiro mais a folga: 26 h no 1d com a folga padrao."""
    return passo + folga_do_alerta(passo, folga_pct)


def passo_do(timeframe: str) -> timedelta:
    return timedelta(seconds=timeframe_seconds(timeframe))


@dataclass(frozen=True)
class Diagnostico:
    estado: Estado
    referencia: datetime | None
    """Fechamento do ultimo candle gravado (`sem_candle`) ou do ultimo avaliado
    (`sem_avaliacao`); `None` quando nao ha nenhum."""


def diagnosticar(
    agora: datetime,
    passo: timedelta,
    prazo: timedelta,
    ultimo_candle: datetime | None,
    ultimo_avaliado: datetime | None,
) -> Diagnostico:
    """O estado do fluxo agora. `ultimo_*` sao `open_time` (o candle fecha um passo depois).

    Candle parado vence: sem candle novo nao ha o que avaliar, e o defeito a
    apontar e o do dado.
    """
    if ultimo_candle is None:
        return Diagnostico(Estado.SEM_CANDLE, None)
    fechou = ultimo_candle + passo
    if agora > fechou + prazo:
        return Diagnostico(Estado.SEM_CANDLE, fechou)
    if ultimo_avaliado is None:
        return Diagnostico(Estado.SEM_AVALIACAO, None)
    avaliado_fechou = ultimo_avaliado + passo
    if agora > avaliado_fechou + prazo:
        return Diagnostico(Estado.SEM_AVALIACAO, avaliado_fechou)
    return Diagnostico(Estado.OK, None)


def quando(instante: datetime) -> str:
    """'07/12 21:00 (Brasilia)': a mensagem vai para e-mail e WhatsApp, sem tela para fusos."""
    return instante.astimezone(BRASILIA).strftime("%d/%m %H:%M") + " (Brasilia)"


def duracao(intervalo: timedelta) -> str:
    """'26 h', '4 h 20 min', '30 min'; de 48 h para cima, '2 d 3 h'."""
    minutos = max(0, round(intervalo.total_seconds() / 60))
    dias, resto = divmod(minutos, 1440) if minutos >= 48 * 60 else (0, minutos)
    horas, minutos = divmod(resto, 60)
    if dias:
        return f"{dias} d {horas} h" if horas else f"{dias} d"
    if horas:
        return f"{horas} h {minutos} min" if minutos else f"{horas} h"
    return f"{minutos} min"


@dataclass(frozen=True)
class Episodio:
    estado: Estado
    desde: datetime
    """Quando o aviso saiu."""
    timeframe: str


def _utc(valor: datetime | None) -> datetime | None:
    """SQLite devolve sem fuso."""
    if valor is None:
        return None
    return valor if valor.tzinfo else valor.replace(tzinfo=UTC)


def episodio_do_registro(row: Any) -> Episodio | None:
    """O episodio em curso a partir do ultimo registro `silence_*`, ou `None`."""
    if row is None:
        return None
    estado = ESTADO_DA_ACAO.get(row.action)
    if estado is None or estado is Estado.OK:
        return None
    return Episodio(estado, _utc(row.timestamp), (row.after or {}).get("timeframe") or row.target)


def mensagem(
    novo: Diagnostico,
    anterior: Episodio | None,
    *,
    timeframe: str,
    passo: timedelta,
    prazo: timedelta,
    agora: datetime,
    ultimo_candle: datetime | None,
) -> str:
    """O corpo do aviso, para o Paulo entender sem abrir nada."""
    regra = (
        f"Prazo do alerta no {timeframe}: {duracao(prazo)} (um candle mais a folga; "
        "ajuste em Configuracoes)."
    )
    if novo.estado is Estado.SEM_CANDLE:
        if novo.referencia is None:
            corpo = (
                f"Nenhum candle {timeframe} gravado no banco, {duracao(CARENCIA)} depois de o "
                "sistema subir. O coletor de mercado esta de pe e nao grava: exchange fora do "
                "ar, rede, credencial ou par inexistente. Sem candle o motor nao avalia nem opera."
            )
        else:
            corpo = (
                f"Nenhum candle {timeframe} novo desde o que fechou em {quando(novo.referencia)}; "
                f"o seguinte devia ter chegado em {quando(novo.referencia + passo)}. O coletor "
                "de mercado esta de pe e nao grava candle novo: exchange fora do ar, rede ou "
                "limite de requisicoes. Sem candle o motor nao avalia nem opera."
            )
        return f"{corpo} {regra}"
    if novo.estado is Estado.SEM_AVALIACAO:
        chegou = f" (o mais novo e de {quando(ultimo_candle + passo)})" if ultimo_candle else ""
        if novo.referencia is None:
            corpo = (
                f"Candles {timeframe} chegando{chegou}, mas o registro de avaliacoes do "
                f"timeframe esta vazio {duracao(CARENCIA)} depois de o sistema subir. O agente "
                "de estrategia esta de pe e nao avalia: confira o log dele e a tela Radar."
            )
        else:
            corpo = (
                f"Candles {timeframe} chegando{chegou}, mas nenhuma estrategia avalia desde o "
                f"candle que fechou em {quando(novo.referencia)}. O agente de estrategia esta "
                "de pe e nao grava avaliacao: confira o log dele e a tela Radar."
            )
        if anterior is not None and anterior.estado is Estado.SEM_CANDLE:
            corpo = f"Os candles voltaram, mas o motor nao. {corpo}"
        return f"{corpo} {regra}"
    durou = ""
    if anterior is not None:
        durou = f" O silencio durou {duracao(agora - anterior.desde)} desde o aviso."
    sem_candle = anterior is not None and anterior.estado is Estado.SEM_CANDLE
    tipo = "sem candle novo" if sem_candle else "sem avaliacao"
    mais_novo = ""
    if ultimo_candle is not None:
        mais_novo = f" Candle {timeframe} mais novo: {quando(ultimo_candle + passo)}."
    return f"O motor voltou a receber candles e a avaliar (estava {tipo}).{mais_novo}{durou}"


class VigiaDoSilencio:
    """Julga o fluxo a cada ciclo e avisa so nas transicoes.

    Roda no ciclo do watchdog (`Orchestrator._watch_health`): continua girando
    com os agentes pausados, que e quando a pausa precisa ser respeitada, e nao
    depende de nenhum agente estar vivo para conferir o banco.
    """

    def __init__(
        self,
        settings: Settings,
        bus: EventBus,
        relogio: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._bus = bus
        self._relogio = relogio
        self._julga_a_partir_de = relogio() + CARENCIA.total_seconds()
        self._timeframe: str | None = None
        self._bloqueado_antes: tuple[bool, bool] = (False, False)
        self._aberto: Episodio | None = None
        self._carregado = False

    @property
    def aberto(self) -> Episodio | None:
        return self._aberto

    def conceder_carencia(self) -> None:
        """Adia o julgamento por `CARENCIA` (subida, suspensao, timeframe, retomada)."""
        self._julga_a_partir_de = self._relogio() + CARENCIA.total_seconds()

    @property
    def em_carencia(self) -> bool:
        return self._relogio() < self._julga_a_partir_de

    async def conferir(
        self,
        *,
        julga_candle: bool = True,
        julga_avaliacao: bool = True,
        agora: datetime | None = None,
    ) -> Estado | None:
        """Um ciclo. Devolve o estado avisado, ou `None` quando nada mudou.

        `julga_candle` / `julga_avaliacao` falsos: o agente responsavel esta
        pausado ou desistido (ver a fronteira no docstring do modulo).
        """
        timeframe = self._settings.trading.timeframe
        if timeframe != self._timeframe:
            if self._timeframe is not None:
                self.conceder_carencia()
            self._timeframe = timeframe
        bloqueado = (not julga_candle, not julga_avaliacao)
        pares = zip(self._bloqueado_antes, bloqueado, strict=True)
        if any(antes and not depois for antes, depois in pares):
            # Retomado: o agente volta a buscar e a avaliar; da a ele a carencia.
            self.conceder_carencia()
        self._bloqueado_antes = bloqueado

        agora = agora or datetime.now(UTC)
        passo = passo_do(timeframe)
        prazo = prazo_do_alerta(passo, self._settings.trading.radar_silence_slack_pct)
        async with session_scope(self._settings) as session:
            radar = RadarRepository(session)
            if not self._carregado:
                self._aberto = episodio_do_registro(await radar.ultimo_alerta_de_silencio(ACOES))
                self._carregado = True
            if self.em_carencia:
                return None
            ultimo_candle = _utc(await radar.ultimo_candle_time(timeframe))
            ultimo_avaliado = _utc(await radar.ultimo_candle_avaliado(timeframe))

        diag = diagnosticar(agora, passo, prazo, ultimo_candle, ultimo_avaliado)
        if diag.estado is Estado.SEM_CANDLE and not julga_candle:
            return None
        if diag.estado is Estado.SEM_AVALIACAO and not julga_avaliacao:
            return None
        atual = self._aberto.estado if self._aberto else Estado.OK
        if diag.estado is atual:
            return None

        acao = ACAO[diag.estado]
        texto = mensagem(
            diag, self._aberto, timeframe=timeframe, passo=passo, prazo=prazo, agora=agora,
            ultimo_candle=ultimo_candle,
        )
        depois = {
            "estado": str(diag.estado),
            "timeframe": timeframe,
            "referencia": diag.referencia.isoformat() if diag.referencia else None,
            "prazo_segundos": int(prazo.total_seconds()),
            "ultimo_candle": ultimo_candle.isoformat() if ultimo_candle else None,
            "ultimo_avaliado": ultimo_avaliado.isoformat() if ultimo_avaliado else None,
        }
        antes = (
            {"estado": str(self._aberto.estado), "desde": self._aberto.desde.isoformat()}
            if self._aberto
            else {}
        )
        # Primeiro o registro: e ele que guarda o estado entre reinicios. Se o
        # banco falha aqui, nada mudou e o proximo ciclo tenta de novo.
        async with session_scope(self._settings) as session:
            await AuditLogRepository(session).append(
                action=acao, actor=ATOR, target=timeframe, before=antes, after=depois, detail=texto
            )
        self._aberto = None if diag.estado is Estado.OK else Episodio(diag.estado, agora, timeframe)
        nivel = log.info if diag.estado is Estado.OK else log.error
        nivel("radar.silencio", estado=str(diag.estado), timeframe=timeframe, detail=texto)
        try:
            await self._bus.publish(
                Topics.ALERTS,
                {
                    "type": acao,
                    "title": TITULO[acao],
                    "message": texto,
                    # `reason`: o campo que o feed mostra depois do titulo.
                    "reason": texto,
                    "timestamp": agora.isoformat(),
                },
            )
        except Exception as exc:
            # O registro ja esta no banco (feed e Radar o mostram); so o aviso
            # pelos canais se perdeu, e isso fica no log.
            log.error("radar.silencio_publicacao_falhou", error=str(exc), acao=acao)
        return diag.estado
