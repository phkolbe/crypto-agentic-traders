"""A mesa de exchanges (CRYP-118): Binance e Coinbase no mesmo processo.

Cobre o que a mesa decide sozinha -- quando a Coinbase esta no ar, de onde vem a
taxa, para que conta vai cada ordem, como as posicoes se somam -- e a
configuracao que liga ou deixa a Coinbase de fora (sem chave, so a Binance).
Nenhum teste toca a rede: a fonte de dados da Coinbase e falsa.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from crypto_traders.config import (
    ExchangeCredentials,
    RiskSettings,
    Settings,
    TradingMode,
    TradingSettings,
)
from crypto_traders.domain.enums import ExchangeName, OrderStatus, OrderType, Side
from crypto_traders.domain.models import OrderRequest, Ticker
from crypto_traders.exchanges import build_mesa
from crypto_traders.exchanges.ccxt_adapter import _segredo_pem
from crypto_traders.exchanges.mesa import (
    FALHAS_PARA_FORA,
    TAXA_DE_RESERVA,
    MesaDeExchanges,
    Praca,
)
from crypto_traders.exchanges.paper import PaperBroker

INICIO = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class Relogio:
    def __init__(self) -> None:
        self.agora = INICIO

    def __call__(self) -> datetime:
        return self.agora


def mercado(simbolo: str, quote: str = "USDC", **extra) -> dict:
    base = simbolo.partition("/")[0]
    return {
        "symbol": simbolo,
        "base": base,
        "quote": quote,
        "spot": True,
        "active": True,
        "precision": {"amount": 0.00000001},
        "limits": {"amount": {"min": 0.00000001}, "cost": {"min": 1}},
        **extra,
    }


class FonteFalsa:
    """O cliente ccxt da Coinbase, sem rede."""

    def __init__(self) -> None:
        self.mercados = {
            "BTC/USDC": mercado("BTC/USDC"),
            "ETH/USDC": mercado("ETH/USDC"),
            "BTC/USD": mercado("BTC/USD", quote="USD"),
            "OLD/USDC": mercado("OLD/USDC", active=False),
        }
        self.taxa: Decimal | None = Decimal("0.006")
        self.taxa_falha = False
        self.precos = {"BTC/USDC": Decimal("100"), "ETH/USDC": Decimal("10")}
        self.preco_falha = False

    async def carregar_mercados(self) -> dict:
        return self.mercados

    async def ler_taxa_taker(self, symbols: list[str]) -> Decimal | None:
        if self.taxa_falha:
            raise RuntimeError("401 Unauthorized")
        return self.taxa

    async def fetch_tickers(self, symbols: list[str]) -> dict[str, Ticker]:
        if self.preco_falha:
            raise ConnectionError("timeout")
        return {
            s: Ticker(exchange=ExchangeName.COINBASE, symbol=s, price=self.precos[s])
            for s in symbols
            if s in self.precos
        }


def montar(relogio: Relogio | None = None) -> tuple[MesaDeExchanges, FonteFalsa]:
    fonte = FonteFalsa()
    binance = PaperBroker(quote_currency="USDC", initial_balance=Decimal("100"))
    coinbase = PaperBroker(
        quote_currency="USDC",
        initial_balance=Decimal("50"),
        fee_pct=TAXA_DE_RESERVA["coinbase"],
        simulated_exchange="coinbase",
        preenche_limit_no_preco=False,
        taxa_na_cotacao=True,
    )
    mesa = MesaDeExchanges(
        [
            Praca(nome="binance", broker=binance, referencia=True, taxa=Decimal("0.001")),
            Praca(
                nome="coinbase",
                broker=coinbase,
                fonte=fonte,
                taxa=TAXA_DE_RESERVA["coinbase"],
                origem_da_taxa="reserva",
            ),
        ],
        quote_currency="USDC",
        relogio=relogio or Relogio(),
    )
    mesa.definir_precos_da_referencia(lambda: {"BTC": Decimal("101"), "ETH": Decimal("11")})
    mesa.set_price_source(lambda: {"BTC": Decimal("101"), "ETH": Decimal("11")})
    return mesa, fonte


def ordem(exchange: ExchangeName, side: Side = Side.BUY, quantidade: str = "0.1") -> OrderRequest:
    return OrderRequest(
        client_order_id=f"cat-{exchange}-{side}",
        signal_id="sig-1",
        risk_event_id="risk-1",
        exchange=exchange,
        symbol="BTC/USDC",
        side=side,
        order_type=OrderType.MARKET,
        quantity=Decimal(quantidade),
        notional=Decimal(quantidade) * Decimal("100"),
        strategy="ma_crossover",
    )


SIMBOLOS = ["BTC/USDC", "ETH/USDC", "PEPE/USDC"]


class TestCarregar:
    async def test_le_so_os_pares_ativos_na_moeda_de_cotacao(self):
        mesa, _ = montar()
        await mesa.carregar(SIMBOLOS)
        coinbase = mesa.praca("coinbase")
        assert set(coinbase.filtros) == {"BTC/USDC", "ETH/USDC"}
        assert coinbase.pares_ausentes == ["PEPE/USDC"]

    async def test_taxa_lida_da_conta_vira_a_taxa_do_papel(self):
        mesa, _ = montar()
        await mesa.carregar(SIMBOLOS)
        coinbase = mesa.praca("coinbase")
        assert coinbase.taxa == Decimal("0.006")
        assert coinbase.origem_da_taxa == "conta"
        assert coinbase.broker.fee_pct == Decimal("0.006")

    async def test_sem_leitura_da_conta_usa_a_reserva(self):
        mesa, fonte = montar()
        fonte.taxa = None
        await mesa.carregar(SIMBOLOS)
        coinbase = mesa.praca("coinbase")
        assert coinbase.taxa == TAXA_DE_RESERVA["coinbase"]
        assert coinbase.origem_da_taxa == "reserva"

    async def test_erro_ao_ler_a_taxa_usa_a_reserva_e_guarda_o_erro(self):
        mesa, fonte = montar()
        fonte.taxa_falha = True
        await mesa.carregar(SIMBOLOS)
        coinbase = mesa.praca("coinbase")
        assert coinbase.origem_da_taxa == "reserva"
        assert "401" in coinbase.ultimo_erro

    async def test_recarrega_o_catalogo_a_cada_24_horas(self):
        relogio = Relogio()
        mesa, _ = montar(relogio)
        assert mesa.precisa_recarregar()
        await mesa.carregar(SIMBOLOS)
        assert not mesa.precisa_recarregar()
        relogio.agora += timedelta(hours=24)
        assert mesa.precisa_recarregar()


class TestNoAr:
    async def test_referencia_sempre_no_ar(self):
        mesa, _ = montar()
        assert mesa.no_ar("binance") == (True, None)

    async def test_coinbase_fora_ate_ler_catalogo_e_preco(self):
        mesa, _ = montar()
        assert mesa.no_ar("coinbase")[0] is False
        await mesa.carregar(SIMBOLOS)
        assert mesa.no_ar("coinbase") == (False, "nenhum preco lido ainda")
        await mesa.atualizar_precos(SIMBOLOS)
        assert mesa.no_ar("coinbase") == (True, None)
        assert mesa.precos_frescos("coinbase") == {"BTC": Decimal("100"), "ETH": Decimal("10")}

    async def test_preco_velho_tira_do_ar_e_nao_decide_compra(self):
        relogio = Relogio()
        mesa, _ = montar(relogio)
        await mesa.carregar(SIMBOLOS)
        await mesa.atualizar_precos(SIMBOLOS)
        relogio.agora += timedelta(minutes=4)
        no_ar, motivo = mesa.no_ar("coinbase")
        assert no_ar is False
        assert "ultimo preco ha 240 s" in motivo
        assert mesa.precos_frescos("coinbase") == {}

    async def test_falhas_seguidas_tiram_do_ar(self):
        mesa, fonte = montar()
        await mesa.carregar(SIMBOLOS)
        await mesa.atualizar_precos(SIMBOLOS)
        fonte.preco_falha = True
        for _ in range(FALHAS_PARA_FORA):
            await mesa.atualizar_precos(SIMBOLOS)
        no_ar, motivo = mesa.no_ar("coinbase")
        assert no_ar is False
        assert "timeout" in motivo
        fonte.preco_falha = False
        await mesa.atualizar_precos(SIMBOLOS)
        assert mesa.no_ar("coinbase") == (True, None)

    async def test_estado_para_a_tela(self):
        mesa, _ = montar()
        await mesa.carregar(SIMBOLOS)
        await mesa.atualizar_precos(SIMBOLOS)
        estado = {item["nome"]: item for item in mesa.estado()}
        assert estado["binance"]["referencia"] is True
        assert estado["coinbase"]["no_ar"] is True
        assert estado["coinbase"]["origem_da_taxa"] == "conta"
        assert estado["coinbase"]["pares_listados"] == 2
        assert estado["coinbase"]["pares_ausentes"] == ["PEPE/USDC"]

    def test_mesa_exige_a_referencia_primeiro(self):
        papel = PaperBroker()
        with pytest.raises(ValueError):
            MesaDeExchanges([Praca(nome="coinbase", broker=papel)], quote_currency="USDC")


class TestOrdensESaldos:
    async def test_ordem_vai_para_a_conta_da_exchange_pedida(self):
        mesa, _ = montar()
        await mesa.carregar(SIMBOLOS)
        await mesa.atualizar_precos(SIMBOLOS)
        resultado = await mesa.place_order(ordem(ExchangeName.COINBASE))
        assert resultado.status is OrderStatus.FILLED
        saldos = await mesa.saldos_por_exchange()
        assert saldos["coinbase"]["BTC"] == Decimal("0.1")
        assert "BTC" not in saldos["binance"]
        # A Coinbase cobra a taxa DELA (0,6% lida da conta) e na cotacao, em USDC.
        assert resultado.fee_currency == "USDC"
        bruto = resultado.filled_quantity * resultado.average_price
        assert resultado.fee == bruto * Decimal("0.006")
        assert saldos["coinbase"]["USDC"] == Decimal("50") - bruto - resultado.fee

    async def test_ordem_na_coinbase_fora_do_ar_falha_sem_ordem(self):
        mesa, _ = montar()  # catalogo nao lido: fora do ar
        resultado = await mesa.place_order(ordem(ExchangeName.COINBASE))
        assert resultado.status is OrderStatus.FAILED
        assert resultado.error.startswith("coinbase fora do ar")
        assert "BTC" not in (await mesa.saldos_por_exchange())["coinbase"]

    async def test_ordem_sem_exchange_conhecida_vai_para_a_referencia(self):
        mesa, _ = montar()
        resultado = await mesa.place_order(ordem(ExchangeName.PAPER))
        assert resultado.status is OrderStatus.FILLED
        # Na Binance de papel a taxa da compra sai do ativo recebido.
        assert (await mesa.saldos_por_exchange())["binance"]["BTC"] == Decimal("0.0999")

    async def test_saldos_e_posicoes_somam_com_a_divisao_por_exchange(self):
        mesa, _ = montar()
        await mesa.carregar(SIMBOLOS)
        await mesa.atualizar_precos(SIMBOLOS)
        await mesa.place_order(ordem(ExchangeName.COINBASE))
        assert (await mesa.fetch_balances())["USDC"] < Decimal("150")
        posicoes = {p.asset: p for p in await mesa.fetch_positions({"BTC": Decimal("100")})}
        btc = posicoes["BTC"]
        assert btc.exchange is ExchangeName.COINBASE
        assert btc.por_exchange == {"coinbase": Decimal("0.1")}

        await mesa.place_order(ordem(ExchangeName.BINANCE, quantidade="0.2"))
        btc = {p.asset: p for p in await mesa.fetch_positions({"BTC": Decimal("100")})}["BTC"]
        assert btc.quantity == Decimal("0.2998")
        assert btc.por_exchange == {"binance": Decimal("0.1998"), "coinbase": Decimal("0.1")}
        assert btc.exchange is ExchangeName.BINANCE

    async def test_filtro_e_o_da_exchange_que_executa(self):
        mesa, fonte = montar()
        fonte.mercados["BTC/USDC"]["limits"]["cost"]["min"] = 7
        await mesa.carregar(SIMBOLOS)
        filtro = mesa.market_filter_em("coinbase", "BTC/USDC")
        assert filtro is not None and filtro.min_cost == Decimal("7")


# ---------------------------------------------------------------------------
# Configuracao: quem opera
# ---------------------------------------------------------------------------


def configuracao(**extra) -> Settings:
    return Settings(
        _env_file=None,
        trading=TradingSettings(symbols=["BTC/USDC"], quote_currency="USDC"),
        **extra,
    )


CHAVE = ExchangeCredentials(api_key="organizations/x/apiKeys/y", api_secret="segredo")


class TestQuemOpera:
    def test_sem_chave_segue_so_a_binance(self):
        settings = configuracao()
        assert settings.exchanges_de_execucao == ("binance",)
        assert "sem chave no .env" in settings.motivo_fora_da_execucao("coinbase")
        mesa = build_mesa(settings)
        assert mesa.nomes == ["binance"]
        assert not mesa.varias

    def test_com_chave_em_dry_run_opera_as_duas(self):
        settings = configuracao(coinbase=CHAVE, trading_mode=TradingMode.DRY_RUN)
        assert settings.exchanges_de_execucao == ("binance", "coinbase")
        mesa = build_mesa(settings)
        assert mesa.nomes == ["binance", "coinbase"]
        coinbase = mesa.praca("coinbase")
        assert isinstance(coinbase.broker, PaperBroker)
        assert coinbase.origem_da_taxa == "reserva"

    def test_fora_do_dry_run_a_coinbase_nao_opera(self):
        settings = configuracao(coinbase=CHAVE, trading_mode=TradingMode.TESTNET)
        assert settings.exchanges_de_execucao == ("binance",)
        assert "so opera em dry_run" in settings.motivo_fora_da_execucao("coinbase")

    def test_coinbase_nao_tem_credencial_de_testnet(self):
        settings = configuracao(coinbase=CHAVE)
        assert settings.credentials_for("coinbase", testnet=True).configured is False
        assert settings.credentials_for("coinbase", testnet=False).configured is True


class TestCapitalEPapelPorExchange:
    def test_coinbase_comeca_igual_a_binance(self):
        risco = RiskSettings(authorized_capital=Decimal("29.29"))
        assert risco.capital_autorizado("coinbase") == Decimal("29.29")
        papel = TradingSettings(paper_initial_balance=Decimal("29.29"))
        assert papel.saldo_de_papel("coinbase") == Decimal("29.29")

    def test_cada_exchange_editavel_em_separado(self):
        risco = RiskSettings(
            authorized_capital=Decimal("29.29"), authorized_capital_coinbase=Decimal("10")
        )
        assert risco.capital_autorizado("binance") == Decimal("29.29")
        assert risco.capital_autorizado("coinbase") == Decimal("10")

    def test_build_mesa_usa_o_saldo_de_papel_da_coinbase(self):
        settings = configuracao(coinbase=CHAVE)
        settings.trading = TradingSettings(
            symbols=["BTC/USDC"],
            quote_currency="USDC",
            paper_initial_balance=Decimal("29.29"),
            paper_initial_balance_coinbase=Decimal("12"),
        )
        papel = build_mesa(settings).praca("coinbase").broker
        assert papel._balances["USDC"] == Decimal("12")


class TestChavePem:
    def test_quebra_de_linha_literal_vira_quebra_de_verdade(self):
        crua = "-----BEGIN EC PRIVATE KEY-----\\nABC\\n-----END EC PRIVATE KEY-----\\n"
        assert _segredo_pem(crua) == (
            "-----BEGIN EC PRIVATE KEY-----\nABC\n-----END EC PRIVATE KEY-----\n"
        )

    def test_segredo_que_nao_e_pem_fica_igual(self):
        assert _segredo_pem("abc\\ndef") == "abc\\ndef"
