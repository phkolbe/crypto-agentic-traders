"""Mesa de exchanges: as contas de execucao de um processo (CRYP-118, D44).

O sistema opera a Binance e a Coinbase ao mesmo tempo, num processo so. A mesa e
o `Broker` que os agentes veem: por fora, a mesma interface de sempre; por dentro,
um broker por exchange (de papel no `dry_run`, cada um com o seu saldo) e, para
as exchanges alem da de referencia, a leitura do mercado dela -- preco corrente,
catalogo de pares e filtros, e a taxa da conta.

Quem decide para ONDE vai cada ordem e o motor de risco (`risk.roteamento`): a
escolha muda o dimensionamento. A mesa so executa na exchange que a ordem traz
(`OrderRequest.exchange`) e fornece o que a escolha precisa (`dados_de_roteamento`).

O que NAO muda: os candles das estrategias e do Radar continuam vindo so da
exchange de referencia (a Binance), pelo Market Data Agent. A Coinbase e lida aqui
so pelo preco corrente, a cada ciclo, numa chamada so.

Uma exchange alem da de referencia esta **no ar** quando a ultima leitura de preco
deu certo dentro da idade maxima do preco (a mesma do Market Data) e o catalogo
dela foi lido. Fora do ar ela nao recebe compra, e a venda que for para ela falha
com o motivo -- como falharia na exchange de verdade --, o que mantem a saida de
protecao tentando de novo no retrato seguinte.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from ..domain.enums import ExchangeName, OrderStatus
from ..domain.models import OrderRequest, OrderResult, Position
from ..logging_setup import get_logger
from .base import Broker
from .filters import MarketFilter
from .paper import PaperBroker

log = get_logger(__name__)

#: Taxa taker usada quando a da conta nao pode ser lida (sem chave, ou a leitura
#: falhou). E a faixa PUBLICA de entrada da Coinbase Advanced Trade (1,20% taker,
#: 0,60% maker, a mesma que o catalogo do ccxt traz), de proposito o lado caro:
#: errar para cima so faz a Binance vencer a escolha. Noticias de 09/2026 falam em
#: 0,10% taker no Brasil, nao confirmado na pagina da Coinbase -- por isso a taxa
#: real vem da conta (`fetch_trading_fees`) e esta e so a reserva.
TAXA_DE_RESERVA = {"coinbase": Decimal("0.012")}

#: Leituras de preco que falham seguidas antes de a exchange contar como fora do
#: ar, alem da idade do ultimo preco. Uma falha isolada (rede) nao tira a exchange.
FALHAS_PARA_FORA = 3

#: De quanto em quanto tempo o catalogo e a taxa sao relidos.
RELEITURA_DO_CATALOGO = timedelta(hours=24)


def _agora() -> datetime:
    return datetime.now(UTC)


@dataclass
class Praca:
    """Uma exchange de execucao: o broker dela e o que se sabe do mercado dela."""

    nome: str
    broker: Broker
    referencia: bool = False
    fonte: Any = None
    """Cliente ccxt desta exchange (preco, catalogo, taxa). `None` na de referencia,
    cujo mercado e lido pelo Market Data Agent."""

    taxa: Decimal = Decimal(0)
    origem_da_taxa: str = "configurada"
    """`conta` (lida da exchange), `reserva` (`TAXA_DE_RESERVA`) ou `configurada`."""

    filtros: dict[str, MarketFilter] | None = None
    """Par -> filtro, so dos pares na moeda de cotacao. `None` = catalogo nao lido."""

    precos: dict[str, Decimal] = field(default_factory=dict)
    precos_em: dict[str, datetime] = field(default_factory=dict)
    ultima_leitura: datetime | None = None
    ultimo_erro: str | None = None
    falhas_seguidas: int = 0
    catalogo_em: datetime | None = None
    pares_ausentes: list[str] = field(default_factory=list)


class MesaDeExchanges(Broker):
    """`Broker` composto: uma conta por exchange, a de referencia primeiro."""

    name = "mesa"

    def __init__(
        self,
        pracas: list[Praca],
        *,
        quote_currency: str,
        idade_maxima: Callable[[], timedelta] | None = None,
        relogio: Callable[[], datetime] = _agora,
    ) -> None:
        if not pracas or not pracas[0].referencia:
            raise ValueError("a mesa precisa da exchange de referencia em primeiro lugar")
        self._pracas = {praca.nome: praca for praca in pracas}
        self._ordem = [praca.nome for praca in pracas]
        self._quote = quote_currency
        self._idade_maxima = idade_maxima or (lambda: timedelta(minutes=3))
        self._relogio = relogio
        self._precos_da_referencia: Callable[[], dict[str, Decimal]] = dict

    # ------------------------------------------------------------------
    # Consultas
    # ------------------------------------------------------------------
    @property
    def nomes(self) -> list[str]:
        return list(self._ordem)

    @property
    def referencia(self) -> Praca:
        return self._pracas[self._ordem[0]]

    @property
    def varias(self) -> bool:
        return len(self._ordem) > 1

    def praca(self, nome: str) -> Praca | None:
        return self._pracas.get(str(nome).lower())

    def broker_de(self, nome: str) -> Broker | None:
        praca = self.praca(nome)
        return praca.broker if praca is not None else None

    def precos_frescos(self, nome: str) -> dict[str, Decimal]:
        """Preco corrente RECENTE desta exchange por ativo (o que pode decidir compra)."""
        praca = self.praca(nome)
        if praca is None:
            return {}
        if praca.referencia:
            return dict(self._precos_da_referencia())
        limite = self._relogio() - self._idade_maxima()
        return {
            ativo: preco
            for ativo, preco in praca.precos.items()
            if praca.precos_em.get(ativo, datetime.min.replace(tzinfo=UTC)) >= limite
        }

    def no_ar(self, nome: str) -> tuple[bool, str | None]:
        """A exchange pode receber ordem agora? E, se nao, por que."""
        praca = self.praca(nome)
        if praca is None:
            return False, "exchange desconhecida"
        if praca.referencia:
            return True, None
        if praca.filtros is None:
            return False, praca.ultimo_erro or "catalogo de pares ainda nao lido"
        if praca.ultima_leitura is None:
            return False, praca.ultimo_erro or "nenhum preco lido ainda"
        idade = self._relogio() - praca.ultima_leitura
        if idade > self._idade_maxima() or praca.falhas_seguidas >= FALHAS_PARA_FORA:
            detalhe = f"ultimo preco ha {int(idade.total_seconds())} s"
            if praca.ultimo_erro:
                detalhe += f"; {praca.ultimo_erro}"
            return False, detalhe
        return True, None

    def market_filter(self, symbol: str) -> MarketFilter | None:
        """Os filtros da exchange de referencia (compatibilidade com quem nao sabe a exchange)."""
        return self.market_filter_em(self.referencia.nome, symbol)

    def market_filter_em(self, exchange: str, symbol: str) -> MarketFilter | None:
        """Os filtros do par NA exchange que vai executar (passo do lote, minimo)."""
        praca = self.praca(exchange) or self.referencia
        if not praca.referencia and praca.filtros is not None:
            conhecido = praca.filtros.get(symbol)
            if conhecido is not None:
                return conhecido
        fonte = getattr(praca.broker, "market_filter", None)
        return fonte(symbol) if callable(fonte) else None

    def dados_de_roteamento(self) -> list[dict[str, Any]]:
        """O que o roteador precisa de cada exchange: preco recente, taxa, pares, saude."""
        dados: list[dict[str, Any]] = []
        for nome in self._ordem:
            praca = self._pracas[nome]
            no_ar, motivo = self.no_ar(nome)
            dados.append(
                {
                    "nome": nome,
                    "precos": self.precos_frescos(nome),
                    "taxa": praca.taxa,
                    "filtros": None if praca.referencia else praca.filtros,
                    "no_ar": no_ar,
                    "motivo_fora": motivo,
                }
            )
        return dados

    def estado(self) -> list[dict[str, Any]]:
        """Para a tela Status e a API: como esta cada exchange agora."""
        saida: list[dict[str, Any]] = []
        for nome in self._ordem:
            praca = self._pracas[nome]
            no_ar, motivo = self.no_ar(nome)
            listados = None if praca.filtros is None else len(praca.filtros)
            saida.append(
                {
                    "nome": nome,
                    "referencia": praca.referencia,
                    "no_ar": no_ar,
                    "motivo_fora": motivo,
                    "taxa": str(praca.taxa),
                    "origem_da_taxa": praca.origem_da_taxa,
                    "pares_listados": listados,
                    "pares_ausentes": list(praca.pares_ausentes),
                    "ultima_leitura": praca.ultima_leitura.isoformat()
                    if praca.ultima_leitura
                    else None,
                    "ultimo_erro": praca.ultimo_erro,
                    "broker": type(praca.broker).__name__,
                }
            )
        return saida

    # ------------------------------------------------------------------
    # Leitura do mercado das exchanges alem da de referencia
    # ------------------------------------------------------------------
    def definir_precos_da_referencia(self, fonte: Callable[[], dict[str, Decimal]]) -> None:
        """Preco corrente recente da exchange de referencia (o do Market Data)."""
        self._precos_da_referencia = fonte

    async def carregar(self, symbols: list[str]) -> None:
        """Catalogo de pares, filtros e taxa da conta de cada exchange adicional.

        Falha aqui nao derruba nada: a exchange fica fora do ar com o motivo, e a
        proxima releitura tenta de novo. A de referencia nao passa por aqui.
        """
        for nome in self._ordem[1:]:
            praca = self._pracas[nome]
            if praca.fonte is None:
                continue
            try:
                mercados = await praca.fonte.carregar_mercados()
            except Exception as exc:
                praca.ultimo_erro = f"catalogo: {type(exc).__name__}: {exc}"[:240]
                log.warning("mesa.catalogo_falhou", exchange=nome, error=praca.ultimo_erro)
                continue
            filtros: dict[str, MarketFilter] = {}
            crus: dict[str, dict[str, Any]] = {}
            for simbolo, mercado in mercados.items():
                if not isinstance(mercado, dict):
                    continue
                if mercado.get("quote") != self._quote or mercado.get("spot") is False:
                    continue
                if mercado.get("active") is False:
                    continue
                filtros[simbolo] = MarketFilter.from_ccxt({**mercado, "symbol": simbolo})
                crus[simbolo] = mercado
            praca.filtros = filtros
            praca.catalogo_em = self._relogio()
            praca.pares_ausentes = sorted(s for s in symbols if s not in filtros)
            definir = getattr(praca.broker, "set_market_filters", None)
            if callable(definir):
                definir(crus)
            if praca.pares_ausentes:
                log.warning(
                    "mesa.pares_ausentes",
                    exchange=nome,
                    pares=praca.pares_ausentes,
                    detail="ficam so nas outras exchanges",
                )
            await self._ler_taxa(praca, [s for s in symbols if s in filtros])

    async def _ler_taxa(self, praca: Praca, symbols: list[str]) -> None:
        taxa: Decimal | None = None
        erro: str | None = None
        ler = getattr(praca.fonte, "ler_taxa_taker", None)
        if callable(ler):
            try:
                taxa = await ler(symbols)
            except Exception as exc:
                erro = f"{type(exc).__name__}: {exc}"[:240]
                log.warning("mesa.taxa_nao_lida", exchange=praca.nome, error=erro)
        if taxa is not None and taxa >= 0:
            praca.taxa, praca.origem_da_taxa = taxa, "conta"
        else:
            praca.taxa = TAXA_DE_RESERVA.get(praca.nome, praca.taxa)
            praca.origem_da_taxa = "reserva"
            if erro:
                praca.ultimo_erro = f"taxa: {erro}"
        if isinstance(praca.broker, PaperBroker):
            # O papel cobra a taxa da conta: simular a Coinbase com a taxa da
            # Binance mediria uma exchange que nao existe.
            praca.broker.fee_pct = praca.taxa
        log.info(
            "mesa.taxa",
            exchange=praca.nome,
            taxa=str(praca.taxa),
            origem=praca.origem_da_taxa,
        )

    def precisa_recarregar(self) -> bool:
        agora = self._relogio()
        return any(
            self._pracas[nome].fonte is not None
            and (
                self._pracas[nome].catalogo_em is None
                or agora - self._pracas[nome].catalogo_em >= RELEITURA_DO_CATALOGO
            )
            for nome in self._ordem[1:]
        )

    async def atualizar_precos(self, symbols: list[str]) -> None:
        """Le o preco corrente das exchanges adicionais, numa chamada por exchange."""
        for nome in self._ordem[1:]:
            praca = self._pracas[nome]
            if praca.fonte is None or praca.filtros is None:
                continue
            pares = [s for s in symbols if s in praca.filtros]
            if not pares:
                continue
            try:
                tickers = await praca.fonte.fetch_tickers(pares)
            except Exception as exc:
                praca.falhas_seguidas += 1
                praca.ultimo_erro = f"preco: {type(exc).__name__}: {exc}"[:240]
                log.warning(
                    "mesa.preco_falhou",
                    exchange=nome,
                    falhas=praca.falhas_seguidas,
                    error=praca.ultimo_erro,
                )
                continue
            agora = self._relogio()
            for simbolo, ticker in tickers.items():
                ativo = simbolo.partition("/")[0]
                if ticker.price is None or ticker.price <= 0:
                    continue
                praca.precos[ativo] = ticker.price
                praca.precos_em[ativo] = agora
            praca.ultima_leitura = agora
            praca.falhas_seguidas = 0
            praca.ultimo_erro = None

    # ------------------------------------------------------------------
    # Broker
    # ------------------------------------------------------------------
    def _praca_da_ordem(self, request: OrderRequest) -> Praca:
        praca = self.praca(str(request.exchange))
        if praca is None:
            # `paper` ou exchange sem conta aqui: a ordem e da referencia, como era
            # antes de existir mais de uma exchange.
            return self.referencia
        return praca

    async def place_order(self, request: OrderRequest) -> OrderResult:
        praca = self._praca_da_ordem(request)
        if not praca.referencia:
            no_ar, motivo = self.no_ar(praca.nome)
            if not no_ar:
                # A exchange de verdade tambem nao executaria: FAILED, sem ordem
                # criada. A venda de protecao tenta de novo no retrato seguinte.
                return OrderResult(
                    order_request_id=request.id,
                    client_order_id=request.client_order_id,
                    exchange_order_id=None,
                    status=OrderStatus.FAILED,
                    error=f"{praca.nome} fora do ar: {motivo}",
                )
        return await praca.broker.place_order(request)

    async def fetch_balances(self) -> dict[str, Decimal]:
        total: dict[str, Decimal] = {}
        for nome in self._ordem:
            for ativo, quantidade in (await self._pracas[nome].broker.fetch_balances()).items():
                total[ativo] = total.get(ativo, Decimal(0)) + quantidade
        return total

    async def saldos_por_exchange(self) -> dict[str, dict[str, Decimal]]:
        return {
            nome: await self._pracas[nome].broker.fetch_balances() for nome in self._ordem
        }

    async def fetch_positions(self, prices: dict[str, Decimal]) -> list[Position]:
        """Uma posicao por ativo, somada entre as exchanges, com a divisao em `por_exchange`.

        A soma e o que o risco olha (exposicao, vagas, circuit breaker sao globais,
        D44); a divisao e o que a venda usa para sair de onde o ativo esta.
        """
        por_ativo: dict[str, list[tuple[str, Position]]] = {}
        for nome in self._ordem:
            for posicao in await self._pracas[nome].broker.fetch_positions(prices):
                por_ativo.setdefault(posicao.asset, []).append((nome, posicao))
        posicoes: list[Position] = []
        for ativo, partes in por_ativo.items():
            primeira = partes[0][1]
            exchange = primeira.exchange
            if len(partes) == 1 and self.varias:
                exchange = _enum(partes[0][0], primeira.exchange)
            elif len(partes) > 1:
                exchange = _enum(self.referencia.nome, primeira.exchange)
            preco = next((p.current_price for _, p in partes if p.current_price is not None), None)
            posicoes.append(
                Position(
                    exchange=exchange,
                    asset=ativo,
                    quantity=sum((p.quantity for _, p in partes), start=Decimal(0)),
                    current_price=preco,
                    por_exchange={nome: p.quantity for nome, p in partes},
                )
            )
        return posicoes

    def set_price_source(self, fonte: Callable[[], dict[str, Decimal]]) -> None:
        """O papel da referencia le o Market Data; o de cada outra, o preco DELA."""
        for nome in self._ordem:
            praca = self._pracas[nome]
            definir = getattr(praca.broker, "set_price_source", None)
            if not callable(definir):
                continue
            if praca.referencia:
                definir(fonte)
            else:
                definir(lambda nome=nome: self.precos_frescos(nome))

    def set_prices(self, prices: dict[str, Decimal]) -> None:
        definir = getattr(self.referencia.broker, "set_prices", None)
        if callable(definir):
            definir(prices)

    async def close(self) -> None:
        for nome in self._ordem:
            praca = self._pracas[nome]
            for recurso in (praca.broker, praca.fonte):
                fechar = getattr(recurso, "close", None)
                if callable(fechar):
                    try:
                        await fechar()
                    except Exception as exc:  # pragma: no cover - fechamento de melhor esforco
                        log.warning("mesa.fechamento_falhou", exchange=nome, error=str(exc))


def _enum(nome: str, padrao: ExchangeName) -> ExchangeName:
    try:
        return ExchangeName(nome)
    except ValueError:
        return padrao


__all__ = ["FALHAS_PARA_FORA", "TAXA_DE_RESERVA", "MesaDeExchanges", "Praca"]
