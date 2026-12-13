"""Repositorios: unico ponto de acesso ao banco.

Agentes e API nunca montam SQL nem manipulam entidades ORM diretamente. Isso
mantem as conversoes Decimal/datetime em um lugar so e permite trocar de banco
sem tocar na logica de negocio.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Integer, cast, delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..domain import models as dm
from ..domain.enums import (
    OrderStatus,
    RiskDecision,
    RiskEventType,
    SignalDirection,
    TradeOrigin,
)
from ..logging_setup import get_logger
from . import models as orm

log = get_logger(__name__)


def _new_id() -> str:
    return uuid.uuid4().hex


def _as_decimal(value: Any) -> Decimal:
    """SQLite devolve `Numeric` como float/str; normalizamos sempre para Decimal."""
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _as_optional_decimal(value: Any) -> Decimal | None:
    return None if value is None else _as_decimal(value)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite perde o timezone na ida e volta; reanexamos UTC na leitura."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _mais_novos(linhas: list[Any], limite: int, consulta: str, modo: str | None) -> list[Any]:
    """`linhas` em ordem DECRESCENTE, lidas com `limite + 1`; corta e grita se passou."""
    if len(linhas) > limite:
        log.error(
            "db.historico_truncado",
            consulta=consulta,
            limite=limite,
            modo=modo,
            detail=(
                "o historico tem mais linhas que o limite; os registros mais ANTIGOS "
                "ficaram de fora e o que for derivado dele (custo medio, razao) sai errado"
            ),
        )
    return linhas[:limite]


class CandleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_many(self, candles: list[dm.Candle]) -> int:
        """Grava candles ignorando os que ja existem.

        Refazer o fetch de historico e rotina (reconexao, restart do agente),
        entao a colisao na chave natural e o caso normal, nao um erro.
        """
        if not candles:
            return 0

        rows = [
            {
                "exchange": str(c.exchange),
                "symbol": c.symbol,
                "timeframe": c.timeframe,
                "open_time": c.open_time,
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
            }
            for c in candles
            if c.closed
        ]
        if not rows:
            return 0

        dialect = self._session.bind.dialect.name if self._session.bind else "sqlite"
        if dialect == "sqlite":
            stmt = sqlite_insert(orm.Candle).values(rows).on_conflict_do_nothing()
        else:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(orm.Candle).values(rows).on_conflict_do_nothing()

        result = await self._session.execute(stmt)
        return result.rowcount or 0

    async def recent(
        self, exchange: str, symbol: str, timeframe: str, limit: int = 500
    ) -> list[dm.Candle]:
        stmt = (
            select(orm.Candle)
            .where(
                orm.Candle.exchange == exchange,
                orm.Candle.symbol == symbol,
                orm.Candle.timeframe == timeframe,
            )
            .order_by(orm.Candle.open_time.desc())
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            dm.Candle(
                exchange=row.exchange,
                symbol=row.symbol,
                timeframe=row.timeframe,
                open_time=_aware(row.open_time),
                open=_as_decimal(row.open),
                high=_as_decimal(row.high),
                low=_as_decimal(row.low),
                close=_as_decimal(row.close),
                volume=_as_decimal(row.volume),
            )
            # Devolvido em ordem cronologica: os indicadores dependem disso.
            for row in reversed(rows)
        ]

    async def ultimo_fechamento_ate(
        self, symbol: str, instante: datetime
    ) -> tuple[datetime, Decimal] | None:
        """(quando fechou, fechamento) do candle mais recente FECHADO ate `instante`.

        Olha todos os timeframes e exchanges gravados do par: o que se quer e o
        ultimo preco conhecido no instante (a cotacao da taxa em BNB de um trade),
        nao a serie da estrategia. Candle que ainda estava aberto no instante fica
        de fora: o fechamento dele e preco do futuro, e a escolha mudaria quando o
        candle chegasse -- o realizado ja publicado se moveria sozinho.
        """
        # Import tardio: o pacote `exchanges` carrega o ccxt, e o repositorio e
        # usado por comandos (migrar, copiar-sqlite) que nao falam com exchange.
        from ..exchanges.base import timeframe_seconds

        timeframes = (
            await self._session.execute(
                select(orm.Candle.timeframe).where(orm.Candle.symbol == symbol).distinct()
            )
        ).scalars().all()
        melhor: tuple[datetime, Decimal] | None = None
        for timeframe in timeframes:
            try:
                duracao = timedelta(seconds=timeframe_seconds(timeframe))
            except ValueError:
                continue
            linha = (
                await self._session.execute(
                    select(orm.Candle.open_time, orm.Candle.close)
                    .where(
                        orm.Candle.symbol == symbol,
                        orm.Candle.timeframe == timeframe,
                        orm.Candle.open_time <= instante - duracao,
                    )
                    .order_by(orm.Candle.open_time.desc())
                    .limit(1)
                )
            ).first()
            if linha is None:
                continue
            fechou = _aware(linha.open_time) + duracao
            if melhor is None or fechou > melhor[0]:
                melhor = (fechou, _as_decimal(linha.close))
        return melhor


class SignalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, signal: dm.Signal) -> None:
        self._session.add(
            orm.Signal(
                id=signal.id,
                created_at=signal.created_at,
                exchange=str(signal.exchange),
                symbol=signal.symbol,
                timeframe=signal.timeframe,
                strategy=signal.strategy,
                direction=str(signal.direction),
                confidence=signal.confidence,
                reason=signal.reason,
                reference_price=signal.reference_price,
                indicators=signal.indicators.values,
            )
        )

    async def list(self, limit: int = 100, offset: int = 0) -> list[orm.Signal]:
        stmt = (
            select(orm.Signal).order_by(orm.Signal.created_at.desc()).limit(limit).offset(offset)
        )
        return list((await self._session.execute(stmt)).scalars().all())


class StrategyEvaluationRepository:
    """Escrita e poda do registro do Radar (`strategy_evaluations`, CRYP-101)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save_many(self, rows: Sequence[dict[str, Any]]) -> int:
        """Grava as avaliacoes de um candle; a mesma chave sobrescreve.

        Candle republicado (reconexao, restart do agente) reavalia o mesmo par x
        estrategia x candle: a avaliacao mais nova vale, e a colisao na chave
        natural e o caso normal, nao um erro que derrubaria a gravacao.
        """
        if not rows:
            return 0
        chave = ("candle_time", "exchange", "strategy", "symbol", "timeframe")
        dialect = self._session.bind.dialect.name if self._session.bind else "sqlite"
        if dialect == "sqlite":
            stmt = sqlite_insert(orm.StrategyEvaluation).values(list(rows))
        else:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(orm.StrategyEvaluation).values(list(rows))
        colunas = [c.name for c in orm.StrategyEvaluation.__table__.columns if c.name not in chave]
        stmt = stmt.on_conflict_do_update(
            index_elements=list(chave),
            set_={nome: stmt.excluded[nome] for nome in colunas},
        )
        result = await self._session.execute(stmt)
        return result.rowcount or 0

    async def prune(self, older_than: datetime) -> int:
        """Apaga as avaliacoes de candles anteriores a `older_than` (retencao)."""
        result = await self._session.execute(
            delete(orm.StrategyEvaluation).where(orm.StrategyEvaluation.candle_time < older_than)
        )
        return result.rowcount or 0


#: Status de ordem que contam como "executada" no funil do Radar.
ORDENS_EXECUTADAS = (str(OrderStatus.FILLED), str(OrderStatus.PARTIALLY_FILLED))


class RadarRepository:
    """Leituras do Radar: avaliacoes, sinais, decisoes de risco e ordens.

    So leitura, e so agregados ou recortes limitados: o registro cresce com
    pares x estrategias x candles, e nenhuma consulta daqui traz a tabela
    inteira para o Python.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _filtros(
        coluna_tempo: Any,
        inicio: datetime,
        fim: datetime,
        modelo: Any,
        symbol: str | None,
        strategy: str | None,
    ) -> list[Any]:
        filtros = [coluna_tempo >= inicio, coluna_tempo <= fim]
        if symbol is not None:
            filtros.append(modelo.symbol == symbol)
        if strategy is not None:
            filtros.append(modelo.strategy == strategy)
        return filtros

    async def last_evaluation(self) -> orm.StrategyEvaluation | None:
        stmt = (
            select(orm.StrategyEvaluation)
            .order_by(orm.StrategyEvaluation.evaluated_at.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def last_signal(self) -> orm.Signal | None:
        stmt = select(orm.Signal).order_by(orm.Signal.created_at.desc()).limit(1)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def last_candle(self, timeframe: str) -> orm.Candle | None:
        """O candle fechado mais novo gravado no timeframe (qualquer par)."""
        stmt = (
            select(orm.Candle)
            .where(orm.Candle.timeframe == timeframe)
            .order_by(orm.Candle.open_time.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def results_by_group(
        self,
        inicio: datetime,
        fim: datetime,
        symbol: str | None = None,
        strategy: str | None = None,
    ) -> list[tuple[str, str, str, int]]:
        """(symbol, strategy, result, total) das avaliacoes feitas no periodo."""
        modelo = orm.StrategyEvaluation
        stmt = (
            select(modelo.symbol, modelo.strategy, modelo.result, func.count())
            .where(*self._filtros(modelo.evaluated_at, inicio, fim, modelo, symbol, strategy))
            .group_by(modelo.symbol, modelo.strategy, modelo.result)
        )
        return [
            (simbolo, estrategia, resultado, int(total))
            for simbolo, estrategia, resultado, total in (await self._session.execute(stmt)).all()
        ]

    async def signals_by_direction(
        self,
        inicio: datetime,
        fim: datetime,
        symbol: str | None = None,
        strategy: str | None = None,
    ) -> dict[str, int]:
        modelo = orm.Signal
        stmt = (
            select(modelo.direction, func.count())
            .where(*self._filtros(modelo.created_at, inicio, fim, modelo, symbol, strategy))
            .group_by(modelo.direction)
        )
        return {d: int(n) for d, n in (await self._session.execute(stmt)).all()}

    async def risk_decisions(
        self,
        inicio: datetime,
        fim: datetime,
        symbol: str | None = None,
        strategy: str | None = None,
    ) -> list[tuple[str | None, list]]:
        """(decisao, motivos) de cada decisao de risco sobre sinal no periodo.

        Volume de sinais, nao de avaliacoes (dezenas por mes): os motivos sao
        listas em JSON e a contagem por motivo e feita em Python.
        """
        stmt = select(orm.RiskEvent.decision, orm.RiskEvent.reasons).where(
            orm.RiskEvent.event_type == str(RiskEventType.SIGNAL_EVALUATED),
            orm.RiskEvent.created_at >= inicio,
            orm.RiskEvent.created_at <= fim,
        )
        if symbol is not None or strategy is not None:
            stmt = stmt.join(orm.Signal, orm.Signal.id == orm.RiskEvent.signal_id)
            if symbol is not None:
                stmt = stmt.where(orm.Signal.symbol == symbol)
            if strategy is not None:
                stmt = stmt.where(orm.Signal.strategy == strategy)
        return [(d, list(r or [])) for d, r in (await self._session.execute(stmt)).all()]

    async def executed_orders(
        self,
        inicio: datetime,
        fim: datetime,
        symbol: str | None = None,
        strategy: str | None = None,
    ) -> dict[str, int]:
        """Ordens executadas (inteira ou parcial) criadas no periodo, por lado."""
        modelo = orm.Order
        stmt = (
            select(modelo.side, func.count())
            .where(
                modelo.status.in_(ORDENS_EXECUTADAS),
                *self._filtros(modelo.created_at, inicio, fim, modelo, symbol, strategy),
            )
            .group_by(modelo.side)
        )
        return {lado: int(n) for lado, n in (await self._session.execute(stmt)).all()}

    async def latest_per_pair(self, timeframe: str) -> list[orm.StrategyEvaluation]:
        """A ultima avaliacao de cada par x estrategia no timeframe (a matriz)."""
        modelo = orm.StrategyEvaluation
        ultima = (
            select(
                modelo.exchange,
                modelo.symbol,
                modelo.strategy,
                func.max(modelo.candle_time).label("candle_time"),
            )
            .where(modelo.timeframe == timeframe)
            .group_by(modelo.exchange, modelo.symbol, modelo.strategy)
            .subquery()
        )
        stmt = (
            select(modelo)
            .join(
                ultima,
                (modelo.exchange == ultima.c.exchange)
                & (modelo.symbol == ultima.c.symbol)
                & (modelo.strategy == ultima.c.strategy)
                & (modelo.candle_time == ultima.c.candle_time),
            )
            .where(modelo.timeframe == timeframe)
            .order_by(modelo.symbol, modelo.strategy)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def for_symbol(
        self,
        symbol: str,
        timeframe: str,
        inicio: datetime,
        fim: datetime,
        strategy: str | None = None,
        limit: int = 5000,
    ) -> tuple[list[orm.StrategyEvaluation], bool]:
        """Avaliacoes de um par no periodo, em ordem cronologica de candle.

        Devolve as `limit` mais NOVAS e se houve corte (verdadeiro = havia mais).
        """
        modelo = orm.StrategyEvaluation
        stmt = select(modelo).where(
            modelo.symbol == symbol,
            modelo.timeframe == timeframe,
            modelo.candle_time >= inicio,
            modelo.candle_time <= fim,
        )
        if strategy is not None:
            stmt = stmt.where(modelo.strategy == strategy)
        stmt = stmt.order_by(modelo.candle_time.desc(), modelo.strategy.desc()).limit(limit + 1)
        linhas = list((await self._session.execute(stmt)).scalars().all())
        return list(reversed(linhas[:limit])), len(linhas) > limit

    async def candles_for_symbol(
        self, symbol: str, timeframe: str, inicio: datetime, fim: datetime, limit: int = 5000
    ) -> tuple[list[orm.Candle], bool]:
        """Candles do par no periodo (cronologicos), os `limit` mais novos."""
        stmt = (
            select(orm.Candle)
            .where(
                orm.Candle.symbol == symbol,
                orm.Candle.timeframe == timeframe,
                orm.Candle.open_time >= inicio,
                orm.Candle.open_time <= fim,
            )
            .order_by(orm.Candle.open_time.desc())
            .limit(limit + 1)
        )
        linhas = list((await self._session.execute(stmt)).scalars().all())
        return list(reversed(linhas[:limit])), len(linhas) > limit

    # --- "E se tivesse comprado?" e silencios (CRYP-103) -------------------
    async def evaluations_with_result(
        self,
        results: tuple[str, ...],
        timeframe: str,
        inicio: datetime,
        fim: datetime,
        symbol: str | None = None,
        strategy: str | None = None,
        limit: int = 5000,
    ) -> tuple[list[orm.StrategyEvaluation], bool]:
        """Avaliacoes com um dos `results`, por instante do candle, as mais NOVAS primeiro."""
        modelo = orm.StrategyEvaluation
        stmt = (
            select(modelo)
            .where(
                modelo.result.in_(results),
                modelo.timeframe == timeframe,
                *self._filtros(modelo.candle_time, inicio, fim, modelo, symbol, strategy),
            )
            .order_by(modelo.candle_time.desc(), modelo.symbol, modelo.strategy)
            .limit(limit + 1)
        )
        linhas = list((await self._session.execute(stmt)).scalars().all())
        return linhas[:limit], len(linhas) > limit

    async def rejected_buy_signals(
        self,
        timeframe: str,
        inicio: datetime,
        fim: datetime,
        symbol: str | None = None,
        strategy: str | None = None,
        limit: int = 5000,
    ) -> tuple[list[tuple[orm.Signal, list, datetime | None]], bool]:
        """Sinais de COMPRA que o Risco rejeitou no periodo, os mais novos primeiro.

        Cada um com os motivos e o `candle_time` da avaliacao que o gerou (None
        para sinal anterior ao registro das avaliacoes).
        """
        sinal, evento, avaliacao = orm.Signal, orm.RiskEvent, orm.StrategyEvaluation
        stmt = (
            select(sinal, evento.reasons, avaliacao.candle_time)
            .join(evento, evento.signal_id == sinal.id)
            .outerjoin(avaliacao, avaliacao.signal_id == sinal.id)
            .where(
                evento.event_type == str(RiskEventType.SIGNAL_EVALUATED),
                evento.decision == str(RiskDecision.REJECTED),
                sinal.direction == str(SignalDirection.LONG),
                sinal.timeframe == timeframe,
                *self._filtros(sinal.created_at, inicio, fim, sinal, symbol, strategy),
            )
            .order_by(sinal.created_at.desc())
            .limit(limit + 1)
        )
        linhas = [(s, list(r or []), t) for s, r, t in (await self._session.execute(stmt)).all()]
        return linhas[:limit], len(linhas) > limit

    async def candles_between(
        self, symbol: str, timeframe: str, desde: datetime, ate: datetime
    ) -> list[orm.Candle]:
        """Candles do par com `desde <= open_time <= ate`, em ordem cronologica."""
        stmt = (
            select(orm.Candle)
            .where(
                orm.Candle.symbol == symbol,
                orm.Candle.timeframe == timeframe,
                orm.Candle.open_time >= desde,
                orm.Candle.open_time <= ate,
            )
            .order_by(orm.Candle.open_time)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def candle_times(self, timeframe: str, inicio: datetime, fim: datetime) -> list[datetime]:
        """Os `open_time` distintos (qualquer par) no timeframe, em ordem.

        Uma coluna por instante, nao por par: 366 linhas por ano em 1d, ~35 mil
        em 15m.
        """
        coluna = orm.Candle.open_time
        stmt = (
            select(coluna)
            .where(orm.Candle.timeframe == timeframe, coluna >= inicio, coluna <= fim)
            .distinct()
            .order_by(coluna)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def candle_time_before(self, timeframe: str, antes: datetime) -> datetime | None:
        """O `open_time` mais novo antes de `antes`: o vizinho do primeiro do periodo."""
        stmt = select(func.max(orm.Candle.open_time)).where(
            orm.Candle.timeframe == timeframe, orm.Candle.open_time < antes
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def evaluated_candle_times(
        self, timeframe: str, inicio: datetime, fim: datetime
    ) -> list[datetime]:
        """Os `candle_time` distintos que alguma estrategia avaliou no periodo."""
        coluna = orm.StrategyEvaluation.candle_time
        stmt = (
            select(coluna)
            .where(orm.StrategyEvaluation.timeframe == timeframe, coluna >= inicio, coluna <= fim)
            .distinct()
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def first_evaluated_candle(self, timeframe: str) -> datetime | None:
        """Desde quando o registro existe no timeframe (o candle avaliado mais velho)."""
        stmt = select(func.min(orm.StrategyEvaluation.candle_time)).where(
            orm.StrategyEvaluation.timeframe == timeframe
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def ultimo_candle_time(self, timeframe: str) -> datetime | None:
        """O `open_time` mais novo gravado no timeframe (qualquer par)."""
        stmt = select(func.max(orm.Candle.open_time)).where(orm.Candle.timeframe == timeframe)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def ultimo_candle_avaliado(self, timeframe: str) -> datetime | None:
        """O `candle_time` mais novo que alguma estrategia avaliou no timeframe."""
        stmt = select(func.max(orm.StrategyEvaluation.candle_time)).where(
            orm.StrategyEvaluation.timeframe == timeframe
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def ultimo_alerta_de_silencio(self, acoes: Sequence[str]) -> orm.AuditLog | None:
        """O registro mais novo do alerta de silencio (CRYP-104): o estado do episodio.

        Le o `audit_log` sem tocar no contrato append-only de
        `AuditLogRepository` (que expoe so `append` e `list`): aqui e leitura.
        """
        stmt = (
            select(orm.AuditLog)
            .where(orm.AuditLog.action.in_(tuple(acoes)))
            .order_by(orm.AuditLog.timestamp.desc(), orm.AuditLog.id.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def alertas_de_silencio(
        self, acoes: Sequence[str], inicio: datetime, fim: datetime
    ) -> list[orm.AuditLog]:
        """Os registros do alerta de silencio no periodo, do mais novo ao mais velho."""
        stmt = (
            select(orm.AuditLog)
            .where(
                orm.AuditLog.action.in_(tuple(acoes)),
                orm.AuditLog.timestamp >= inicio,
                orm.AuditLog.timestamp <= fim,
            )
            .order_by(orm.AuditLog.timestamp.desc(), orm.AuditLog.id.desc())
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def circuit_breaker_events(self, inicio: datetime, fim: datetime) -> list[orm.RiskEvent]:
        """Circuit breaker armado e rearmado no periodo, do mais novo ao mais velho."""
        stmt = (
            select(orm.RiskEvent)
            .where(
                orm.RiskEvent.event_type.in_(
                    (
                        str(RiskEventType.CIRCUIT_BREAKER_TRIPPED),
                        str(RiskEventType.CIRCUIT_BREAKER_RESET),
                    )
                ),
                orm.RiskEvent.created_at >= inicio,
                orm.RiskEvent.created_at <= fim,
            )
            .order_by(orm.RiskEvent.created_at.desc())
        )
        return list((await self._session.execute(stmt)).scalars().all())


class RiskEventRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save_assessment(self, assessment: dm.RiskAssessment) -> None:
        self._session.add(
            orm.RiskEvent(
                id=assessment.id,
                created_at=assessment.created_at,
                event_type=str(RiskEventType.SIGNAL_EVALUATED),
                signal_id=assessment.signal_id,
                decision=str(assessment.decision),
                reasons=assessment.reasons,
                approved_quantity=assessment.approved_quantity,
                approved_notional=assessment.approved_notional,
                stop_loss=assessment.stop_loss,
                take_profit=assessment.take_profit,
                snapshot=assessment.snapshot,
            )
        )

    async def save_event(
        self, event_type: RiskEventType, reasons: list[str], snapshot: dict | None = None
    ) -> str:
        event_id = _new_id()
        self._session.add(
            orm.RiskEvent(
                id=event_id,
                event_type=str(event_type),
                reasons=reasons,
                snapshot=snapshot or {},
            )
        )
        return event_id

    async def list(self, limit: int = 100, offset: int = 0) -> list[orm.RiskEvent]:
        stmt = (
            select(orm.RiskEvent)
            .order_by(orm.RiskEvent.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list((await self._session.execute(stmt)).scalars().all())


class OrderRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_client_id(self, client_order_id: str) -> orm.Order | None:
        stmt = select(orm.Order).where(orm.Order.client_order_id == client_order_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def create_pending(self, request: dm.OrderRequest, mode: str) -> orm.Order:
        """Registra a ordem ANTES de enviar a exchange.

        A ordem nasce PENDING no banco. Se o processo morrer entre o envio e a
        confirmacao, sobra o rastro para reconciliar depois -- em vez de uma
        ordem existindo na exchange e em lugar nenhum aqui.
        """
        order = orm.Order(
            id=request.id,
            created_at=request.created_at,
            client_order_id=request.client_order_id,
            signal_id=request.signal_id,
            risk_event_id=request.risk_event_id,
            exchange=str(request.exchange),
            symbol=request.symbol,
            side=str(request.side),
            order_type=str(request.order_type),
            quantity=request.quantity,
            price=request.price,
            notional=request.notional,
            stop_loss=request.stop_loss,
            take_profit=request.take_profit,
            status=str(OrderStatus.PENDING),
            strategy=request.strategy,
            mode=mode,
        )
        self._session.add(order)
        await self._session.flush()
        return order

    async def apply_result(self, result: dm.OrderResult) -> orm.Order | None:
        order = await self._session.get(orm.Order, result.order_request_id)
        if order is None:
            return None
        filled = str(OrderStatus.FILLED)
        if order.status == filled and str(result.status) != filled:
            # Sem maquina de estados, um resultado tardio (`open`, `pending`, ou a
            # consulta de reconciliacao vendo a ordem antes do preenchimento)
            # REGREDIA a ordem preenchida -- e o que decide "ha ordem viva" volta
            # a ver uma ordem que ja executou (auditoria de 09/11/2026, banco).
            # Preenchida e fato consumado: o resultado tardio fica so no log.
            log.warning(
                "db.ordem_preenchida_nao_regride",
                order_id=order.id,
                status_recebido=str(result.status),
            )
            return order
        order.status = str(result.status)
        order.exchange_order_id = result.exchange_order_id
        order.filled_quantity = result.filled_quantity
        order.average_price = result.average_price
        order.error = result.error
        order.raw = result.raw
        return order

    async def list(self, limit: int = 100, offset: int = 0) -> list[orm.Order]:
        stmt = select(orm.Order).order_by(orm.Order.created_at.desc()).limit(limit).offset(offset)
        return list((await self._session.execute(stmt)).scalars().all())

    async def last_order_time(self, symbol: str) -> datetime | None:
        """Usado pelo cooldown do Risk Manager."""
        stmt = (
            select(func.max(orm.Order.created_at))
            .where(orm.Order.symbol == symbol)
            .where(orm.Order.status != str(OrderStatus.REJECTED))
        )
        return _aware((await self._session.execute(stmt)).scalar_one_or_none())


class TradeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        *,
        executed_at: datetime,
        exchange: str,
        symbol: str,
        side: str,
        quantity: Decimal,
        price: Decimal,
        fee: Decimal = Decimal(0),
        fee_currency: str | None = None,
        origin: TradeOrigin = TradeOrigin.AGENT,
        order_id: str | None = None,
        signal_id: str | None = None,
        strategy: str | None = None,
        mode: str = "dry_run",
        realized_pnl: Decimal | None = None,
        notes: str | None = None,
    ) -> orm.Trade:
        trade = orm.Trade(
            id=_new_id(),
            executed_at=executed_at,
            exchange=exchange,
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            notional=quantity * price,
            fee=fee,
            fee_currency=fee_currency,
            origin=str(origin),
            order_id=order_id,
            signal_id=signal_id,
            strategy=strategy,
            mode=mode,
            realized_pnl=realized_pnl,
            notes=notes,
        )
        self._session.add(trade)
        await self._session.flush()
        return trade

    async def list(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        origin: str | None = None,
        symbol: str | None = None,
        side: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[orm.Trade]:
        stmt = select(orm.Trade)
        if origin:
            stmt = stmt.where(orm.Trade.origin == origin)
        if symbol:
            stmt = stmt.where(orm.Trade.symbol == symbol)
        if side:
            stmt = stmt.where(orm.Trade.side == side)
        if start:
            stmt = stmt.where(orm.Trade.executed_at >= start)
        if end:
            stmt = stmt.where(orm.Trade.executed_at <= end)
        stmt = stmt.order_by(orm.Trade.executed_at.desc()).limit(limit).offset(offset)
        return list((await self._session.execute(stmt)).scalars().all())

    async def count(
        self,
        *,
        origin: str | None = None,
        symbol: str | None = None,
        side: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(orm.Trade)
        if origin:
            stmt = stmt.where(orm.Trade.origin == origin)
        if symbol:
            stmt = stmt.where(orm.Trade.symbol == symbol)
        if side:
            stmt = stmt.where(orm.Trade.side == side)
        if start:
            stmt = stmt.where(orm.Trade.executed_at >= start)
        if end:
            stmt = stmt.where(orm.Trade.executed_at <= end)
        return int((await self._session.execute(stmt)).scalar_one())

    async def get(self, trade_id: str) -> orm.Trade | None:
        return await self._session.get(orm.Trade, trade_id)

    async def delete(self, trade_id: str) -> bool:
        """So faz sentido para lancamentos manuais digitados errado."""
        trade = await self._session.get(orm.Trade, trade_id)
        if trade is None or trade.origin != str(TradeOrigin.MANUAL):
            return False
        await self._session.delete(trade)
        return True

    async def for_cost_basis(
        self, limit: int = 200_000, *, modo: str | None = None
    ) -> list[orm.Trade]:
        """Historico para derivar custo medio e PnL realizado, em ordem cronologica.

        Sem `modo`, sem filtro de modo, de cotacao ou de origem **de proposito**:
        quem apura (`PortfolioAgent._apurar`) precisa VER o trade que vai
        descartar para registrar o descarte no `audit_log`. Filtrar aqui deixaria
        o descarte invisivel, que e como este projeto perde protecao. Com
        `modo`, o filtro vai para o SQL (o modo pedido mais os lancamentos
        manuais, que valem em qualquer modo), e o limite passa a contar so o
        historico que a apuracao usa.

        O limite guarda os MAIS NOVOS. Era o contrario (ordem crescente com
        limite), e ao bater o limite caiam justamente os registros mais novos:
        depois de semanas de dry_run, os trades do live (auditoria de
        09/11/2026, banco). Bater o limite continua sendo historico truncado --
        o custo medio sai errado --, entao sai ERROR com o tamanho.

        A ordenacao final e feita em Python: compra tem de vir antes de venda
        quando o instante empata, e isso o banco nao sabe.
        """
        stmt = select(orm.Trade)
        if modo is not None:
            stmt = stmt.where(orm.Trade.mode.in_([modo, str(TradeOrigin.MANUAL)]))
        # Um a mais que o limite: e o que distingue "cabia exatamente" de "cortou".
        stmt = stmt.order_by(orm.Trade.executed_at.desc(), orm.Trade.id.desc()).limit(limit + 1)
        trades = list((await self._session.execute(stmt)).scalars().all())
        trades = _mais_novos(trades, limit, "trades.for_cost_basis", modo)
        trades.reverse()
        return trades

    async def realized_pnl_total(self) -> Decimal:
        """Soma a COLUNA `realized_pnl` em Python, nao com `SUM()` no banco.

        No SQLite estas colunas sao texto (ver `db.models.Money`), e deixar o
        banco somar forcaria uma conversao para float -- reintroduzindo pela
        agregacao o erro de precisao que o tipo evita no armazenamento.

        ATENCAO: nao e o realizado do portfolio. Esta coluna so e preenchida pelo
        Execution Agent quando ele mesmo fecha a posicao que abriu; lancamento
        manual, venda parcial e posicao herdada a deixam vazia. O realizado
        publicado no retrato e DERIVADO do historico por custo medio em
        `PortfolioAgent._apurar` -- com esta soma, um historico de 650 de lucro
        publicava zero.
        """
        stmt = select(orm.Trade.realized_pnl).where(orm.Trade.realized_pnl.is_not(None))
        values = (await self._session.execute(stmt)).scalars().all()
        return sum((_as_decimal(value) for value in values), start=Decimal(0))


class PortfolioSnapshotRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, snapshot: dm.PortfolioSnapshot, mode: str) -> None:
        self._session.add(
            orm.PortfolioSnapshot(
                id=snapshot.id,
                timestamp=snapshot.timestamp,
                total_value=snapshot.total_value,
                cash_value=snapshot.cash_value,
                positions_value=snapshot.positions_value,
                realized_pnl=snapshot.realized_pnl,
                unrealized_pnl=snapshot.unrealized_pnl,
                allocations=snapshot.allocations,
                positions=[p.model_dump(mode="json") for p in snapshot.positions],
                mode=mode,
            )
        )

    async def latest(self, mode: str | None = None) -> orm.PortfolioSnapshot | None:
        """Ultimo retrato; com `mode`, o ultimo retrato DAQUELE modo.

        O recorte por modo existe porque o retrato do ensaio em dry_run carrega
        contabilidade de dinheiro de papel (realizado, saldo reconciliado). Usar
        esse retrato como referencia do modo real seria a contaminacao do papel
        entrando pela porta de tras, depois de barrada na apuracao dos trades.
        """
        stmt = select(orm.PortfolioSnapshot)
        if mode is not None:
            stmt = stmt.where(orm.PortfolioSnapshot.mode == mode)
        stmt = stmt.order_by(orm.PortfolioSnapshot.timestamp.desc()).limit(1)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def history(
        self, since: datetime | None = None, limit: int = 1000
    ) -> list[orm.PortfolioSnapshot]:
        stmt = select(orm.PortfolioSnapshot)
        if since:
            stmt = stmt.where(orm.PortfolioSnapshot.timestamp >= since)
        stmt = stmt.order_by(orm.PortfolioSnapshot.timestamp.desc()).limit(limit)
        rows = list((await self._session.execute(stmt)).scalars().all())
        return list(reversed(rows))

    async def amostrado(
        self, inicio: datetime, fim: datetime, segundos_por_faixa: int
    ) -> list[orm.PortfolioSnapshot]:
        """O ULTIMO retrato de cada faixa de `segundos_por_faixa` em [inicio, fim].

        Existe porque `history(limit=N)` devolve os N retratos MAIS RECENTES: com
        um retrato por minuto, 5.000 cobriam ~3,5 dias, e os botoes 7d, 30d e 90d
        do dashboard desenhavam a mesma curva. Aqui a janela inteira e coberta,
        com no maximo `(fim - inicio) / segundos_por_faixa` pontos, e quem escolhe
        o representante da faixa e o banco (o ultimo retrato dela, o "fechamento"),
        sem trazer as centenas de milhares de linhas de um ano para o Python.

        As faixas sao alinhadas no instante zero do Unix: com 86.400 s, cada faixa
        e um dia UTC, o mesmo dia dos candles diarios da exchange.
        """
        coluna = orm.PortfolioSnapshot.timestamp
        dialeto = self._session.bind.dialect.name if self._session.bind else ""
        if dialeto == "postgresql":
            faixa = func.floor(func.extract("epoch", coluna) / segundos_por_faixa)
        else:
            # SQLite: a data mora como texto; `strftime('%s')` da os segundos UTC.
            # `//`, e nao `/`: no SQLAlchemy 2 o `/` entre inteiros vira divisao
            # REAL (com CAST para NUMERIC), cada retrato caia numa faixa propria e
            # a "amostra" devolvia todas as linhas.
            faixa = cast(func.strftime("%s", coluna), Integer) // segundos_por_faixa
        ordem = func.row_number().over(partition_by=faixa, order_by=coluna.desc())
        interna = (
            select(orm.PortfolioSnapshot, ordem.label("ordem_na_faixa"))
            .where(coluna >= inicio, coluna <= fim)
            .subquery()
        )
        retrato = aliased(orm.PortfolioSnapshot, interna)
        stmt = (
            select(retrato)
            .where(interna.c.ordem_na_faixa == 1)
            .order_by(interna.c.timestamp.asc())
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def value_at_or_before(self, moment: datetime) -> Decimal | None:
        """Patrimonio na virada do dia/semana, base do circuit breaker."""
        stmt = (
            select(orm.PortfolioSnapshot.total_value)
            .where(orm.PortfolioSnapshot.timestamp <= moment)
            .order_by(orm.PortfolioSnapshot.timestamp.desc())
            .limit(1)
        )
        value = (await self._session.execute(stmt)).scalar_one_or_none()
        return _as_optional_decimal(value)

    async def first_value_since(self, moment: datetime) -> Decimal | None:
        stmt = (
            select(orm.PortfolioSnapshot.total_value)
            .where(orm.PortfolioSnapshot.timestamp >= moment)
            .order_by(orm.PortfolioSnapshot.timestamp.asc())
            .limit(1)
        )
        value = (await self._session.execute(stmt)).scalar_one_or_none()
        return _as_optional_decimal(value)

    async def first_result_since(self, moment: datetime) -> Decimal | None:
        """Resultado acumulado de NEGOCIACAO no primeiro retrato do periodo.

        `realized_pnl` (acumulado desde sempre) mais `unrealized_pnl` (marcacao a
        mercado das posicoes abertas). A soma e imune a deposito e saque: dinheiro
        que entra ou sai da conta nao muda lucro realizado nem nao realizado.

        E por isso que ela substitui o patrimonio bruto no circuit breaker. Ver
        `RiskManagerAgent.check_circuit_breaker`.
        """
        stmt = (
            select(
                orm.PortfolioSnapshot.realized_pnl,
                orm.PortfolioSnapshot.unrealized_pnl,
            )
            .where(orm.PortfolioSnapshot.timestamp >= moment)
            .order_by(orm.PortfolioSnapshot.timestamp.asc())
            .limit(1)
        )
        row = (await self._session.execute(stmt)).first()
        if row is None:
            return None
        realizado = _as_optional_decimal(row[0]) or Decimal(0)
        nao_realizado = _as_optional_decimal(row[1]) or Decimal(0)
        return realizado + nao_realizado


class AgentRunRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def heartbeat(self, agent: str, state: str, detail: str | None = None) -> None:
        self._session.add(orm.AgentRun(agent=agent, state=state, detail=detail))

    async def latest_per_agent(self) -> dict[str, orm.AgentRun]:
        subquery = (
            select(orm.AgentRun.agent, func.max(orm.AgentRun.timestamp).label("ts"))
            .group_by(orm.AgentRun.agent)
            .subquery()
        )
        stmt = select(orm.AgentRun).join(
            subquery,
            (orm.AgentRun.agent == subquery.c.agent) & (orm.AgentRun.timestamp == subquery.c.ts),
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return {row.agent: row for row in rows}

    async def prune(self, older_than_days: int = 7) -> int:
        """Heartbeat vira lixo rapido; mantemos apenas a janela util."""
        cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
        stmt = select(orm.AgentRun).where(orm.AgentRun.timestamp < cutoff)
        rows = (await self._session.execute(stmt)).scalars().all()
        for row in rows:
            await self._session.delete(row)
        return len(rows)


class AuditLogRepository:
    """Append-only por contrato: esta classe nao expoe update nem delete."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def append(
        self,
        *,
        action: str,
        actor: str = "system",
        target: str | None = None,
        before: dict | None = None,
        after: dict | None = None,
        detail: str | None = None,
    ) -> None:
        self._session.add(
            orm.AuditLog(
                actor=actor,
                action=action,
                target=target,
                before=before or {},
                after=after or {},
                detail=detail,
            )
        )

    async def list(self, limit: int = 100, offset: int = 0) -> list[orm.AuditLog]:
        stmt = (
            select(orm.AuditLog).order_by(orm.AuditLog.timestamp.desc()).limit(limit).offset(offset)
        )
        return list((await self._session.execute(stmt)).scalars().all())


class PortfolioLedgerRepository:
    """Leitura do razao de fantasmas do Portfolio Agent, gravado no `audit_log`.

    O razao registra quanta quantidade o historico afirma e a exchange nao
    confirma, e quanto credito ja foi atribuido a ela. Precisa das tres
    propriedades ao mesmo tempo: durar entre reinicios, ser append-only e ser
    legivel por uma pessoa -- e o registro do ajuste E o razao dele.

    Mora numa classe propria, e nao em `AuditLogRepository`, porque aquela e
    append-only por contrato e expoe EXATAMENTE `append` e `list` (existe teste
    cobrando o conjunto de metodos). Ler linhas ja gravadas nao afrouxa esse
    contrato -- nada aqui faz update nem delete --, e a separacao mantem obvio,
    para quem le a outra classe, que o contrato dela nao mudou.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def movements(
        self, actions: Sequence[str], limit: int = 20_000, *, modo: str | None = None
    ) -> list[orm.AuditLog]:
        """Movimentos do razao, em ordem cronologica; com `modo`, so os dele.

        O limite guarda os MAIS NOVOS, e bater nele sai como ERROR: o razao e
        uma soma, e soma de historico truncado esta errada (ver
        `TradeRepository.for_cost_basis`, mesmo defeito). O filtro de modo e
        sobre `after.mode`, onde o Portfolio grava o modo do movimento.
        """
        stmt = select(orm.AuditLog).where(orm.AuditLog.action.in_(list(actions)))
        if modo is not None:
            stmt = stmt.where(orm.AuditLog.after["mode"].as_string() == modo)
        stmt = stmt.order_by(orm.AuditLog.timestamp.desc(), orm.AuditLog.id.desc()).limit(
            limit + 1
        )
        movimentos = list((await self._session.execute(stmt)).scalars().all())
        movimentos = _mais_novos(movimentos, limit, "audit_log.movements", modo)
        movimentos.reverse()
        return movimentos


class OnChainMetricRepository:
    """Serie diaria de metricas on-chain."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_many(self, metric: str, points: list[tuple[date, float]]) -> int:
        """Grava ignorando dias que ja existem.

        Rebuscar a serie inteira e o caminho normal (o provedor nao oferece
        recorte por data), entao colisao na chave natural e o caso esperado.
        """
        if not points:
            return 0
        rows = [{"metric": metric, "day": day, "value": value} for day, value in points]
        dialect = self._session.bind.dialect.name if self._session.bind else "sqlite"
        if dialect == "sqlite":
            stmt = sqlite_insert(orm.OnChainMetric).values(rows).on_conflict_do_nothing()
        else:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(orm.OnChainMetric).values(rows).on_conflict_do_nothing()
        result = await self._session.execute(stmt)
        return result.rowcount or 0

    async def replace_many(self, metric: str, points: list[tuple[date, float]]) -> int:
        """Grava sobrescrevendo o valor dos dias que ja existem; devolve os dias NOVOS.

        Para troca de fonte (CRYP-120): a serie em cache passa a ser toda da fonte
        nova, sem dias de uma fonte misturados aos da outra. `rowcount` de um
        upsert conta tambem as linhas atualizadas, entao os novos sao contados
        pelos dias que nao existiam.
        """
        if not points:
            return 0
        existentes = set(
            (
                await self._session.execute(
                    select(orm.OnChainMetric.day).where(orm.OnChainMetric.metric == metric)
                )
            ).scalars()
        )
        agora = datetime.now(UTC)
        rows = [
            {"metric": metric, "day": day, "value": value, "fetched_at": agora}
            for day, value in points
        ]
        dialect = self._session.bind.dialect.name if self._session.bind else "sqlite"
        if dialect == "sqlite":
            base = sqlite_insert(orm.OnChainMetric)
        else:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            base = pg_insert(orm.OnChainMetric)
        # Lotes: o SQLite limita as variaveis por comando, e a serie tem ~1500 dias.
        for inicio in range(0, len(rows), 500):
            stmt = base.values(rows[inicio : inicio + 500])
            stmt = stmt.on_conflict_do_update(
                index_elements=["metric", "day"],
                set_={"value": stmt.excluded.value, "fetched_at": stmt.excluded.fetched_at},
            )
            await self._session.execute(stmt)
        return sum(1 for day, _ in points if day not in existentes)

    async def series(self, metric: str) -> list[tuple[date, float]]:
        stmt = (
            select(orm.OnChainMetric.day, orm.OnChainMetric.value)
            .where(orm.OnChainMetric.metric == metric)
            .order_by(orm.OnChainMetric.day.asc())
        )
        rows = (await self._session.execute(stmt)).all()
        return [(row[0], float(row[1])) for row in rows]

    async def latest(self, metric: str) -> tuple[date, float] | None:
        stmt = (
            select(orm.OnChainMetric.day, orm.OnChainMetric.value)
            .where(orm.OnChainMetric.metric == metric)
            .order_by(orm.OnChainMetric.day.desc())
            .limit(1)
        )
        row = (await self._session.execute(stmt)).first()
        return (row[0], float(row[1])) if row else None


class NotificationConfigRepository:
    """Preferencias de alerta (liga/desliga e destinatarios). Linha unica."""

    ROW_ID = 1

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_or_create(self) -> orm.NotificationConfig:
        config = await self._session.get(orm.NotificationConfig, self.ROW_ID)
        if config is None:
            # Ambos desligados por padrao: um canal so passa a existir quando o
            # operador liga conscientemente e informa o destinatario.
            config = orm.NotificationConfig(id=self.ROW_ID)
            self._session.add(config)
            await self._session.flush()
        return config

    async def update(self, values: dict) -> orm.NotificationConfig:
        config = await self.get_or_create()
        for field in ("email_enabled", "email_to", "whatsapp_enabled", "whatsapp_to"):
            if field in values:
                setattr(config, field, values[field])
        return config


class TradingConfigRepository:
    """Linha unica com a configuracao de negocio vigente."""

    ROW_ID = 1

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self) -> dict | None:
        """Valores gravados, ou `None` quando a linha ainda nao existe.

        Devolver `None` (e nao um dicionario vazio) permite ao chamador
        distinguir "nunca configurado" de "configurado com os padroes" -- e essa
        diferenca decide se a semeadura inicial deve rodar.
        """
        config = await self._session.get(orm.TradingConfig, self.ROW_ID)
        if config is None:
            return None
        return dict(config.values or {})

    async def save(self, values: dict) -> None:
        config = await self._session.get(orm.TradingConfig, self.ROW_ID)
        if config is None:
            self._session.add(orm.TradingConfig(id=self.ROW_ID, values=values))
            await self._session.flush()
            return
        config.values = values


class RiskConfigRepository:
    """Linha unica com os limites vigentes e o estado do circuit breaker."""

    ROW_ID = 1

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_or_create(self, defaults: dict) -> orm.RiskConfig:
        config = await self._session.get(orm.RiskConfig, self.ROW_ID)
        if config is None:
            config = orm.RiskConfig(id=self.ROW_ID, values=defaults)
            self._session.add(config)
            await self._session.flush()
        return config

    async def update_values(self, values: dict) -> orm.RiskConfig:
        config = await self.get_or_create(values)
        config.values = values
        return config

    async def trip_circuit_breaker(self, reason: str) -> None:
        config = await self.get_or_create({})
        config.circuit_breaker_active = True
        config.circuit_breaker_reason = reason
        config.circuit_breaker_tripped_at = datetime.now(UTC)

    async def reset_circuit_breaker(self) -> None:
        """Rearme e sempre manual e deliberado -- nunca automatico por tempo."""
        config = await self.get_or_create({})
        config.circuit_breaker_active = False
        config.circuit_breaker_reason = None
        config.circuit_breaker_tripped_at = None


class ManutencaoRepository:
    """Manutencao programada (tela Status). O rastro de quem fez fica no `audit_log`."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def agendar(self, *, inicio: datetime, fim: datetime, descricao: str) -> orm.Manutencao:
        linha = orm.Manutencao(inicio=inicio, fim=fim, descricao=descricao)
        self._session.add(linha)
        await self._session.flush()
        return linha

    async def cancelar(self, manutencao_id: int, quando: datetime) -> orm.Manutencao | None:
        """Marca como cancelada. `None` se nao existe, ja acabou ou ja foi cancelada."""
        linha = await self._session.get(orm.Manutencao, manutencao_id)
        if linha is None or linha.cancelada_em is not None:
            return None
        if _com_fuso(linha.fim) <= quando:
            return None
        linha.cancelada_em = quando
        await self._session.flush()
        return linha

    async def vigentes(self, agora: datetime, limite: int = 20) -> list[orm.Manutencao]:
        """As que ainda nao acabaram e nao foram canceladas, da mais proxima para a mais longe."""
        stmt = (
            select(orm.Manutencao)
            .where(orm.Manutencao.cancelada_em.is_(None), orm.Manutencao.fim > agora)
            .order_by(orm.Manutencao.inicio)
            .limit(limite)
        )
        return list((await self._session.execute(stmt)).scalars().all())


def _com_fuso(valor: datetime) -> datetime:
    """O SQLite devolve `DateTime(timezone=True)` sem fuso; o valor gravado e UTC."""
    return valor if valor.tzinfo is not None else valor.replace(tzinfo=UTC)


class EventosDeStatusRepository:
    """Leitura do `audit_log` para o historico de incidentes da tela Status."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def desde(
        self, acoes: Sequence[str], inicio: datetime, limite: int = 500
    ) -> list[orm.AuditLog]:
        """As linhas com estas acoes a partir de `inicio`, da mais velha para a mais nova."""
        stmt = (
            select(orm.AuditLog)
            .where(orm.AuditLog.action.in_(list(acoes)), orm.AuditLog.timestamp >= inicio)
            .order_by(orm.AuditLog.timestamp.desc(), orm.AuditLog.id.desc())
            .limit(limite)
        )
        linhas = list((await self._session.execute(stmt)).scalars().all())
        linhas.reverse()
        return linhas

    async def ultima(self, acoes: Sequence[str]) -> orm.AuditLog | None:
        stmt = (
            select(orm.AuditLog)
            .where(orm.AuditLog.action.in_(list(acoes)))
            .order_by(orm.AuditLog.timestamp.desc(), orm.AuditLog.id.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalars().first()
