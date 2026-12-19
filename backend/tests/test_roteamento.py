"""Roteamento entre exchanges (CRYP-118, D44).

As regras que o Paulo decidiu em 19/12/2026, cada uma com o caso que a aciona e o
que a desliga: compra nova onde o preco com taxa e menor; aumento de posicao na
exchange onde ela ja esta; exchange fora do ar, sem o par ou sem caixa fica de
fora; venda sai de onde o ativo esta; o risco (capital, exposicao) e global sobre
a soma das contas.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from crypto_traders.domain.enums import ExchangeName, RiskDecision, SignalDirection
from crypto_traders.domain.models import Signal
from crypto_traders.exchanges.filters import MarketFilter
from crypto_traders.risk.roteamento import (
    ContaDeExchange,
    ancora,
    dividir_venda,
    escolher_compra,
)
from crypto_traders.risk.rules import PortfolioState, RiskEngine

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
MINIMO = Decimal("10")
POEIRA = MINIMO / 2


def conta(
    nome: str,
    *,
    caixa: str = "1000",
    preco: str | None = "100",
    taxa: str = "0.001",
    posicao: str | None = None,
    autorizado: str | None = None,
    no_ar: bool = True,
    filtros: dict[str, MarketFilter] | None = None,
) -> ContaDeExchange:
    posicoes = {"BTC": Decimal(posicao)} if posicao else {}
    total = Decimal(caixa) + sum(
        (q * Decimal(preco or "0") for q in posicoes.values()), start=Decimal(0)
    )
    return ContaDeExchange(
        nome=nome,
        total=total,
        caixa=Decimal(caixa),
        autorizado=Decimal(autorizado) if autorizado is not None else None,
        posicoes=posicoes,
        precos={"BTC": Decimal(preco)} if preco is not None else {},
        taxa=Decimal(taxa),
        filtros=filtros,
        no_ar=no_ar,
        motivo_fora=None if no_ar else "3 leituras seguidas falharam",
    )


def comprar(contas: list[ContaDeExchange], notional: str = "100"):
    return escolher_compra(contas, "BTC/USDT", "BTC", Decimal(notional), MINIMO, POEIRA)


class TestCompraNova:
    def test_vai_para_o_menor_preco_com_taxa(self):
        # Coinbase 0,5% mais barata no preco, mas 1,1 ponto a mais de taxa: perde.
        binance = conta("binance", preco="100", taxa="0.001")
        coinbase = conta("coinbase", preco="99.5", taxa="0.012")
        assert comprar([binance, coinbase]).exchange == "binance"

    def test_a_taxa_nao_anula_uma_diferenca_grande_de_preco(self):
        binance = conta("binance", preco="100", taxa="0.001")
        coinbase = conta("coinbase", preco="98", taxa="0.012")
        escolha = comprar([binance, coinbase])
        assert escolha.exchange == "coinbase"
        assert escolha.preco == Decimal("98")
        assert not escolha.ancorada
        assert "menor preco com taxa" in escolha.explicar()

    def test_empate_fica_com_a_de_referencia(self):
        assert comprar([conta("binance"), conta("coinbase")]).exchange == "binance"

    def test_quantidade_e_dimensionada_pelo_preco_da_escolhida(self):
        escolha = comprar([conta("binance", preco="200"), conta("coinbase", preco="100")])
        assert escolha.exchange == "coinbase"
        assert escolha.quantidade == Decimal("1")
        assert escolha.notional == Decimal("100")


class TestAncora:
    def test_aumento_vai_para_onde_a_posicao_esta_mesmo_mais_caro(self):
        binance = conta("binance", preco="100")
        coinbase = conta("coinbase", preco="105", posicao="0.5")
        escolha = comprar([binance, coinbase])
        assert escolha.exchange == "coinbase"
        assert escolha.ancorada
        assert "onde a posicao ja esta" in escolha.explicar()

    def test_ancora_fora_do_ar_libera_a_outra(self):
        binance = conta("binance", preco="100")
        coinbase = conta("coinbase", preco="105", posicao="0.5", no_ar=False)
        escolha = comprar([binance, coinbase])
        assert escolha.exchange == "binance"
        assert "fora do ar" in escolha.motivos["coinbase"]

    def test_ancora_sem_caixa_para_o_minimo_libera_a_outra(self):
        binance = conta("binance", caixa="1000")
        coinbase = conta("coinbase", caixa="5", posicao="0.5")
        assert comprar([binance, coinbase]).exchange == "binance"

    def test_ancora_com_caixa_parcial_encolhe_a_ordem_ali(self):
        """A ancora paga o que pode (acima do minimo): a posicao fica inteira numa conta."""
        binance = conta("binance", caixa="1000")
        coinbase = conta("coinbase", caixa="40", posicao="0.5")
        escolha = comprar([binance, coinbase])
        assert escolha.exchange == "coinbase"
        assert escolha.notional == Decimal("40")

    def test_poeira_nao_ancora(self):
        # 0,01 BTC a 100 = 1 USDT, abaixo da poeira (5): a compra segue o preco.
        binance = conta("binance", preco="100", posicao="0.01")
        coinbase = conta("coinbase", preco="90")
        assert ancora([binance, coinbase], "BTC", POEIRA) is None
        assert comprar([binance, coinbase]).exchange == "coinbase"

    def test_posicao_dividida_ancora_na_de_maior_valor(self):
        binance = conta("binance", posicao="0.2")
        coinbase = conta("coinbase", posicao="0.6")
        assert ancora([binance, coinbase], "BTC", POEIRA) == "coinbase"


class TestQuemFicaDeFora:
    def test_exchange_fora_do_ar_nao_recebe_compra(self):
        binance = conta("binance", preco="100")
        coinbase = conta("coinbase", preco="90", no_ar=False)
        escolha = comprar([binance, coinbase])
        assert escolha.exchange == "binance"
        assert "fora do ar" in escolha.explicar()

    def test_referencia_fora_do_ar_compra_na_outra(self):
        escolha = comprar([conta("binance", no_ar=False), conta("coinbase")])
        assert escolha.exchange == "coinbase"

    def test_exchange_que_nao_lista_o_par_fica_de_fora(self):
        coinbase = conta("coinbase", preco="90", filtros={})
        escolha = comprar([conta("binance"), coinbase])
        assert escolha.exchange == "binance"
        assert escolha.motivos["coinbase"] == "nao lista BTC/USDT"

    def test_sem_preco_recente_fica_de_fora(self):
        escolha = comprar([conta("binance"), conta("coinbase", preco=None)])
        assert escolha.exchange == "binance"
        assert "sem preco corrente" in escolha.motivos["coinbase"]

    def test_filtro_da_exchange_recusa_e_passa_para_a_outra(self):
        filtro = MarketFilter(
            symbol="BTC/USDT",
            amount_step=Decimal("0.00001"),
            min_cost=Decimal("500"),
            min_amount=Decimal("0"),
        )
        coinbase = conta("coinbase", preco="90", filtros={"BTC/USDT": filtro})
        escolha = comprar([conta("binance"), coinbase])
        assert escolha.exchange == "binance"
        assert escolha.motivos["coinbase"].startswith("filtro da exchange")

    def test_nenhuma_apta_explica_cada_uma(self):
        escolha = comprar([conta("binance", no_ar=False), conta("coinbase", caixa="3")])
        assert escolha.exchange is None
        texto = escolha.explicar()
        assert texto.startswith("nenhuma exchange pode receber a compra")
        assert "binance: fora do ar" in texto
        assert "coinbase: caixa autorizado 3.00 abaixo do minimo" in texto


class TestCaixaPorConta:
    def test_quem_paga_a_ordem_inteira_vem_antes_do_preco(self):
        # Coinbase mais barata, mas so tem 50 de caixa: a Binance paga os 100.
        binance = conta("binance", caixa="1000", preco="100")
        coinbase = conta("coinbase", caixa="50", preco="90")
        escolha = comprar([binance, coinbase])
        assert escolha.exchange == "binance"
        assert escolha.notional == Decimal("100")

    def test_nenhuma_paga_inteira_vai_a_de_maior_caixa_e_encolhe(self):
        binance = conta("binance", caixa="30")
        coinbase = conta("coinbase", caixa="60")
        escolha = comprar([binance, coinbase])
        assert escolha.exchange == "coinbase"
        assert escolha.notional == Decimal("60")

    def test_caixa_utilizavel_respeita_o_teto_daquela_conta(self):
        # 1000 de caixa, mas so 40 autorizados nesta conta.
        coinbase = conta("coinbase", caixa="1000", autorizado="40")
        assert coinbase.caixa_utilizavel() == Decimal("40")
        escolha = comprar([conta("binance", caixa="20"), coinbase])
        assert escolha.exchange == "coinbase"
        assert escolha.notional == Decimal("40")


class TestVenda:
    def test_venda_sai_de_onde_o_ativo_esta(self):
        contas = [conta("binance"), conta("coinbase", posicao="0.5")]
        assert dividir_venda(contas, "BTC", Decimal("0.5")) == {"coinbase": Decimal("0.5")}

    def test_posicao_dividida_sai_em_uma_ordem_por_exchange(self):
        contas = [conta("binance", posicao="0.2"), conta("coinbase", posicao="0.3")]
        partes = dividir_venda(contas, "BTC", Decimal("0.5"))
        assert partes == {"coinbase": Decimal("0.3"), "binance": Decimal("0.2")}

    def test_nao_pede_a_uma_exchange_o_que_esta_em_voo(self):
        coinbase = conta("coinbase", posicao="0.5")
        coinbase.em_voo["BTC"] = Decimal("0.5")
        contas = [conta("binance", posicao="0.2"), coinbase]
        assert dividir_venda(contas, "BTC", Decimal("0.7")) == {"binance": Decimal("0.2")}


# ---------------------------------------------------------------------------
# No motor de risco: o roteamento dentro da decisao, o risco sobre a soma
# ---------------------------------------------------------------------------


def sinal(direction: SignalDirection = SignalDirection.LONG, confidence: float = 0.8) -> Signal:
    return Signal(
        exchange=ExchangeName.BINANCE,
        symbol="BTC/USDT",
        timeframe="1d",
        strategy="teste",
        direction=direction,
        confidence=confidence,
        reason="teste",
        reference_price=Decimal("100"),
    )


def estado(*contas_: ContaDeExchange) -> PortfolioState:
    posicoes: dict[str, Decimal] = {}
    for c in contas_:
        for ativo, q in c.posicoes.items():
            posicoes[ativo] = posicoes.get(ativo, Decimal(0)) + q
    return PortfolioState(
        total_value=sum((c.total for c in contas_), start=Decimal(0)),
        cash=sum((c.caixa for c in contas_), start=Decimal(0)),
        positions=posicoes,
        prices={"BTC": Decimal("100")},
        contas=list(contas_),
    )


@pytest.fixture
def engine(risk_limits) -> RiskEngine:
    return RiskEngine(risk_limits, quote_currency="USDT")


class TestNoMotorDeRisco:
    def test_compra_aprovada_registra_a_escolha_na_auditoria(self, engine):
        result = engine.evaluate(
            sinal(), estado(conta("binance"), conta("coinbase", preco="95")), NOW
        )
        assert result.decision is RiskDecision.APPROVED
        roteamento = result.snapshot["roteamento"]
        assert roteamento["exchange"] == "coinbase"
        assert "compra na coinbase" in roteamento["explicacao"]
        # O preco que dimensiona e o da Coinbase, e o stop parte dele.
        assert result.stop_loss == Decimal("95") * Decimal("0.97")
        assert set(result.snapshot["contas"]) == {"binance", "coinbase"}

    def test_todas_fora_rejeita_com_o_motivo_de_cada_uma(self, engine):
        result = engine.evaluate(
            sinal(),
            estado(conta("binance", no_ar=False), conta("coinbase", no_ar=False)),
            NOW,
        )
        assert result.decision is RiskDecision.REJECTED
        assert "nenhuma exchange pode receber a compra" in result.reasons[0]

    def test_capital_de_trabalho_e_a_soma_das_contas_cada_uma_com_seu_teto(self):
        state = estado(
            conta("binance", caixa="1000", autorizado="30"),
            conta("coinbase", caixa="1000", autorizado="20"),
        )
        # O `authorized` global e ignorado com contas: o teto e por conta.
        assert state.working_value(None) == Decimal("50")
        assert state.unauthorized_value(None) == Decimal("1950")
        assert state.usable_cash(None) == Decimal("30")

    def test_limite_por_ordem_e_global_sobre_a_soma(self, engine):
        # 10% de (500 + 500) = 100: o teto por ordem olha a soma, nao uma conta.
        result = engine.evaluate(
            sinal(), estado(conta("binance", caixa="500"), conta("coinbase", caixa="500")), NOW
        )
        assert result.approved_notional == Decimal("100")

    def test_exposicao_por_ativo_soma_as_exchanges(self, engine):
        # 50% de exposicao maxima em BTC sobre 1000: ja ha 500 (250 em cada conta).
        result = engine.evaluate(
            sinal(),
            estado(
                conta("binance", caixa="250", posicao="2.5"),
                conta("coinbase", caixa="250", posicao="2.5"),
            ),
            NOW,
        )
        assert result.decision is RiskDecision.REJECTED
        assert "exposicao em BTC" in result.reasons[0]

    def test_venda_sai_da_exchange_da_posicao(self, engine):
        result = engine.evaluate(
            sinal(SignalDirection.FLAT),
            estado(conta("binance"), conta("coinbase", posicao="0.5")),
            NOW,
        )
        assert result.decision is RiskDecision.APPROVED
        assert {k: Decimal(v) for k, v in result.snapshot["vendas_por_exchange"].items()} == {
            "coinbase": Decimal("0.5")
        }
        assert result.approved_quantity == Decimal("0.5")

    def test_lote_ve_o_caixa_ja_gasto_naquela_conta(self, engine):
        """Duas compras no lote: a segunda nao pode gastar de novo o caixa da primeira.

        A Binance tem patrimonio (900 aplicados fora destes pares) e nenhum caixa;
        a Coinbase tem 100 de caixa. A primeira compra (BTC, 100) esvazia a
        Coinbase; a segunda (ETH) nao acha caixa em conta nenhuma.
        """
        binance = conta("binance", caixa="0")
        binance.total = Decimal("900")
        coinbase = conta("coinbase", caixa="100")
        for c in (binance, coinbase):
            c.precos["ETH"] = Decimal("10")
        state = estado(binance, coinbase)
        state.prices["ETH"] = Decimal("10")
        eth = sinal().model_copy(
            update={"symbol": "ETH/USDT", "reference_price": Decimal("10"), "confidence": 0.7}
        )
        decisoes = dict(
            (s.symbol, a) for s, a in engine.evaluate_batch([sinal(), eth], state, NOW)
        )
        assert decisoes["BTC/USDT"].decision is RiskDecision.APPROVED
        assert decisoes["BTC/USDT"].snapshot["roteamento"]["exchange"] == "coinbase"
        assert decisoes["ETH/USDT"].decision is RiskDecision.REJECTED

    def test_sem_contas_o_motor_e_o_de_antes(self, engine):
        """Uma exchange so (e o backtest): nada de roteamento no snapshot."""
        state = PortfolioState(
            total_value=Decimal("1000"),
            cash=Decimal("1000"),
            positions={},
            prices={"BTC": Decimal("100")},
        )
        result = engine.evaluate(sinal(), state, NOW)
        assert result.decision is RiskDecision.APPROVED
        assert "roteamento" not in result.snapshot
        assert "contas" not in result.snapshot
        assert "authorized_capital_coinbase" not in result.snapshot["limits"]
