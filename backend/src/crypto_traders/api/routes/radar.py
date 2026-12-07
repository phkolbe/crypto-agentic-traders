"""Radar: o que o motor avaliou, por que nao operou e quao perto chegou.

Le o registro das avaliacoes das estrategias (`strategy_evaluations`, gravado
pelo agente de estrategia a cada candle fechado; CRYP-101) e o junta a
`signals`, `risk_events` e `orders`. Quatro leituras, que o card "pulso do
motor" (CRYP-102) e a tela Radar (CRYP-103) consomem:

- `GET /api/radar/pulso` -- ultimo candle, ultima avaliacao, ultimo sinal, as
  contagens do periodo e o par x estrategia mais perto do gatilho de compra;
- `GET /api/radar/funil` -- do candle avaliado a ordem executada, no periodo;
- `GET /api/radar/matriz` -- a ultima avaliacao de cada par x estrategia;
- `GET /api/radar/avaliacoes` -- as avaliacoes de um par no periodo, com os
  indicadores e os candles, para o grafico;
- `GET /api/radar/e-se` -- "E se tivesse comprado?": o resultado, apos as taxas,
  das entradas recusadas, com os candles seguintes (CRYP-103);
- `GET /api/radar/silencios` -- trechos sem candle ou sem avaliacao, e os
  alertas do periodo (CRYP-103), com o alerta de silencio do CRYP-104.

Periodo como nas outras telas (`frontend/src/api/periodo.ts`): `days` ate agora
ou `start`/`end` em ISO-8601, no maximo 1 ano, com 422 para janela invertida ou
maior (`routes.portfolio.periodo`). As contagens de avaliacoes usam o instante
em que o motor avaliou (`evaluated_at`); o grafico de um par usa o instante do
candle (`candle_time`). Contrato completo, campo a campo, em `docs/RADAR.md`.

So leitura; o portao de acesso vale como para qualquer rota.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ...analise import resumo_de_risco
from ...db.repositories import RadarRepository
from ...exchanges.base import timeframe_seconds
from ...radar import (
    GRUPOS_E_SE,
    Premissas,
    resumir,
    silencios_de_dado,
    silencios_de_motor,
    simular_entrada,
)
from ...silencio import ACOES as ACOES_DO_SILENCIO
from ...silencio import episodio_do_registro, folga_do_alerta, prazo_do_alerta
from ...strategies import Resultado
from ..deps import db_session, settings_dep
from ..schemas import (
    AlertaRadarOut,
    AvaliacaoOut,
    AvaliacoesParOut,
    CandleRadarOut,
    ContagemRiscoOut,
    ContagensRadarOut,
    EntradaESeOut,
    ESeOut,
    EtapaFunilOut,
    FunilOut,
    GrupoResultadoOut,
    MatrizOut,
    MotivoOut,
    PremissasESeOut,
    PulsoOut,
    ResumoESeOut,
    SilencioOut,
    SilenciosOut,
    UltimoCandleOut,
    UltimoSinalOut,
)
from .portfolio import periodo

router = APIRouter()

#: Resultados em que o gatilho de compra (ou de venda) disparou.
GATILHO_TOCADO = (Resultado.SINAL, Resultado.JANELA_ESTREITA)

#: Resultados em que a estrategia nao chegou a olhar o mercado.
NAO_AVALIADA = (Resultado.AQUECENDO, Resultado.JANELA_RECUSADA, Resultado.ERRO)

#: Teto de linhas de `GET /radar/avaliacoes` (avaliacoes e candles, cada um).
LIMITE_MAXIMO = 20000


def _utc(valor: datetime | None) -> datetime | None:
    """SQLite devolve sem fuso; sem isto a tela leria o horario como local."""
    if valor is None:
        return None
    return valor if valor.tzinfo else valor.replace(tzinfo=UTC)


def _avaliacao(row) -> AvaliacaoOut:
    return AvaliacaoOut(
        exchange=row.exchange,
        symbol=row.symbol,
        timeframe=row.timeframe,
        strategy=row.strategy,
        candle_time=_utc(row.candle_time),
        evaluated_at=_utc(row.evaluated_at),
        result=row.result,
        trigger_side=row.trigger_side,
        distance=row.distance,
        threshold=row.threshold,
        distance_unit=row.distance_unit,
        proximity=row.proximity,
        detail=row.detail,
        signal_id=row.signal_id,
        indicators=row.indicators or {},
    )


async def _contagens(
    radar: RadarRepository,
    inicio: datetime,
    fim: datetime,
    ativos: set[str],
    symbol: str | None = None,
    strategy: str | None = None,
) -> tuple[ContagensRadarOut, list[tuple[str, str, str, int]]]:
    grupos = await radar.results_by_group(inicio, fim, symbol, strategy)
    por_resultado = {str(r): 0 for r in Resultado}
    for _simbolo, _estrategia, resultado, total in grupos:
        por_resultado[resultado] = por_resultado.get(resultado, 0) + total
        ativos.add(_simbolo.partition("/")[0])

    sinais = await radar.signals_by_direction(inicio, fim, symbol, strategy)
    decisoes = await radar.risk_decisions(inicio, fim, symbol, strategy)
    risco = resumo_de_risco(
        (SimpleNamespace(decision=d, reasons=r) for d, r in decisoes), ativos, limite=10
    )
    ordens = await radar.executed_orders(inicio, fim, symbol, strategy)

    contagens = ContagensRadarOut(
        avaliacoes=sum(por_resultado.values()),
        por_resultado=por_resultado,
        gatilhos_tocados=sum(por_resultado[str(r)] for r in GATILHO_TOCADO),
        recusas={
            "janela_estreita": por_resultado[str(Resultado.JANELA_ESTREITA)],
            "janela_recusada": por_resultado[str(Resultado.JANELA_RECUSADA)],
            "aquecendo": por_resultado[str(Resultado.AQUECENDO)],
            "erro": por_resultado[str(Resultado.ERRO)],
            "risco": risco.rejeitadas,
        },
        sinais=sum(sinais.values()),
        sinais_por_direcao=sinais,
        risco=ContagemRiscoOut(
            aprovados=risco.aprovadas,
            rejeitados=risco.rejeitadas,
            motivos=[MotivoOut(motivo=m, total=t, exemplo=e) for m, t, e in risco.motivos],
        ),
        ordens_executadas=sum(ordens.values()),
        ordens_por_lado=ordens,
    )
    return contagens, grupos


def _ativos(request: Request) -> set[str]:
    return {s.partition("/")[0] for s in settings_dep(request).trading.symbols}


def _mais_perto(celulas: list) -> object | None:
    """A celula de menor proximidade do gatilho de COMPRA; empate, a mais nova."""
    candidatas = [c for c in celulas if c.proximity is not None]
    if not candidatas:
        return None
    return min(
        candidatas,
        key=lambda c: (c.proximity, -_utc(c.candle_time).timestamp(), c.symbol, c.strategy),
    )


@router.get("/radar/pulso", response_model=PulsoOut)
async def radar_pulso(
    request: Request,
    days: int = Query(default=1, ge=1, le=365),
    start: datetime | None = Query(default=None, description="Inicio (ISO-8601); ate 1 ano"),
    end: datetime | None = Query(default=None, description="Fim (ISO-8601); padrao agora"),
    session: AsyncSession = Depends(db_session),
) -> PulsoOut:
    """O motor esta vivo e avaliando? Quao perto esta de operar? (padrao: 24 h)

    `ultimo_candle` e o candle fechado mais novo gravado no timeframe
    configurado; `ultima_avaliacao` e `ultimo_sinal`, os mais novos de qualquer
    par. `mais_perto` sai da matriz atual (a ultima avaliacao de cada par x
    estrategia no timeframe), pela menor proximidade do gatilho de compra.
    `folga_alerta_segundos` e a folga do alerta de silencio no timeframe: o card
    acusa candle atrasado com a mesma regra do alerta (CRYP-104).
    """
    trading = settings_dep(request).trading
    inicio, fim = periodo(days, start, end)
    radar = RadarRepository(session)

    contagens, _ = await _contagens(radar, inicio, fim, _ativos(request))
    candle = await radar.last_candle(trading.timeframe)
    avaliacao = await radar.last_evaluation()
    sinal = await radar.last_signal()
    perto = _mais_perto(await radar.latest_per_pair(trading.timeframe))

    return PulsoOut(
        inicio=inicio,
        fim=fim,
        timeframe=trading.timeframe,
        estrategias=list(trading.strategies),
        ultimo_candle=(
            UltimoCandleOut(
                symbol=candle.symbol, timeframe=candle.timeframe, open_time=_utc(candle.open_time)
            )
            if candle is not None
            else None
        ),
        ultima_avaliacao=_avaliacao(avaliacao) if avaliacao is not None else None,
        ultimo_sinal=(
            UltimoSinalOut(
                id=sinal.id,
                created_at=_utc(sinal.created_at),
                symbol=sinal.symbol,
                strategy=sinal.strategy,
                direction=sinal.direction,
                confidence=float(sinal.confidence),
                reason=sinal.reason,
            )
            if sinal is not None
            else None
        ),
        contagens=contagens,
        mais_perto=_avaliacao(perto) if perto is not None else None,
        folga_alerta_segundos=int(
            folga_do_alerta(
                _passo(trading.timeframe), trading.radar_silence_slack_pct
            ).total_seconds()
        ),
    )


@router.get("/radar/funil", response_model=FunilOut)
async def radar_funil(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    symbol: str | None = Query(default=None, description="So este par (ex.: BTC/USDC)"),
    strategy: str | None = Query(default=None, description="So esta estrategia"),
    session: AsyncSession = Depends(db_session),
) -> FunilOut:
    """Do candle avaliado a ordem executada, no periodo (padrao: 30 dias).

    Etapas, cada uma contida na anterior: avaliacoes; avaliadas de fato (sem
    aquecimento, janela recusada nem erro); perto ou gatilho; gatilho tocado
    (sinal ou janela estreita); sinais (`signals`); aprovados pelo Risco
    (`risk_events`); ordens executadas (`orders`, inteiras ou parciais). As tres
    ultimas vem das proprias tabelas, e portanto contam tambem o que aconteceu
    antes de o registro das avaliacoes existir.
    """
    inicio, fim = periodo(days, start, end)
    radar = RadarRepository(session)
    contagens, grupos = await _contagens(radar, inicio, fim, _ativos(request), symbol, strategy)
    por = contagens.por_resultado
    avaliadas = contagens.avaliacoes - sum(por[str(r)] for r in NAO_AVALIADA)
    etapas = [
        EtapaFunilOut(etapa="avaliacoes", rotulo="Avaliações", total=contagens.avaliacoes),
        EtapaFunilOut(etapa="avaliadas", rotulo="Avaliadas de fato", total=avaliadas),
        EtapaFunilOut(
            etapa="perto_ou_gatilho",
            rotulo="Perto ou no gatilho",
            total=por[str(Resultado.PERTO)] + contagens.gatilhos_tocados,
        ),
        EtapaFunilOut(
            etapa="gatilhos_tocados", rotulo="Gatilho tocado", total=contagens.gatilhos_tocados
        ),
        EtapaFunilOut(etapa="sinais", rotulo="Sinais", total=contagens.sinais),
        EtapaFunilOut(
            etapa="aprovados_risco", rotulo="Aprovados pelo Risco", total=contagens.risco.aprovados
        ),
        EtapaFunilOut(
            etapa="ordens_executadas",
            rotulo="Ordens executadas",
            total=contagens.ordens_executadas,
        ),
    ]
    return FunilOut(
        inicio=inicio,
        fim=fim,
        symbol=symbol,
        strategy=strategy,
        etapas=etapas,
        contagens=contagens,
        por_par_estrategia=[
            GrupoResultadoOut(symbol=s, strategy=e, result=r, total=t)
            for s, e, r, t in sorted(grupos)
        ],
    )


@router.get("/radar/matriz", response_model=MatrizOut)
async def radar_matriz(
    request: Request,
    timeframe: str | None = Query(default=None, description="Padrao: o timeframe configurado"),
    session: AsyncSession = Depends(db_session),
) -> MatrizOut:
    """A ultima avaliacao de cada par x estrategia no timeframe.

    Pode trazer par ou estrategia que ja saiu da configuracao (a linha antiga
    continua no registro ate a retencao); `estrategias` diz quais estao ativas, e
    `candle_time` mostra se a celula e de hoje.
    """
    trading = settings_dep(request).trading
    alvo = timeframe or trading.timeframe
    celulas = await RadarRepository(session).latest_per_pair(alvo)
    return MatrizOut(
        timeframe=alvo,
        estrategias=list(trading.strategies),
        celulas=[_avaliacao(c) for c in celulas],
    )


@router.get("/radar/avaliacoes", response_model=AvaliacoesParOut)
async def radar_avaliacoes(
    request: Request,
    symbol: str = Query(description="O par, ex.: BTC/USDC"),
    days: int = Query(default=30, ge=1, le=365),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    timeframe: str | None = Query(default=None, description="Padrao: o timeframe configurado"),
    strategy: str | None = Query(default=None, description="So esta estrategia"),
    limite: int = Query(default=5000, ge=1, le=LIMITE_MAXIMO),
    session: AsyncSession = Depends(db_session),
) -> AvaliacoesParOut:
    """As avaliacoes de um par no periodo, com indicadores, e os candles.

    Recorte pelo instante do CANDLE. Em ordem cronologica; acima de `limite`
    vem os mais novos e `truncado` diz que havia mais.
    """
    trading = settings_dep(request).trading
    alvo = timeframe or trading.timeframe
    inicio, fim = periodo(days, start, end)
    radar = RadarRepository(session)
    avaliacoes, cortou_avaliacoes = await radar.for_symbol(
        symbol, alvo, inicio, fim, strategy, limit=limite
    )
    candles, cortou_candles = await radar.candles_for_symbol(symbol, alvo, inicio, fim, limite)
    return AvaliacoesParOut(
        symbol=symbol,
        timeframe=alvo,
        inicio=inicio,
        fim=fim,
        truncado=cortou_avaliacoes or cortou_candles,
        avaliacoes=[_avaliacao(a) for a in avaliacoes],
        candles=[
            CandleRadarOut(
                open_time=_utc(c.open_time), open=c.open, high=c.high, low=c.low, close=c.close
            )
            for c in candles
        ],
    )


# ---------------------------------------------------------------------------
# "E se tivesse comprado?" (CRYP-103)
# ---------------------------------------------------------------------------
#: Rotulos dos grupos, na ordem da tela.
ROTULOS_E_SE = {
    "janela_estreita": "Gatilho tocado, recusado pela janela",
    "risco": "Sinal de compra rejeitado pelo Risco",
    "perto": "Perto do gatilho (não disparou)",
}

#: Teto de entradas simuladas por consulta, de cada fonte (as mais novas).
TETO_E_SE = 5000


@dataclass
class _Candidata:
    grupo: str
    symbol: str
    strategy: str
    gatilho: datetime | None
    """`open_time` do candle do gatilho; None no sinal anterior ao registro."""
    instante: datetime
    motivo: str | None
    reserva: Decimal | None
    """Preco a usar se o candle do gatilho nao estiver gravado."""


def _passo(timeframe: str) -> timedelta:
    try:
        return timedelta(seconds=timeframe_seconds(timeframe))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"timeframe desconhecido: {timeframe}") from exc


def _candle_do_sinal(tempos: list[datetime], criado: datetime, passo: timedelta) -> datetime | None:
    """Sinal sem avaliacao (anterior ao registro): o candle mais novo ja fechado na hora."""
    indice = bisect.bisect_right(tempos, criado - passo) - 1
    return tempos[indice] if indice >= 0 else None


@router.get("/radar/e-se", response_model=ESeOut)
async def radar_e_se(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    timeframe: str | None = Query(default=None, description="Padrao: o timeframe configurado"),
    symbol: str | None = Query(default=None),
    strategy: str | None = Query(default=None),
    horizonte: int = Query(default=30, ge=1, le=365, description="Teto em candles"),
    limite: int = Query(default=500, ge=1, le=TETO_E_SE, description="Entradas na lista"),
    session: AsyncSession = Depends(db_session),
) -> ESeOut:
    """E se tivesse comprado? O resultado, apos as taxas, das entradas recusadas.

    Entradas: gatilho de compra tocado e recusado pelo piso de janela
    (`janela_estreita`), sinal de compra rejeitado pelo Risco e, em grupo a
    parte, as avaliacoes "perto" (decisao do Paulo, 06/12/2026). Compra no
    fechamento do candle do gatilho; sai no stop ou no alvo do Risco (regra do
    backtest, com as folgas) ou no fechamento do `horizonte`-esimo candle. Taxa e
    deslizamento do paper trading nas duas pontas. Recorte pelo instante do
    candle do gatilho (no sinal rejeitado, pelo instante do sinal).
    """
    cfg = settings_dep(request)
    alvo_tf = timeframe or cfg.trading.timeframe
    passo = _passo(alvo_tf)
    inicio, fim = periodo(days, start, end)
    premissas = Premissas(
        taxa=cfg.trading.paper_fee_pct,
        deslizamento=cfg.trading.paper_slippage_pct,
        stop=Decimal(str(cfg.risk.stop_loss_pct)),
        alvo=Decimal(str(cfg.risk.take_profit_pct)),
        horizonte=horizonte,
    )
    radar = RadarRepository(session)

    avaliacoes, cortou_avaliacoes = await radar.evaluations_with_result(
        (str(Resultado.JANELA_ESTREITA), str(Resultado.PERTO)),
        alvo_tf,
        inicio,
        fim,
        symbol,
        strategy,
        TETO_E_SE,
    )
    sinais, cortou_sinais = await radar.rejected_buy_signals(
        alvo_tf, inicio, fim, symbol, strategy, TETO_E_SE
    )
    candidatas = [
        _Candidata(
            grupo=a.result,
            symbol=a.symbol,
            strategy=a.strategy,
            gatilho=_utc(a.candle_time),
            instante=_utc(a.candle_time),
            motivo=a.detail,
            reserva=_decimal((a.indicators or {}).get("close")),
        )
        for a in avaliacoes
    ] + [
        _Candidata(
            grupo="risco",
            symbol=s.symbol,
            strategy=s.strategy,
            gatilho=_utc(candle_time),
            instante=_utc(s.created_at),
            motivo="; ".join(str(m) for m in motivos) or None,
            reserva=s.reference_price,
        )
        for s, motivos, candle_time in sinais
    ]

    # Uma consulta de candles por par: do gatilho mais velho ao teto do mais novo.
    por_par: dict[str, list[_Candidata]] = defaultdict(list)
    for candidata in candidatas:
        por_par[candidata.symbol].append(candidata)
    simuladas: list[tuple[_Candidata, datetime, Decimal, object]] = []
    for par, lista in por_par.items():
        candles = await radar.candles_between(
            par,
            alvo_tf,
            min(c.instante for c in lista) - passo * 2,
            max(c.instante for c in lista) + passo * (horizonte + 1),
        )
        tempos = [_utc(c.open_time) for c in candles]
        for c in lista:
            gatilho = c.gatilho or _candle_do_sinal(tempos, c.instante, passo)
            if gatilho is None:
                continue
            indice = bisect.bisect_left(tempos, gatilho)
            gravado = indice < len(tempos) and tempos[indice] == gatilho
            fechamento = candles[indice].close if gravado else c.reserva
            if fechamento is None:
                continue
            seguintes = candles[bisect.bisect_right(tempos, gatilho) :]
            desfecho = simular_entrada(fechamento, seguintes, premissas)
            simuladas.append((c, gatilho, fechamento, desfecho))

    simuladas.sort(key=lambda s: (s[1], s[0].symbol, s[0].strategy), reverse=True)
    grupos = [
        ResumoESeOut(
            grupo=g,
            rotulo=ROTULOS_E_SE[g],
            **asdict(resumir([d for c, _, _, d in simuladas if c.grupo == g])),
        )
        for g in GRUPOS_E_SE
    ]
    return ESeOut(
        inicio=inicio,
        fim=fim,
        timeframe=alvo_tf,
        symbol=symbol,
        strategy=strategy,
        premissas=PremissasESeOut(
            taxa=float(premissas.taxa),
            deslizamento=float(premissas.deslizamento),
            stop=float(premissas.stop),
            alvo=float(premissas.alvo),
            horizonte=horizonte,
        ),
        grupos=grupos,
        entradas=[
            EntradaESeOut(
                grupo=c.grupo,
                symbol=c.symbol,
                strategy=c.strategy,
                candle_time=gatilho,
                preco_gatilho=fechamento,
                preco_entrada=d.preco_entrada,
                preco_saida=d.preco_saida,
                saida=d.saida,
                candle_saida=_utc(d.candle_saida),
                candles=d.candles,
                resultado_pct=d.resultado_pct,
                motivo=c.motivo,
            )
            for c, gatilho, fechamento, d in simuladas[:limite]
        ],
        truncado=cortou_avaliacoes or cortou_sinais or len(simuladas) > limite,
    )


def _decimal(valor: object) -> Decimal | None:
    return Decimal(str(valor)) if isinstance(valor, int | float) else None


# ---------------------------------------------------------------------------
# Historico de silencios e alertas (CRYP-103)
# ---------------------------------------------------------------------------
@router.get("/radar/silencios", response_model=SilenciosOut)
async def radar_silencios(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    timeframe: str | None = Query(default=None, description="Padrao: o timeframe configurado"),
    session: AsyncSession = Depends(db_session),
) -> SilenciosOut:
    """Trechos sem candle novo (`dado`) ou sem avaliacao (`motor`), e os alertas.

    Derivado do proprio registro: `dado` sao candles que deviam ter fechado e
    nenhum par gravou; `motor`, candles gravados que nenhuma estrategia avaliou,
    contados so depois do primeiro candle avaliado (`registro_desde`). O candle
    tem ate `min(timeframe, 15 min)` depois do fechamento para chegar e ser
    avaliado. Alertas: circuit breaker armado e rearmado, e o alerta de silencio
    do CRYP-104 (`silence_*`, do `audit_log`), com o prazo dele no timeframe e o
    episodio em curso, se houver.
    """
    config = settings_dep(request).trading
    alvo_tf = timeframe or config.timeframe
    passo = _passo(alvo_tf)
    inicio, fim = periodo(days, start, end)
    radar = RadarRepository(session)

    tempos = [_utc(t) for t in await radar.candle_times(alvo_tf, inicio, fim)]
    vizinho = _utc(await radar.candle_time_before(alvo_tf, inicio))
    if vizinho is not None:
        tempos.insert(0, vizinho)
    avaliados = {_utc(t) for t in await radar.evaluated_candle_times(alvo_tf, inicio, fim)}
    desde = _utc(await radar.first_evaluated_candle(alvo_tf))

    silencios = silencios_de_dado(tempos, passo, inicio, fim) + silencios_de_motor(
        tempos, avaliados, passo, desde, fim
    )
    silencios.sort(key=lambda s: s.inicio, reverse=True)
    eventos = await radar.circuit_breaker_events(inicio, fim)
    alertas = [
        AlertaRadarOut(
            criado_em=_utc(e.created_at),
            tipo=e.event_type,
            detalhe="; ".join(str(m) for m in (e.reasons or [])) or e.event_type,
        )
        for e in eventos
    ]
    alertas += [
        _alerta_de_silencio(row)
        for row in await radar.alertas_de_silencio(ACOES_DO_SILENCIO, inicio, fim)
    ]
    alertas.sort(key=lambda a: a.criado_em, reverse=True)
    ultimo = await radar.ultimo_alerta_de_silencio(ACOES_DO_SILENCIO)
    return SilenciosOut(
        inicio=inicio,
        fim=fim,
        timeframe=alvo_tf,
        registro_desde=desde,
        ultimo_candle=tempos[-1] if tempos else None,
        silencios=[SilencioOut(**asdict(s)) for s in silencios],
        alertas=alertas,
        prazo_alerta_segundos=int(
            prazo_do_alerta(passo, config.radar_silence_slack_pct).total_seconds()
        ),
        alerta_aberto=_alerta_de_silencio(ultimo) if episodio_do_registro(ultimo) else None,
    )


def _alerta_de_silencio(row) -> AlertaRadarOut:
    return AlertaRadarOut(criado_em=_utc(row.timestamp), tipo=row.action, detalhe=row.detail or "")
