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
  indicadores e os candles, para o grafico.

Periodo como nas outras telas (`frontend/src/api/periodo.ts`): `days` ate agora
ou `start`/`end` em ISO-8601, no maximo 1 ano, com 422 para janela invertida ou
maior (`routes.portfolio.periodo`). As contagens de avaliacoes usam o instante
em que o motor avaliou (`evaluated_at`); o grafico de um par usa o instante do
candle (`candle_time`). Contrato completo, campo a campo, em `docs/RADAR.md`.

So leitura; o portao de acesso vale como para qualquer rota.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ...analise import resumo_de_risco
from ...db.repositories import RadarRepository
from ...strategies import Resultado
from ..deps import db_session, settings_dep
from ..schemas import (
    AvaliacaoOut,
    AvaliacoesParOut,
    CandleRadarOut,
    ContagemRiscoOut,
    ContagensRadarOut,
    EtapaFunilOut,
    FunilOut,
    GrupoResultadoOut,
    MatrizOut,
    MotivoOut,
    PulsoOut,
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

