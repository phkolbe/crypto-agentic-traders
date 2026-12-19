"""Integracao com exchanges: leitura de mercado e execucao de ordens."""

from __future__ import annotations

from ..config import Settings
from ..domain.enums import TradingMode
from ..logging_setup import get_logger
from .base import Broker, ExchangeError, InsufficientFunds, MarketDataSource
from .ccxt_adapter import CcxtExchange, build_market_data_source
from .mesa import TAXA_DE_RESERVA, MesaDeExchanges, Praca
from .paper import PaperBroker

log = get_logger(__name__)

__all__ = [
    "Broker",
    "CcxtExchange",
    "ExchangeError",
    "InsufficientFunds",
    "MarketDataSource",
    "MesaDeExchanges",
    "PaperBroker",
    "build_broker",
    "build_market_data_source",
    "build_mesa",
]


def build_broker(settings: Settings) -> Broker:
    """Escolhe o broker pelo modo de operacao.

    Ponto unico onde se decide se ordens saem ou nao da maquina. Em DRY_RUN --
    o padrao -- e sempre o `PaperBroker`, entao esquecer de configurar algo
    resulta em simulacao, nunca em uma ordem real inesperada.
    """
    if settings.trading_mode is TradingMode.DRY_RUN:
        return PaperBroker(
            quote_currency=settings.trading.quote_currency,
            initial_balance=settings.trading.paper_initial_balance,
            fee_pct=settings.trading.paper_fee_pct,
            slippage_pct=settings.trading.paper_slippage_pct,
            # No dry_run nao ha motor de backtest decidindo o preco: LIMIT seria
            # simulada errada, entao e recusada (ver `PaperBroker`).
            preenche_limit_no_preco=False,
        )

    testnet = settings.trading_mode is TradingMode.TESTNET
    credentials = settings.credentials_for(settings.exchange, testnet=testnet)
    if not credentials.configured:
        variavel = f"{settings.exchange.upper()}{'_TESTNET' if testnet else ''}__API_KEY"
        raise ExchangeError(
            f"TRADING_MODE={settings.trading_mode} exige credenciais da exchange "
            f"'{settings.exchange}' no .env ({variavel} e o segredo)."
        )

    log.warning(
        "broker.real_orders_enabled",
        exchange=settings.exchange,
        mode=str(settings.trading_mode),
        testnet=testnet,
    )
    return CcxtExchange(settings.exchange, credentials, testnet=testnet)


def build_mesa(settings: Settings) -> MesaDeExchanges:
    """As contas de execucao do processo: a de referencia e as adicionais (CRYP-118).

    A de referencia e o broker de sempre (`build_broker`). Cada exchange adicional
    que `Settings.exchanges_de_execucao` libera -- hoje so a Coinbase, com chave e
    em `dry_run` -- ganha um broker de papel com saldo proprio e um cliente ccxt para
    o mercado e a taxa dela. A chave vai para esse cliente so para ler a taxa da
    conta; ordem nenhuma sai da maquina por ele (o broker e o de papel).
    """
    quote = settings.trading.quote_currency
    pracas = [Praca(nome=settings.exchange.lower(), broker=build_broker(settings), referencia=True)]
    pracas[0].taxa = settings.trading.paper_fee_pct

    for nome in settings.exchanges_de_execucao[1:]:
        if settings.trading_mode is not TradingMode.DRY_RUN:  # pragma: no cover - Settings ja barra
            raise ExchangeError(f"{nome} so opera em dry_run nesta entrega")
        taxa = TAXA_DE_RESERVA.get(nome, settings.trading.paper_fee_pct)
        papel = PaperBroker(
            quote_currency=quote,
            initial_balance=settings.trading.saldo_de_papel(nome),
            fee_pct=taxa,
            slippage_pct=settings.trading.paper_slippage_pct,
            simulated_exchange=nome,
            preenche_limit_no_preco=False,
            taxa_na_cotacao=True,
        )
        fonte = CcxtExchange(nome, settings.credentials_for(nome, testnet=False))
        pracas.append(
            Praca(nome=nome, broker=papel, fonte=fonte, taxa=taxa, origem_da_taxa="reserva")
        )
        log.warning(
            "mesa.exchange_adicional",
            exchange=nome,
            modo=str(settings.trading_mode),
            detail="broker de papel com dados reais da exchange; nenhuma ordem real",
        )

    return MesaDeExchanges(pracas, quote_currency=quote)
