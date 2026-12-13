"""Fonte de dados on-chain (MVRV Z-Score, calculado da Coin Metrics), com cache no banco.

Diferente do OHLCV, este dado **nao vem da exchange**: depende de um provedor
externo que pode sair do ar, mudar formato ou limitar acesso. Duas consequencias
que moldaram o desenho:

1. **Cache em banco.** A serie e diaria e imutavel no passado, entao buscar uma
   vez e guardar e correto -- e permite backtest sem depender da rede.
2. **Falha nao bloqueia negociacao.** Se o provedor cair, o filtro de regime
   simplesmente nao se aplica e o sistema volta a se comportar como antes,
   registrando um alerta. Essa e a unica excecao ao "falhar fechado" do projeto,
   e a razao e concreeta: sem o dado, o estado alternativo nao e "arriscado", e
   o mesmo estado testado que o sistema teve durante todo o desenvolvimento.
   Travar toda a operacao porque um site de terceiros ficou lento seria uma
   fragilidade nova, nao uma protecao.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

import httpx
import pandas as pd

from .config import Settings
from .db.repositories import OnChainMetricRepository
from .db.session import session_scope
from .indicators.onchain import MvrvReading, mvrv_zscore, zone_by_percentile
from .logging_setup import get_logger

log = get_logger(__name__)

#: Fonte publica das capitalizacoes do Bitcoin: Coin Metrics Community API, sem
#: chave (licenca de uso nao comercial, com atribuicao). O Z-Score nao vem pronto:
#: e calculado aqui (`zscore_da_coinmetrics`) com a capitalizacao de mercado e o
#: MVRV, de onde sai a capitalizacao realizada (`mercado / MVRV`).
#:
#: Ate 13/12/2026 a fonte era o bitcoin-data.com, que desde 11/09/2026 entrega a
#: serie com 7 dias de atraso no plano gratuito (`X-Data-Restricted`,
#: `X-Data-Available-Until`): com `IDADE_MAXIMA_MVRV` de 3 dias, a serie estava
#: sempre "velha" e o filtro nunca agiria. A Coin Metrics publica o dia D em D+1,
#: e o Z-Score calculado dela bate com o do bitcoin-data.com (correlacao 1,0 em
#: 1455 dias, diferenca media 0,002). CRYP-120.
MVRV_URL = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
MVRV_PARAMS = {
    "assets": "btc",
    "metrics": "CapMrktCurUSD,CapMVRVCur",
    "frequency": "1d",
    # O desvio do Z-Score e expansivo (toda a historia ate cada ponto): baixar
    # menos que a serie inteira mudaria todos os valores.
    "start_time": "2010-01-01",
    "page_size": "10000",
}

#: Paginas no maximo por busca. A serie diaria desde 2010 cabe numa so; o limite
#: existe para um `next_page_url` em laco nao prender a busca.
MAX_PAGINAS_MVRV = 5

#: Primeiro dia guardado. O percentil do filtro compara com TODOS os pontos em
#: cache, e o 0,40 da D14 foi calibrado na janela que o bitcoin-data.com dava
#: (desde 08/09/2022). Inicio fixo, igual em dev e producao, mantem o percentil
#: com o mesmo sentido; a janela cresce dia a dia (decisao do Paulo, 13/12/2026).
INICIO_DA_SERIE_MVRV = date(2022, 9, 8)

METRIC_MVRV = "mvrv_zscore"

#: A serie e diaria: rebuscar mais de uma vez ao dia e desperdicio.
REFRESH_INTERVAL = timedelta(hours=12)

#: Idade maxima do ultimo ponto para ele ainda valer como "o mercado de agora".
#: O ponto do dia D so sai depois do fim de D (e o provedor publica horas
#: depois), entao na manha de D+1 o mais novo e o de D-1: 2 dias pela data. Tres
#: dias de folga cobrem um atraso do provedor sem deixar semanas passarem.
IDADE_MAXIMA_MVRV = timedelta(days=3)


class OnChainProvider:
    """Busca e cacheia metricas on-chain."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._last_fetch: datetime | None = None
        self._velho_avisado = False
        """O `onchain.mvrv_stale` ja saiu neste episodio de serie envelhecida."""
        self.ultima_busca: dict[str, object] | None = None
        """A ultima ida ao provedor: `{"em", "ok", "erro"}` (a tela Status le daqui,
        sem chamar o provedor de novo: a API gratuita tem cota baixa por hora)."""

    async def refresh_mvrv(self, force: bool = False) -> int:
        """Baixa a serie e grava o que ainda nao existe. Devolve quantos pontos novos."""
        now = datetime.now(UTC)
        if (
            not force
            and self._last_fetch is not None
            and now - self._last_fetch < REFRESH_INTERVAL
        ):
            return 0

        try:
            async with httpx.AsyncClient(timeout=30) as http:
                linhas = await _baixar_coinmetrics(http)
        except Exception as exc:
            log.error("onchain.mvrv_fetch_failed", error=str(exc), url=MVRV_URL)
            self.ultima_busca = {"em": now, "ok": False, "erro": str(exc) or type(exc).__name__}
            return 0

        pontos = [(d, v) for d, v in zscore_da_coinmetrics(linhas) if d >= INICIO_DA_SERIE_MVRV]

        if not pontos:
            log.error("onchain.mvrv_empty_payload", url=MVRV_URL)
            self.ultima_busca = {"em": now, "ok": False, "erro": "resposta sem pontos validos"}
            return 0

        async with session_scope(self._settings) as session:
            # Substitui o que ja existe: a serie antiga veio do bitcoin-data.com, e
            # uma serie com duas fontes misturadas daria percentis de nenhuma das duas.
            novos = await OnChainMetricRepository(session).replace_many(METRIC_MVRV, pontos)

        self._last_fetch = now
        self.ultima_busca = {"em": now, "ok": True, "erro": None}
        log.info(
            "onchain.mvrv_refreshed",
            pontos=len(pontos),
            novos=novos,
            primeiro=str(pontos[0][0]),
            ultimo=str(pontos[-1][0]),
            valor_atual=pontos[-1][1],
        )
        return novos

    async def mvrv_series(self) -> list[tuple[date, float]]:
        async with session_scope(self._settings) as session:
            return await OnChainMetricRepository(session).series(METRIC_MVRV)

    async def mvrv_reading(self, moment: datetime | None = None) -> MvrvReading | None:
        """Leitura interpretada na data pedida (ou a mais recente disponivel).

        Devolve `None` quando nao ha dado -- e o chamador precisa tratar isso
        como "sem filtro", nao como "bloqueado".

        O percentil e calculado **apenas com o passado** em relacao ao momento
        pedido. Usar a serie inteira daria ao backtest conhecimento do futuro: um
        Z-Score de 3,0 em 2023 pareceria mediano por causa de valores que so
        aconteceriam em 2025.

        E o ultimo ponto precisa ser RECENTE (`IDADE_MAXIMA_MVRV`). Sem limite,
        com o provedor fora do ar (ou `mvrv_empty_payload`) por 3 semanas, o
        ultimo percentil em cache (0,85) seguia valendo: o Risk recusava toda
        compra com "mercado caro" sem o aviso `risk.mvrv_unavailable`, e o
        percentil baixo congelado deixava comprar num mercado que esquentou
        (auditoria de 09/11/2026, dados M3). Dado velho que parece atual e pior
        que dado nenhum: velho vira `None`, e o filtro se desliga de forma visivel.
        """
        serie = await self.mvrv_series()
        alvo = moment or datetime.now(UTC)
        passado = sorted((d, v) for d, v in serie if d <= _dia_utc(alvo))
        if passado:
            idade = _dia_utc(alvo) - passado[-1][0]
            if idade > IDADE_MAXIMA_MVRV:
                if not self._velho_avisado:
                    # Um aviso por episodio: o Risk le isto a cada lote de sinais.
                    self._velho_avisado = True
                    log.error(
                        "onchain.mvrv_stale",
                        ultimo_ponto=str(passado[-1][0]),
                        idade_dias=idade.days,
                        limite_dias=IDADE_MAXIMA_MVRV.days,
                        detail="filtro de regime desligado ate o provedor voltar",
                    )
                return None
            self._velho_avisado = False
        return reading_from_series(serie, alvo)

    async def ultimo_ponto_mvrv(self) -> date | None:
        """Data do ponto mais novo em cache, para o aviso de serie envelhecida."""
        serie = await self.mvrv_series()
        return serie[-1][0] if serie else None


async def _baixar_coinmetrics(http: httpx.AsyncClient) -> list[dict]:
    """Todas as linhas diarias da Coin Metrics, seguindo a paginacao."""
    linhas: list[dict] = []
    url: str | None = MVRV_URL
    params: dict[str, str] | None = MVRV_PARAMS
    for _ in range(MAX_PAGINAS_MVRV):
        response = await http.get(url, params=params)
        response.raise_for_status()
        corpo = response.json()
        linhas.extend(corpo.get("data") or [])
        url = corpo.get("next_page_url")
        params = None  # a proxima pagina ja traz os parametros na URL
        if not url:
            return linhas
    # Historia cortada daria outro desvio e, portanto, outro Z-Score em todo dia.
    raise RuntimeError(f"serie da Coin Metrics passou de {MAX_PAGINAS_MVRV} paginas")


def zscore_da_coinmetrics(linhas: list[dict]) -> list[tuple[date, float]]:
    """MVRV Z-Score diario a partir das linhas da Coin Metrics, sem rede e sem banco.

    Capitalizacao realizada = capitalizacao de mercado / MVRV. O Z-Score usa o
    desvio expansivo de `mvrv_zscore`, a definicao original e a dos graficos
    publicados. Linha malformada e pulada: um ponto ruim nao invalida a serie.
    Valores com 4 casas, como a fonte anterior gravava.
    """
    dias: dict[date, tuple[float, float]] = {}
    for row in linhas if isinstance(linhas, list) else []:
        try:
            dia = datetime.strptime(str(row["time"])[:10], "%Y-%m-%d").date()
            mercado = float(row["CapMrktCurUSD"])
            mvrv = float(row["CapMVRVCur"])
        except (KeyError, TypeError, ValueError):
            continue
        if mercado <= 0 or mvrv <= 0 or not math.isfinite(mercado) or not math.isfinite(mvrv):
            continue
        dias[dia] = (mercado, mercado / mvrv)
    if not dias:
        return []
    ordem = sorted(dias)
    mercado_s = pd.Series([dias[d][0] for d in ordem])
    realizado_s = pd.Series([dias[d][1] for d in ordem])
    z = mvrv_zscore(mercado_s, realizado_s)
    return [
        (dia, round(float(valor), 4))
        for dia, valor in zip(ordem, z, strict=True)
        if math.isfinite(valor)
    ]


def reading_from_series(
    serie: list[tuple[date, float]], moment: datetime
) -> MvrvReading | None:
    """Versao pura, para backtest: sem banco e sem rede.

    Recebe a serie ja carregada e respeita o mesmo cuidado com o futuro -- so
    usa pontos anteriores ou iguais ao momento avaliado.

    Nao aplica `IDADE_MAXIMA_MVRV`: a serie historica do backtest e diaria e
    completa, e quem precisa do limite e a leitura ao vivo (`mvrv_reading`).

    Ordena a serie em vez de supor que ela chega ordenada: `passado[-1]` e "o
    ponto mais novo" so numa lista em ordem, e uma serie montada a mao (teste,
    backtest com fonte trocada) daria o percentil de um dia qualquer.
    """
    alvo = _dia_utc(moment)
    passado = sorted((d, v) for d, v in serie if d <= alvo)
    if not passado:
        return None
    return zone_by_percentile(passado[-1][1], [v for _, v in passado])


def _dia_utc(moment: datetime) -> date:
    """O dia UTC do instante: a serie e por dia UTC.

    `moment.date()` sem normalizar pega o dia do fuso do objeto: 22:00 de D em
    Brasilia ja e D+1 em UTC. Instante sem fuso e tratado como UTC, a convencao
    do projeto.
    """
    if moment.tzinfo is None:
        return moment.date()
    return moment.astimezone(UTC).date()
