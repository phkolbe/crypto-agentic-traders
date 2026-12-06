"""Radar (CRYP-103): "E se tivesse comprado?" e o historico de silencios.

Duas contas puras, sem banco, que as rotas `GET /api/radar/e-se` e
`GET /api/radar/silencios` aplicam sobre o registro das avaliacoes
(`strategy_evaluations`), os sinais, as decisoes de risco e os candles.

**E se tivesse comprado?** (decisao do Paulo, 06/12/2026). Cada entrada recusada
-- gatilho de compra tocado e barrado pelo piso de janela (`janela_estreita`),
sinal de compra rejeitado pelo Risco, ou avaliacao "perto" (em grupo a parte: ali
o gatilho nao disparou) -- vira uma compra hipotetica no FECHAMENTO do candle do
gatilho, a mesma convencao do backtest. A saida segue a regra unica do backtest
(`backtest.protecao.saida_de_protecao`): stop e alvo do Risco sobre o custo por
unidade, com as folgas calibradas; se nenhum disparar em `horizonte` candles,
vende no fechamento do ultimo. Taxa e deslizamento do paper trading
(`TradingSettings.paper_fee_pct` e `paper_slippage_pct`) nas duas pontas. Sem
candles suficientes, a entrada fica "em aberto", com o resultado ate o ultimo
fechamento conhecido.

**Silencios.** Dois tipos, derivados do proprio registro (o alerta de silencio do
CRYP-104 reaproveita a regra):

- `dado`: candles que deviam ter fechado e nao chegaram (nenhum par gravou
  aquele `open_time`): o coletor de mercado parou, ou o sistema estava desligado;
- `motor`: candle gravado que nenhuma estrategia avaliou, depois que o registro
  comecou: o agente de estrategia parou com o dado chegando.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Protocol

from .backtest.protecao import FOLGAS_PADRAO, FolgasDeProtecao, saida_de_protecao

#: Grupos de "E se tivesse comprado?", na ordem da tela.
GRUPOS_E_SE = ("janela_estreita", "risco", "perto")

#: Saidas possiveis de uma entrada simulada.
SAIDA_STOP = "stop"
SAIDA_ALVO = "alvo"
SAIDA_TETO = "teto"
SAIDA_EM_ABERTO = "em_aberto"
SAIDA_SEM_CANDLES = "sem_candles"

#: Saidas que encerram a entrada (o resultado nao muda mais).
ENCERRADAS = (SAIDA_STOP, SAIDA_ALVO, SAIDA_TETO)


class CandleOHLC(Protocol):
    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True)
class Premissas:
    """O que a simulacao supoe; vai inteiro para a resposta, para a tela mostrar."""

    taxa: Decimal
    """Fracao por ponta (0.001 = 0,1%)."""
    deslizamento: Decimal
    stop: Decimal
    """Fracao abaixo do custo por unidade (0.03 = 3%)."""
    alvo: Decimal
    horizonte: int
    """Teto em candles depois do candle do gatilho."""
    folgas: FolgasDeProtecao = FOLGAS_PADRAO


@dataclass(frozen=True)
class Desfecho:
    saida: str
    """stop | alvo | teto | em_aberto | sem_candles"""
    preco_entrada: Decimal
    """Preenchimento da compra: fechamento do gatilho mais o deslizamento."""
    preco_saida: Decimal | None
    """Preenchimento da venda, ja com deslizamento (ou o fechamento, em aberto)."""
    candle_saida: datetime | None
    """`open_time` do candle em que saiu (ou do ultimo conhecido, em aberto)."""
    candles: int
    """Candles percorridos depois do gatilho."""
    resultado_pct: float | None
    """Resultado liquido das taxas, em % do custo."""


def simular_entrada(fechamento: Decimal, seguintes: Sequence[CandleOHLC], p: Premissas) -> Desfecho:
    """Compra no `fechamento` do gatilho e caminha pelos candles `seguintes`.

    `seguintes` sao os candles fechados DEPOIS do gatilho, em ordem; so os
    primeiros `p.horizonte` contam. O custo por unidade inclui a taxa de compra,
    e stop e alvo saem dele (como no backtest, sobre o medio com taxa).
    """
    um = Decimal(1)
    entrada = fechamento * (um + p.deslizamento)
    custo = entrada * (um + p.taxa)
    stop = custo * (um - p.stop)
    alvo = custo * (um + p.alvo)

    janela = list(seguintes[: p.horizonte])
    if not janela:
        return Desfecho(SAIDA_SEM_CANDLES, entrada, None, None, 0, None)

    saida, bruto, ultimo, andados = None, None, janela[-1], len(janela)
    for indice, candle in enumerate(janela, start=1):
        disparo = saida_de_protecao(candle.open, candle.high, candle.low, stop, alvo, p.folgas)
        if disparo is not None:
            saida, bruto = disparo
            ultimo, andados = candle, indice
            break
    if saida is None:
        saida = SAIDA_TETO if len(janela) >= p.horizonte else SAIDA_EM_ABERTO
        bruto = ultimo.close

    venda = bruto * (um - p.deslizamento)
    liquido = venda * (um - p.taxa)
    resultado = float((liquido / custo - um) * 100)
    return Desfecho(saida, entrada, venda, ultimo.open_time, andados, resultado)


@dataclass(frozen=True)
class ResumoDoGrupo:
    total: int
    encerradas: int
    em_aberto: int
    sem_candles: int
    positivas: int
    """Encerradas com resultado > 0."""
    negativas: int
    por_saida: dict[str, int]
    media_pct: float | None
    """Media das encerradas."""
    media_em_aberto_pct: float | None
    melhor_pct: float | None
    pior_pct: float | None


def resumir(desfechos: Sequence[Desfecho]) -> ResumoDoGrupo:
    encerrados = [d for d in desfechos if d.saida in ENCERRADAS]
    abertos = [d for d in desfechos if d.saida == SAIDA_EM_ABERTO]
    resultados = [d.resultado_pct for d in encerrados if d.resultado_pct is not None]
    parciais = [d.resultado_pct for d in abertos if d.resultado_pct is not None]
    return ResumoDoGrupo(
        total=len(desfechos),
        encerradas=len(encerrados),
        em_aberto=len(abertos),
        sem_candles=sum(1 for d in desfechos if d.saida == SAIDA_SEM_CANDLES),
        positivas=sum(1 for r in resultados if r > 0),
        negativas=sum(1 for r in resultados if r <= 0),
        por_saida={s: sum(1 for d in encerrados if d.saida == s) for s in ENCERRADAS},
        media_pct=sum(resultados) / len(resultados) if resultados else None,
        media_em_aberto_pct=sum(parciais) / len(parciais) if parciais else None,
        melhor_pct=max(resultados) if resultados else None,
        pior_pct=min(resultados) if resultados else None,
    )


# ---------------------------------------------------------------------------
# Silencios
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Silencio:
    tipo: str
    """dado | motor"""
    inicio: datetime
    """`open_time` do primeiro candle que faltou (ou que nao foi avaliado)."""
    fim: datetime
    """Fechamento do ultimo candle do trecho (ou o fim do periodo, em curso)."""
    candles: int
    em_curso: bool


def folga_de_chegada(passo: timedelta) -> timedelta:
    """Quanto o candle pode demorar, depois de fechar, para chegar e ser avaliado.

    O coletor le a exchange a cada minuto e o agente avalia logo depois: um
    candle de 1d que ainda nao apareceu 15 min depois do fechamento e silencio; o
    de 1m tem 1 min.
    """
    return min(passo, timedelta(minutes=15))


def silencios_de_dado(
    tempos: Sequence[datetime], passo: timedelta, inicio: datetime, fim: datetime
) -> list[Silencio]:
    """Trechos sem candle: buracos entre `open_time` gravados e o rabo ate `fim`.

    `tempos`: os `open_time` distintos (qualquer par) no timeframe, em ordem, ja
    recortados no periodo. Um buraco antes do primeiro candle do periodo nao e
    medido: sem o candle anterior, nao ha como saber se o sistema ja existia.
    """
    saida: list[Silencio] = []
    for anterior, seguinte in pairwise(tempos):
        faltam = round((seguinte - anterior) / passo) - 1
        if faltam > 0:
            saida.append(Silencio("dado", anterior + passo, seguinte, faltam, False))
    if tempos:
        # O proximo candle esperado depois do ultimo gravado ja devia ter chegado?
        esperado = tempos[-1] + passo
        fechados = int((fim - folga_de_chegada(passo) - esperado) / passo)
        if fechados > 0:
            saida.append(Silencio("dado", esperado, fim, fechados, True))
    return [s for s in saida if s.fim > inicio]


def silencios_de_motor(
    tempos: Sequence[datetime],
    avaliados: set[datetime],
    passo: timedelta,
    desde: datetime | None,
    fim: datetime,
) -> list[Silencio]:
    """Trechos de candles gravados que nenhuma estrategia avaliou.

    So conta a partir de `desde` (o primeiro candle avaliado do registro): antes
    disso o registro nao existia, e todo candle pareceria "nao avaliado". O
    candle mais novo so conta depois da folga de chegada -- a avaliacao pode
    estar em curso. Um buraco de dado separa trechos (ali o silencio e do dado);
    o trecho termina no fechamento do ultimo candle nao avaliado e esta "em
    curso" se chega ao candle mais novo.
    """
    if desde is None:
        return []
    folga = folga_de_chegada(passo)
    contaveis = [t for t in tempos if t >= desde and t + passo + folga <= fim]
    saida: list[Silencio] = []
    trecho: list[datetime] = []

    def fechar(em_curso: bool) -> None:
        if trecho:
            saida.append(Silencio("motor", trecho[0], trecho[-1] + passo, len(trecho), em_curso))
            trecho.clear()

    for tempo in contaveis:
        if tempo in avaliados:
            fechar(em_curso=False)
            continue
        if trecho and tempo != trecho[-1] + passo:
            fechar(em_curso=False)
        trecho.append(tempo)
    # Sobrou trecho no fim: nada avaliado desde entao, o silencio continua.
    fechar(em_curso=True)
    return saida
