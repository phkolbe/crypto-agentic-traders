"""Estrategias baseadas em indicadores tecnicos classicos.

As quatro implementadas aqui sao deliberadamente simples e transparentes: o
objetivo do MVP e validar toda a cadeia de decisao (dados -> sinal -> risco ->
execucao -> portfolio), nao encontrar alfa. Estrategia sofisticada sobre um
pipeline nao testado e a forma mais rapida de perder dinheiro com elegancia.

Todas seguem o mesmo padrao:
- Decidem apenas sobre o **ultimo candle fechado**.
- Emitem `LONG` para abrir/aumentar, `FLAT` para fechar. Nao ha `SHORT`: o MVP
  opera spot, onde vender a descoberto nao existe.
- Devolvem `None` na maioria das barras -- nao operar e o caso normal.

Cada uma implementa `diagnose` (ver `base.py`): a decisao e a mesma de antes,
linha a linha, e quando nao ha sinal ela mede o que falta para o gatilho de
compra. A medicao so roda com `medir_distancia=True` (o agente ao vivo); o
`evaluate` do backtest nao a calcula.

O "perto" de cada uma (um candle tipico basta; decisao do Paulo, 06/12/2026):

- `ma_crossover`: o fechamento do proximo candle que cruza as medias, em % do
  fechamento atual, contra `relative_move(close, slow)` em %.
- `macd_trend`: o fechamento do proximo candle que cruza MACD x sinal e fica
  acima da EMA de tendencia, em %, contra `relative_move(close, slow)` em %.
- `rsi_reversion`: `abs(RSI - oversold)` em pontos de RSI, contra a media de
  `abs(delta RSI)` nos ultimos `period` candles.
- `bollinger_reversion`: `abs(%B)` em unidades de %B, contra a media de
  `abs(delta %B)` nos ultimos `period` candles.

Nas duas de cruzamento o fechamento-alvo sai em forma fechada, porque a EMA
(e a SMA) do proximo candle e linear no proximo fechamento. Quando as medias ja
estao cruzadas para cima, nao existe compra antes de uma venda: o diagnostico
mede a distancia ate a VENDA e nunca e "perto".
"""

from __future__ import annotations

import pandas as pd

from ..domain.enums import SignalDirection
from ..indicators import (
    bollinger_bands,
    crossed_above,
    crossed_below,
    ema,
    macd,
    relative_move,
    rsi_detail,
    sma,
)
from .base import (
    MIN_WINDOW_WIDTH,
    UNIDADE_PERCENT_B,
    UNIDADE_PRECO,
    UNIDADE_RSI,
    Diagnostico,
    Distancia,
    LadoDoGatilho,
    MarketFrame,
    Resultado,
    Strategy,
    clean,
    media_do_movimento,
)


def _alfa(period: int) -> float:
    """O alpha da `ema` de `indicators.core` (2 / (period + 1))."""
    return 2.0 / (period + 1.0)


def _movimento_tipico_pct(close: pd.Series, period: int) -> float:
    """Movimento medio de um candle, em % do preco (`relative_move` x 100)."""
    return 100.0 * float(relative_move(close, period).iloc[-1])


def _distancia_de_cruzamento(
    *,
    abaixo: bool,
    alvo: float,
    fechamento: float,
    limiar: float,
    nome: str,
    piso: float | None = None,
    nome_piso: str = "",
) -> Distancia | None:
    """Distancia em % do fechamento ate o fechamento-alvo do proximo candle.

    `abaixo`: a linha rapida esta abaixo (ou igual) da lenta, entao o proximo
    gatilho e a COMPRA, que dispara com fechamento acima de `alvo` (e de `piso`,
    quando ha filtro de tendencia). Senao, o proximo e a VENDA, abaixo de `alvo`.
    """
    if not fechamento > 0:
        return None
    if abaixo:
        preco = alvo if piso is None else max(alvo, piso)
        distancia = 100.0 * (preco / fechamento - 1.0)
        motivo = (
            f"o que cruza {nome} para cima"
            if piso is None or alvo >= piso
            else f"o que leva o preco acima da {nome_piso}"
        )
        return Distancia(
            gatilho=LadoDoGatilho.COMPRA,
            distancia=distancia,
            limiar=limiar,
            unidade=UNIDADE_PRECO,
            detalhe=(
                f"compra se o proximo candle fechar acima de {preco:.8g} ({distancia:+.2f}%), "
                f"{motivo}; um candle tipico anda {limiar:.2f}%"
            ),
            extras={"preco_gatilho": clean(preco)},
        )
    distancia = 100.0 * (1.0 - alvo / fechamento)
    return Distancia(
        gatilho=LadoDoGatilho.VENDA,
        distancia=distancia,
        limiar=limiar,
        unidade=UNIDADE_PRECO,
        detalhe=(
            f"{nome} ja cruzou para cima: a proxima compra so depois de uma venda, que vem "
            f"se o proximo candle fechar abaixo de {alvo:.8g} ({distancia:.2f}% de queda)"
        ),
        extras={"preco_gatilho": clean(alvo)},
    )


class MovingAverageCrossover(Strategy):
    """Cruzamento de medias moveis (tendencia).

    Compra quando a media rapida cruza a lenta para cima, fecha no cruzamento
    inverso. A confianca cresce com a separacao entre as medias: um cruzamento
    raspando e ruido com muito mais frequencia do que um cruzamento decidido.

    Tem a mesma cegueira a largura da janela que as duas estrategias de
    reversao, e ela importa mais aqui do que em qualquer outra: esta e a unica
    estrategia habilitada em producao hoje. Medido em 2026-09-09, num par plano
    ao ultimo bit com um serrote de UM tique de 1e-08 (180 candles), esta
    estrategia emitia **39 LONGs** -- `relative_move` da janela: 4,9e-11. A
    confianca sai no piso (0,55), mas confianca baixa nao impede a ordem: com
    20% do capital por ordem e minimo de 5 USDC, 0,55 gasta dinheiro real num
    par que nao andou. Por isso a recusa vale para as quatro, e nao so para as
    de reversao.
    """

    name = "ma_crossover"
    description = "Cruzamento de media rapida sobre media lenta"

    def __init__(
        self,
        fast: int = 9,
        slow: int = 21,
        use_ema: bool = True,
        min_window_width: float = MIN_WINDOW_WIDTH,
    ) -> None:
        if fast >= slow:
            raise ValueError("ma_crossover exige fast < slow")
        super().__init__(
            fast=fast, slow=slow, use_ema=use_ema, min_window_width=min_window_width
        )
        self.fast = fast
        self.slow = slow
        self.use_ema = use_ema
        self.min_window_width = min_window_width
        self.min_candles = slow + 5

    def diagnose(self, market: MarketFrame, *, medir_distancia: bool = True) -> Diagnostico:
        if not self._has_warmup(market):
            return Diagnostico.aquecendo(market.size, self.min_candles)

        close = market.frame["close"]
        average = ema if self.use_ema else sma
        fast_line = average(close, self.fast)
        slow_line = average(close, self.slow)

        if pd.isna(fast_line.iloc[-1]) or pd.isna(slow_line.iloc[-1]):
            return Diagnostico.aquecendo(
                market.size, self.min_candles, "medias moveis ainda sem valor (aquecimento)"
            )

        indicators = {
            "ma_fast": clean(fast_line.iloc[-1]),
            "ma_slow": clean(slow_line.iloc[-1]),
            "close": clean(close.iloc[-1]),
        }

        # Separacao relativa entre as medias, usada como proxy de convicção.
        spread = abs(fast_line.iloc[-1] - slow_line.iloc[-1]) / slow_line.iloc[-1]
        confidence = 0.55 + min(0.35, float(spread) * 20)

        if bool(crossed_above(fast_line, slow_line).iloc[-1]):
            width = float(relative_move(close, self.slow).iloc[-2:].min(skipna=False))
            if self._window_is_too_narrow(
                market,
                width,
                medida="relative_move",
                separacao=float(spread),
            ):
                return self._janela_estreita(indicators, width)
            return self._com_sinal(
                self._signal(
                    market,
                    SignalDirection.LONG,
                    confidence,
                    f"MA{self.fast} cruzou acima da MA{self.slow} "
                    f"(separacao {spread:.2%})",
                    indicators,
                )
            )

        if bool(crossed_below(fast_line, slow_line).iloc[-1]):
            return self._com_sinal(
                self._signal(
                    market,
                    SignalDirection.FLAT,
                    confidence,
                    f"MA{self.fast} cruzou abaixo da MA{self.slow} "
                    f"(separacao {spread:.2%})",
                    indicators,
                )
            )

        return self._sem_sinal(
            indicators,
            (lambda: self._distancia(close, fast_line, slow_line)) if medir_distancia else None,
        )

    def _distancia(
        self, close: pd.Series, fast_line: pd.Series, slow_line: pd.Series
    ) -> Distancia | None:
        """O fechamento do proximo candle que cruza as medias, em forma fechada.

        EMA: `F' = F + af (x - F)` e `S' = S + as (x - S)`, entao `F' > S'` se e so
        se `x > ((1 - as) S - (1 - af) F) / (af - as)`. SMA: entra `x` e sai o
        fechamento mais antigo de cada janela, `F' = F + (x - c[-fast]) / fast`.
        """
        rapida, lenta = float(fast_line.iloc[-1]), float(slow_line.iloc[-1])
        if self.use_ema:
            af, al = _alfa(self.fast), _alfa(self.slow)
            alvo = ((1.0 - al) * lenta - (1.0 - af) * rapida) / (af - al)
        else:
            k = 1.0 / self.fast - 1.0 / self.slow
            alvo = (
                lenta
                - rapida
                + float(close.iloc[-self.fast]) / self.fast
                - float(close.iloc[-self.slow]) / self.slow
            ) / k
        return _distancia_de_cruzamento(
            abaixo=rapida <= lenta,
            alvo=alvo,
            fechamento=float(close.iloc[-1]),
            limiar=_movimento_tipico_pct(close, self.slow),
            nome=f"a MA{self.fast} sobre a MA{self.slow}",
        )


class RsiReversion(Strategy):
    """Reversao a media por RSI.

    Compra na **saida** da zona de sobrevenda, nao na entrada. A diferenca e
    importante: um ativo em queda forte pode ficar com RSI abaixo de 30 por
    dezenas de candles, e comprar na entrada da zona significa comprar no meio
    da queda, repetidamente.

    Sair da zona nao basta: a janela tambem precisa ter tido movimento
    economico. Medido em 2026-09-09, com 40 fechamentos diarios identicos
    seguidos de um tique de -0,01% e a volta ao mesmo preco, esta estrategia
    emitia LONG com **confianca 0,90 -- a maxima que ela sabe emitir**. A
    cadeia: janela plana -> `avg_gain` e `avg_loss` exatamente zero -> RSI 100;
    um tique de baixa -> `avg_gain` continua exatamente zero -> RSI 0 por
    definicao; o tique de volta -> RSI 51,9. A regra "0 <= 30 < 51,9" dava
    sobrevenda profunda, e `depth` batia no teto. Nada disso era mercado: era um
    par morto e um centavo. Com 20% do capital por ordem e selecao de lote por
    confianca, esse sinal ganharia de qualquer sinal legitimo do dia.

    A primeira versao da guarda usava `one_sided` -- `avg_gain == 0.0`,
    aritmetica exata -- e isso NAO fechava o defeito, fechava so o caso
    sintetico. Par sem liquidez de verdade tem movimento minusculo, nao
    movimento zero: um unico tique de alta de 1e-08 em qualquer barra da janela
    tira `avg_gain` do zero exato (1,62e-10), `one_sided` vira False e a compra
    de 0,90 volta inteira. No caso realista (altcoin a 0,00123000 USDC, um tique
    de 1e-08) e pior: o RSI anterior le 13,9 em vez de 0, entao nem o log
    denuncia -- uma inspecao humana leria "saiu de sobrevenda profunda".

    A guarda que vale e RELATIVA: `relative_width` (movimento medio por barra
    dividido pelo preco) contra `MIN_WINDOW_WIDTH`, cuja medicao em tres janelas
    independentes esta documentada em `base.py`. `one_sided` continua sendo
    reportado no log porque distingue "janela estreita" de "janela literalmente
    de um lado so", mas nao decide mais nada.

    A guarda vale so para a COMPRA. Fechar posicao nunca pode ser bloqueado por
    duvida sobre a qualidade do dado -- e a mesma regra do circuit breaker (D4).
    """

    name = "rsi_reversion"
    description = "Compra na saida da sobrevenda, fecha na sobrecompra"

    def __init__(
        self,
        period: int = 14,
        oversold: float = 30.0,
        overbought: float = 70.0,
        min_window_width: float = MIN_WINDOW_WIDTH,
    ) -> None:
        if not 0 < oversold < overbought < 100:
            raise ValueError("rsi_reversion exige 0 < oversold < overbought < 100")
        super().__init__(
            period=period,
            oversold=oversold,
            overbought=overbought,
            min_window_width=min_window_width,
        )
        self.period = period
        self.oversold = oversold
        self.overbought = overbought
        self.min_window_width = min_window_width
        self.min_candles = period * 3

    def diagnose(self, market: MarketFrame, *, medir_distancia: bool = True) -> Diagnostico:
        if not self._has_warmup(market):
            return Diagnostico.aquecendo(market.size, self.min_candles)

        reading = rsi_detail(market.frame["close"], self.period)
        values = reading.value
        current, previous = values.iloc[-1], values.iloc[-2]
        if pd.isna(current) or pd.isna(previous):
            return Diagnostico.aquecendo(
                market.size, self.min_candles, "RSI ainda sem valor (aquecimento)"
            )

        indicators = {"rsi": clean(current), "rsi_previous": clean(previous)}

        if previous <= self.oversold < current:
            # Largura das DUAS barras que a regra de D9 le. O minimo, nao a
            # media: basta uma das duas ser degenerada para a comparacao
            # "previous <= oversold < current" nao ser sobre mercado.
            widths = reading.relative_width(market.frame["close"])
            # `skipna=False`: NaN em qualquer das duas barras propaga, e NaN
            # recusa a compra. `min()` do Python devolveria a outra barra.
            width = float(widths.iloc[-2:].min(skipna=False))
            if self._window_is_too_narrow(
                market,
                width,
                medida="rsi.relative_width",
                rsi_anterior=clean(previous),
                rsi_atual=clean(current),
                avg_gain=clean(reading.avg_gain.iloc[-2]),
                avg_loss=clean(reading.avg_loss.iloc[-2]),
                one_sided=bool(reading.one_sided.iloc[-2] or reading.one_sided.iloc[-1]),
            ):
                return self._janela_estreita(indicators, width)
            # Quanto mais fundo esteve o RSI, mais forte a reversao.
            depth = (self.oversold - previous) / self.oversold
            return self._com_sinal(
                self._signal(
                    market,
                    SignalDirection.LONG,
                    0.60 + min(0.30, float(depth)),
                    f"RSI saiu da sobrevenda ({previous:.1f} -> {current:.1f})",
                    indicators,
                )
            )

        if previous >= self.overbought > current:
            return self._com_sinal(
                self._signal(
                    market,
                    SignalDirection.FLAT,
                    0.60,
                    f"RSI saiu da sobrecompra ({previous:.1f} -> {current:.1f})",
                    indicators,
                )
            )

        return self._sem_sinal(
            indicators,
            (lambda: self._distancia(values, float(current))) if medir_distancia else None,
        )

    def _distancia(self, values: pd.Series, current: float) -> Distancia:
        """Pontos de RSI ate `oversold`, contra o quanto o RSI anda num candle.

        Dentro da sobrevenda o RSI esta "armado": a compra vem quando ele voltar
        acima de `oversold`. Fora, ele precisa primeiro cair ate la. Nos dois
        casos a distancia e `abs(RSI - oversold)`.
        """
        limiar = media_do_movimento(values, self.period)
        distancia = abs(current - self.oversold)
        if current <= self.oversold:
            detalhe = (
                f"RSI {current:.1f} na sobrevenda: compra quando voltar acima de "
                f"{self.oversold:g} (faltam {distancia:.1f} pontos)"
            )
        else:
            detalhe = (
                f"RSI {current:.1f}: precisa cair ate {self.oversold:g} e voltar "
                f"(faltam {distancia:.1f} pontos)"
            )
        return Distancia(
            gatilho=LadoDoGatilho.COMPRA,
            distancia=distancia,
            limiar=limiar,
            unidade=UNIDADE_RSI,
            detalhe=f"{detalhe}; um candle tipico anda {limiar:.1f} pontos",
            extras={"rsi_alvo": self.oversold},
        )


class MacdTrend(Strategy):
    """Cruzamento do MACD com sua linha de sinal, filtrado pela tendencia.

    O filtro de tendencia (preco acima da EMA longa) existe porque o MACD gera
    muitos cruzamentos para cima dentro de mercados em queda -- cada um deles
    seria uma compra contra a tendencia dominante.

    O filtro de tendencia nao protege de par morto: num par plano com um unico
    tique de alta no fim, o preco fica acima da EMA por definicao e o
    cruzamento acontece. Medido em 2026-09-09: LONG com confianca 0,58 sobre
    `relative_move` de 1,6e-07. Dai a mesma recusa por largura de janela.
    """

    name = "macd_trend"
    description = "Cruzamento MACD x sinal, filtrado por EMA de tendencia"

    def __init__(
        self,
        fast: int = 12,
        slow: int = 26,
        signal_period: int = 9,
        trend_period: int = 100,
        min_window_width: float = MIN_WINDOW_WIDTH,
    ) -> None:
        super().__init__(
            fast=fast,
            slow=slow,
            signal_period=signal_period,
            trend_period=trend_period,
            min_window_width=min_window_width,
        )
        self.fast = fast
        self.slow = slow
        self.signal_period = signal_period
        self.trend_period = trend_period
        self.min_window_width = min_window_width
        self.min_candles = max(trend_period, slow + signal_period) + 5

    def diagnose(self, market: MarketFrame, *, medir_distancia: bool = True) -> Diagnostico:
        if not self._has_warmup(market):
            return Diagnostico.aquecendo(market.size, self.min_candles)

        close = market.frame["close"]
        result = macd(close, self.fast, self.slow, self.signal_period)
        trend = ema(close, self.trend_period)

        if pd.isna(result.macd.iloc[-1]) or pd.isna(trend.iloc[-1]):
            return Diagnostico.aquecendo(
                market.size, self.min_candles, "MACD ou EMA de tendencia sem valor (aquecimento)"
            )

        uptrend = bool(close.iloc[-1] > trend.iloc[-1])
        indicators = {
            "macd": clean(result.macd.iloc[-1]),
            "macd_signal": clean(result.signal.iloc[-1]),
            "macd_histogram": clean(result.histogram.iloc[-1]),
            "ema_trend": clean(trend.iloc[-1]),
        }

        if bool(crossed_above(result.macd, result.signal).iloc[-1]):
            if not uptrend:
                # O gatilho tocou e o filtro de tendencia barrou. No proximo
                # candle o MACD ja esta acima da linha de sinal: a compra so
                # volta depois de cruzar para baixo e para cima de novo.
                return Diagnostico(
                    Resultado.SEM_GATILHO,
                    indicadores={**indicators, "barrado_pela_tendencia": 1.0},
                    gatilho=LadoDoGatilho.COMPRA,
                    detalhe=(
                        "MACD cruzou acima da linha de sinal com o preco abaixo da "
                        f"EMA{self.trend_period}: o filtro de tendencia barrou a compra"
                    ),
                )
            width = float(relative_move(close, self.slow).iloc[-2:].min(skipna=False))
            if self._window_is_too_narrow(
                market, width, medida="relative_move", em_alta=uptrend
            ):
                return self._janela_estreita(indicators, width)
            momentum = abs(float(result.histogram.iloc[-1])) / float(close.iloc[-1])
            return self._com_sinal(
                self._signal(
                    market,
                    SignalDirection.LONG,
                    0.58 + min(0.30, momentum * 200),
                    "MACD cruzou acima da linha de sinal com preco acima da "
                    f"EMA{self.trend_period}",
                    indicators,
                )
            )

        if bool(crossed_below(result.macd, result.signal).iloc[-1]):
            return self._com_sinal(
                self._signal(
                    market,
                    SignalDirection.FLAT,
                    0.60,
                    "MACD cruzou abaixo da linha de sinal",
                    indicators,
                )
            )

        return self._sem_sinal(
            indicators,
            (lambda: self._distancia(close, result, trend)) if medir_distancia else None,
        )

    def _distancia(self, close: pd.Series, result, trend: pd.Series) -> Distancia | None:
        """O fechamento do proximo candle que cruza MACD x sinal, em forma fechada.

        `M' = (af - as) x + (1 - af) F - (1 - as) S` (F e S as EMAs rapida e
        lenta) e `M' - G' = (1 - ag)(M' - G)`, entao o cruzamento para cima vem
        com `x > (G - (1 - af) F + (1 - as) S) / (af - as)`. O filtro de
        tendencia exige ainda `x > T` (`x > T'` equivale a `x > T`). A compra
        pede o maior dos dois.
        """
        af, al = _alfa(self.fast), _alfa(self.slow)
        rapida = float(ema(close, self.fast).iloc[-1])
        lenta = float(ema(close, self.slow).iloc[-1])
        linha, sinal = float(result.macd.iloc[-1]), float(result.signal.iloc[-1])
        alvo = (sinal - (1.0 - af) * rapida + (1.0 - al) * lenta) / (af - al)
        return _distancia_de_cruzamento(
            abaixo=linha <= sinal,
            alvo=alvo,
            fechamento=float(close.iloc[-1]),
            limiar=_movimento_tipico_pct(close, self.slow),
            nome="o MACD sobre a linha de sinal",
            piso=float(trend.iloc[-1]),
            nome_piso=f"EMA{self.trend_period} (filtro de tendencia)",
        )


class BollingerReversion(Strategy):
    """Reversao nas Bandas de Bollinger.

    Compra no reingresso apos tocar a banda inferior (nao no toque em si, pelo
    mesmo motivo do RSI: em queda forte o preco anda colado na banda), e fecha
    ao alcancar a banda superior.

    Tem o MESMO defeito do RSI, e por muito tempo sem guarda nenhuma: `percent_b`
    e a posicao do preco entre as bandas, normalizada pela largura da propria
    banda, e portanto e cego a largura. Medido em 2026-09-09, com 19 fechamentos
    identicos e um de 99,99 na janela de 20, o desvio padrao fica minusculo
    (`bandwidth` 8,72e-05, ou 0,0087% da banda media) e o %B salta de -0,59 para
    +0,56 com um centavo de movimento -- que a estrategia lia como "reingresso
    acima da banda inferior" e comprava com confianca 0,62.

    A recusa usa `bandwidth`, que ja e adimensional por construcao, contra
    `MIN_WINDOW_WIDTH` (medicao em `base.py`). Recusa so ABRIR: o fechamento no
    reingresso abaixo da banda superior continua livre (D4).
    """

    name = "bollinger_reversion"
    description = "Reversao nas bandas de Bollinger"

    def __init__(
        self,
        period: int = 20,
        std_multiplier: float = 2.0,
        min_window_width: float = MIN_WINDOW_WIDTH,
    ) -> None:
        super().__init__(
            period=period, std_multiplier=std_multiplier, min_window_width=min_window_width
        )
        self.period = period
        self.std_multiplier = std_multiplier
        self.min_window_width = min_window_width
        self.min_candles = period * 3

    def diagnose(self, market: MarketFrame, *, medir_distancia: bool = True) -> Diagnostico:
        if not self._has_warmup(market):
            return Diagnostico.aquecendo(market.size, self.min_candles)

        close = market.frame["close"]
        bands = bollinger_bands(close, self.period, self.std_multiplier)
        percent_b = bands.percent_b
        current, previous = percent_b.iloc[-1], percent_b.iloc[-2]
        if pd.isna(current) or pd.isna(previous):
            return Diagnostico.aquecendo(
                market.size, self.min_candles, "%B ainda sem valor (aquecimento)"
            )

        indicators = {
            "percent_b": clean(current),
            "bandwidth": clean(bands.bandwidth.iloc[-1]),
            "bb_upper": clean(bands.upper.iloc[-1]),
            "bb_lower": clean(bands.lower.iloc[-1]),
            "bb_middle": clean(bands.middle.iloc[-1]),
        }

        if previous <= 0.0 < current:
            width = float(bands.bandwidth.iloc[-2:].min(skipna=False))
            if self._window_is_too_narrow(
                market,
                width,
                medida="bollinger.bandwidth",
                percent_b_anterior=clean(previous),
                percent_b_atual=clean(current),
            ):
                return self._janela_estreita(indicators, width)
            return self._com_sinal(
                self._signal(
                    market,
                    SignalDirection.LONG,
                    0.62,
                    "preco reingressou acima da banda inferior "
                    f"(%B {previous:.2f} -> {current:.2f})",
                    indicators,
                )
            )

        if previous >= 1.0 > current:
            return self._com_sinal(
                self._signal(
                    market,
                    SignalDirection.FLAT,
                    0.62,
                    "preco reingressou abaixo da banda superior "
                    f"(%B {previous:.2f} -> {current:.2f})",
                    indicators,
                )
            )

        return self._sem_sinal(
            indicators,
            (lambda: self._distancia(percent_b, float(current))) if medir_distancia else None,
        )

    def _distancia(self, percent_b: pd.Series, current: float) -> Distancia:
        """Distancia do %B ate 0 (a banda inferior), contra o quanto o %B anda num candle.

        Abaixo da banda (%B <= 0) a compra esta "armada": vem no reingresso.
        Acima, o preco precisa primeiro tocar a banda inferior.
        """
        limiar = media_do_movimento(percent_b, self.period)
        distancia = abs(current)
        if current <= 0.0:
            detalhe = (
                f"%B {current:.2f}, abaixo da banda inferior: compra no reingresso "
                f"(faltam {distancia:.2f})"
            )
        else:
            detalhe = (
                f"%B {current:.2f}: o preco precisa tocar a banda inferior e voltar "
                f"(faltam {distancia:.2f})"
            )
        return Distancia(
            gatilho=LadoDoGatilho.COMPRA,
            distancia=distancia,
            limiar=limiar,
            unidade=UNIDADE_PERCENT_B,
            detalhe=f"{detalhe}; um candle tipico anda {limiar:.2f} de %B",
            extras={"percent_b_alvo": 0.0},
        )
