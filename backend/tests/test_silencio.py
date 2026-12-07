"""Alerta de silencio do motor (CRYP-104).

O sistema ficou semanas sem operar e ninguem sabia se era defeito; em 28/10 ficou
sete dias parado sem aviso. Estes testes provocam os dois silencios que sao
defeito -- nenhum candle novo, e candle chegando sem avaliacao -- e a volta do
fluxo, e provam o que o projeto ja pagou caro para aprender: um aviso por
episodio, nao um por ciclo (o watchdog chegou a 1.440 por dia). Tambem: o prazo
mudado pela tela Configuracoes vale na hora, a carencia depois de subir, a pausa
que nao alerta, o reinicio no meio do episodio, e o alerta no feed de atividade e
no historico de silencios do Radar, com o filtro por periodo.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from helpers import make_candles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from crypto_traders.agents.orchestrator import Orchestrator
from crypto_traders.api.app import create_app
from crypto_traders.bus import InMemoryEventBus, Topics
from crypto_traders.config import Settings, TradingSettings
from crypto_traders.db import models as orm
from crypto_traders.db.repositories import CandleRepository, StrategyEvaluationRepository
from crypto_traders.db.session import dispose_engine, init_db, session_scope
from crypto_traders.silencio import (
    ACOES,
    CARENCIA,
    Estado,
    VigiaDoSilencio,
    diagnosticar,
    duracao,
    folga_do_alerta,
    passo_do,
    prazo_do_alerta,
)

DIA = timedelta(days=1)
T0 = datetime(2026, 12, 1, tzinfo=UTC)
"""`open_time` do primeiro candle 1d dos testes."""
PADRAO = TradingSettings().radar_silence_slack_pct


# ---------------------------------------------------------------------------
# O prazo: um candle mais a folga (decisao do Paulo, 07/12/2026)
# ---------------------------------------------------------------------------
class TestPrazo:
    @pytest.mark.parametrize(
        ("timeframe", "esperado"),
        [
            ("1d", timedelta(hours=26)),
            ("4h", timedelta(hours=4, minutes=20)),
            ("1h", timedelta(hours=1, minutes=15)),
            ("15m", timedelta(minutes=30)),
            ("1m", timedelta(minutes=16)),
        ],
    )
    def test_um_candle_mais_um_doze_avos_com_piso_de_15_min(self, timeframe, esperado):
        prazo = prazo_do_alerta(passo_do(timeframe), PADRAO)
        # 8,34% e o "1/12" que o Paulo viu na tela: 6 s a mais em 26 h.
        assert abs(prazo - esperado) < timedelta(seconds=10)

    def test_padrao_no_banco_e_2_horas_no_1d(self):
        assert Decimal("8.34") == PADRAO
        assert duracao(folga_do_alerta(DIA, PADRAO)) == "2 h"
        assert duracao(prazo_do_alerta(DIA, PADRAO)) == "26 h"
        assert duracao(timedelta(days=2, hours=3)) == "2 d 3 h"

    def test_folga_zero_fica_no_piso(self):
        assert folga_do_alerta(DIA, Decimal("0")) == timedelta(minutes=15)

    def test_campo_validado(self):
        with pytest.raises(ValueError):
            TradingSettings(radar_silence_slack_pct=Decimal("-1"))
        with pytest.raises(ValueError):
            TradingSettings(radar_silence_slack_pct=Decimal("101"))


class TestDiagnostico:
    PRAZO = prazo_do_alerta(DIA, PADRAO)
    ULTIMO = T0 + 2 * DIA  # fecha em T0 + 3d

    def _d(self, agora, candle=ULTIMO, avaliado=ULTIMO):
        return diagnosticar(agora, DIA, self.PRAZO, candle, avaliado)

    def test_dentro_do_prazo_e_ok(self):
        assert self._d(T0 + 3 * DIA + timedelta(hours=25, minutes=59)).estado is Estado.OK

    def test_candle_atrasado_alem_do_prazo(self):
        d = self._d(T0 + 3 * DIA + timedelta(hours=26, minutes=1))
        assert d.estado is Estado.SEM_CANDLE and d.referencia == T0 + 3 * DIA

    def test_candle_chega_e_ninguem_avalia(self):
        agora = T0 + 4 * DIA + timedelta(hours=3)
        d = self._d(agora, candle=T0 + 3 * DIA, avaliado=T0 + DIA)
        assert d.estado is Estado.SEM_AVALIACAO and d.referencia == T0 + 2 * DIA

    def test_avaliacao_em_curso_do_candle_novo_nao_e_silencio(self):
        # O candle de T0+3d acabou de chegar; o avaliado ainda e o anterior.
        agora = T0 + 4 * DIA + timedelta(minutes=5)
        assert self._d(agora, candle=T0 + 3 * DIA).estado is Estado.OK

    def test_candle_parado_vence_avaliacao_parada(self):
        agora = T0 + 9 * DIA
        assert self._d(agora, avaliado=T0).estado is Estado.SEM_CANDLE

    def test_banco_vazio(self):
        assert self._d(T0, candle=None, avaliado=None).estado is Estado.SEM_CANDLE
        assert self._d(T0 + 3 * DIA, avaliado=None).estado is Estado.SEM_AVALIACAO


# ---------------------------------------------------------------------------
# Bancada: banco SQLite e Postgres, candles 1d, relogio da carencia na mao
# ---------------------------------------------------------------------------
@pytest.fixture(params=["sqlite", "postgres"])
async def cfg(request, settings):
    """O banco da suite (SQLite) e, com POSTGRES_TEST_URL, um Postgres descartavel."""
    if request.param == "sqlite":
        settings.with_business_config(
            settings.trading.model_copy(update={"timeframe": "1d"}), settings.risk
        )
        yield settings
    else:
        base_url = os.environ.get("POSTGRES_TEST_URL")
        if not base_url:
            pytest.skip("POSTGRES_TEST_URL nao definida")
        base = make_url(base_url)
        nome = f"crypto_t_{uuid.uuid4().hex[:8]}"
        admin = create_async_engine(base, isolation_level="AUTOCOMMIT")
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{nome}"'))
        try:
            await dispose_engine()
            alvo = Settings(
                database_url=base.set(database=nome).render_as_string(hide_password=False),
                trading=settings.trading.model_copy(update={"timeframe": "1d"}),
                risk=settings.risk,
            )
            await init_db(alvo)
            yield alvo
        finally:
            await dispose_engine()
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{nome}" WITH (FORCE)'))
            await admin.dispose()
    for tarefa in ESCUTAS:
        tarefa.cancel()
    ESCUTAS.clear()


ESCUTAS: list[asyncio.Task] = []


class Relogio:
    """O monotonico da carencia, adiantado pelo teste."""

    def __init__(self) -> None:
        self.agora = 0.0

    def __call__(self) -> float:
        return self.agora

    def passar_carencia(self) -> None:
        self.agora += CARENCIA.total_seconds() + 1


async def _escuta(bus: InMemoryEventBus) -> list[dict]:
    recebidos: list[dict] = []

    async def escutar() -> None:
        async for alerta in bus.subscribe(Topics.ALERTS):
            recebidos.append(alerta)

    ESCUTAS.append(asyncio.get_running_loop().create_task(escutar()))
    await asyncio.sleep(0)
    return recebidos


async def _vigia(cfg) -> tuple[VigiaDoSilencio, Relogio, list[dict]]:
    bus = InMemoryEventBus()
    await bus.start()
    recebidos = await _escuta(bus)
    relogio = Relogio()
    vigia = VigiaDoSilencio(cfg, bus, relogio=relogio)
    relogio.passar_carencia()
    return vigia, relogio, recebidos


async def _candles(cfg, *indices: int, symbol: str = "BTC/USDT") -> None:
    async with session_scope(cfg) as session:
        await CandleRepository(session).upsert_many(
            [
                c
                for i, c in enumerate(make_candles([100.0] * (max(indices) + 1), symbol=symbol,
                                                   timeframe="1d", start=T0))
                if i in indices
            ]
        )


async def _avaliacoes(cfg, *indices: int) -> None:
    async with session_scope(cfg) as session:
        await StrategyEvaluationRepository(session).save_many(
            [
                {
                    "exchange": "binance",
                    "symbol": "BTC/USDT",
                    "timeframe": "1d",
                    "strategy": "ma_crossover",
                    "candle_time": T0 + DIA * i,
                    "evaluated_at": T0 + DIA * (i + 1) + timedelta(minutes=1),
                    "result": "sem_gatilho",
                    "indicators": {},
                    "detail": "longe do gatilho",
                }
                for i in indices
            ]
        )


async def _registros(cfg) -> list[orm.AuditLog]:
    async with session_scope(cfg) as session:
        stmt = select(orm.AuditLog).where(orm.AuditLog.action.in_(ACOES)).order_by(orm.AuditLog.id)
        return list((await session.execute(stmt)).scalars().all())


async def _esperar(recebidos: list, n: int) -> None:
    for _ in range(200):
        if len(recebidos) >= n:
            return
        await asyncio.sleep(0.005)


def _h(horas: float, base: datetime = T0 + 3 * DIA) -> datetime:
    """Horas depois do fechamento do candle de T0+2d (o mais novo da bancada)."""
    return base + timedelta(hours=horas)


# ---------------------------------------------------------------------------
# Provocar o silencio e a volta
# ---------------------------------------------------------------------------
class TestSemCandle:
    async def test_um_aviso_ao_parar_nenhum_repetido_e_um_ao_voltar(self, cfg):
        await _candles(cfg, 0, 1, 2)
        await _avaliacoes(cfg, 0, 1, 2)
        vigia, _, recebidos = await _vigia(cfg)

        assert await vigia.conferir(agora=_h(25)) is None  # dentro das 26 h
        assert await vigia.conferir(agora=_h(26.1)) is Estado.SEM_CANDLE
        # Ciclo a ciclo, por horas: nenhum aviso a mais.
        for horas in (26.2, 27, 30, 40):
            assert await vigia.conferir(agora=_h(horas)) is None
        registros = await _registros(cfg)
        assert [r.action for r in registros] == ["silence_no_candles"]
        assert registros[0].after["timeframe"] == "1d"
        assert registros[0].after["prazo_segundos"] == pytest.approx(26 * 3600, abs=10)
        assert "Nenhum candle 1d novo desde o que fechou em 03/12 21:00 (Brasilia)" in (
            registros[0].detail
        )
        await _esperar(recebidos, 1)
        assert [(a["type"], a["title"]) for a in recebidos] == [
            ("silence_no_candles", "Motor sem candle novo")
        ]
        assert recebidos[0]["message"] == registros[0].detail

        # O coletor volta: candle de T0+3d (e a avaliacao dele).
        await _candles(cfg, 3)
        await _avaliacoes(cfg, 3)
        # O candle novo fechou em _h(24): o prazo dele corre ate _h(50).
        assert await vigia.conferir(agora=_h(41)) is Estado.OK
        assert await vigia.conferir(agora=_h(42)) is None
        registros = await _registros(cfg)
        assert [r.action for r in registros] == ["silence_no_candles", "silence_resolved"]
        assert "voltou a receber candles" in registros[1].detail
        assert "estava sem candle novo" in registros[1].detail
        assert registros[1].before["estado"] == "sem_candle"
        await _esperar(recebidos, 2)
        assert recebidos[1]["type"] == "silence_resolved"

    async def test_um_par_parado_com_outros_chegando_nao_e_silencio(self, cfg):
        await _candles(cfg, 0, 1, 2)
        await _candles(cfg, 0, 1, 2, 3, 4, symbol="ETH/USDT")
        await _avaliacoes(cfg, 4)
        vigia, _, _ = await _vigia(cfg)
        assert await vigia.conferir(agora=_h(20, T0 + 5 * DIA)) is None

    async def test_banco_sem_candle_nenhum(self, cfg):
        vigia, _, _ = await _vigia(cfg)
        assert await vigia.conferir(agora=_h(0)) is Estado.SEM_CANDLE
        assert "Nenhum candle 1d gravado" in (await _registros(cfg))[0].detail


class TestCandleSemAvaliacao:
    async def test_candles_chegando_e_o_motor_parado(self, cfg):
        await _candles(cfg, 0, 1, 2, 3, 4)
        await _avaliacoes(cfg, 0, 1, 2)
        vigia, _, recebidos = await _vigia(cfg)
        # Avaliado ate o candle de T0+2d (fecha T0+3d); o prazo acaba em T0+4d+2h.
        agora = T0 + 4 * DIA + timedelta(hours=2, minutes=1)
        assert await vigia.conferir(agora=agora) is Estado.SEM_AVALIACAO
        assert await vigia.conferir(agora=agora + timedelta(hours=5)) is None
        registro = (await _registros(cfg))[-1]
        assert registro.action == "silence_no_evaluations"
        assert "nenhuma estrategia avalia desde o candle que fechou em 03/12 21:00" in (
            registro.detail
        )
        await _esperar(recebidos, 1)
        assert recebidos[0]["title"] == "Candles chegando, motor sem avaliar"

        await _avaliacoes(cfg, 3, 4)
        assert await vigia.conferir(agora=agora + timedelta(hours=6)) is Estado.OK
        assert "estava sem avaliacao" in (await _registros(cfg))[-1].detail

    async def test_candles_voltam_e_o_motor_nao_muda_o_tipo_do_aviso(self, cfg):
        await _candles(cfg, 0, 1, 2)
        await _avaliacoes(cfg, 0, 1, 2)
        vigia, _, _ = await _vigia(cfg)
        assert await vigia.conferir(agora=_h(27)) is Estado.SEM_CANDLE
        # Chegam tres candles de uma vez; nenhum avaliado.
        await _candles(cfg, 3, 4, 5)
        assert await vigia.conferir(agora=T0 + 6 * DIA + timedelta(hours=1)) is (
            Estado.SEM_AVALIACAO
        )
        registros = await _registros(cfg)
        assert [r.action for r in registros] == ["silence_no_candles", "silence_no_evaluations"]
        assert registros[1].detail.startswith("Os candles voltaram, mas o motor nao.")


class TestPrazoMudadoPelaTela:
    async def test_folga_maior_pela_tela_adia_o_alerta_e_deixa_rastro(self, cfg):
        """PUT /api/trading/config, o que a tela Configuracoes envia."""
        from crypto_traders.agents.market_data import MarketDataAgent
        from crypto_traders.agents.strategy import StrategyAgent
        from crypto_traders.strategies import build_strategies

        await _candles(cfg, 0, 1, 2)
        await _avaliacoes(cfg, 0, 1, 2)
        orquestrador = Orchestrator(cfg)
        orquestrador.bus = InMemoryEventBus()
        await orquestrador.bus.start()
        orquestrador.strategy = StrategyAgent(
            orquestrador.bus, build_strategies(cfg.trading.strategies), cfg
        )
        orquestrador.market_data = MarketDataAgent(orquestrador.bus, None, cfg)
        app = create_app()
        app.state.settings = cfg
        app.state.orchestrator = orquestrador
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            resposta = await http.put(
                "/api/trading/config",
                json={"radar_silence_slack_pct": "50", "confirm": True},
            )
            assert resposta.status_code == 200, resposta.text
            assert Decimal(resposta.json()["radar_silence_slack_pct"]) == Decimal("50")
            # Fora da faixa: recusado pela validacao.
            ruim = await http.put(
                "/api/trading/config", json={"radar_silence_slack_pct": "150", "confirm": True}
            )
            assert ruim.status_code == 422
            corpo = (await http.get("/api/radar/silencios", params={"days": 30})).json()
            assert corpo["prazo_alerta_segundos"] == 36 * 3600
            # O card do pulso acusa com a mesma folga (12 h = 50% de 1d).
            pulso = (await http.get("/api/radar/pulso")).json()
            assert pulso["folga_alerta_segundos"] == 12 * 3600

        async with session_scope(cfg) as session:
            rastro = (
                await session.execute(
                    select(orm.AuditLog).where(orm.AuditLog.action == "trading_config_updated")
                )
            ).scalars().all()
        assert any("radar_silence_slack_pct" in (r.detail or "") for r in rastro)

        # 1d com 50%: prazo de 36 h. As 30 h o padrao ja teria alertado; agora nao.
        vigia, _, _ = await _vigia(cfg)
        assert await vigia.conferir(agora=_h(30)) is None
        assert await vigia.conferir(agora=_h(36.1)) is Estado.SEM_CANDLE
        assert "Prazo do alerta no 1d: 36 h" in (await _registros(cfg))[0].detail

        # E de volta a 1%: a folga cai no piso de 15 min, sem reiniciar nada.
        cfg.with_business_config(
            cfg.trading.model_copy(update={"radar_silence_slack_pct": Decimal("1")}), cfg.risk
        )
        await _candles(cfg, 3)
        await _avaliacoes(cfg, 3)
        assert await vigia.conferir(agora=T0 + 4 * DIA + timedelta(hours=24)) is Estado.OK
        assert await vigia.conferir(agora=T0 + 5 * DIA + timedelta(minutes=16)) is (
            Estado.SEM_CANDLE
        )


# ---------------------------------------------------------------------------
# O que NAO alerta: carencia, pausa, reinicio no meio do episodio
# ---------------------------------------------------------------------------
class TestSemRuido:
    async def test_carencia_depois_de_subir_da_suspensao_e_do_timeframe(self, cfg):
        await _candles(cfg, 0, 1, 2)
        await _avaliacoes(cfg, 0, 1, 2)
        bus = InMemoryEventBus()
        await bus.start()
        relogio = Relogio()
        vigia = VigiaDoSilencio(cfg, bus, relogio=relogio)
        tarde = _h(40)
        assert await vigia.conferir(agora=tarde) is None  # acabou de subir
        relogio.agora += CARENCIA.total_seconds() - 5
        assert await vigia.conferir(agora=tarde) is None
        relogio.agora += 10
        assert await vigia.conferir(agora=tarde) is Estado.SEM_CANDLE

        # Voltou da suspensao: o coletor busca o atrasado dentro da carencia.
        vigia.conceder_carencia()
        await _candles(cfg, 3)
        await _avaliacoes(cfg, 3)
        assert await vigia.conferir(agora=tarde) is None
        relogio.passar_carencia()
        assert await vigia.conferir(agora=tarde) is Estado.OK

        # Timeframe trocado para 4h: sem candle 4h nenhum, mas so depois da carencia.
        cfg.with_business_config(cfg.trading.model_copy(update={"timeframe": "4h"}), cfg.risk)
        assert await vigia.conferir(agora=tarde) is None
        relogio.passar_carencia()
        assert await vigia.conferir(agora=tarde) is Estado.SEM_CANDLE

    async def test_agente_pausado_nao_alerta_e_a_retomada_ganha_carencia(self, cfg):
        await _candles(cfg, 0, 1, 2)
        await _avaliacoes(cfg, 0)
        vigia, relogio, _ = await _vigia(cfg)
        agora = _h(30)
        # Coletor pausado: sem candle nao e julgado.
        assert await vigia.conferir(julga_candle=False, agora=agora) is None
        # Estrategia pausada (circuit breaker): avaliacao parada nao e julgada.
        meio = T0 + 3 * DIA + timedelta(hours=1)
        assert await vigia.conferir(julga_avaliacao=False, agora=meio) is None
        assert await _registros(cfg) == []
        # Retomados: carencia, e so depois o julgamento.
        assert await vigia.conferir(agora=agora) is None
        relogio.passar_carencia()
        assert await vigia.conferir(agora=agora) is Estado.SEM_CANDLE

    async def test_reinicio_no_meio_do_episodio_nao_repete_e_avisa_a_volta(self, cfg):
        await _candles(cfg, 0, 1, 2)
        await _avaliacoes(cfg, 0, 1, 2)
        primeiro, _, _ = await _vigia(cfg)
        assert await primeiro.conferir(agora=_h(27)) is Estado.SEM_CANDLE

        # Processo novo (reinicio do conteiner, notebook que acordou): o estado
        # vem do `audit_log`.
        segundo, _, recebidos = await _vigia(cfg)
        assert await segundo.conferir(agora=_h(50)) is None
        assert segundo.aberto is not None and segundo.aberto.estado is Estado.SEM_CANDLE
        await _candles(cfg, 3, 4)
        await _avaliacoes(cfg, 3, 4)
        assert await segundo.conferir(agora=T0 + 5 * DIA + timedelta(hours=1)) is Estado.OK
        assert [r.action for r in await _registros(cfg)] == [
            "silence_no_candles",
            "silence_resolved",
        ]
        await _esperar(recebidos, 1)
        assert [a["type"] for a in recebidos] == ["silence_resolved"]

    async def test_sem_episodio_aberto_fluxo_normal_nao_avisa_nada(self, cfg):
        await _candles(cfg, 0, 1, 2)
        await _avaliacoes(cfg, 0, 1, 2)
        vigia, _, _ = await _vigia(cfg)
        for horas in range(0, 26):
            assert await vigia.conferir(agora=_h(horas)) is None
        assert await _registros(cfg) == []


class TestNoOrquestrador:
    async def test_watchdog_respeita_pausa_e_desistencia(self, cfg, monkeypatch):
        """`_conferir_silencio` le o estado dos agentes que o watchdog conhece."""
        from crypto_traders.agents import orchestrator as modulo

        class Agente:
            def __init__(self) -> None:
                self.is_paused = False

        coletor, estrategia = Agente(), Agente()
        orq = Orchestrator(cfg)
        orq.bus = InMemoryEventBus()
        await orq.bus.start()
        monkeypatch.setattr(
            Orchestrator,
            "agents",
            property(lambda self: {"market_data": coletor, "strategy": estrategia}),
        )
        chamadas: list[tuple[bool, bool]] = []

        async def conferir(self, *, julga_candle=True, julga_avaliacao=True, agora=None):
            chamadas.append((julga_candle, julga_avaliacao))

        monkeypatch.setattr(modulo.VigiaDoSilencio, "conferir", conferir)
        await orq._conferir_silencio()
        coletor.is_paused = True
        orq._given_up.add("strategy")
        await orq._conferir_silencio()
        assert chamadas == [(True, True), (False, False)]

    async def test_suspensao_detectada_pelo_watchdog_da_carencia_ao_silencio(self, cfg):
        orq = Orchestrator(cfg)
        orq.bus = InMemoryEventBus()
        await orq.bus.start()
        relogio = Relogio()
        orq._vigia_silencio = VigiaDoSilencio(cfg, orq.bus, relogio=relogio)
        relogio.passar_carencia()
        assert not orq._vigia_silencio.em_carencia
        antes = datetime.now(UTC)
        concedida = await orq._observar_relogio(
            antes, antes + timedelta(hours=3), timedelta(seconds=60)
        )
        assert concedida
        # O laco do watchdog repassa a carencia; aqui, o mesmo que ele faz.
        orq._vigia_silencio.conceder_carencia()
        assert orq._vigia_silencio.em_carencia


# ---------------------------------------------------------------------------
# Onde o Paulo ve: feed de atividade e historico de silencios do Radar
# ---------------------------------------------------------------------------
class TestVisivelNasTelas:
    async def test_feed_e_radar_com_filtro_por_periodo(self, cfg):
        agora = datetime.now(UTC)
        # Um episodio antigo (40 dias), fechado, e um aberto agora.
        async with session_scope(cfg) as session:
            for quando, acao, detalhe in (
                (agora - timedelta(days=40), "silence_no_candles", "antigo"),
                (agora - timedelta(days=39), "silence_resolved", "antigo voltou"),
                (agora - timedelta(hours=2), "silence_no_evaluations", "motor parado"),
            ):
                session.add(
                    orm.AuditLog(
                        timestamp=quando, actor="radar", action=acao, target="1d",
                        before={}, after={"timeframe": "1d"}, detail=detalhe,
                    )
                )
        app = create_app()
        app.state.settings = cfg
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            feed = (await http.get("/api/atividade")).json()
            alertas = [i["data"] for i in feed if i["event"] == "alert"]
            assert alertas[0]["type"] == "silence_no_evaluations"
            assert alertas[0]["title"] == "Candles chegando, motor sem avaliar"
            assert alertas[0]["reason"] == "motor parado"

            curto = (await http.get("/api/radar/silencios", params={"days": 30})).json()
            assert [a["tipo"] for a in curto["alertas"]] == ["silence_no_evaluations"]
            assert curto["alerta_aberto"]["detalhe"] == "motor parado"
            assert curto["prazo_alerta_segundos"] == pytest.approx(26 * 3600, abs=10)
            pulso = (await http.get("/api/radar/pulso")).json()
            assert pulso["folga_alerta_segundos"] == pytest.approx(2 * 3600, abs=10)

            longo = (await http.get("/api/radar/silencios", params={"days": 60})).json()
            assert [a["tipo"] for a in longo["alertas"]] == [
                "silence_no_evaluations",
                "silence_resolved",
                "silence_no_candles",
            ]
            inicio = (agora - timedelta(days=41)).isoformat()
            fim = (agora - timedelta(days=38)).isoformat()
            recorte = (
                await http.get("/api/radar/silencios", params={"start": inicio, "end": fim})
            ).json()
            assert [a["detalhe"] for a in recorte["alertas"]] == ["antigo voltou", "antigo"]

    async def test_episodio_fechado_nao_aparece_como_aberto(self, cfg):
        await _candles(cfg, 0, 1, 2)
        await _avaliacoes(cfg, 0, 1, 2)
        app = create_app()
        app.state.settings = cfg
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            corpo = (await http.get("/api/radar/silencios")).json()
        assert corpo["alerta_aberto"] is None and corpo["alertas"] == []
