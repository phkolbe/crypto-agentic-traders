"""Roteamento entre exchanges (CRYP-118, D44): para onde vai cada ordem.

Logica **pura**, como o `RiskEngine` que a usa: recebe o retrato de cada conta e
devolve a escolha com o motivo, sem banco, rede nem bus. Mora no motor de risco, e
nao na execucao, porque a escolha muda o dimensionamento (o caixa de UMA conta paga
a compra) e o lote precisa ver o caixa ja gasto por uma aprovacao anterior.

As regras decididas pelo Paulo em 19/12/2026:

- **Compra nova vai para onde estiver melhor na hora:** o menor custo efetivo, o
  preco corrente da exchange mais a taxa taker da conta, entre as exchanges que
  estao no ar, tem o par, tem caixa autorizado para a ordem e aceitam o tamanho
  (passo do lote e minimo). Empate fica com a primeira conta da lista, a de
  referencia.
- **Aumento de posicao vai para a exchange onde a posicao ja esta** (a ancora),
  para cada posicao ficar inteira numa conta: um preco medio, uma venda, um stop.
  Se a ancora estiver fora do ar, sem o par ou sem caixa para o minimo, vale a
  regra da compra nova.
- **Venda sai na exchange onde a posicao esta.** Posicao dividida (deposito
  externo, sobra de poeira) sai em uma ordem por exchange.

Sem contas (`PortfolioState.contas` vazio) nada disto roda: o motor se comporta
como antes, com uma exchange so. E o caminho do backtest, cuja paridade com a
producao nao pode mudar.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal

from ..exchanges.filters import MarketFilter, check_quantity_viability

#: Precisao de quantidade (a mesma de `risk.rules`).
_PRECISAO = Decimal("0.00000001")


@dataclass
class ContaDeExchange:
    """Uma conta numa exchange, no instante da avaliacao."""

    nome: str
    total: Decimal
    """Patrimonio desta conta na moeda de cotacao (caixa + posicoes)."""

    caixa: Decimal
    autorizado: Decimal | None = None
    """Teto de capital desta conta (`None` = portao desligado)."""

    posicoes: dict[str, Decimal] = field(default_factory=dict)
    """Ativo base -> quantidade nesta conta."""

    em_voo: dict[str, Decimal] = field(default_factory=dict)
    """Ativo base -> quantidade desta conta que nao pode ser vendida agora."""

    precos: dict[str, Decimal] = field(default_factory=dict)
    """Ativo base -> preco corrente RECENTE nesta exchange. Sem preco, nao compra."""

    taxa: Decimal = Decimal(0)
    """Taxa taker da conta (fracao: 0.001 = 0,1%)."""

    filtros: dict[str, MarketFilter] | None = None
    """Par -> filtro da exchange. `None` = catalogo desconhecido (nao recusa por par);
    dicionario sem o par = a exchange NAO lista o par."""

    no_ar: bool = True
    motivo_fora: str | None = None

    def copy(self) -> ContaDeExchange:
        return ContaDeExchange(
            nome=self.nome,
            total=self.total,
            caixa=self.caixa,
            autorizado=self.autorizado,
            posicoes=dict(self.posicoes),
            em_voo=dict(self.em_voo),
            precos=dict(self.precos),
            taxa=self.taxa,
            filtros=self.filtros,
            no_ar=self.no_ar,
            motivo_fora=self.motivo_fora,
        )

    def capital_de_trabalho(self) -> Decimal:
        """O patrimonio desta conta que o sistema pode dimensionar contra."""
        if self.autorizado is None:
            return self.total
        return min(self.total, self.autorizado)

    def caixa_utilizavel(self) -> Decimal:
        """Caixa que pode ser gasto aqui, respeitando o teto desta conta.

        Mesma regra de `PortfolioState.usable_cash`, por conta: o aplicado consome
        o autorizado, senao vender e recomprar furaria o portao.
        """
        if self.autorizado is None:
            return max(Decimal(0), self.caixa)
        aplicado = self.total - self.caixa
        return max(Decimal(0), min(self.caixa, self.autorizado - aplicado))

    def nao_autorizado(self) -> Decimal:
        if self.autorizado is None:
            return Decimal(0)
        return max(Decimal(0), self.total - self.autorizado)

    def vendavel(self, ativo: str) -> Decimal:
        return max(
            Decimal(0),
            self.posicoes.get(ativo, Decimal(0)) - self.em_voo.get(ativo, Decimal(0)),
        )

    def custo_efetivo(self, ativo: str) -> Decimal | None:
        """Preco corrente mais a taxa: quanto custa, aqui, uma unidade comprada agora."""
        preco = self.precos.get(ativo)
        if preco is None or preco <= 0:
            return None
        return preco * (Decimal(1) + self.taxa)

    def lista(self, simbolo: str) -> bool:
        return self.filtros is None or simbolo in self.filtros


@dataclass(frozen=True)
class EscolhaDeCompra:
    """Para onde vai uma compra, com quanto, e por que."""

    exchange: str | None
    """`None` = nenhuma exchange pode receber a compra (ver `motivos`)."""

    notional: Decimal = Decimal(0)
    preco: Decimal = Decimal(0)
    quantidade: Decimal = Decimal(0)
    ancorada: bool = False
    custos: dict[str, str] = field(default_factory=dict)
    """Exchange -> custo efetivo considerado (texto), para a auditoria."""

    motivos: dict[str, str] = field(default_factory=dict)
    """Exchange -> por que ficou de fora."""

    def explicar(self) -> str:
        fora = "; ".join(f"{nome}: {motivo}" for nome, motivo in sorted(self.motivos.items()))
        if self.exchange is None:
            return f"nenhuma exchange pode receber a compra ({fora})"
        texto = f"compra na {self.exchange}"
        texto += " (onde a posicao ja esta)" if self.ancorada else " (menor preco com taxa)"
        if self.custos:
            texto += ", custo " + ", ".join(
                f"{nome} {custo}" for nome, custo in sorted(self.custos.items())
            )
        if fora:
            texto += f"; fora: {fora}"
        return texto

    def para_auditoria(self) -> dict[str, object]:
        return {
            "exchange": self.exchange,
            "ancorada": self.ancorada,
            "custos": dict(self.custos),
            "fora": dict(self.motivos),
        }


def ancora(contas: list[ContaDeExchange], ativo: str, poeira: Decimal) -> str | None:
    """A exchange onde a posicao do ativo ja esta (a de maior valor), ou `None`.

    Poeira nao ancora: a sobra abaixo do minimo de uma venda antiga nao pode prender
    as compras seguintes numa exchange pior. Sem preco nesta conta, vale a
    quantidade: uma posicao que existe ancora mesmo sem cotacao.
    """
    melhor: tuple[Decimal, str] | None = None
    for conta in contas:
        quantidade = conta.posicoes.get(ativo, Decimal(0))
        if quantidade <= 0:
            continue
        preco = conta.precos.get(ativo)
        valor = quantidade * preco if preco is not None else None
        if valor is not None and valor < poeira:
            continue
        chave = valor if valor is not None else Decimal(0)
        if melhor is None or chave > melhor[0]:
            melhor = (chave, conta.nome)
    return melhor[1] if melhor else None


def escolher_compra(
    contas: list[ContaDeExchange],
    simbolo: str,
    ativo: str,
    notional_desejado: Decimal,
    minimo: Decimal,
    poeira: Decimal,
) -> EscolhaDeCompra:
    """Escolhe a exchange da compra e o tamanho que cabe nela.

    `notional_desejado` ja vem limitado pelos tetos globais (por ordem, exposicao).
    Aqui entra o caixa de cada conta: a ordem e reduzida ao caixa da escolhida
    quando nenhuma conta tem o valor inteiro -- desde que fique acima do minimo.
    """
    motivos: dict[str, str] = {}
    aptas: list[tuple[ContaDeExchange, Decimal, Decimal]] = []
    for conta in contas:
        if not conta.no_ar:
            motivos[conta.nome] = f"fora do ar ({conta.motivo_fora or 'sem detalhe'})"
            continue
        if not conta.lista(simbolo):
            motivos[conta.nome] = f"nao lista {simbolo}"
            continue
        custo = conta.custo_efetivo(ativo)
        if custo is None:
            motivos[conta.nome] = f"sem preco corrente recente de {ativo}"
            continue
        caixa = conta.caixa_utilizavel()
        if caixa < minimo:
            motivos[conta.nome] = f"caixa autorizado {caixa:.2f} abaixo do minimo {minimo}"
            continue
        aptas.append((conta, custo, caixa))

    custos = {conta.nome: f"{custo:.8f}".rstrip("0").rstrip(".") for conta, custo, _ in aptas}

    def tentar(
        conta: ContaDeExchange, caixa: Decimal, ancorada: bool
    ) -> EscolhaDeCompra | None:
        notional = min(notional_desejado, caixa)
        if notional < minimo:
            motivos[conta.nome] = f"cabe so {notional:.2f}, abaixo do minimo {minimo}"
            return None
        preco = conta.precos[ativo]
        quantidade = (notional / preco).quantize(_PRECISAO, rounding=ROUND_DOWN)
        if quantidade <= 0:
            motivos[conta.nome] = "quantidade arredondou para zero"
            return None
        filtro = conta.filtros.get(simbolo) if conta.filtros is not None else None
        if filtro is not None:
            viabilidade = check_quantity_viability(filtro, quantidade, preco)
            if not viabilidade.viable:
                motivos[conta.nome] = f"filtro da exchange: {viabilidade.reason}"
                return None
        return EscolhaDeCompra(
            exchange=conta.nome,
            notional=quantidade * preco,
            preco=preco,
            quantidade=quantidade,
            ancorada=ancorada,
            custos=custos,
            motivos={k: v for k, v in motivos.items() if k != conta.nome},
        )

    nome_da_ancora = ancora(contas, ativo, poeira)
    if nome_da_ancora is not None:
        for conta, _, caixa in aptas:
            if conta.nome == nome_da_ancora:
                escolha = tentar(conta, caixa, ancorada=True)
                if escolha is not None:
                    return escolha
                break
        else:
            motivos.setdefault(nome_da_ancora, "fora da escolha")

    # Primeiro as que pagam a ordem inteira, pelo menor custo; depois, se nenhuma
    # paga, a de maior caixa (a ordem encolhe ao caixa dela). A ordem estavel do
    # `sorted` mantem a conta de referencia na frente em caso de empate.
    inteiras = [item for item in aptas if item[2] >= notional_desejado]
    candidatas = sorted(inteiras, key=lambda item: item[1]) or sorted(
        aptas, key=lambda item: item[2], reverse=True
    )
    for conta, _, caixa in candidatas:
        if conta.nome == nome_da_ancora:
            continue
        escolha = tentar(conta, caixa, ancorada=False)
        if escolha is not None:
            return escolha
    return EscolhaDeCompra(exchange=None, custos=custos, motivos=motivos)


def dividir_venda(
    contas: list[ContaDeExchange], ativo: str, quantidade: Decimal
) -> dict[str, Decimal]:
    """Quanto vender em cada exchange para fechar `quantidade` do ativo.

    Cada exchange vende o que ela tem livre (posicao menos o que ja esta em voo),
    a de maior saldo primeiro. Nunca pede a uma exchange mais do que ela tem: o
    ativo esta fisicamente la, e vender na outra seria vender o que nao existe.
    """
    restante = quantidade
    partes: dict[str, Decimal] = {}
    for conta in sorted(contas, key=lambda c: c.vendavel(ativo), reverse=True):
        if restante <= 0:
            break
        livre = conta.vendavel(ativo).quantize(_PRECISAO, rounding=ROUND_DOWN)
        if livre <= 0:
            continue
        parte = min(livre, restante)
        partes[conta.nome] = parte
        restante -= parte
    return partes
