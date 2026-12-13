"""MVRV da Coin Metrics (CRYP-120).

Desde 11/09/2026 o bitcoin-data.com entrega a serie com 7 dias de atraso no plano
gratuito. Com `IDADE_MAXIMA_MVRV` de 3 dias a serie estava sempre "velha", e o
filtro de regime nunca agiria. A fonte passou a ser a Coin Metrics Community
API: capitalizacao de mercado e MVRV diarios, de onde o Z-Score e calculado.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta

import httpx
import pandas as pd
import pytest

import crypto_traders.onchain as mod
from crypto_traders.config import Settings
from crypto_traders.db.repositories import OnChainMetricRepository
from crypto_traders.db.session import dispose_engine, init_db, session_scope
from crypto_traders.indicators.onchain import mvrv_zscore
from crypto_traders.onchain import (
    INICIO_DA_SERIE_MVRV,
    METRIC_MVRV,
    OnChainProvider,
    zscore_da_coinmetrics,
)


def _linha(dia: date, mercado: float, mvrv: float) -> dict:
    """Uma linha como a Coin Metrics devolve: numeros em texto, hora em ISO."""
    return {
        "asset": "btc",
        "time": f"{dia.isoformat()}T00:00:00.000000000Z",
        "CapMrktCurUSD": str(mercado),
        "CapMVRVCur": str(mvrv),
    }


def _linhas(inicio: date, dias: int) -> list[dict]:
    return [
        _linha(inicio + timedelta(days=i), 100.0 + 10 * i, 1.0 + 0.01 * i) for i in range(dias)
    ]


class TestZScoreDaCoinMetrics:
    def test_bate_com_a_formula_sobre_mercado_e_realizado(self):
        """Realizado = mercado / MVRV; o Z-Score e o de `mvrv_zscore`."""
        linhas = _linhas(date(2026, 1, 1), 5)
        pontos = zscore_da_coinmetrics(linhas)

        mercado = pd.Series([100.0 + 10 * i for i in range(5)])
        realizado = mercado / pd.Series([1.0 + 0.01 * i for i in range(5)])
        esperado = mvrv_zscore(mercado, realizado)

        assert [d for d, _ in pontos] == [date(2026, 1, 1) + timedelta(days=i) for i in range(1, 5)]
        assert pontos[-1][1] == pytest.approx(round(esperado.iloc[-1], 4))

    def test_primeiro_dia_sem_desvio_fica_de_fora(self):
        assert zscore_da_coinmetrics(_linhas(date(2026, 1, 1), 1)) == []

    def test_ordena_e_pula_linhas_ruins(self):
        """Linha malformada nao derruba a serie; ordem da resposta nao importa."""
        linhas = _linhas(date(2026, 1, 1), 4)
        bagunca = [
            linhas[3],
            {"time": "2026-01-09", "CapMrktCurUSD": "abc", "CapMVRVCur": "1"},
            {"time": "2026-01-10", "CapMVRVCur": "1"},
            _linha(date(2026, 1, 11), 100.0, 0.0),  # MVRV zero: divisao impossivel
            linhas[0],
            linhas[2],
            linhas[1],
        ]
        assert zscore_da_coinmetrics(bagunca) == zscore_da_coinmetrics(linhas)

    def test_resposta_que_nao_e_lista_da_vazio(self):
        assert zscore_da_coinmetrics({"error": "x"}) == []  # type: ignore[arg-type]


class _CoinMetricsFalsa:
    """Transporte httpx que serve as paginas da Coin Metrics, sem rede."""

    def __init__(self, paginas: list[list[dict]], paginas_sem_fim: bool = False) -> None:
        self.paginas = paginas
        self.paginas_sem_fim = paginas_sem_fim
        self.pedidos: list[httpx.URL] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.pedidos.append(request.url)
        n = int(request.url.params.get("pagina", "0"))
        corpo: dict = {"data": self.paginas[min(n, len(self.paginas) - 1)]}
        if self.paginas_sem_fim or n + 1 < len(self.paginas):
            corpo["next_page_url"] = f"{mod.MVRV_URL}?pagina={n + 1}"
        return httpx.Response(200, json=corpo)


@pytest.fixture
def coinmetrics(monkeypatch):
    def instalar(falsa: _CoinMetricsFalsa) -> _CoinMetricsFalsa:
        original = httpx.AsyncClient

        def cliente(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(falsa)
            return original(*args, **kwargs)

        monkeypatch.setattr(mod.httpx, "AsyncClient", cliente)
        return falsa

    return instalar


class TestRefresh:
    async def test_segue_a_paginacao_e_grava_so_desde_o_inicio_da_serie(
        self, settings, coinmetrics
    ):
        antes = _linhas(INICIO_DA_SERIE_MVRV - timedelta(days=5), 5)
        depois = _linhas(INICIO_DA_SERIE_MVRV, 3)
        falsa = coinmetrics(_CoinMetricsFalsa([antes, depois]))

        novos = await OnChainProvider(settings).refresh_mvrv(force=True)

        assert len(falsa.pedidos) == 2
        assert falsa.pedidos[0].params["start_time"] == "2010-01-01"
        serie = await OnChainProvider(settings).mvrv_series()
        assert [d for d, _ in serie] == [INICIO_DA_SERIE_MVRV + timedelta(days=i) for i in range(3)]
        assert novos == 3

    async def test_troca_os_valores_da_fonte_antiga(self, settings, coinmetrics):
        """A serie em cache passa a ser toda da Coin Metrics, sem mistura."""
        dia = INICIO_DA_SERIE_MVRV + timedelta(days=1)
        async with session_scope(settings) as session:
            await OnChainMetricRepository(session).upsert_many(METRIC_MVRV, [(dia, 99.0)])
        coinmetrics(_CoinMetricsFalsa([_linhas(INICIO_DA_SERIE_MVRV - timedelta(days=1), 4)]))

        novos = await OnChainProvider(settings).refresh_mvrv(force=True)

        serie = dict(await OnChainProvider(settings).mvrv_series())
        assert serie[dia] != 99.0
        assert novos == len(serie) - 1, "o dia que ja existia nao conta como novo"

    async def test_paginas_sem_fim_falham_sem_gravar(self, settings, coinmetrics):
        """Historia cortada daria outro desvio e outro Z-Score em todo dia."""
        coinmetrics(_CoinMetricsFalsa([_linhas(INICIO_DA_SERIE_MVRV, 3)], paginas_sem_fim=True))
        provedor = OnChainProvider(settings)

        assert await provedor.refresh_mvrv(force=True) == 0

        assert await provedor.mvrv_series() == []
        assert provedor.ultima_busca is not None
        assert provedor.ultima_busca["ok"] is False
        assert "paginas" in provedor.ultima_busca["erro"]

    async def test_serie_em_dia_vale_para_o_filtro(self, settings, coinmetrics):
        """Com a Coin Metrics o ponto mais novo e o de ontem: dentro dos 3 dias."""
        ontem = datetime.now(UTC).date() - timedelta(days=1)
        coinmetrics(_CoinMetricsFalsa([_linhas(ontem - timedelta(days=9), 10)]))
        provedor = OnChainProvider(settings)

        await provedor.refresh_mvrv(force=True)

        assert await provedor.ultimo_ponto_mvrv() == ontem
        assert await provedor.mvrv_reading() is not None


POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")


@pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL nao definida")
class TestReplaceNoPostgres:
    """O upsert com troca de valor tem um caminho proprio no dialeto de producao."""

    @pytest.fixture
    async def pg(self, postgres_descartavel):
        await dispose_engine()
        configurado = Settings(database_url=postgres_descartavel)
        await init_db(configurado)
        yield configurado
        await dispose_engine()

    async def test_troca_valores_e_conta_so_os_dias_novos(self, pg):
        dias = [INICIO_DA_SERIE_MVRV + timedelta(days=i) for i in range(600)]
        async with session_scope(pg) as session:
            await OnChainMetricRepository(session).upsert_many(METRIC_MVRV, [(dias[0], 99.0)])
        async with session_scope(pg) as session:
            novos = await OnChainMetricRepository(session).replace_many(
                METRIC_MVRV, [(d, float(i)) for i, d in enumerate(dias)]
            )
        async with session_scope(pg) as session:
            serie = await OnChainMetricRepository(session).series(METRIC_MVRV)

        assert novos == 599
        assert len(serie) == 600
        assert serie[0] == (dias[0], 0.0)
