"""Motor de regras de risco.

Logica **pura**: sem banco, sem rede, sem event bus. Recebe um sinal e um retrato
do portfolio, devolve um veredito. Essa pureza e proposital -- e o componente que
decide se dinheiro real e usado, entao precisa ser testavel exaustivamente sem
nenhum mock de infraestrutura.

O mesmo motor e usado pelo Risk Manager Agent em producao e pelo backtest. Se as
regras divergissem entre os dois, o backtest estaria validando um sistema que nao
existe.

Assimetrias deliberadas entre ABRIR e FECHAR posicao:

- Cooldown e circuit breaker **bloqueiam abertura**, nunca fechamento. Impedir
  uma saida durante uma queda -- exatamente quando o circuit breaker dispara --
  transformaria uma protecao em armadilha.
- Notional minimo vale so para abertura. Uma posicao pequena precisa poder ser
  fechada por inteiro, senao vira poeira presa na carteira para sempre.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from ..config import RiskSettings
from ..domain.enums import RiskDecision, SignalDirection
from ..domain.models import RiskAssessment, Signal
from .roteamento import ContaDeExchange, dividir_venda, escolher_compra

#: Precisao de quantidade. A exchange aplica a sua propria (stepSize); arredondar
#: para baixo aqui garante que nunca pedimos mais do que o permitido pelo limite.
QUANTITY_PRECISION = Decimal("0.00000001")


@dataclass
class PortfolioState:
    """Retrato do portfolio no instante da avaliacao."""

    total_value: Decimal
    """Patrimonio total na moeda de cotacao (caixa + posicoes)."""

    cash: Decimal
    positions: dict[str, Decimal] = field(default_factory=dict)
    """Ativo base -> quantidade detida."""

    prices: dict[str, Decimal] = field(default_factory=dict)
    """Ativo base -> preco na moeda de cotacao."""

    last_order_at: dict[str, datetime] = field(default_factory=dict)
    """Simbolo -> horario da ultima ordem, para o cooldown."""

    circuit_breaker_active: bool = False
    circuit_breaker_reason: str | None = None

    mvrv_percentile: float | None = None
    """Posicao do MVRV Z-Score na historia observada, de 0 a 1.

    `None` significa "sem dado" e NAO deve bloquear nada: o provedor on-chain e
    externo e pode cair, e o estado sem filtro e o mesmo que o sistema teve
    durante todo o desenvolvimento -- conhecido e testado, nao arriscado.
    """

    em_voo: dict[str, Decimal] = field(default_factory=dict)
    """Ativo base -> quantidade em `positions` que NAO pode ser vendida agora.

    Duas origens, as duas entre a ordem publicada e o retrato que a mostra:
    a venda ja em voo (FLAT aprovado ou saida de protecao), cuja quantidade o
    retrato ainda exibe; e a compra reservada, que conta para exposicao e vagas
    mas ainda nao esta na conta (e chega menor que a pedida, com a taxa cobrada
    no ativo). Conta na exposicao e nas vagas -- o lado conservador --, e so o
    fechamento a desconta. Sem isto, dois FLAT do mesmo ativo em lotes seguidos
    viravam duas vendas do mesmo saldo.
    """

    contas: list[ContaDeExchange] = field(default_factory=list)
    """Uma conta por exchange de execucao (CRYP-118). VAZIO = uma exchange so.

    Com contas, o capital de trabalho e a soma do de cada conta (cada uma com o seu
    teto), a compra e roteada para uma delas (`roteamento.escolher_compra`) e paga
    com o caixa DELA, e a venda sai de onde o ativo esta (`dividir_venda`). Os
    limites que sao de risco -- exposicao por ativo, vagas, circuit breaker --
    continuam sobre a soma (`positions`, `total_value`). Vazio e o caminho de
    antes, e o do backtest: a paridade com a producao nao muda.
    """

    def copy(self) -> PortfolioState:
        """Copia rasa com dicionarios proprios.

        A avaliacao em lote precisa simular cada aprovacao sobre o estado para
        que o sinal seguinte enxergue a vaga e o caixa ja consumidos -- e isso
        nao pode alterar o retrato que o chamador passou.
        """
        return PortfolioState(
            total_value=self.total_value,
            cash=self.cash,
            positions=dict(self.positions),
            prices=dict(self.prices),
            last_order_at=dict(self.last_order_at),
            circuit_breaker_active=self.circuit_breaker_active,
            circuit_breaker_reason=self.circuit_breaker_reason,
            mvrv_percentile=self.mvrv_percentile,
            em_voo=dict(self.em_voo),
            contas=[conta.copy() for conta in self.contas],
        )

    def working_value(self, authorized: Decimal | None) -> Decimal:
        """Patrimonio que o sistema pode dimensionar contra.

        Com portao ativo, e o menor entre o patrimonio real e o autorizado --
        entao um deposito nao autorizado nao aumenta o tamanho das ordens. Com
        varias exchanges, e a soma do de cada conta, cada uma com o seu teto
        (`authorized` e ignorado: o teto e por conta).
        """
        if self.contas:
            return sum((c.capital_de_trabalho() for c in self.contas), start=Decimal(0))
        if authorized is None:
            return self.total_value
        return min(self.total_value, authorized)

    def usable_cash(self, authorized: Decimal | None) -> Decimal:
        """Caixa que pode ser gasto, respeitando a autorizacao.

        As posicoes ja abertas consomem capital autorizado, entao o que resta
        para gastar e o autorizado MENOS o que ja esta aplicado. Sem essa
        subtracao, o portao seria furado pela reciclagem: vender uma posicao e
        recomprar outra manteria a exposicao acima do autorizado.
        """
        if self.contas:
            # A ordem sai de UMA conta: o maximo que uma compra pode gastar e o
            # maior caixa utilizavel entre elas. Qual conta paga, o roteador decide.
            return max((c.caixa_utilizavel() for c in self.contas), default=Decimal(0))
        if authorized is None:
            return self.cash
        aplicado = self.total_value - self.cash
        return max(Decimal(0), min(self.cash, authorized - aplicado))

    def unauthorized_value(self, authorized: Decimal | None) -> Decimal:
        """Quanto do patrimonio esta parado por falta de autorizacao."""
        if self.contas:
            return sum((c.nao_autorizado() for c in self.contas), start=Decimal(0))
        if authorized is None:
            return Decimal(0)
        return max(Decimal(0), self.total_value - authorized)

    def quantity_of(self, asset: str) -> Decimal:
        return self.positions.get(asset, Decimal(0))

    def sellable_of(self, asset: str) -> Decimal:
        """Quantidade que um fechamento pode vender agora (ver `em_voo`)."""
        return max(Decimal(0), self.quantity_of(asset) - self.em_voo.get(asset, Decimal(0)))

    def value_of(self, asset: str) -> Decimal:
        price = self.prices.get(asset)
        if price is None:
            return Decimal(0)
        return self.quantity_of(asset) * price

    def open_positions(self, quote_currency: str, dust_threshold: Decimal) -> int:
        """Conta posicoes relevantes, ignorando poeira e o proprio caixa."""
        return sum(
            1
            for asset in self.positions
            if asset != quote_currency and self.value_of(asset) >= dust_threshold
        )


@dataclass(frozen=True)
class SizingFeasibility:
    """Diagnostico: com estes limites e este patrimonio, alguma ordem e possivel?

    Existe porque a combinacao "carteira pequena + limites conservadores" produz
    o pior estado do sistema: ele sobe, coleta dados, gera sinais e rejeita
    TODOS em silencio -- heartbeat verde, dashboard atualizando, e o motivo
    enterrado numa mensagem tecnica em `risk_events`. Parece saudavel e nunca
    vai operar.

    Exemplo real: R$100 (~19 USDT) com os padroes de fabrica da 2% por ordem, ou
    seja 39 centavos -- abaixo do minimo de 10 USDT e do proprio minimo da
    Binance (5 USDT). Nenhuma ordem jamais sairia.
    """

    feasible: bool
    portfolio_value: Decimal
    max_possible_order: Decimal
    min_order_notional: Decimal
    binding_limit: str
    """Qual limite trava o dimensionamento no melhor cenario possivel."""

    minimum_portfolio: Decimal
    """Patrimonio minimo para que uma ordem passe, sem mexer em nenhum limite."""

    def explain(self, quote_currency: str = "USDT") -> str:
        if self.feasible:
            return (
                f"maior ordem possivel: {self.max_possible_order:.2f} {quote_currency} "
                f"(limitada por {self.binding_limit})"
            )
        return (
            f"NENHUMA ordem e possivel: o patrimonio de {self.portfolio_value:.2f} "
            f"{quote_currency} permite no maximo {self.max_possible_order:.2f} "
            f"(travado por {self.binding_limit}), mas o minimo por ordem e "
            f"{self.min_order_notional:.2f}. Seriam necessarios ao menos "
            f"{self.minimum_portfolio:.2f} {quote_currency} para operar com os "
            f"limites atuais."
        )


def assess_sizing_feasibility(
    limits: RiskSettings, portfolio_value: Decimal
) -> SizingFeasibility:
    """Avalia o MELHOR cenario: carteira toda em caixa, sem posicao no ativo.

    Se nem assim uma ordem passa, nenhuma passara jamais -- e o operador precisa
    saber disso na subida, nao depois de dias olhando um dashboard que nunca
    registra operacao.
    """
    # O que vale e o capital autorizado: dimensionar contra o patrimonio bruto
    # diria "tudo pronto" para um saldo que o sistema nao pode tocar.
    if limits.authorized_capital is not None:
        portfolio_value = min(portfolio_value, limits.authorized_capital)

    pct_cap = portfolio_value * Decimal(str(limits.max_order_pct_portfolio))
    exposure_cap = portfolio_value * Decimal(str(limits.max_asset_exposure_pct))

    candidates = {
        f"{limits.max_order_pct_portfolio:.0%} do portfolio por ordem": pct_cap,
        f"exposicao maxima de {limits.max_asset_exposure_pct:.0%} por ativo": exposure_cap,
    }
    # Teto ausente nao entra na disputa do gargalo: `None` nao se compara com
    # Decimal, e um teto que nao existe nunca e o limite que trava.
    if limits.max_order_notional is not None:
        candidates["teto absoluto por ordem"] = limits.max_order_notional
    binding_limit, max_possible = min(candidates.items(), key=lambda item: item[1])

    # O gargalo e sempre o menor entre o percentual por ordem e a exposicao
    # maxima -- foi a exposicao que travou o caso de R$100 mesmo depois de
    # afrouxar o percentual, e apontar o limite errado manda investigar em vao.
    tightest_pct = Decimal(
        str(min(limits.max_order_pct_portfolio, limits.max_asset_exposure_pct))
    )
    minimum_portfolio = (limits.min_order_notional / tightest_pct).quantize(Decimal("0.01"))

    return SizingFeasibility(
        feasible=max_possible >= limits.min_order_notional,
        portfolio_value=portfolio_value,
        max_possible_order=max_possible,
        min_order_notional=limits.min_order_notional,
        binding_limit=binding_limit,
        minimum_portfolio=minimum_portfolio,
    )


class RiskEngine:
    """Aplica todas as regras de risco a um sinal."""

    def __init__(self, limits: RiskSettings, quote_currency: str = "USDT") -> None:
        self.limits = limits
        self.quote_currency = quote_currency

    # ------------------------------------------------------------------
    def evaluate(
        self, signal: Signal, state: PortfolioState, now: datetime | None = None
    ) -> RiskAssessment:
        now = now or datetime.now(UTC)
        base, quote = _split_symbol(signal.symbol)

        if signal.direction is SignalDirection.LONG:
            return self._evaluate_open(signal, state, base, quote, now)
        if signal.direction is SignalDirection.FLAT:
            return self._evaluate_close(signal, state, base, now)

        # SHORT nao existe no MVP: operamos spot, onde vender a descoberto nao e
        # possivel. Rejeitar explicitamente evita que uma estrategia futura
        # produza ordens sem sentido silenciosamente.
        return self._reject(
            signal,
            ["venda a descoberto (SHORT) nao e suportada em spot"],
            state,
        )

    # ------------------------------------------------------------------
    def evaluate_batch(
        self, signals: list[Signal], state: PortfolioState, now: datetime | None = None
    ) -> list[tuple[Signal, RiskAssessment]]:
        """Avalia sinais que competem pelas mesmas vagas, do melhor para o pior.

        Sem isto, `evaluate` chamado sinal a sinal atende quem chegou primeiro.
        Com muitos pares monitorados isso e o pior dos mundos: o sistema tem
        escolhas e gasta as vagas com sinal mediano por ordem de chegada. Foi o
        que os dados mostraram -- 369 sinais rejeitados por "posicoes abertas"
        num teste de 16 pares, descartados sem comparacao de qualidade.

        Ordem de avaliacao, deliberada:

        1. **Fechamentos primeiro**, independente de confianca. Fechar libera
           caixa e vaga, e a assimetria do sistema e nunca travar uma saida.
        2. **Aberturas por confianca decrescente**, com desempate estavel pelo
           simbolo para o resultado ser reprodutivel.

        Cada aprovacao e simulada no estado antes do sinal seguinte ser
        avaliado, senao duas aberturas concorrentes gastariam o mesmo caixa.
        """
        now = now or datetime.now(UTC)
        closes = [s for s in signals if s.direction is SignalDirection.FLAT]
        opens = [s for s in signals if s.direction is not SignalDirection.FLAT]
        ordered = closes + sorted(opens, key=lambda s: (-s.confidence, s.symbol))

        working = state.copy()
        results: list[tuple[Signal, RiskAssessment]] = []
        for signal in ordered:
            assessment = self.evaluate(signal, working, now)
            results.append((signal, assessment))
            if assessment.decision is RiskDecision.APPROVED:
                _apply_fill(working, signal, assessment, now, self.limits.min_order_notional)
        return results

    # ------------------------------------------------------------------
    # Abertura / aumento de posicao
    # ------------------------------------------------------------------
    def _evaluate_open(
        self,
        signal: Signal,
        state: PortfolioState,
        base: str,
        quote: str,
        now: datetime,
    ) -> RiskAssessment:
        limits = self.limits
        reasons: list[str] = []

        if state.circuit_breaker_active:
            reasons.append(
                f"circuit breaker ativo: {state.circuit_breaker_reason or 'sem detalhe'}"
            )

        if signal.symbol not in limits.symbol_whitelist:
            reasons.append(f"simbolo '{signal.symbol}' fora da whitelist")
        if base not in limits.asset_whitelist:
            reasons.append(f"ativo '{base}' fora da whitelist")
        if quote != self.quote_currency:
            reasons.append(
                f"moeda de cotacao '{quote}' difere da configurada '{self.quote_currency}'"
            )

        # Filtro de regime de mercado (MVRV Z-Score). Bloqueia apenas ABERTURA:
        # o indicador diz "o mercado esta caro", nao "saia da posicao" -- e a
        # assimetria do sistema e nunca travar uma saida.
        if (
            limits.mvrv_max_percentile < 1.0
            and state.mvrv_percentile is not None
            and state.mvrv_percentile > limits.mvrv_max_percentile
        ):
            reasons.append(
                f"MVRV no percentil {state.mvrv_percentile:.0%} da historia, acima do "
                f"limite de {limits.mvrv_max_percentile:.0%} (mercado historicamente caro)"
            )

        if signal.confidence < limits.min_signal_confidence:
            reasons.append(
                f"confianca {signal.confidence:.2f} abaixo do minimo "
                f"{limits.min_signal_confidence:.2f}"
            )

        last_order = state.last_order_at.get(signal.symbol)
        if last_order is not None and limits.cooldown_seconds > 0:
            elapsed = now - _aware(last_order)
            if elapsed < timedelta(seconds=limits.cooldown_seconds):
                remaining = timedelta(seconds=limits.cooldown_seconds) - elapsed
                reasons.append(
                    f"cooldown ativo para {signal.symbol}: faltam {int(remaining.total_seconds())}s"
                )

        dust = limits.min_order_notional / 2
        already_held = state.quantity_of(base) > 0
        # Aumentar uma posicao existente nao abre uma nova, entao o limite de
        # posicoes abertas nao deve bloquear esse caso.
        if not already_held and limits.max_open_positions is not None:
            open_count = state.open_positions(self.quote_currency, dust)
            if open_count >= limits.max_open_positions:
                reasons.append(
                    "limite de posicoes abertas atingido "
                    f"({open_count}/{limits.max_open_positions})"
                )

        price = signal.reference_price
        if price <= 0:
            reasons.append("preco de referencia invalido")
            return self._reject(signal, reasons, state)

        if state.total_value <= 0:
            reasons.append("portfolio sem valor apurado; impossivel dimensionar a ordem")
            return self._reject(signal, reasons, state)

        # Todo dimensionamento acontece sobre o capital AUTORIZADO, nao sobre o
        # patrimonio bruto. Um deposito nao autorizado nao aumenta ordem nenhuma.
        working = state.working_value(limits.authorized_capital)
        if working <= 0:
            reasons.append(
                "nenhum capital autorizado para operar "
                f"(patrimonio {state.total_value:.2f} {self.quote_currency}); "
                "autorize o uso do saldo na interface"
            )
            return self._reject(signal, reasons, state)

        # Tamanho pelo teto percentual, que acompanha o capital de trabalho...
        notional = working * Decimal(str(limits.max_order_pct_portfolio))
        # ...e pelo teto absoluto, se houver. NULO significa "sem teto": o
        # percentual manda sozinho e a ordem cresce junto com a carteira, sem
        # ninguem reconfigurar nada a cada aporte.
        if limits.max_order_notional is not None:
            notional = min(notional, limits.max_order_notional)

        # Nunca gastar mais caixa do que existe -- nem mais do que o autorizado
        # ainda nao aplicado.
        disponivel = state.usable_cash(limits.authorized_capital)
        notional = min(notional, disponivel)

        if notional < limits.min_order_notional:
            reasons.append(
                f"tamanho disponivel {notional:.2f} {self.quote_currency} abaixo do minimo "
                f"{limits.min_order_notional} (caixa utilizavel: {disponivel:.2f})"
            )

        # Exposicao maxima por ativo, contando o que ja existe.
        exposure_cap = working * Decimal(str(limits.max_asset_exposure_pct))
        current_exposure = state.value_of(base)
        headroom = exposure_cap - current_exposure
        if headroom <= 0:
            # O percentual e sobre o MESMO capital do teto (o autorizado). Sobre o
            # patrimonio bruto, com deposito nao autorizado, a mensagem dizia
            # "ja em 20% (limite 30%)" e rejeitava (auditoria de 09/11/2026, L6).
            reasons.append(
                f"exposicao em {base} ja em {_pct(current_exposure, working)} "
                f"(limite {limits.max_asset_exposure_pct:.0%})"
            )
        elif headroom < notional:
            # Nao rejeitamos: reduzimos a ordem ate caber no limite. Rejeitar
            # aqui deixaria a carteira parada perto do teto sem necessidade.
            notional = headroom
            if notional < limits.min_order_notional:
                reasons.append(
                    f"espaco restante de exposicao em {base} ({notional:.2f}) abaixo do "
                    f"minimo de ordem ({limits.min_order_notional})"
                )

        if reasons:
            return self._reject(signal, reasons, state)

        roteamento: dict[str, object] | None = None
        if state.contas:
            # Varias exchanges: a compra vai para onde estiver melhor (ou para
            # onde a posicao ja esta), e o tamanho cabe no caixa DAQUELA conta. O
            # preco que dimensiona e o daquela exchange.
            escolha = escolher_compra(
                state.contas,
                signal.symbol,
                base,
                notional,
                limits.min_order_notional,
                dust,
            )
            if escolha.exchange is None:
                return self._reject(signal, [escolha.explicar()], state)
            price = escolha.preco
            notional = escolha.notional
            roteamento = {**escolha.para_auditoria(), "explicacao": escolha.explicar()}

        quantity = (notional / price).quantize(QUANTITY_PRECISION, rounding=ROUND_DOWN)
        if quantity <= 0:
            return self._reject(signal, ["quantidade calculada arredondou para zero"], state)

        # Recalcula o notional a partir da quantidade ja arredondada, para que o
        # valor registrado seja o que realmente sera enviado.
        notional = quantity * price

        stop_loss = price * (Decimal(1) - Decimal(str(limits.stop_loss_pct)))
        take_profit = price * (Decimal(1) + Decimal(str(limits.take_profit_pct)))

        snapshot = self._snapshot(state, signal, base)
        if roteamento is not None:
            snapshot["roteamento"] = roteamento
        return RiskAssessment(
            signal_id=signal.id,
            decision=RiskDecision.APPROVED,
            reasons=[],
            approved_quantity=quantity,
            approved_notional=notional,
            stop_loss=stop_loss,
            take_profit=take_profit,
            snapshot=snapshot,
        )

    # ------------------------------------------------------------------
    # Fechamento de posicao
    # ------------------------------------------------------------------
    def _evaluate_close(
        self, signal: Signal, state: PortfolioState, base: str, now: datetime
    ) -> RiskAssessment:
        quantity = state.sellable_of(base).quantize(QUANTITY_PRECISION, rounding=ROUND_DOWN)
        if quantity <= 0:
            if state.em_voo.get(base, Decimal(0)) > 0:
                # Nao e cooldown nem trava: a mesma quantidade ja tem ordem em voo
                # (ou ainda nem chegou a conta). Vender de novo era vender duas vezes.
                return self._reject(
                    signal,
                    [
                        f"posicao em {base} com ordem em voo ({state.em_voo[base]}) "
                        "ainda nao refletida no retrato; nada a fechar alem dela"
                    ],
                    state,
                )
            return self._reject(signal, [f"nao ha posicao em {base} para fechar"], state)

        price = signal.reference_price
        if price <= 0:
            return self._reject(signal, ["preco de referencia invalido"], state)

        snapshot = self._snapshot(state, signal, base) | {"closing": True}
        if state.contas:
            # A venda sai de onde o ativo esta. A soma das partes pode ficar abaixo
            # da quantidade global (o que esta em voo e de uma conta que o global
            # nao separa): vale a soma das partes, que e o que existe para vender.
            partes = dividir_venda(state.contas, base, quantity)
            if not partes:
                return self._reject(
                    signal, [f"nao ha posicao livre em {base} em nenhuma exchange"], state
                )
            quantity = sum(partes.values(), start=Decimal(0))
            snapshot["vendas_por_exchange"] = {nome: str(q) for nome, q in partes.items()}

        # Sem cooldown, sem circuit breaker, sem notional minimo: fechar posicao
        # e sempre permitido. Uma trava que impede a saida deixa de ser protecao.
        return RiskAssessment(
            signal_id=signal.id,
            decision=RiskDecision.APPROVED,
            reasons=[],
            approved_quantity=quantity,
            approved_notional=quantity * price,
            stop_loss=None,
            take_profit=None,
            snapshot=snapshot,
        )

    # ------------------------------------------------------------------
    def _reject(
        self, signal: Signal, reasons: list[str], state: PortfolioState
    ) -> RiskAssessment:
        base, _ = _split_symbol(signal.symbol)
        return RiskAssessment(
            signal_id=signal.id,
            decision=RiskDecision.REJECTED,
            reasons=reasons,
            snapshot=self._snapshot(state, signal, base),
        )

    def _snapshot(self, state: PortfolioState, signal: Signal, base: str) -> dict:
        """Estado usado na decisao, congelado para auditoria posterior."""
        return {
            "symbol": signal.symbol,
            "direction": str(signal.direction),
            "confidence": round(signal.confidence, 4),
            "reference_price": str(signal.reference_price),
            "total_value": str(state.total_value),
            "cash": str(state.cash),
            "asset_quantity": str(state.quantity_of(base)),
            "asset_exposure": str(state.value_of(base)),
            "circuit_breaker_active": state.circuit_breaker_active,
            "mvrv_percentile": state.mvrv_percentile,
            **(
                {
                    "contas": {
                        c.nome: {
                            "total": str(c.total),
                            "caixa": str(c.caixa),
                            "caixa_utilizavel": str(c.caixa_utilizavel()),
                            "no_ar": c.no_ar,
                        }
                        for c in state.contas
                    }
                }
                if state.contas
                else {}
            ),
            "limits": {
                "max_order_notional": (
                    str(self.limits.max_order_notional)
                    if self.limits.max_order_notional is not None
                    else None
                ),
                "authorized_capital": (
                    str(self.limits.authorized_capital)
                    if self.limits.authorized_capital is not None
                    else None
                ),
                **(
                    {
                        "authorized_capital_coinbase": (
                            str(self.limits.authorized_capital_coinbase)
                            if self.limits.authorized_capital_coinbase is not None
                            else None
                        )
                    }
                    if state.contas
                    else {}
                ),
                "max_order_pct_portfolio": self.limits.max_order_pct_portfolio,
                "max_asset_exposure_pct": self.limits.max_asset_exposure_pct,
                "min_signal_confidence": self.limits.min_signal_confidence,
                "cooldown_seconds": self.limits.cooldown_seconds,
            },
        }


def _apply_fill(
    state: PortfolioState,
    signal: Signal,
    assessment: RiskAssessment,
    now: datetime,
    min_executable: Decimal,
) -> None:
    """Reflete uma aprovacao no estado, para o proximo sinal do lote ver a realidade.

    Aproximacao deliberada: usa o preco de referencia do sinal e ignora taxa e
    slippage. O objetivo aqui nao e contabilidade -- e impedir que dois sinais
    concorrentes sejam ambos aprovados contra o mesmo caixa. Quem contabiliza de
    verdade e o broker.

    `min_executable` e o menor valor que a exchange aceita negociar. Ele existe
    aqui por causa de um furo MEDIDO no portao de capital: o fechamento de uma
    posicao de poeira e aprovado de proposito (D4 nunca trava uma saida), mas a
    exchange o RECUSA por valor minimo -- e creditar o caixa dessa venda no
    estado simulado financiava abertura com dinheiro que nunca ia existir.
    Medido com a configuracao de producao (29,29 USDC autorizados, 20% por
    ordem, minimo de 5): 28 USDC parados em sete posicoes de poeira liberaram
    11,72 USDC de nova exposicao, levando a exposicao total a 39,72 -- 35,6%
    acima do autorizado.
    """
    base, _ = _split_symbol(signal.symbol)
    quantity = assessment.approved_quantity or Decimal(0)
    notional = assessment.approved_notional or Decimal(0)

    contas = {conta.nome: conta for conta in state.contas}
    if signal.direction is SignalDirection.FLAT:
        if notional < min_executable:
            # Saida aprovada e irrealizavel: nada de caixa, nada de vaga. So o
            # cooldown, porque o pedido foi de fato publicado.
            state.last_order_at[signal.symbol] = now
            return
        state.cash += notional
        state.positions[base] = state.quantity_of(base) - quantity
        preco = notional / quantity if quantity > 0 else Decimal(0)
        for nome, parte in (assessment.snapshot.get("vendas_por_exchange") or {}).items():
            conta = contas.get(nome)
            if conta is None:
                continue
            parte = Decimal(str(parte))
            conta.caixa += parte * preco
            conta.posicoes[base] = conta.posicoes.get(base, Decimal(0)) - parte
    else:
        state.cash -= notional
        state.positions[base] = state.quantity_of(base) + quantity
        roteamento = assessment.snapshot.get("roteamento") or {}
        conta = contas.get(str(roteamento.get("exchange")))
        if conta is not None:
            # O caixa que pagou foi o DESTA conta: a proxima compra do lote tem de
            # ver o que sobrou aqui, nao no total.
            conta.caixa -= notional
            conta.posicoes[base] = conta.posicoes.get(base, Decimal(0)) + quantity

    # Marca o cooldown: duas ordens no mesmo par dentro de um lote seriam
    # overtrading imediato, exatamente o que o cooldown existe para evitar.
    state.last_order_at[signal.symbol] = now


def _split_symbol(symbol: str) -> tuple[str, str]:
    base, _, quote = symbol.partition("/")
    return base, quote or "USDT"


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _pct(part: Decimal, whole: Decimal) -> str:
    if whole <= 0:
        return "0%"
    return f"{(part / whole):.1%}"
