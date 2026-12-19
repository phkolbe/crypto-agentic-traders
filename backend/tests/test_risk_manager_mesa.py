"""O Risk Manager com duas exchanges (CRYP-118): a saida sai de onde o ativo esta.

O stop e o alvo de uma posicao na Coinbase sao decididos pelo preco DA COINBASE,
que e o preco que a venda vai pegar, e a ordem vai para a Coinbase. A venda de
uma posicao dividida sai em uma ordem por exchange.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from crypto_traders.agents.risk_manager import RiskManagerAgent
from crypto_traders.bus import InMemoryEventBus, Topics
from crypto_traders.domain.enums import ExchangeName, RiskDecision, Side, SignalDirection
from crypto_traders.domain.models import (
    OrderRequest,
    PortfolioSnapshot,
    Position,
    RiskAssessment,
    Signal,
)

AGORA = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class MesaFalsa:
    """O que o Risk Manager le da mesa: precos de cada exchange e quem esta no ar."""

    varias = True

    def __init__(self, coinbase: dict[str, Decimal]) -> None:
        self.precos = {"binance": {"BTC": Decimal("101")}, "coinbase": coinbase}

    def precos_frescos(self, nome: str) -> dict[str, Decimal]:
        return dict(self.precos.get(nome, {}))

    def market_filter_em(self, exchange: str, symbol: str) -> None:
        return None

    def dados_de_roteamento(self) -> list[dict[str, Any]]:
        return [
            {
                "nome": nome,
                "precos": self.precos_frescos(nome),
                "taxa": Decimal("0.001"),
                "filtros": None,
                "no_ar": True,
                "motivo_fora": None,
            }
            for nome in ("binance", "coinbase")
        ]


async def agente(settings, coinbase: dict[str, Decimal]) -> RiskManagerAgent:
    bus = InMemoryEventBus()
    await bus.start()
    configurado = settings.model_copy(
        update={
            "risk": settings.risk.model_copy(
                update={"stop_loss_pct": 0.05, "take_profit_pct": 0.10}
            )
        }
    )
    a = RiskManagerAgent(bus, configurado)
    a.definir_mesa(MesaFalsa(coinbase))
    a.definir_precos_de_mercado(lambda: {"BTC": Decimal("101")})
    return a


def retrato(por_exchange: dict[str, str]) -> PortfolioSnapshot:
    quantidade = sum((Decimal(q) for q in por_exchange.values()), start=Decimal(0))
    return PortfolioSnapshot(
        total_value=Decimal("1000"),
        cash_value=Decimal("990"),
        positions_value=Decimal("10"),
        timestamp=AGORA,
        positions=[
            Position(
                exchange=ExchangeName.COINBASE,
                asset="BTC",
                quantity=quantidade,
                average_price=Decimal("100"),
                current_price=Decimal("101"),
                por_exchange={nome: Decimal(q) for nome, q in por_exchange.items()},
            )
        ],
    )


class TestSaidaDeProtecao:
    async def test_stop_decidido_pelo_preco_da_coinbase_e_vendido_la(self, settings):
        # A Binance diz 101 (nada a fazer); a Coinbase, onde a posicao esta, 94.
        a = await agente(settings, coinbase={"BTC": Decimal("94")})
        (ordem,) = await a.enforce_protective_exits(retrato({"coinbase": "0.1"}))
        assert ordem.exchange is ExchangeName.COINBASE
        assert ordem.side is Side.SELL
        assert ordem.quantity == Decimal("0.1")
        assert ordem.notional == Decimal("0.1") * Decimal("94")

    async def test_preco_da_referencia_no_stop_nao_vende_na_coinbase(self, settings):
        a = await agente(settings, coinbase={"BTC": Decimal("100")})
        a.definir_precos_de_mercado(lambda: {"BTC": Decimal("90")})
        assert await a.enforce_protective_exits(retrato({"coinbase": "0.1"})) == []

    async def test_posicao_dividida_sai_pela_de_maior_saldo(self, settings):
        a = await agente(settings, coinbase={"BTC": Decimal("94")})
        (ordem,) = await a.enforce_protective_exits(
            retrato({"binance": "0.04", "coinbase": "0.06"})
        )
        assert ordem.exchange is ExchangeName.COINBASE
        assert ordem.quantity == Decimal("0.06")

    async def test_sem_preco_recente_na_coinbase_nao_decide(self, settings):
        a = await agente(settings, coinbase={})
        assert await a.enforce_protective_exits(retrato({"coinbase": "0.1"})) == []


class TestOrdensDoSinal:
    async def _publicadas(self, a: RiskManagerAgent, assessment, signal) -> list[OrderRequest]:
        recebidas: list[OrderRequest] = []

        async def escuta() -> None:
            async for ordem in a.bus.subscribe(Topics.ORDER_REQUESTS):
                recebidas.append(ordem)

        tarefa = asyncio.create_task(escuta())
        await asyncio.sleep(0)
        await a._persist_and_publish(assessment, signal)
        await asyncio.sleep(0.05)
        tarefa.cancel()
        return recebidas

    def _sinal(self, direcao: SignalDirection) -> Signal:
        return Signal(
            exchange=ExchangeName.BINANCE,
            symbol="BTC/USDT",
            timeframe="1d",
            strategy="ma_crossover",
            direction=direcao,
            confidence=0.8,
            reason="teste",
            reference_price=Decimal("100"),
        )

    async def test_venda_dividida_sai_em_uma_ordem_por_exchange(self, settings):
        a = await agente(settings, coinbase={"BTC": Decimal("100")})
        sinal = self._sinal(SignalDirection.FLAT)
        avaliacao = RiskAssessment(
            signal_id=sinal.id,
            decision=RiskDecision.APPROVED,
            approved_quantity=Decimal("0.5"),
            approved_notional=Decimal("50"),
            snapshot={"vendas_por_exchange": {"coinbase": "0.3", "binance": "0.2"}},
        )
        ordens = await self._publicadas(a, avaliacao, sinal)
        assert {(o.exchange, o.quantity) for o in ordens} == {
            (ExchangeName.COINBASE, Decimal("0.3")),
            (ExchangeName.BINANCE, Decimal("0.2")),
        }
        assert all(o.side is Side.SELL for o in ordens)

    async def test_compra_vai_para_a_exchange_escolhida(self, settings):
        a = await agente(settings, coinbase={"BTC": Decimal("98")})
        sinal = self._sinal(SignalDirection.LONG)
        avaliacao = RiskAssessment(
            signal_id=sinal.id,
            decision=RiskDecision.APPROVED,
            approved_quantity=Decimal("0.5"),
            approved_notional=Decimal("49"),
            stop_loss=Decimal("93.1"),
            take_profit=Decimal("107.8"),
            snapshot={"roteamento": {"exchange": "coinbase"}},
        )
        (ordem,) = await self._publicadas(a, avaliacao, sinal)
        assert ordem.exchange is ExchangeName.COINBASE
        assert ordem.side is Side.BUY
        # A reserva guarda a exchange e o preco da Coinbase (49 / 0,5 = 98).
        reserva = a._reservas[ordem.client_order_id]
        assert reserva.exchange == "coinbase"
        assert reserva.price == Decimal("98")
