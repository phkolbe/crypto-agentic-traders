"""Contrato de estrategia.

Toda estrategia e um plugin com a mesma interface `evaluate(frame) -> Signal | None`.
Isso permite rodar varias em paralelo, comparar performance entre elas e
adicionar estrategias novas (ML, LLM, arbitragem) sem tocar em nenhum agente.

`diagnose(frame) -> Diagnostico` e a mesma decisao contada por inteiro: alem do
sinal (quando ha), diz POR QUE nao houve sinal -- aquecendo, sem gatilho, perto
do gatilho ou janela estreita -- e quanto falta para o gatilho de compra. E o
que o agente de estrategia grava no registro do Radar (`strategy_evaluations`,
CRYP-101). `evaluate` e `diagnose(...).signal` sem a medicao da distancia, e e
por ela que o backtest passa: a decisao e o mesmo codigo, entao o backtest nao
muda (ver `test_radar_diagnostico.py`, paridade sinal a sinal).

O que e "perto" (decisao do Paulo, 06/12/2026): **um candle tipico basta**. A
distancia ate o gatilho de COMPRA e comparada com o movimento medio de UM
candle da propria grandeza, no proprio par e timeframe; perto quando a
distancia nao passa desse limiar. Cada estrategia diz a sua grandeza (docstring
de `diagnose` em cada uma, e `docs/RADAR.md`). So a compra conta como "perto": a
venda so fecha posicao, e sem posicao nunca vira ordem.

Uma estrategia **nunca** decide tamanho de posicao, stop-loss ou take-profit.
Ela responde apenas "para onde e com quanta convicção" -- o dimensionamento e a
protecao sao responsabilidade exclusiva do Risk Manager. Assim, uma estrategia
escrita meses depois nao tem como esquecer de definir um stop: ela nem participa
dessa etapa.
"""

from __future__ import annotations

import abc
import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum

import pandas as pd

from ..domain.enums import ExchangeName, SignalDirection
from ..domain.models import Candle, IndicatorSnapshot, Signal
from ..logging_setup import get_logger

_log = get_logger(__name__)

MIN_WINDOW_WIDTH = 2e-4
"""Piso de largura RELATIVA da janela abaixo do qual nenhuma estrategia ABRE.

Toda estrategia aqui presume que houve movimento de preco para operar. Num par
sem liquidez o movimento nao e zero -- e minusculo -- e todo indicador
normalizado (RSI, %B, separacao de medias) e cego a diferenca: a razao entre
dois ruidos e um numero bem-comportado. Por isso o criterio tem que ser
RELATIVO ao preco, e nunca uma comparacao exata com zero: `avg_gain == 0.0`
fecha o caso sintetico e um tique de 1e-08 em qualquer barra o contorna.

Cada estrategia mede a largura com a grandeza adimensional natural dela, no
proprio periodo, e recusa ABRIR quando o minimo das DUAS barras que ela le fica
abaixo deste piso:

| estrategia | medida | periodo |
|---|---|---|
| rsi_reversion       | `RsiResult.relative_width` | `period` (14) |
| bollinger_reversion | `bandwidth`                | `period` (20) |
| ma_crossover        | `relative_move`            | `slow` (21)   |
| macd_trend          | `relative_move`            | `slow` (26)   |

`relative_width` e `relative_move` sao a MESMA grandeza por dois caminhos (ver a
identidade provada em `indicators/core.py`), o que permite um numero unico em
vez de quatro calibracoes independentes.

**De onde vem o 2e-4** (regra 2 do projeto: tres janelas independentes).
Medido em 2026-09-09 sobre as 34 series do banco (16 pares /USDC 1d, 16 /BRL 1d,
2 /USDT 15m) recortadas em tres janelas temporais DISJUNTAS, olhando so as
barras em que cada estrategia dispara a COMPRA e tomando o minimo das duas
barras lidas -- `n` = gatilhos reais, `min` = a menor largura entre eles:

| estrategia | J1 (candles 0-166) | J2 (167-333) | J3 (334-499) |
|---|---|---|---|
| rsi_reversion       | n=26  min=2,74e-02 | n=152 min=2,09e-03 | n=68  min=1,15e-03 |
| bollinger_reversion | n=140 min=5,32e-03 | n=215 min=2,52e-03 | n=122 min=3,04e-03 |
| ma_crossover        | n=119 min=1,33e-03 | n=81  min=4,23e-04 | n=139 min=6,19e-04 |
| macd_trend          | n=99  min=1,42e-03 | n=14  min=5,50e-04 | n=54  min=5,56e-04 |

E as janelas degeneradas dos ataques, na medida de cada estrategia: par plano
4,76e-06 a 7,14e-06; par plano + tique de 1e-08 identico (o tique nao muda a
ordem de grandeza); altcoin a 0,00123 USDC + tique 6,7e-07 a 8,2e-07; serrote de
um tique 4,9e-11; `bandwidth` do par morto + um centavo 8,72e-05.

Ha portanto uma banda VAZIA entre **8,72e-05** (a pior janela degenerada
medida, em qualquer das duas grandezas) e **4,23e-04** (o menor gatilho real
medido, em qualquer das quatro estrategias e das tres janelas). 2e-4 e o meio
geometrico dessa banda -- `sqrt(8,72e-05 * 4,23e-04) = 1,92e-04` --, com 2,3x de
folga para baixo e 2,1x para cima.

O que sustenta a escolha nao e o valor exato, e a INSENSIBILIDADE a ele: 1e-4,
2e-4 e 3e-4 silenciam **0 de 1.129** gatilhos reais nas tres janelas, e todos
recusam as sete janelas degeneradas atacadas. So a partir de 5e-4 o piso comeca
a silenciar mercado de verdade (2 gatilhos de ma_crossover em J2), e ai ele
deixaria de ser piso de operabilidade e passaria a ser filtro de regime -- que e
exatamente a familia de parametro que este projeto ja mediu e DESLIGOU tres
vezes por nao replicar fora da janela de escolha.

Ancora economica independente, apontando no mesmo sentido: 2e-4 e 0,02% de
movimento medio por barra, um quinto da taxa de spot de uma unica perna na
Binance. Uma janela abaixo do piso nao paga a ida e a volta nem se a operacao
acertar em cheio -- o piso recusa somente o que ja era inoperavel.

D15: este numero e parametro de NEGOCIO. Nasce como argumento de construtor,
igual a `oversold`, `overbought` e `std_multiplier`, editavel por
`get_strategy(nome, min_window_width=...)`, e **nunca** pode ir para o `.env` --
quando os parametros de estrategia ganharem casa no banco, este vai com eles.
"""


@dataclass(frozen=True)
class MarketFrame:
    """Janela de mercado entregue a estrategia.

    Contem apenas candles **fechados**: um sinal calculado sobre um candle ainda
    em formacao pode aparecer e sumir dentro do mesmo minuto, e cada oscilacao
    dessas viraria uma ordem.
    """

    exchange: ExchangeName
    symbol: str
    timeframe: str
    frame: pd.DataFrame
    """Colunas: open, high, low, close, volume. Indice: open_time (UTC), crescente."""

    def __post_init__(self) -> None:
        """Recusa janela com `open_time` repetido -- em QUALQUER caminho.

        Indice nao-unico significa a mesma barra contada duas vezes, e barra
        contada duas vezes deforma toda media movel que passa por ela. Depois de
        a recursao de `_smooth` virar posicional, isso deixou de estourar e
        passou a devolver **numero**: com o candle 30 de uma serie de 50
        duplicado, as quatro estrategias avaliam sem reclamar sobre uma serie
        que nao existiu. Trocar fail-closed por fail-open num dado corrompido e
        pior do que o `ValueError` que existia antes -- por isso a recusa e aqui,
        no `__post_init__`, e nao so no `from_candles`: o backtest de carteira
        monta `MarketFrame` direto de `DataFrame` (backtest/portfolio.py) e essa
        porta tem que fechar tambem.

        A recusa e do DADO, nao da direcao: nenhum sinal sai desta janela, nem
        de compra nem de fechamento. Nao ha assimetria a preservar aqui porque
        nao existe leitura confiavel nenhuma sobre a qual decidir.
        """
        if not self.frame.index.is_unique:
            repetidos = self.frame.index[self.frame.index.duplicated()].unique()
            raise ValueError(
                f"janela de {self.symbol} {self.timeframe} tem open_time repetido "
                f"({len(repetidos)} instante(s), o primeiro em {repetidos[0]}): "
                "barra contada duas vezes deforma as medias moveis; janela recusada"
            )

    @property
    def last_close(self) -> Decimal:
        return Decimal(str(self.frame["close"].iloc[-1]))

    @property
    def size(self) -> int:
        return len(self.frame)

    @classmethod
    def from_candles(cls, candles: list[Candle]) -> MarketFrame:
        if not candles:
            raise ValueError("MarketFrame exige ao menos um candle")

        closed = [c for c in candles if c.closed]
        if not closed:
            raise ValueError("nenhum candle fechado na janela recebida")

        frame = pd.DataFrame(
            {
                "open": [float(c.open) for c in closed],
                "high": [float(c.high) for c in closed],
                "low": [float(c.low) for c in closed],
                "close": [float(c.close) for c in closed],
                "volume": [float(c.volume) for c in closed],
            },
            index=pd.DatetimeIndex([c.open_time for c in closed], name="open_time"),
        ).sort_index()

        reference = closed[-1]
        return cls(
            exchange=reference.exchange,
            symbol=reference.symbol,
            timeframe=reference.timeframe,
            frame=frame,
        )


class Resultado(StrEnum):
    """O que uma avaliacao de par x estrategia x candle fechado concluiu."""

    AQUECENDO = "aquecendo"
    """Candles insuficientes para o aquecimento da estrategia (ou indicador NaN)."""
    SEM_GATILHO = "sem_gatilho"
    """Avaliou e o gatilho de compra esta longe (ou o proximo gatilho e de venda)."""
    PERTO = "perto"
    """Sem sinal, mas um candle tipico basta para o gatilho de compra."""
    JANELA_ESTREITA = "janela_estreita"
    """O gatilho de compra disparou e foi recusado por `MIN_WINDOW_WIDTH`."""
    SINAL = "sinal"
    """Saiu sinal (compra ou venda); o id dele vai junto no registro."""
    JANELA_RECUSADA = "janela_recusada"
    """A janela de candles foi recusada antes de avaliar (hoje: `open_time` repetido)."""
    ERRO = "erro"
    """A estrategia levantou excecao ao avaliar."""


class LadoDoGatilho(StrEnum):
    COMPRA = "compra"
    VENDA = "venda"


#: Unidades de `Diagnostico.unidade`.
UNIDADE_PRECO = "pct_preco"
"""Variacao do fechamento, em % do fechamento atual (MA e MACD)."""
UNIDADE_RSI = "pontos_rsi"
"""Pontos de RSI (0-100)."""
UNIDADE_PERCENT_B = "percent_b"
"""Unidades de %B: 1 = a largura inteira entre as bandas."""


@dataclass(frozen=True)
class Distancia:
    """O que falta ate o proximo gatilho, medido por cada estrategia."""

    gatilho: LadoDoGatilho
    distancia: float
    limiar: float | None
    unidade: str
    detalhe: str
    extras: dict[str, float | None] = field(default_factory=dict)


@dataclass(frozen=True)
class Diagnostico:
    """A avaliacao inteira de uma estrategia sobre um candle fechado.

    `distancia` e `limiar` estao na mesma unidade (`unidade`), e a `distancia` e
    o que falta para o proximo gatilho (`gatilho`): de compra sempre que a
    estrategia tem um definido, de venda quando a compra so existe depois de
    uma venda (as medias ja cruzadas para cima, por exemplo). Negativa quando o
    gatilho dispararia mesmo com o preco andando contra (so nas de cruzamento).
    `limiar` e o movimento medio de um candle da mesma grandeza.
    """

    resultado: Resultado
    signal: Signal | None = None
    indicadores: dict[str, float | None] = field(default_factory=dict)
    gatilho: LadoDoGatilho | None = None
    distancia: float | None = None
    limiar: float | None = None
    unidade: str | None = None
    detalhe: str | None = None

    @property
    def proximidade(self) -> float | None:
        """`distancia / limiar` (0 = no gatilho, 1 = na fronteira do "perto").

        So para o gatilho de COMPRA, que e o unico que conta como "perto"; e o
        numero que ordena "o par x estrategia mais perto do gatilho" entre
        estrategias de grandezas diferentes. Distancia negativa conta como 0.
        """
        if self.gatilho is not LadoDoGatilho.COMPRA:
            return None
        if self.distancia is None or self.limiar is None or not self.limiar > 0:
            return None
        return max(0.0, self.distancia) / self.limiar

    @classmethod
    def aquecendo(cls, candles: int, exigidos: int, detalhe: str | None = None) -> Diagnostico:
        return cls(
            Resultado.AQUECENDO,
            detalhe=detalhe or f"{candles} de {exigidos} candles para aquecer",
        )


class Strategy(abc.ABC):
    """Plugin de estrategia.

    Implementa `diagnose` (as quatro de `builtin.py`) ou so `evaluate` (plugin
    simples, e os roteiros dos testes): o padrao de cada uma chama a outra, e
    `__init_subclass__` recusa a classe que nao implementa nenhuma.
    """

    name: str
    description: str = ""
    min_candles: int = 50
    """Janela minima para os indicadores aquecerem. Abaixo disso nao ha sinal."""

    min_window_width: float = MIN_WINDOW_WIDTH
    """Largura relativa minima da janela para ABRIR posicao. Ver `MIN_WINDOW_WIDTH`."""

    def __init__(self, **params: object) -> None:
        self.params = params

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if cls.evaluate is Strategy.evaluate and cls.diagnose is Strategy.diagnose:
            raise TypeError(f"{cls.__name__} tem de implementar evaluate ou diagnose")

    def evaluate(self, market: MarketFrame) -> Signal | None:
        """Devolve um sinal, ou `None` quando nao ha nada a fazer.

        `None` e a resposta mais comum e mais saudavel: nao operar e uma decisao
        legitima na maioria dos candles. E o caminho do backtest: a mesma
        decisao de `diagnose`, sem medir a distancia ate o gatilho.
        """
        return self.diagnose(market, medir_distancia=False).signal

    def diagnose(self, market: MarketFrame, *, medir_distancia: bool = True) -> Diagnostico:
        """A avaliacao inteira: o sinal e, quando nao ha, o porque.

        Este padrao serve a estrategia que so implementa `evaluate`: ela nao
        sabe dizer distancia, entao o registro fica com "aquecendo", "sinal" ou
        "sem gatilho". As de `builtin.py` sobrescrevem.
        """
        if not self._has_warmup(market):
            return Diagnostico.aquecendo(market.size, self.min_candles)
        sinal = self.evaluate(market)
        if sinal is not None:
            return self._com_sinal(sinal)
        return Diagnostico(Resultado.SEM_GATILHO)

    # ------------------------------------------------------------------
    @staticmethod
    def _com_sinal(sinal: Signal) -> Diagnostico:
        return Diagnostico(
            Resultado.SINAL,
            signal=sinal,
            indicadores=dict(sinal.indicators.values),
            gatilho=(
                LadoDoGatilho.COMPRA
                if sinal.direction is SignalDirection.LONG
                else LadoDoGatilho.VENDA
            ),
            distancia=0.0,
            detalhe=sinal.reason,
        )

    def _sem_sinal(
        self,
        indicadores: dict[str, float | None],
        medir: Callable[[], Distancia | None] | None,
    ) -> Diagnostico:
        """Diagnostico de "nao houve sinal": perto ou sem gatilho.

        `medir` e `None` no caminho do backtest (`evaluate`), e ai nada e
        calculado. A medicao e protegida: uma falha nela vira "sem gatilho"
        sem distancia e um aviso no log, e nunca uma excecao -- o calculo da
        distancia nao pode derrubar a avaliacao que ele so descreve.
        """
        if medir is None:
            return Diagnostico(Resultado.SEM_GATILHO, indicadores=indicadores)
        try:
            medida = medir()
        except Exception as exc:
            _log.warning("estrategia.distancia_falhou", strategy=self.name, error=str(exc))
            medida = None
        if medida is None:
            return Diagnostico(Resultado.SEM_GATILHO, indicadores=indicadores)
        diagnostico = Diagnostico(
            Resultado.SEM_GATILHO,
            indicadores={**indicadores, **medida.extras},
            gatilho=medida.gatilho,
            distancia=_finito(medida.distancia),
            limiar=_finito(medida.limiar),
            unidade=medida.unidade,
            detalhe=medida.detalhe,
        )
        proximidade = diagnostico.proximidade
        if proximidade is not None and proximidade <= 1.0:
            return replace(diagnostico, resultado=Resultado.PERTO)
        return diagnostico

    def _janela_estreita(self, indicadores: dict[str, float | None], largura: float) -> Diagnostico:
        return Diagnostico(
            Resultado.JANELA_ESTREITA,
            indicadores={**indicadores, "largura": clean(largura), "piso": self.min_window_width},
            gatilho=LadoDoGatilho.COMPRA,
            distancia=0.0,
            detalhe=(
                f"gatilho de compra recusado: largura da janela {clean(largura)} abaixo do "
                f"piso {self.min_window_width}"
            ),
        )

    # ------------------------------------------------------------------
    def _signal(
        self,
        market: MarketFrame,
        direction: SignalDirection,
        confidence: float,
        reason: str,
        indicators: dict[str, float | None],
    ) -> Signal:
        return Signal(
            exchange=market.exchange,
            symbol=market.symbol,
            timeframe=market.timeframe,
            strategy=self.name,
            direction=direction,
            # Confianca fora de [0,1] seria erro de programacao da estrategia;
            # limitamos aqui para que isso nunca derrube o pipeline inteiro.
            confidence=max(0.0, min(1.0, confidence)),
            reason=reason,
            reference_price=market.last_close,
            indicators=IndicatorSnapshot(values=indicators),
        )

    def _has_warmup(self, market: MarketFrame) -> bool:
        return market.size >= self.min_candles

    def _window_is_too_narrow(
        self, market: MarketFrame, width: float, medida: str, **contexto: object
    ) -> bool:
        """True quando a janela nao tem largura economica para ABRIR posicao.

        Chamada apenas no ramo de compra de cada estrategia. Fechar posicao
        nunca pode ser bloqueado por duvida sobre a qualidade do dado -- e a
        mesma assimetria do circuit breaker (D4): a duvida recusa entrar, jamais
        recusa sair.

        `width` NaN tambem recusa: "nao sei medir a largura" nao autoriza abrir.
        Recusa silenciosa e indistinguivel de estrategia que parou de funcionar,
        entao toda recusa aparece no log estruturado com o numero medido.
        """
        if not (width >= self.min_window_width):  # NaN cai aqui de proposito
            _log.info(
                "estrategia.janela_estreita",
                strategy=self.name,
                symbol=market.symbol,
                timeframe=market.timeframe,
                medida=medida,
                largura=clean(width),
                piso=self.min_window_width,
                motivo="janela sem largura economica; compra recusada, fechamento livre",
                **contexto,
            )
            return True
        return False


def clean(value: object) -> float | None:
    """Converte valor de indicador para JSON-safe, transformando NaN em None."""
    if value is None:
        return None
    number = float(value)
    return None if pd.isna(number) else number


def _finito(value: float | None) -> float | None:
    """NaN e infinito viram `None`: "nao sei medir" nao e distancia."""
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def media_do_movimento(series: pd.Series, period: int) -> float:
    """Movimento medio de UM candle da grandeza: media de `|delta|` nas ultimas barras.

    E o limiar do "perto" das estrategias que leem um oscilador (RSI, %B): o
    quanto aquele numero costuma andar de um candle para o outro, no proprio
    par e timeframe. NaN quando nao ha barras validas.
    """
    variacao = series.diff().abs().iloc[-period:].dropna()
    return float(variacao.mean()) if len(variacao) else float("nan")
