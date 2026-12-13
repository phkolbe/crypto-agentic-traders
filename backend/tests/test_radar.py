"""Radar (CRYP-101): o registro de cada avaliacao das estrategias e as rotas de leitura.

O sistema em `dry_run` ficou semanas sem operar e o Paulo achou que havia
defeito: quando uma estrategia avaliava um par e nao via entrada, recusava por
janela estreita ou ficava muda por aquecimento, nada ia para o banco. Estes
testes provocam cada resultado do diagnostico, provam que a decisao continua a
mesma do backtest (paridade sinal a sinal), que o agente grava uma linha por par
x estrategia x candle, e que as quatro rotas leem o que foi gravado.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import numpy as np
import pytest
from helpers import make_candles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from structlog.testing import capture_logs

from crypto_traders.agents import strategy as strategy_agent_module
from crypto_traders.agents.strategy import StrategyAgent
from crypto_traders.api.app import create_app
from crypto_traders.bus import InMemoryEventBus, Topics
from crypto_traders.db import models as orm
from crypto_traders.db.repositories import (
    CandleRepository,
    OrderRepository,
    RadarRepository,
    RiskEventRepository,
    SignalRepository,
    StrategyEvaluationRepository,
)
from crypto_traders.db.session import session_scope
from crypto_traders.domain.enums import (
    ExchangeName,
    OrderStatus,
    OrderType,
    RiskDecision,
    Side,
    SignalDirection,
)
from crypto_traders.domain.models import OrderRequest, OrderResult, RiskAssessment, Signal
from crypto_traders.indicators import bollinger_bands, rsi_detail
from crypto_traders.strategies import (
    BollingerReversion,
    LadoDoGatilho,
    MacdTrend,
    MarketFrame,
    MovingAverageCrossover,
    Resultado,
    RsiReversion,
    Strategy,
)
from crypto_traders.strategies.base import UNIDADE_PERCENT_B, UNIDADE_PRECO, UNIDADE_RSI


def _frame(closes: list[float]) -> MarketFrame:
    return MarketFrame.from_candles(make_candles(closes))


def _walk(size: int, seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    return list(100.0 + rng.normal(0, 1.5, size).cumsum())


QUATRO = (
    MovingAverageCrossover,
    RsiReversion,
    MacdTrend,
    BollingerReversion,
)


# ---------------------------------------------------------------------------
# Paridade: a decisao e a mesma do backtest
# ---------------------------------------------------------------------------
class TestParidadeComOBacktest:
    """`evaluate` (o caminho do backtest) e `diagnose(...).signal` decidem igual.

    Se divergissem, o Radar mostraria um motor diferente do que o backtest
    validou. Varre series inteiras, prefixo a prefixo, nas quatro estrategias.
    """

    @pytest.mark.parametrize("classe", QUATRO, ids=lambda c: c.name)
    @pytest.mark.parametrize("seed", [20261206, 7, 42])
    def test_mesmo_sinal_em_todo_candle(self, classe, seed):
        estrategia = classe()
        closes = _walk(260, seed)
        sinais = 0
        for fim in range(estrategia.min_candles - 3, len(closes) + 1):
            market = _frame(closes[:fim])
            pelo_backtest = estrategia.evaluate(market)
            diagnostico = estrategia.diagnose(market)
            pelo_radar = diagnostico.signal
            assert (pelo_backtest is None) == (pelo_radar is None), fim
            if pelo_backtest is None:
                assert diagnostico.resultado is not Resultado.SINAL
                continue
            sinais += 1
            assert diagnostico.resultado is Resultado.SINAL
            for campo in ("direction", "confidence", "reason", "reference_price", "strategy"):
                assert getattr(pelo_backtest, campo) == getattr(pelo_radar, campo), campo
            assert pelo_backtest.indicators.values == pelo_radar.indicators.values
        assert sinais, "a serie nao exercitou nenhum sinal"

    def test_o_backtest_nao_mede_distancia(self):
        """`evaluate` passa por `medir_distancia=False`: nada a mais roda no backtest."""
        estrategia = MovingAverageCrossover()
        market = _frame([100 - 0.5 * i for i in range(40)])
        with patch.object(MovingAverageCrossover, "_distancia") as medir:
            assert estrategia.evaluate(market) is None
        medir.assert_not_called()
        assert estrategia.diagnose(market).distancia is not None

    def test_falha_na_medicao_nao_derruba_a_avaliacao(self):
        estrategia = MovingAverageCrossover()
        market = _frame([100 - 0.5 * i for i in range(40)])
        with (
            patch.object(MovingAverageCrossover, "_distancia", side_effect=ZeroDivisionError),
            capture_logs() as registros,
        ):
            diagnostico = estrategia.diagnose(market)
        assert diagnostico.resultado is Resultado.SEM_GATILHO
        assert diagnostico.distancia is None
        assert any(r["event"] == "estrategia.distancia_falhou" for r in registros)


# ---------------------------------------------------------------------------
# Cada resultado, provocado
# ---------------------------------------------------------------------------
class TestCadaResultado:
    def test_aquecendo(self):
        diagnostico = MovingAverageCrossover().diagnose(_frame([100.0] * 10))
        assert diagnostico.resultado is Resultado.AQUECENDO
        assert diagnostico.signal is None
        assert diagnostico.detalhe == "10 de 26 candles para aquecer"

    def test_sinal_de_compra(self):
        closes = [120.0 - i * 0.5 for i in range(45)] + [97.5 + i * 2.0 for i in range(15)]
        estrategia = MovingAverageCrossover(fast=3, slow=10)
        for fim in range(estrategia.min_candles, len(closes) + 1):
            diagnostico = estrategia.diagnose(_frame(closes[:fim]))
            if diagnostico.resultado is Resultado.SINAL:
                break
        assert diagnostico.signal.direction is SignalDirection.LONG
        assert diagnostico.gatilho is LadoDoGatilho.COMPRA
        assert diagnostico.indicadores == diagnostico.signal.indicators.values

    def test_janela_estreita(self):
        """O gatilho dispara e o piso de largura recusa: vira registro, nao silencio."""
        closes = [120.0 - i * 0.5 for i in range(45)] + [97.5 + i * 2.0 for i in range(15)]
        estrategia = MovingAverageCrossover(fast=3, slow=10, min_window_width=1.0)
        resultados = []
        for fim in range(estrategia.min_candles, len(closes) + 1):
            market = _frame(closes[:fim])
            diagnostico = estrategia.diagnose(market)
            resultados.append(diagnostico.resultado)
            if diagnostico.resultado is Resultado.JANELA_ESTREITA:
                assert estrategia.evaluate(market) is None
                assert diagnostico.signal is None
                assert diagnostico.indicadores["piso"] == 1.0
                assert 0 < diagnostico.indicadores["largura"] < 1.0
                assert "recusado" in diagnostico.detalhe
        assert Resultado.JANELA_ESTREITA in resultados
        assert Resultado.SINAL not in resultados

    def test_perto_e_sem_gatilho_seguem_a_regra_do_candle_tipico(self):
        """Perto se e so se o gatilho e de COMPRA e a distancia cabe num candle tipico."""
        vistos: set[Resultado] = set()
        for classe in QUATRO:
            estrategia = classe()
            closes = _walk(320, 99)
            for fim in range(estrategia.min_candles, len(closes) + 1):
                d = estrategia.diagnose(_frame(closes[:fim]))
                if d.resultado not in (Resultado.PERTO, Resultado.SEM_GATILHO):
                    continue
                vistos.add(d.resultado)
                if d.gatilho is not LadoDoGatilho.COMPRA or d.distancia is None:
                    assert d.resultado is Resultado.SEM_GATILHO
                    continue
                cabe = max(0.0, d.distancia) <= d.limiar
                assert (d.resultado is Resultado.PERTO) == cabe, (classe.name, fim)
                assert d.proximidade == pytest.approx(max(0.0, d.distancia) / d.limiar)
        assert vistos == {Resultado.PERTO, Resultado.SEM_GATILHO}

    def test_plugin_que_so_implementa_evaluate(self):
        class SempreCompra(Strategy):
            name = "sempre_compra"
            min_candles = 5

            def evaluate(self, market):
                return self._signal(market, SignalDirection.LONG, 0.9, "sempre", {})

        assert SempreCompra().diagnose(_frame([1.0] * 3)).resultado is Resultado.AQUECENDO
        diagnostico = SempreCompra().diagnose(_frame([1.0] * 6))
        assert diagnostico.resultado is Resultado.SINAL
        assert diagnostico.signal.reason == "sempre"

    def test_classe_sem_evaluate_nem_diagnose_e_recusada(self):
        with pytest.raises(TypeError, match="evaluate ou diagnose"):

            class Vazia(Strategy):
                name = "vazia"


# ---------------------------------------------------------------------------
# A distancia de cada estrategia
# ---------------------------------------------------------------------------
def _cruza_no_preco(estrategia: Strategy, closes: list[float], preco: float) -> bool:
    sinal = estrategia.evaluate(_frame([*closes, preco]))
    return sinal is not None and sinal.direction is SignalDirection.LONG


class TestDistanciaDosCruzamentos:
    """O fechamento-alvo em forma fechada e exato: um tico acima compra, abaixo nao."""

    @pytest.mark.parametrize("use_ema", [True, False], ids=["ema", "sma"])
    def test_ma_crossover(self, use_ema):
        estrategia = MovingAverageCrossover(use_ema=use_ema)
        closes = [100 - 0.5 * i for i in range(40)]
        d = estrategia.diagnose(_frame(closes))
        assert d.gatilho is LadoDoGatilho.COMPRA
        assert d.unidade == UNIDADE_PRECO
        alvo = d.indicadores["preco_gatilho"]
        assert d.distancia == pytest.approx(100 * (alvo / closes[-1] - 1))
        assert _cruza_no_preco(estrategia, closes, alvo * (1 + 1e-6))
        assert not _cruza_no_preco(estrategia, closes, alvo * (1 - 1e-6))

    def test_ma_crossover_ja_cruzada_mede_a_venda_e_nunca_e_perto(self):
        estrategia = MovingAverageCrossover()
        closes = [100 + 0.5 * i for i in range(40)]
        d = estrategia.diagnose(_frame(closes))
        assert d.resultado is Resultado.SEM_GATILHO
        assert d.gatilho is LadoDoGatilho.VENDA
        assert d.proximidade is None
        alvo = d.indicadores["preco_gatilho"]
        venda = estrategia.evaluate(_frame([*closes, alvo * (1 - 1e-6)]))
        assert venda is not None and venda.direction is SignalDirection.FLAT
        assert estrategia.evaluate(_frame([*closes, alvo * (1 + 1e-6)])) is None

    def test_macd_com_o_cruzamento_decidindo(self):
        """Alta longa e um recuo: o MACD caiu abaixo do sinal com o preco acima da EMA100."""
        estrategia = MacdTrend()
        closes = [50 + 0.5 * i for i in range(200)] + [149.5 - 1.0 * i for i in range(1, 6)]
        d = estrategia.diagnose(_frame(closes))
        assert d.gatilho is LadoDoGatilho.COMPRA
        alvo = d.indicadores["preco_gatilho"]
        assert alvo > d.indicadores["ema_trend"]
        assert "cruza o MACD" in d.detalhe
        assert _cruza_no_preco(estrategia, closes, alvo * (1 + 1e-6))
        assert not _cruza_no_preco(estrategia, closes, alvo * (1 - 1e-6))

    def test_macd_com_o_filtro_de_tendencia_decidindo(self):
        """Queda longa: o cruzamento sai barato, mas a compra exige o preco acima da EMA100."""
        estrategia = MacdTrend()
        closes = [200 - 0.5 * i for i in range(195)] + [102.5 - 1.5 * i for i in range(1, 6)]
        d = estrategia.diagnose(_frame(closes))
        assert d.gatilho is LadoDoGatilho.COMPRA
        alvo = d.indicadores["preco_gatilho"]
        assert "filtro de tendencia" in d.detalhe
        assert _cruza_no_preco(estrategia, closes, alvo * (1 + 1e-6))
        # Um tico abaixo da EMA100: o MACD cruza, e o filtro barra.
        barrado = estrategia.diagnose(_frame([*closes, alvo * (1 - 1e-6)]))
        assert barrado.signal is None
        assert barrado.indicadores["barrado_pela_tendencia"] == 1.0

    def test_rsi(self):
        estrategia = RsiReversion()
        closes = _walk(120, 3) + [60.0 - i for i in range(12)]
        market = _frame(closes)
        d = estrategia.diagnose(market)
        rsi = rsi_detail(market.frame["close"], 14).value
        assert d.unidade == UNIDADE_RSI
        assert d.gatilho is LadoDoGatilho.COMPRA
        assert d.distancia == pytest.approx(abs(rsi.iloc[-1] - 30.0))
        assert d.limiar == pytest.approx(rsi.diff().abs().iloc[-14:].mean())
        assert rsi.iloc[-1] <= 30 and "na sobrevenda" in d.detalhe

    def test_bollinger(self):
        estrategia = BollingerReversion()
        closes = _walk(120, 5)
        market = _frame(closes)
        d = estrategia.diagnose(market)
        pb = bollinger_bands(market.frame["close"], 20, 2.0).percent_b
        assert d.unidade == UNIDADE_PERCENT_B
        assert d.distancia == pytest.approx(abs(pb.iloc[-1]))
        assert d.limiar == pytest.approx(pb.diff().abs().iloc[-20:].mean())


# ---------------------------------------------------------------------------
# O agente grava
# ---------------------------------------------------------------------------
async def _linhas(settings) -> list[orm.StrategyEvaluation]:
    async with session_scope(settings) as session:
        return list(
            (
                await session.execute(
                    select(orm.StrategyEvaluation).order_by(
                        orm.StrategyEvaluation.candle_time, orm.StrategyEvaluation.strategy
                    )
                )
            )
            .scalars()
            .all()
        )


def _agente(settings, estrategias):
    publicados: list = []
    agente = StrategyAgent(InMemoryEventBus(), estrategias, settings)

    async def publicar(topico, carga):
        publicados.append((topico, carga))

    agente.bus.publish = publicar  # type: ignore[method-assign]
    return agente, publicados


class TestAgenteGrava:
    async def test_uma_linha_por_estrategia_e_candle_com_o_sinal_ligado(self, settings):
        agente, publicados = _agente(
            settings, [MovingAverageCrossover(fast=3, slow=10), MacdTrend()]
        )
        closes = [*(120.0 - i * 0.5 for i in range(45)), *(97.5 + i * 2.0 for i in range(15))]
        candles = make_candles(closes)
        for candle in candles:
            async with session_scope(settings) as session:
                await CandleRepository(session).upsert_many([candle])
            await agente._on_candle(candle)

        linhas = await _linhas(settings)
        assert len(linhas) == 2 * len(candles)
        macd = [linha for linha in linhas if linha.strategy == "macd_trend"]
        assert {linha.result for linha in macd} == {"aquecendo"}
        assert macd[-1].detail == "60 de 105 candles para aquecer"

        sinais = [carga for topico, carga in publicados if topico == Topics.SIGNALS]
        assert sinais
        com_sinal = [linha for linha in linhas if linha.result == "sinal"]
        assert [linha.signal_id for linha in com_sinal] == [s.id for s in sinais]
        async with session_scope(settings) as session:
            gravados = {s.id for s in await SignalRepository(session).list()}
        assert {linha.signal_id for linha in com_sinal} <= gravados
        ma = [linha for linha in linhas if linha.strategy == "ma_crossover"]
        assert {"aquecendo", "sinal"} <= {linha.result for linha in ma}
        assert all(linha.candle_time.replace(tzinfo=UTC) == c.open_time
                   for linha, c in zip(ma, candles, strict=True))

    async def test_candle_republicado_sobrescreve(self, settings):
        agente, _ = _agente(settings, [MovingAverageCrossover()])
        candles = make_candles(_walk(40, 1))
        async with session_scope(settings) as session:
            await CandleRepository(session).upsert_many(candles)
        await agente._on_candle(candles[-1])
        await agente._on_candle(candles[-1])
        assert len(await _linhas(settings)) == 1

    async def test_janela_recusada(self, settings):
        agente, _ = _agente(settings, [MovingAverageCrossover(), MacdTrend()])
        candles = make_candles(_walk(60, 2))
        duplicados = [*candles[:40], candles[39], *candles[40:]]

        async def recent(*_a, **_k):
            return duplicados

        with patch.object(strategy_agent_module.CandleRepository, "recent", recent):
            await agente._on_candle(candles[-1])
        resultado = {linha.strategy: linha for linha in await _linhas(settings)}
        assert resultado["ma_crossover"].result == "janela_recusada"
        assert "open_time repetido" in resultado["ma_crossover"].detail
        # A que nem tinha aquecimento continua "aquecendo": nao chegou a olhar a janela.
        assert resultado["macd_trend"].result == "aquecendo"

    async def test_erro_de_uma_estrategia_vira_registro_e_as_outras_seguem(self, settings):
        class Quebra(Strategy):
            name = "quebra"
            min_candles = 5

            def evaluate(self, market):
                raise RuntimeError("defeito de proposito")

        agente, _ = _agente(settings, [Quebra(), MovingAverageCrossover()])
        candles = make_candles(_walk(40, 3))
        async with session_scope(settings) as session:
            await CandleRepository(session).upsert_many(candles)
        await agente._on_candle(candles[-1])
        resultado = {linha.strategy: linha for linha in await _linhas(settings)}
        assert resultado["quebra"].result == "erro"
        assert "defeito de proposito" in resultado["quebra"].detail
        assert resultado["ma_crossover"].result in {"sem_gatilho", "perto", "sinal"}

    async def test_falha_ao_gravar_o_registro_nao_segura_o_sinal(self, settings):
        agente, publicados = _agente(settings, [MovingAverageCrossover(fast=3, slow=10)])
        closes = [*(120.0 - i * 0.5 for i in range(45)), *(97.5 + i * 2.0 for i in range(3))]
        candles = make_candles(closes)
        async with session_scope(settings) as session:
            await CandleRepository(session).upsert_many(candles)
        with (
            patch.object(
                StrategyEvaluationRepository, "save_many", side_effect=RuntimeError("banco fora")
            ),
            capture_logs() as registros,
        ):
            for candle in candles[-3:]:
                await agente._on_candle(candle)
        assert any(topico == Topics.SIGNALS for topico, _ in publicados)
        assert any(r["event"] == "strategy.registro_falhou" for r in registros)

    async def test_poda_pela_retencao_uma_vez_por_dia(self, settings):
        settings.trading.radar_retention_days = 30
        agente, _ = _agente(settings, [MovingAverageCrossover()])
        velho = datetime.now(UTC) - timedelta(days=31)
        async with session_scope(settings) as session:
            await StrategyEvaluationRepository(session).save_many(
                [_linha("BTC/USDT", "ma_crossover", velho, "sem_gatilho")]
            )
        candles = make_candles(_walk(40, 4), start=datetime.now(UTC) - timedelta(hours=10))
        async with session_scope(settings) as session:
            await CandleRepository(session).upsert_many(candles)
        await agente._on_candle(candles[-2])
        linhas = await _linhas(settings)
        assert all(linha.candle_time.replace(tzinfo=UTC) > velho for linha in linhas)

        # Outra linha velha no mesmo dia: so sai na proxima poda, no dia seguinte.
        async with session_scope(settings) as session:
            await StrategyEvaluationRepository(session).save_many(
                [_linha("BTC/USDT", "ma_crossover", velho, "sem_gatilho")]
            )
        await agente._on_candle(candles[-1])
        assert len(await _linhas(settings)) == 3
        agente._ultima_poda -= timedelta(days=1, seconds=1)
        await agente._on_candle(candles[-1])
        assert len(await _linhas(settings)) == 2


# ---------------------------------------------------------------------------
# Rotas
# ---------------------------------------------------------------------------
AGORA = datetime.now(UTC)


def _linha(
    symbol: str,
    strategy: str,
    candle_time: datetime,
    result: str,
    *,
    timeframe: str = "15m",
    evaluated_at: datetime | None = None,
    proximity: float | None = None,
    signal_id: str | None = None,
) -> dict:
    return {
        "exchange": "binance",
        "symbol": symbol,
        "timeframe": timeframe,
        "strategy": strategy,
        "candle_time": candle_time,
        "evaluated_at": evaluated_at or candle_time + timedelta(minutes=15),
        "result": result,
        "trigger_side": "compra" if proximity is not None else None,
        "distance": None if proximity is None else proximity * 0.8,
        "threshold": None if proximity is None else 0.8,
        "distance_unit": None if proximity is None else UNIDADE_PRECO,
        "proximity": proximity,
        "indicators": {"close": 100.0},
        "detail": f"{result} em {symbol}",
        "signal_id": signal_id,
    }


@pytest.fixture
async def client(settings):
    app = create_app()
    app.state.settings = settings
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@pytest.fixture
async def povoado(settings):
    """Duas horas de avaliacoes em dois pares, um sinal aprovado e executado, um rejeitado."""
    base = AGORA.replace(second=0, microsecond=0) - timedelta(hours=2)
    sinal = Signal(
        created_at=base + timedelta(minutes=46),
        exchange=ExchangeName.BINANCE,
        symbol="BTC/USDT",
        timeframe="15m",
        strategy="ma_crossover",
        direction=SignalDirection.LONG,
        confidence=0.7,
        reason="MA9 cruzou acima da MA21",
        reference_price=Decimal("50000"),
    )
    rejeitado = Signal(
        created_at=base + timedelta(minutes=61),
        exchange=ExchangeName.BINANCE,
        symbol="ETH/USDT",
        timeframe="15m",
        strategy="rsi_reversion",
        direction=SignalDirection.LONG,
        confidence=0.6,
        reason="RSI saiu da sobrevenda",
        reference_price=Decimal("3000"),
    )
    linhas = [
        _linha("BTC/USDT", "ma_crossover", base, "aquecendo"),
        _linha("BTC/USDT", "ma_crossover", base + timedelta(minutes=15), "sem_gatilho",
               proximity=3.0),
        _linha("BTC/USDT", "ma_crossover", base + timedelta(minutes=30), "sinal",
               signal_id=sinal.id),
        _linha("BTC/USDT", "ma_crossover", base + timedelta(minutes=45), "perto", proximity=0.7),
        _linha("ETH/USDT", "rsi_reversion", base + timedelta(minutes=30), "janela_estreita"),
        _linha("ETH/USDT", "rsi_reversion", base + timedelta(minutes=45), "sinal",
               signal_id=rejeitado.id),
        _linha("ETH/USDT", "rsi_reversion", base + timedelta(minutes=60), "perto",
               proximity=0.2),
        _linha("ETH/USDT", "ma_crossover", base + timedelta(minutes=60), "erro"),
        # Outro timeframe: fora da matriz de 15m.
        _linha("BTC/USDT", "ma_crossover", base, "perto", timeframe="1d", proximity=0.01),
        # Fora do periodo de 24 h.
        _linha("BTC/USDT", "ma_crossover", AGORA - timedelta(days=3), "sem_gatilho"),
    ]
    aprovado = RiskAssessment(
        created_at=base + timedelta(minutes=47),
        signal_id=sinal.id,
        decision=RiskDecision.APPROVED,
        approved_quantity=Decimal("0.0002"),
        approved_notional=Decimal("10"),
        snapshot={"symbol": "BTC/USDT"},
    )
    recusa = RiskAssessment(
        created_at=base + timedelta(minutes=62),
        signal_id=rejeitado.id,
        decision=RiskDecision.REJECTED,
        reasons=["ETH/USDT fora da whitelist"],
        snapshot={"symbol": "ETH/USDT"},
    )
    pedido = OrderRequest(
        created_at=base + timedelta(minutes=48),
        client_order_id="radar-1",
        signal_id=sinal.id,
        risk_event_id=aprovado.id,
        exchange=ExchangeName.BINANCE,
        symbol="BTC/USDT",
        side=Side.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("0.0002"),
        notional=Decimal("10"),
        strategy="ma_crossover",
    )
    async with session_scope(settings) as session:
        await StrategyEvaluationRepository(session).save_many(linhas)
        await SignalRepository(session).save(sinal)
        await SignalRepository(session).save(rejeitado)
        await RiskEventRepository(session).save_assessment(aprovado)
        await RiskEventRepository(session).save_assessment(recusa)
        ordens = OrderRepository(session)
        await ordens.create_pending(pedido, "dry_run")
        await ordens.apply_result(
            OrderResult(
                order_request_id=pedido.id,
                client_order_id=pedido.client_order_id,
                exchange_order_id="x-1",
                status=OrderStatus.FILLED,
                filled_quantity=Decimal("0.0002"),
                average_price=Decimal("50000"),
            )
        )
        await CandleRepository(session).upsert_many(
            make_candles([50000.0, 50100.0, 50200.0], start=base)
        )
    return {"base": base, "sinal": sinal, "rejeitado": rejeitado}


class TestRotaPulso:
    async def test_contagens_ultimos_e_mais_perto(self, client, povoado):
        resposta = await client.get("/api/radar/pulso")
        assert resposta.status_code == 200, resposta.text
        pulso = resposta.json()
        assert pulso["timeframe"] == "15m"
        assert pulso["estrategias"] == ["ma_crossover"]
        c = pulso["contagens"]
        # 9 linhas nas ultimas 24 h (a de 3 dias atras fica fora; a de 1d entra).
        assert c["avaliacoes"] == 9
        assert c["por_resultado"] == {
            "aquecendo": 1, "sem_gatilho": 1, "perto": 3, "janela_estreita": 1,
            "sinal": 2, "janela_recusada": 0, "erro": 1,
        }
        assert c["gatilhos_tocados"] == 3
        assert c["recusas"] == {
            "janela_estreita": 1, "janela_recusada": 0, "aquecendo": 1, "erro": 1, "risco": 1,
        }
        assert c["sinais"] == 2 and c["sinais_por_direcao"] == {"long": 2}
        assert c["risco"]["aprovados"] == 1 and c["risco"]["rejeitados"] == 1
        assert c["risco"]["motivos"][0]["total"] == 1
        assert c["ordens_executadas"] == 1 and c["ordens_por_lado"] == {"buy": 1}

        assert pulso["ultimo_candle"]["symbol"] == "BTC/USDT"
        assert pulso["ultima_avaliacao"]["result"] in {"perto", "erro"}
        assert pulso["ultimo_sinal"]["id"] == povoado["rejeitado"].id
        # Da matriz de 15m: a de 1d (0,01) e de outro timeframe.
        perto = pulso["mais_perto"]
        assert (perto["symbol"], perto["strategy"], perto["proximity"]) == (
            "ETH/USDT", "rsi_reversion", 0.2,
        )

    async def test_banco_vazio(self, client):
        pulso = (await client.get("/api/radar/pulso")).json()
        assert pulso["ultimo_candle"] is None
        assert pulso["ultima_avaliacao"] is None
        assert pulso["mais_perto"] is None
        assert pulso["contagens"]["avaliacoes"] == 0
        assert set(pulso["contagens"]["por_resultado"]) == {str(r) for r in Resultado}

    async def test_periodo_invertido_e_422(self, client):
        resposta = await client.get(
            "/api/radar/pulso",
            params={"start": AGORA.isoformat(), "end": (AGORA - timedelta(days=1)).isoformat()},
        )
        assert resposta.status_code == 422


class TestRotaFunil:
    async def test_etapas_encaixadas(self, client, povoado):
        funil = (await client.get("/api/radar/funil", params={"days": 1})).json()
        etapas = {e["etapa"]: e["total"] for e in funil["etapas"]}
        assert list(etapas) == [
            "avaliacoes", "avaliadas", "perto_ou_gatilho", "gatilhos_tocados",
            "sinais", "aprovados_risco", "ordens_executadas",
        ]
        assert etapas == {
            "avaliacoes": 9, "avaliadas": 7, "perto_ou_gatilho": 6, "gatilhos_tocados": 3,
            "sinais": 2, "aprovados_risco": 1, "ordens_executadas": 1,
        }
        totais = list(etapas.values())
        assert totais == sorted(totais, reverse=True)
        grupos = {(g["symbol"], g["strategy"], g["result"]): g["total"]
                  for g in funil["por_par_estrategia"]}
        assert grupos[("BTC/USDT", "ma_crossover", "perto")] == 2

    async def test_filtro_por_par_vale_para_todas_as_fontes(self, client, povoado):
        funil = (
            await client.get("/api/radar/funil", params={"days": 1, "symbol": "ETH/USDT"})
        ).json()
        etapas = {e["etapa"]: e["total"] for e in funil["etapas"]}
        assert etapas == {
            "avaliacoes": 4, "avaliadas": 3, "perto_ou_gatilho": 3, "gatilhos_tocados": 2,
            "sinais": 1, "aprovados_risco": 0, "ordens_executadas": 0,
        }
        assert funil["contagens"]["risco"]["rejeitados"] == 1


class TestRotaMatriz:
    async def test_ultima_avaliacao_de_cada_par_e_estrategia(self, client, povoado):
        matriz = (await client.get("/api/radar/matriz")).json()
        assert matriz["timeframe"] == "15m"
        celulas = {(c["symbol"], c["strategy"]): c for c in matriz["celulas"]}
        assert set(celulas) == {
            ("BTC/USDT", "ma_crossover"), ("ETH/USDT", "rsi_reversion"),
            ("ETH/USDT", "ma_crossover"),
        }
        assert celulas[("BTC/USDT", "ma_crossover")]["result"] == "perto"
        assert celulas[("ETH/USDT", "rsi_reversion")]["proximity"] == 0.2

    async def test_outro_timeframe(self, client, povoado):
        matriz = (await client.get("/api/radar/matriz", params={"timeframe": "1d"})).json()
        assert [c["result"] for c in matriz["celulas"]] == ["perto"]


class TestRotaAvaliacoes:
    async def test_cronologicas_com_candles(self, client, povoado):
        corpo = (
            await client.get("/api/radar/avaliacoes", params={"symbol": "BTC/USDT", "days": 1})
        ).json()
        tempos = [a["candle_time"] for a in corpo["avaliacoes"]]
        assert tempos == sorted(tempos) and len(tempos) == 4
        assert corpo["truncado"] is False
        assert [Decimal(c["close"]) for c in corpo["candles"]] == [
            Decimal("50000"), Decimal("50100"), Decimal("50200"),
        ]
        assert corpo["avaliacoes"][2]["signal_id"] == povoado["sinal"].id

    async def test_limite_traz_as_mais_novas(self, client, povoado):
        corpo = (
            await client.get(
                "/api/radar/avaliacoes", params={"symbol": "BTC/USDT", "days": 1, "limite": 2}
            )
        ).json()
        assert corpo["truncado"] is True
        assert [a["result"] for a in corpo["avaliacoes"]] == ["sinal", "perto"]

    async def test_par_obrigatorio(self, client):
        assert (await client.get("/api/radar/avaliacoes")).status_code == 422


# ---------------------------------------------------------------------------
# Configuracao: a retencao mora no banco
# ---------------------------------------------------------------------------
class TestRetencaoNaConfiguracao:
    def test_padrao_e_limites(self):
        from pydantic import ValidationError

        from crypto_traders.config import TradingSettings

        assert TradingSettings().radar_retention_days == 366
        with pytest.raises(ValidationError):
            TradingSettings(radar_retention_days=0)

    def test_volume_documentado_bate_com_a_conta(self):
        """16 pares x 4 estrategias: as contas da descricao do campo."""
        por_ano = {tf: 16 * 4 * (365 * 24 * 60 // m) for tf, m in {"1d": 1440, "15m": 15}.items()}
        assert round(por_ano["1d"], -3) == 23_000
        assert round(por_ano["15m"] / 1e6, 1) == 2.2


async def test_repositorio_conta_linhas(settings):
    async with session_scope(settings) as session:
        await StrategyEvaluationRepository(session).save_many(
            [_linha("BTC/USDT", "ma_crossover", AGORA, "sem_gatilho")]
        )
    async with session_scope(settings) as session:
        total = (
            await session.execute(select(func.count()).select_from(orm.StrategyEvaluation))
        ).scalar_one()
        assert total == 1
        assert (await RadarRepository(session).last_evaluation()).result == "sem_gatilho"


# ---------------------------------------------------------------------------
# Postgres de verdade: migracao 3 e o usuario da aplicacao
# ---------------------------------------------------------------------------
from test_migracoes import POSTGRES_TEST_URL, _banco_v1, _migrar, pg  # noqa: E402, F401

from crypto_traders.config import Settings  # noqa: E402
from crypto_traders.db.migracoes import VERSAO_ATUAL  # noqa: E402
from crypto_traders.db.session import dispose_engine, init_db  # noqa: E402


@pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL nao definida")
class TestRadarNoPostgres:
    async def test_banco_antigo_ganha_a_tabela_e_a_aplicacao_grava_le_e_poda(
        self, pg  # noqa: F811 (a fixture vem de test_migracoes)
    ):
        url, url_app, usuario = pg["dono"], pg["app"], pg["usuario_app"]
        await _banco_v1(url)
        assert await _migrar(url, usuario) == 0
        assert VERSAO_ATUAL >= 3  # a tabela do Radar entrou na migracao 3

        # O usuario da aplicacao (nao e dono) grava, sobrescreve, le e poda.
        cfg = Settings(database_url=url_app)
        await init_db(cfg, migrar=False)
        velho = AGORA - timedelta(days=400)
        async with session_scope(cfg) as session:
            repo = StrategyEvaluationRepository(session)
            await repo.save_many(
                [
                    _linha("BTC/USDC", "ma_crossover", AGORA, "sem_gatilho", timeframe="1d"),
                    _linha("BTC/USDC", "rsi_reversion", AGORA, "perto", timeframe="1d",
                           proximity=0.5),
                    _linha("ETH/USDC", "ma_crossover", velho, "aquecendo", timeframe="1d"),
                ]
            )
        async with session_scope(cfg) as session:
            await StrategyEvaluationRepository(session).save_many(
                [_linha("BTC/USDC", "ma_crossover", AGORA, "sinal", timeframe="1d",
                        signal_id="s1")]
            )
        async with session_scope(cfg) as session:
            radar = RadarRepository(session)
            matriz = {(c.symbol, c.strategy): c for c in await radar.latest_per_pair("1d")}
            assert matriz[("BTC/USDC", "ma_crossover")].result == "sinal"
            assert matriz[("BTC/USDC", "ma_crossover")].signal_id == "s1"
            assert matriz[("BTC/USDC", "rsi_reversion")].proximity == 0.5
            grupos = await radar.results_by_group(AGORA - timedelta(days=1), AGORA + timedelta(
                hours=1))
            assert sorted(grupos) == [
                ("BTC/USDC", "ma_crossover", "sinal", 1),
                ("BTC/USDC", "rsi_reversion", "perto", 1),
            ]
            linhas, cortou = await radar.for_symbol(
                "BTC/USDC", "1d", AGORA - timedelta(days=1), AGORA + timedelta(days=1)
            )
            assert [x.strategy for x in linhas] == ["ma_crossover", "rsi_reversion"]
            assert cortou is False
        async with session_scope(cfg) as session:
            podadas = await StrategyEvaluationRepository(session).prune(
                AGORA - timedelta(days=366)
            )
        assert podadas == 1
        await dispose_engine()


# ---------------------------------------------------------------------------
# CRYP-103: "E se tivesse comprado?" e o historico de silencios
# ---------------------------------------------------------------------------
from crypto_traders.backtest.protecao import FOLGAS_PADRAO  # noqa: E402
from crypto_traders.domain.enums import RiskEventType  # noqa: E402
from crypto_traders.radar import (  # noqa: E402
    Premissas,
    folga_de_chegada,
    resumir,
    silencios_de_dado,
    silencios_de_motor,
    simular_entrada,
)

QUINZE = timedelta(minutes=15)
PREMISSAS = Premissas(
    taxa=Decimal("0.001"),
    deslizamento=Decimal("0.0005"),
    stop=Decimal("0.03"),
    alvo=Decimal("0.06"),
    horizonte=5,
)


def _custo(fechamento: str) -> Decimal:
    return Decimal(fechamento) * Decimal("1.0005") * Decimal("1.001")


def _liquido_pct(bruto: Decimal, custo: Decimal) -> float:
    return float((bruto * Decimal("0.9995") * Decimal("0.999") / custo - 1) * 100)


def _iso(instante: datetime) -> str:
    return instante.isoformat().replace("+00:00", "Z")


class TestSimularEntrada:
    def test_alvo_preenche_no_nivel_sobre_o_custo_com_taxa(self):
        seguintes = make_candles([101.0, 103.0, 107.0, 90.0], start=AGORA)
        d = simular_entrada(Decimal("100"), seguintes, PREMISSAS)
        alvo = _custo("100") * Decimal("1.06")
        assert (d.saida, d.candles, d.preco_entrada) == ("alvo", 3, Decimal("100.05"))
        assert d.candle_saida == seguintes[2].open_time
        assert d.resultado_pct == pytest.approx(_liquido_pct(alvo, _custo("100")))
        assert 5.7 < d.resultado_pct < 5.9  # 6% de alvo menos ~0,3% de custos

    def test_stop_com_gap_preenche_na_abertura(self):
        seguintes = make_candles([10.0, 9.5], start=AGORA)
        d = simular_entrada(Decimal("10"), seguintes, PREMISSAS)
        assert (d.saida, d.candles) == ("stop", 2)
        # Abriu abaixo do stop: vende na abertura (9,5), nao no nivel.
        assert d.preco_saida == Decimal("9.5") * Decimal("0.9995")
        assert d.resultado_pct == pytest.approx(_liquido_pct(Decimal("9.5"), _custo("10")))

    def test_teto_vende_no_fechamento_do_ultimo(self):
        seguintes = make_candles([100.0] * 8, start=AGORA)
        d = simular_entrada(Decimal("100"), seguintes, PREMISSAS)
        assert (d.saida, d.candles) == ("teto", 5)
        # Preco parado: so as taxas e o deslizamento, nas duas pontas.
        assert d.resultado_pct == pytest.approx(_liquido_pct(Decimal("100"), _custo("100")))
        assert -0.31 < d.resultado_pct < -0.29

    def test_em_aberto_e_sem_candles(self):
        aberto = simular_entrada(Decimal("100"), make_candles([102.0], start=AGORA), PREMISSAS)
        assert (aberto.saida, aberto.candles) == ("em_aberto", 1)
        assert aberto.resultado_pct > 0
        vazio = simular_entrada(Decimal("100"), [], PREMISSAS)
        assert (vazio.saida, vazio.resultado_pct, vazio.preco_saida) == ("sem_candles", None, None)

    def test_mesma_regra_do_backtest(self):
        """O pavio que nao passa da folga nao vende: a regra e `saida_de_protecao`."""
        assert PREMISSAS.folgas is FOLGAS_PADRAO
        stop = _custo("100") * Decimal("0.97")
        candle = make_candles([100.0], start=AGORA)[0]
        raso = candle.model_copy(update={"low": stop * (1 - FOLGAS_PADRAO.pavio_stop / 2)})
        assert simular_entrada(Decimal("100"), [raso], PREMISSAS).saida == "em_aberto"
        fundo = candle.model_copy(update={"low": stop * (1 - FOLGAS_PADRAO.pavio_stop * 2)})
        assert simular_entrada(Decimal("100"), [fundo], PREMISSAS).saida == "stop"

    def test_resumo_separa_encerradas_de_em_aberto(self):
        desfechos = [
            simular_entrada(
                Decimal("100"), make_candles([101.0, 103.0, 107.0], start=AGORA), PREMISSAS
            ),
            simular_entrada(Decimal("10"), make_candles([10.0, 9.5], start=AGORA), PREMISSAS),
            simular_entrada(Decimal("100"), make_candles([102.0], start=AGORA), PREMISSAS),
            simular_entrada(Decimal("100"), [], PREMISSAS),
        ]
        r = resumir(desfechos)
        assert (r.total, r.encerradas, r.em_aberto, r.sem_candles) == (4, 2, 1, 1)
        assert (r.positivas, r.negativas) == (1, 1)
        assert r.por_saida == {"stop": 1, "alvo": 1, "teto": 0}
        assert r.media_pct == pytest.approx(
            (desfechos[0].resultado_pct + desfechos[1].resultado_pct) / 2
        )
        assert r.melhor_pct == desfechos[0].resultado_pct
        assert r.media_em_aberto_pct == desfechos[2].resultado_pct


class TestSilencios:
    T0 = datetime(2026, 12, 1, tzinfo=UTC)

    def _t(self, *indices: int) -> list[datetime]:
        return [self.T0 + QUINZE * i for i in indices]

    def test_buraco_entre_candles_e_rabo_ate_agora(self):
        tempos = self._t(0, 1, 2, 5, 6)
        fim = self.T0 + QUINZE * 10
        s = silencios_de_dado(tempos, QUINZE, self.T0, fim)
        assert [(x.inicio, x.fim, x.candles, x.em_curso) for x in s] == [
            (self.T0 + QUINZE * 3, self.T0 + QUINZE * 5, 2, False),
            # Esperados 7 e 8 (fecharam ate 2h15 + folga); o 9 ainda esta na folga.
            (self.T0 + QUINZE * 7, fim, 2, True),
        ]

    def test_candle_dentro_da_folga_nao_e_silencio(self):
        tempos = self._t(0, 1)
        # O candle 2 fechou em T0 + 45 min; a folga de 15 min ainda nao passou.
        fim = self.T0 + QUINZE * 3 + folga_de_chegada(QUINZE) - timedelta(seconds=1)
        assert silencios_de_dado(tempos, QUINZE, self.T0, fim) == []
        assert folga_de_chegada(timedelta(days=1)) == timedelta(minutes=15)
        assert folga_de_chegada(timedelta(minutes=1)) == timedelta(minutes=1)

    def test_motor_so_conta_depois_do_registro_e_quebra_no_buraco(self):
        tempos = self._t(0, 1, 2, 3, 4, 7, 8, 9)
        avaliados = set(self._t(2, 3))
        fim = self.T0 + QUINZE * 20
        s = silencios_de_motor(tempos, avaliados, QUINZE, self.T0 + QUINZE * 2, fim)
        assert [(x.inicio, x.fim, x.candles, x.em_curso) for x in s] == [
            (self.T0 + QUINZE * 4, self.T0 + QUINZE * 5, 1, False),
            (self.T0 + QUINZE * 7, self.T0 + QUINZE * 10, 3, True),
        ]
        # Antes do registro existir nada e "motor parado".
        assert silencios_de_motor(tempos, set(), QUINZE, None, fim) == []


@pytest.fixture
async def recusas(settings):
    """Tres tipos de entrada recusada, com candles depois: janela estreita, Risco e perto."""
    base = (AGORA - timedelta(hours=10)).replace(minute=0, second=0, microsecond=0)
    sol = make_candles(
        [100.0, 100.0, 100.0, 101.0, 103.0, 107.0, 106.0], symbol="SOL/USDT", start=base
    )
    xrp = make_candles([10.0, 10.0, 10.0, 9.5], symbol="XRP/USDT", start=base)
    # Sinal de compra rejeitado, sem avaliacao (anterior ao registro): o candle
    # do gatilho e o ultimo fechado antes dele (o de indice 1).
    rejeitado = Signal(
        created_at=base + QUINZE * 2 + timedelta(minutes=1),
        exchange=ExchangeName.BINANCE,
        symbol="XRP/USDT",
        timeframe="15m",
        strategy="rsi_reversion",
        direction=SignalDirection.LONG,
        confidence=0.6,
        reason="RSI saiu da sobrevenda",
        reference_price=Decimal("10"),
    )
    # Venda rejeitada: nao e entrada recusada.
    venda = Signal(
        created_at=base + QUINZE * 2 + timedelta(minutes=2),
        exchange=ExchangeName.BINANCE,
        symbol="XRP/USDT",
        timeframe="15m",
        strategy="ma_crossover",
        direction=SignalDirection.FLAT,
        confidence=0.6,
        reason="MA cruzou para baixo",
        reference_price=Decimal("10"),
    )
    async with session_scope(settings) as session:
        await CandleRepository(session).upsert_many(sol + xrp)
        await StrategyEvaluationRepository(session).save_many(
            [
                _linha("SOL/USDT", "ma_crossover", base + QUINZE * 2, "janela_estreita"),
                _linha("SOL/USDT", "ma_crossover", base + QUINZE * 5, "perto", proximity=0.5),
                _linha("SOL/USDT", "ma_crossover", base + QUINZE * 6, "perto", proximity=0.4),
                # Nao entra: nao e recusa.
                _linha("SOL/USDT", "ma_crossover", base + QUINZE * 3, "sem_gatilho"),
            ]
        )
        for sinal in (rejeitado, venda):
            await SignalRepository(session).save(sinal)
            await RiskEventRepository(session).save_assessment(
                RiskAssessment(
                    created_at=sinal.created_at + timedelta(seconds=5),
                    signal_id=sinal.id,
                    decision=RiskDecision.REJECTED,
                    reasons=["XRP/USDT fora da whitelist"],
                    snapshot={"symbol": "XRP/USDT"},
                )
            )
    return {"base": base}


class TestRotaESe:
    async def test_tres_grupos_com_premissas_do_banco(self, client, recusas):
        corpo = (await client.get("/api/radar/e-se", params={"days": 1})).json()
        assert corpo["premissas"] == {
            "taxa": 0.001, "deslizamento": 0.0005, "stop": 0.03, "alvo": 0.06, "horizonte": 30,
        }
        grupos = {g["grupo"]: g for g in corpo["grupos"]}
        assert list(grupos) == ["janela_estreita", "risco", "perto"]

        janela = grupos["janela_estreita"]
        assert (janela["total"], janela["encerradas"], janela["por_saida"]["alvo"]) == (1, 1, 1)
        alvo = _custo("100") * Decimal("1.06")
        assert janela["media_pct"] == pytest.approx(_liquido_pct(alvo, _custo("100")))

        risco = grupos["risco"]
        assert (risco["total"], risco["por_saida"]["stop"], risco["negativas"]) == (1, 1, 1)

        perto = grupos["perto"]
        assert (perto["total"], perto["em_aberto"], perto["sem_candles"]) == (2, 1, 1)

        entradas = corpo["entradas"]
        assert [e["grupo"] for e in entradas] == ["perto", "perto", "janela_estreita", "risco"]
        sinal = entradas[-1]
        assert sinal["candle_time"] == _iso(recusas["base"] + QUINZE)
        assert sinal["motivo"] == "XRP/USDT fora da whitelist"
        assert isinstance(sinal["preco_entrada"], str)
        assert Decimal(sinal["preco_gatilho"]) == Decimal("10")
        assert sinal["saida"] == "stop" and sinal["candles"] == 2
        assert corpo["truncado"] is False

    async def test_filtros_e_limite(self, client, recusas):
        so_xrp = (
            await client.get("/api/radar/e-se", params={"days": 1, "symbol": "XRP/USDT"})
        ).json()
        assert [g["total"] for g in so_xrp["grupos"]] == [0, 1, 0]
        curto = (
            await client.get("/api/radar/e-se", params={"days": 1, "limite": 1, "horizonte": 1})
        ).json()
        assert len(curto["entradas"]) == 1 and curto["truncado"] is True
        # Horizonte de 1 candle: a janela estreita sai no teto, sem chegar ao alvo.
        janela = next(g for g in curto["grupos"] if g["grupo"] == "janela_estreita")
        assert janela["por_saida"] == {"stop": 0, "alvo": 0, "teto": 1}

    async def test_vazio_e_timeframe_invalido(self, client):
        corpo = (await client.get("/api/radar/e-se")).json()
        assert [g["total"] for g in corpo["grupos"]] == [0, 0, 0]
        assert corpo["grupos"][0]["media_pct"] is None
        resposta = await client.get("/api/radar/e-se", params={"timeframe": "7x"})
        assert resposta.status_code == 422


class TestRotaSilencios:
    async def test_dado_motor_e_alertas(self, client, settings):
        base = (AGORA - timedelta(hours=5)).replace(minute=0, second=0, microsecond=0)
        # Candles 0..5 e 8..9 (6 e 7 nao chegaram); nada depois do 9.
        candles = [
            c for i, c in enumerate(make_candles([100.0] * 10, start=base)) if i not in (6, 7)
        ]
        async with session_scope(settings) as session:
            await CandleRepository(session).upsert_many(candles)
            # O registro comeca no candle 2; o 4 e o 5 ninguem avaliou.
            await StrategyEvaluationRepository(session).save_many(
                [
                    _linha("BTC/USDT", "ma_crossover", base + QUINZE * i, "sem_gatilho")
                    for i in (2, 3, 8, 9)
                ]
            )
            await RiskEventRepository(session).save_event(
                RiskEventType.CIRCUIT_BREAKER_TRIPPED, ["perda diaria de 5,2% passou de 5%"]
            )
        corpo = (await client.get("/api/radar/silencios", params={"days": 1})).json()
        assert corpo["registro_desde"] == _iso(base + QUINZE * 2)
        assert corpo["ultimo_candle"] == _iso(base + QUINZE * 9)
        s = [(x["tipo"], x["candles"], x["em_curso"]) for x in corpo["silencios"]]
        # Do mais novo ao mais velho: o rabo sem candle, o buraco 6-7, o motor 4-5.
        assert s[0][0] == "dado" and s[0][2] is True
        assert s[1:] == [("dado", 2, False), ("motor", 2, False)]
        assert corpo["alertas"][0]["tipo"] == "circuit_breaker_tripped"
        assert "5,2%" in corpo["alertas"][0]["detalhe"]

    async def test_banco_vazio(self, client):
        corpo = (await client.get("/api/radar/silencios")).json()
        assert corpo["silencios"] == [] and corpo["alertas"] == []
        assert corpo["registro_desde"] is None and corpo["ultimo_candle"] is None


@pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL nao definida")
class TestRadarCryp103NoPostgres:
    async def test_consultas_do_e_se_e_dos_silencios(
        self, pg  # noqa: F811 (a fixture vem de test_migracoes)
    ):
        """Join externo sinal x avaliacao, DISTINCT de instantes e min/max no Postgres."""
        url, url_app, usuario = pg["dono"], pg["app"], pg["usuario_app"]
        await _banco_v1(url)
        assert await _migrar(url, usuario) == 0
        cfg = Settings(database_url=url_app)
        await init_db(cfg, migrar=False)
        base = (AGORA - timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
        com_avaliacao = Signal(
            created_at=base + QUINZE * 3,
            exchange=ExchangeName.BINANCE,
            symbol="BTC/USDC",
            timeframe="15m",
            strategy="ma_crossover",
            direction=SignalDirection.LONG,
            confidence=0.7,
            reason="MA cruzou",
            reference_price=Decimal("100"),
        )
        sem_avaliacao = com_avaliacao.model_copy(
            update={"id": "sem-registro", "created_at": base + QUINZE * 4}
        )
        async with session_scope(cfg) as session:
            await CandleRepository(session).upsert_many(
                make_candles([100.0] * 4, symbol="BTC/USDC", start=base)
                + make_candles([10.0] * 4, symbol="ETH/USDC", start=base)
            )
            await StrategyEvaluationRepository(session).save_many(
                [
                    _linha("BTC/USDC", "ma_crossover", base + QUINZE * 2, "sinal",
                           signal_id=com_avaliacao.id),
                    _linha("ETH/USDC", "ma_crossover", base + QUINZE * 2, "perto",
                           proximity=0.3),
                ]
            )
            for sinal in (com_avaliacao, sem_avaliacao):
                await SignalRepository(session).save(sinal)
                await RiskEventRepository(session).save_assessment(
                    RiskAssessment(
                        signal_id=sinal.id,
                        decision=RiskDecision.REJECTED,
                        reasons=["teto de posicoes"],
                        snapshot={"symbol": "BTC/USDC"},
                    )
                )
        async with session_scope(cfg) as session:
            radar = RadarRepository(session)
            inicio, fim = base - timedelta(hours=1), AGORA + timedelta(minutes=1)
            sinais, cortou = await radar.rejected_buy_signals("15m", inicio, fim)
            assert cortou is False
            assert {(s.id, t is not None) for s, _, t in sinais} == {
                (com_avaliacao.id, True), ("sem-registro", False),
            }
            assert sinais[0][1] == ["teto de posicoes"]
            perto, _ = await radar.evaluations_with_result(("perto",), "15m", inicio, fim)
            assert [a.symbol for a in perto] == ["ETH/USDC"]
            tempos = await radar.candle_times("15m", inicio, fim)
            assert tempos == [base + QUINZE * i for i in range(4)]
            assert await radar.candle_time_before("15m", base + QUINZE) == base
            assert await radar.evaluated_candle_times("15m", inicio, fim) == [base + QUINZE * 2]
            assert await radar.first_evaluated_candle("15m") == base + QUINZE * 2
            assert len(await radar.candles_between("BTC/USDC", "15m", base, fim)) == 4
            assert await radar.circuit_breaker_events(inicio, fim) == []
        await dispose_engine()
