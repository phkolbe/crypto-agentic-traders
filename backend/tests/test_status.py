"""Status page (CRYP-119): `/api/versao`, `/api/status`, manutencao e disponibilidade.

Nenhum teste vai a rede: as sondas (`status.sondar_*`) e o Prometheus
(`status.consultar_prometheus`) sao trocados aqui. A sonda de SMTP e a unica
exercitada de verdade, contra um servidor local de mentira.
"""

from __future__ import annotations

import asyncio
import json
import tomllib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from crypto_traders import __version__
from crypto_traders import status as st
from crypto_traders.api.app import create_app
from crypto_traders.config import Settings
from crypto_traders.db.repositories import AuditLogRepository
from crypto_traders.db.session import session_scope
from crypto_traders.silencio import BRASILIA
from crypto_traders.versao import CHANGELOG, NAO_PUBLICADO, ler_notas, versao_no_ar

RAIZ = Path(__file__).resolve().parents[2]
AGORA = datetime(2026, 12, 13, 15, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fixtures


class Sondas:
    """Sondas de mentira: cada uma responde ok, falha ou demora, e conta as chamadas."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.chamadas: dict[str, int] = {}
        self.falhas: dict[str, Exception] = {}
        for nome in ("banco", "binance", "coinbase", "tls", "smtp", "whatsapp", "redis"):
            monkeypatch.setattr(st, f"sondar_{nome}", self._sonda(nome))

    def _sonda(self, nome: str):
        async def sonda(*_args: Any, **_kwargs: Any) -> str:
            self.chamadas[nome] = self.chamadas.get(nome, 0) + 1
            if nome in self.falhas:
                raise self.falhas[nome]
            return f"{nome} ok"

        return sonda


@pytest.fixture
def sondas(monkeypatch):
    return Sondas(monkeypatch)


class ProvedorFalso:
    def __init__(self, ultimo: date | None, busca: dict | None = None) -> None:
        self._ultimo = ultimo
        self.ultima_busca = busca

    async def ultimo_ponto_mvrv(self) -> date | None:
        return self._ultimo


def _agente(**campos: Any) -> dict[str, Any]:
    base = {
        "state": "running",
        "running": True,
        "paused": False,
        "last_heartbeat": AGORA.isoformat(),
        "stale": False,
        "last_error": None,
        "given_up": False,
    }
    return {**base, **campos}


def _saude(**campos: Any) -> dict[str, Any]:
    base = {
        "mode": "dry_run",
        "exchange": "binance",
        "symbols": ["BTC/USDT"],
        "strategies": ["ma_crossover"],
        "started_at": AGORA.isoformat(),
        "circuit_breaker_active": False,
        "agents": {
            nome: _agente()
            for nome in ("market_data", "strategy", "risk_manager", "execution", "portfolio")
        },
        "tasks": {"watchdog": True, "alert-listener": True, "onchain-refresher": True},
        "alert_delivery": {
            "entregues": 0,
            "falhas": 0,
            "falhas_por_canal": {},
            "ultima_falha": None,
        },
        "instancia_unica": None,
    }
    return {**base, **campos}


class OrquestradorFalso:
    def __init__(self, saude: dict[str, Any], problemas: list[str] | None = None) -> None:
        self.saude = saude
        self.problemas = problemas or []
        hoje = datetime.now(UTC).date()
        self.onchain = ProvedorFalso(
            hoje - timedelta(days=1), {"em": AGORA, "ok": True, "erro": None}
        )
        self.risk_manager = SimpleNamespace(limits=SimpleNamespace(mvrv_max_percentile=0.9))

    async def health(self) -> dict[str, Any]:
        return self.saude

    def vitalidade(self) -> list[str]:
        return self.problemas


@pytest.fixture
async def api(settings, sondas):
    """A API com um orquestrador falso (estado escolhido pelo teste) e sondas falsas."""
    app = create_app()
    app.state.settings = settings
    orquestrador = OrquestradorFalso(_saude())
    app.state.orchestrator = orquestrador
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield SimpleNamespace(http=http, app=app, orq=orquestrador, sondas=sondas)


@pytest.fixture
async def sem_agentes(settings, sondas):
    app = create_app()
    app.state.settings = settings
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


# ---------------------------------------------------------------------------
# Versao: uma fonte so e o contrato comum


def _versao_do_pyproject() -> str:
    return tomllib.loads((RAIZ / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]


def test_a_versao_do_codigo_vem_do_pyproject():
    assert __version__ == _versao_do_pyproject()


def test_a_api_nao_tem_versao_propria():
    """Era `version="0.5.1"` fixo no `app.py`, repetido a cada release."""
    assert create_app().version == __version__
    fonte = (RAIZ / "backend" / "src" / "crypto_traders" / "api" / "app.py").read_text(
        encoding="utf-8"
    )
    assert __version__ not in fonte


def test_o_package_json_acompanha_o_pyproject():
    pacote = json.loads((RAIZ / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert pacote["version"] == _versao_do_pyproject()


def test_versao_em_dev_e_local():
    corpo = versao_no_ar(Settings(environment="dev"))
    assert corpo == {
        "servico": "crypto",
        "versao": "local",
        "commit": None,
        "data_build": None,
        "no_ar_desde": None,
        "ambiente": "dev",
    }


def test_versao_da_imagem_tira_o_v_da_tag():
    corpo = versao_no_ar(
        Settings(
            environment="prd",
            app_versao="v0.6.0",
            app_commit="abc1234",
            app_data_build="2026-12-13T10:00:00Z",
            app_no_ar_desde="2026-12-13T12:00:00Z",
            app_ambiente="producao",
        )
    )
    assert corpo["versao"] == "0.6.0"
    assert corpo["commit"] == "abc1234"
    assert corpo["data_build"] == "2026-12-13T10:00:00Z"
    assert corpo["no_ar_desde"] == "2026-12-13T12:00:00Z"
    assert corpo["ambiente"] == "producao"


async def test_get_versao_responde_no_contrato(sem_agentes):
    resposta = await sem_agentes.get("/api/versao")
    assert resposta.status_code == 200
    assert set(resposta.json()) == {
        "servico",
        "versao",
        "commit",
        "data_build",
        "no_ar_desde",
        "ambiente",
    }
    assert resposta.json()["versao"] == "local"


# ---------------------------------------------------------------------------
# Notas da versao


def test_le_as_secoes_do_changelog():
    notas = ler_notas(
        "# Notas\n\n## [Não publicado]\n\n- item novo\n  continua aqui\n\n"
        "## [0.5.1] — 2026-12-07\n\n### Corrigido\n\n- um\n- dois\n\n"
        "## [0.5.0] - 2026-12-06\n- tres\n"
    )
    assert [(n.versao, n.data) for n in notas] == [
        ("Não publicado", None),
        ("0.5.1", "2026-12-07"),
        ("0.5.0", "2026-12-06"),
    ]
    assert notas[0].itens == ["item novo continua aqui"]
    assert notas[1].itens == ["um", "dois"]


def test_o_changelog_tem_a_versao_do_codigo():
    """Tag sem nota quebra a secao "Notas da versao": a versao do codigo tem de estar la."""
    notas = ler_notas(CHANGELOG.read_text(encoding="utf-8"), limite=100)
    versoes = [n.versao for n in notas]
    assert __version__ in versoes
    assert versoes[0] in (NAO_PUBLICADO, __version__)


# ---------------------------------------------------------------------------
# /api/status


async def test_tudo_bem_e_operacional(api):
    resposta = await api.http.get("/api/status")
    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["estado"] == "operacional", corpo["incidentes"]
    assert corpo["modo"] == "dry_run"
    assert corpo["versao"]["versao"] == "local"
    assert corpo["versao_codigo"] == __version__
    assert corpo["saude"]["mode"] == "dry_run"
    nomes = {s["nome"] for s in corpo["servicos"]}
    assert {"market_data", "execution", "watchdog", "alert-listener"} <= nomes
    deps = {d["nome"]: d for d in corpo["dependencias"]}
    assert deps["binance"]["estado"] == "operacional"
    assert deps["binance"]["latencia_ms"] is not None
    assert deps["mvrv"]["estado"] == "operacional"
    # Sem SMTP nem WhatsApp no ambiente de teste: aparecem, e nao degradam nada.
    assert deps["smtp"]["estado"] == "nao_configurado"
    assert deps["whatsapp"]["estado"] == "nao_configurado"
    assert corpo["notas"], "as notas da versao saem do CHANGELOG.md"
    assert corpo["disponibilidade_configurada"] is False


async def test_sem_chave_da_coinbase_a_tela_diz_que_segue_so_a_binance(api):
    """CRYP-118: sem chave nao e falha. A Coinbase aparece, sem pintar de vermelho."""
    corpo = (await api.http.get("/api/status")).json()
    deps = {d["nome"]: d for d in corpo["dependencias"]}
    assert deps["coinbase"]["estado"] == "nao_configurado"
    assert "segue so a Binance" in deps["coinbase"]["detalhe"]
    assert "coinbase" not in api.sondas.chamadas
    assert corpo["estado"] == "operacional"


class MesaFalsa:
    def __init__(self, **coinbase: Any) -> None:
        self.coinbase = {
            "nome": "coinbase",
            "referencia": False,
            "no_ar": True,
            "motivo_fora": None,
            "taxa": "0.006",
            "origem_da_taxa": "conta",
            "pares_listados": 16,
            "pares_ausentes": [],
            **coinbase,
        }

    def estado(self) -> list[dict[str, Any]]:
        return [{"nome": "binance", "referencia": True, "no_ar": True}, self.coinbase]


def _com_coinbase(api, settings, **estado: Any) -> None:
    from crypto_traders.config import ExchangeCredentials

    settings.coinbase = ExchangeCredentials(api_key="k", api_secret="s")
    api.orq.mesa = MesaFalsa(**estado)


async def test_coinbase_operando_mostra_taxa_da_conta_e_pares(api, settings):
    _com_coinbase(api, settings)
    corpo = (await api.http.get("/api/status")).json()
    coinbase = {d["nome"]: d for d in corpo["dependencias"]}["coinbase"]
    assert coinbase["estado"] == "operacional", coinbase
    assert "taxa 0,600% da conta" in coinbase["detalhe"]
    assert "todos os pares negociados listados" in coinbase["detalhe"]
    assert api.sondas.chamadas["coinbase"] == 1


async def test_coinbase_com_taxa_de_reserva_e_par_ausente_degrada(api, settings):
    _com_coinbase(api, settings, origem_da_taxa="reserva", taxa="0.012", pares_ausentes=["X/USDC"])
    corpo = (await api.http.get("/api/status")).json()
    coinbase = {d["nome"]: d for d in corpo["dependencias"]}["coinbase"]
    assert coinbase["estado"] == "degradado"
    assert "de reserva" in coinbase["detalhe"]
    assert "sem X/USDC (ficam só na Binance)" in coinbase["detalhe"]


async def test_coinbase_fora_da_escolha_diz_o_motivo(api, settings):
    _com_coinbase(api, settings, no_ar=False, motivo_fora="ultimo preco ha 400 s")
    corpo = (await api.http.get("/api/status")).json()
    coinbase = {d["nome"]: d for d in corpo["dependencias"]}["coinbase"]
    assert coinbase["estado"] == "degradado"
    assert "fora da escolha de compras: ultimo preco ha 400 s" in coinbase["detalhe"]


async def test_sem_orquestrador_e_fora(sem_agentes):
    corpo = (await sem_agentes.get("/api/status")).json()
    assert corpo["estado"] == "fora"
    assert corpo["modo"] is None
    assert corpo["incidentes"][0]["tipo"] == "agentes_parados"
    assert corpo["servicos"] == []


async def test_exchange_fora_degrada_e_vira_incidente(api):
    api.sondas.falhas["binance"] = ConnectionError("recusou a conexao")
    corpo = (await api.http.get("/api/status")).json()
    assert corpo["estado"] == "degradado"
    (binance,) = [d for d in corpo["dependencias"] if d["nome"] == "binance"]
    assert binance["estado"] == "fora"
    assert "recusou" in binance["detalhe"]
    (incidente,) = [i for i in corpo["incidentes"] if i["tipo"] == "dependencia_binance"]
    assert incidente["severidade"] == "aviso"


async def test_exchange_fora_em_live_e_critico(api):
    api.orq.saude = _saude(mode="live")
    api.sondas.falhas["binance"] = ConnectionError("fora")
    corpo = (await api.http.get("/api/status")).json()
    (incidente,) = [i for i in corpo["incidentes"] if i["tipo"] == "dependencia_binance"]
    assert incidente["severidade"] == "critico"


async def test_sonda_que_demora_conta_como_fora(api, monkeypatch):
    monkeypatch.setattr(st, "TIMEOUT_S", 0.05)

    async def lenta(*_a: Any) -> str:
        await asyncio.sleep(1)
        return "nunca"

    monkeypatch.setattr(st, "sondar_binance", lenta)
    corpo = (await api.http.get("/api/status")).json()
    (binance,) = [d for d in corpo["dependencias"] if d["nome"] == "binance"]
    assert binance["estado"] == "fora"
    assert "sem resposta" in binance["detalhe"]


async def test_banco_fora_derruba_o_estado(api):
    api.sondas.falhas["banco"] = OSError("conexao recusada")
    corpo = (await api.http.get("/api/status")).json()
    assert corpo["estado"] == "fora"
    assert any(
        i["tipo"] == "dependencia_banco" and i["severidade"] == "critico"
        for i in corpo["incidentes"]
    )


async def test_vitalidade_com_problema_e_fora(api):
    api.orq.problemas = ["execution: tarefa parada"]
    api.orq.saude = _saude(agents={**_saude()["agents"], "execution": _agente(running=False)})
    corpo = (await api.http.get("/api/status")).json()
    assert corpo["estado"] == "fora"
    assert corpo["resumo"] == "O sistema não está protegendo a carteira"
    (execucao,) = [s for s in corpo["servicos"] if s["nome"] == "execution"]
    assert execucao["estado"] == "fora"


async def test_agente_pausado_nao_e_incidente(api):
    api.orq.saude = _saude(agents={**_saude()["agents"], "strategy": _agente(paused=True)})
    corpo = (await api.http.get("/api/status")).json()
    assert corpo["estado"] == "operacional"
    (estrategia,) = [s for s in corpo["servicos"] if s["nome"] == "strategy"]
    assert estrategia["estado"] == "pausado"


async def test_as_dependencias_sao_checadas_no_maximo_a_cada_validade(api):
    await api.http.get("/api/status")
    await api.http.get("/api/status")
    await api.http.get("/api/status")
    assert api.sondas.chamadas["binance"] == 1


async def test_mvrv_com_serie_velha_e_filtro_ligado_degrada(api):
    hoje = datetime.now(UTC).date()
    api.orq.onchain = ProvedorFalso(
        hoje - timedelta(days=10), {"em": AGORA, "ok": False, "erro": "429"}
    )
    corpo = (await api.http.get("/api/status")).json()
    (mvrv,) = [d for d in corpo["dependencias"] if d["nome"] == "mvrv"]
    assert mvrv["estado"] == "degradado"
    assert "429" in mvrv["detalhe"]
    assert corpo["estado"] == "degradado"


async def test_mvrv_velho_com_filtro_desligado_vira_aviso_com_a_data(api):
    """CRYP-120: com o filtro desligado a serie parada nao notifica, mas aparece.

    A serie do bitcoin-data.com ficou "parada" (7 dias de atraso) e so se via na
    linha da dependencia. Agora vira incidente de aviso com a data do ultimo ponto.
    """
    hoje = datetime.now(UTC).date()
    ultimo = hoje - timedelta(days=10)
    api.orq.onchain = ProvedorFalso(ultimo)
    api.orq.risk_manager.limits.mvrv_max_percentile = 1.0
    corpo = (await api.http.get("/api/status")).json()
    (mvrv,) = [d for d in corpo["dependencias"] if d["nome"] == "mvrv"]
    assert mvrv["estado"] == "degradado"
    assert mvrv["conta_no_geral"] is False
    (incidente,) = [i for i in corpo["incidentes"] if i["tipo"] == "serie_mvrv_velha"]
    assert incidente["severidade"] == "aviso"
    assert ultimo.strftime("%d/%m/%Y") in incidente["titulo"]
    assert corpo["estado"] == "degradado"


async def test_mvrv_sem_serie_com_filtro_desligado_tambem_avisa(api):
    api.orq.onchain = ProvedorFalso(None)
    api.orq.risk_manager.limits.mvrv_max_percentile = 1.0
    corpo = (await api.http.get("/api/status")).json()
    (incidente,) = [i for i in corpo["incidentes"] if i["tipo"] == "serie_mvrv_velha"]
    assert "nenhum" in incidente["titulo"]


async def test_mvrv_em_dia_com_filtro_desligado_nao_abre_incidente(api):
    api.orq.risk_manager.limits.mvrv_max_percentile = 1.0
    corpo = (await api.http.get("/api/status")).json()
    assert not [i for i in corpo["incidentes"] if i["tipo"] == "serie_mvrv_velha"]
    assert corpo["estado"] == "operacional"


async def test_mvrv_velho_com_filtro_ligado_nao_duplica_o_incidente(api):
    """Filtro ligado: o incidente da dependencia (e a notificacao) ja cobrem."""
    hoje = datetime.now(UTC).date()
    api.orq.onchain = ProvedorFalso(hoje - timedelta(days=10))
    corpo = (await api.http.get("/api/status")).json()
    tipos = [i["tipo"] for i in corpo["incidentes"]]
    assert "serie_mvrv_velha" not in tipos
    assert "dependencia_mvrv" in tipos


async def test_mvrv_nao_chama_o_provedor(api):
    """So a conexao TLS: a serie inteira so e baixada pelo refresher, a cada 12 h."""
    await api.http.get("/api/status")
    assert api.sondas.chamadas.get("tls") == 1


async def test_smtp_configurado_e_sondado(api, settings):
    settings.smtp_host = "smtp.exemplo.com"
    settings.smtp_username = "quem"
    settings.smtp_password = "segredo"
    corpo = (await api.http.get("/api/status")).json()
    (smtp,) = [d for d in corpo["dependencias"] if d["nome"] == "smtp"]
    assert smtp["estado"] == "operacional"
    assert api.sondas.chamadas["smtp"] == 1
    assert "segredo" not in json.dumps(corpo)


async def test_historico_e_silencio_vem_do_audit_log(api, settings):
    async with session_scope(settings) as session:
        auditoria = AuditLogRepository(session)
        await auditoria.append(action="circuit_breaker_tripped", detail="perda diaria")
        await auditoria.append(action="silence_no_candles", detail="26 h sem candle")
    corpo = (await api.http.get("/api/status")).json()
    titulos = [e["titulo"] for e in corpo["historico"]]
    assert titulos[:2] == ["Motor sem candle novo", "Circuit breaker armado"]
    assert any(i["tipo"] == "silencio" for i in corpo["incidentes"])
    assert corpo["estado"] == "degradado"


# ---------------------------------------------------------------------------
# Funcoes puras: incidentes e historico


def test_falha_de_entrega_recente_e_incidente_e_velha_nao():
    def com_falha(quando: datetime) -> dict[str, Any]:
        return _saude(
            alert_delivery={
                "entregues": 1,
                "falhas": 1,
                "falhas_por_canal": {"email": 1},
                "ultima_falha": {"canal": "email", "detalhe": "535", "quando": quando.isoformat()},
            }
        )

    recente = st.incidentes_abertos(
        com_falha(AGORA - timedelta(hours=2)),
        [],
        [],
        ultimo_silencio=None,
        ultimo_breaker=None,
        agora=AGORA,
    )
    velha = st.incidentes_abertos(
        com_falha(AGORA - timedelta(days=2)),
        [],
        [],
        ultimo_silencio=None,
        ultimo_breaker=None,
        agora=AGORA,
    )
    assert [i.tipo for i in recente] == ["entrega_de_alertas"]
    assert velha == []


def test_circuit_breaker_traz_o_motivo_e_desde_quando():
    linha = SimpleNamespace(
        action="circuit_breaker_tripped", detail="perda diaria", timestamp=AGORA
    )
    (incidente,) = st.incidentes_abertos(
        _saude(circuit_breaker_active=True),
        [],
        [],
        ultimo_silencio=None,
        ultimo_breaker=linha,
        agora=AGORA,
    )
    assert incidente.severidade == "critico"
    assert incidente.detalhe == "perda diaria"
    assert incidente.desde == AGORA


def test_silencio_resolvido_nao_e_incidente():
    linha = SimpleNamespace(action="silence_resolved", detail=None, timestamp=AGORA)
    assert (
        st.incidentes_abertos(
            _saude(), [], [], ultimo_silencio=linha, ultimo_breaker=None, agora=AGORA
        )
        == []
    )


def _linha(action: str, minutos: int, actor: str = "system", detail: str | None = None):
    return SimpleNamespace(
        action=action, actor=actor, detail=detail, timestamp=AGORA + timedelta(minutes=minutos)
    )


def test_historico_mostra_queda_sem_parada_e_esconde_subidas_limpas():
    eventos = st.historico(
        [
            _linha("system_started", 0),
            _linha("system_stopped", 10),
            _linha("system_started", 11),  # limpa: nao entra
            _linha("system_started", 30),  # sem a parada antes: caiu
            _linha("all_agents_paused", 40, actor="watchdog"),
            _linha("all_agents_paused", 50, actor="user"),
        ]
    )
    assert [(e.titulo, e.severidade) for e in eventos] == [
        ("Operação pausada pelo operador", "info"),
        ("Watchdog suspendeu a operação", "critico"),
        ("Subiu de novo sem desligamento limpo", "aviso"),
    ]


# ---------------------------------------------------------------------------
# Manutencao programada


def _janela(inicio_h: float, fim_h: float) -> dict[str, str]:
    agora = datetime.now(UTC)
    return {
        "inicio": (agora + timedelta(hours=inicio_h)).isoformat(),
        "fim": (agora + timedelta(hours=fim_h)).isoformat(),
    }


async def test_agendar_exige_confirmacao(api):
    resposta = await api.http.post(
        "/api/status/manutencoes", json={**_janela(1, 2), "descricao": "trocar o servidor"}
    )
    assert resposta.status_code == 400


@pytest.mark.parametrize(("inicio", "fim"), [(2, 1), (-3, -1)])
async def test_janela_invalida_e_recusada(api, inicio, fim):
    resposta = await api.http.post(
        "/api/status/manutencoes",
        json={**_janela(inicio, fim), "descricao": "x" * 10, "confirm": True},
    )
    assert resposta.status_code == 422


async def test_data_sem_fuso_e_recusada(api):
    resposta = await api.http.post(
        "/api/status/manutencoes",
        json={
            "inicio": "2099-01-01T10:00",
            "fim": "2099-01-01T11:00",
            "descricao": "sem fuso",
            "confirm": True,
        },
    )
    assert resposta.status_code == 422


async def test_agendar_aparece_no_status_e_cancelar_tira(api, settings):
    resposta = await api.http.post(
        "/api/status/manutencoes",
        json={**_janela(-1, 2), "descricao": "  atualizar a imagem  ", "confirm": True},
    )
    assert resposta.status_code == 201, resposta.text
    criada = resposta.json()
    assert criada["descricao"] == "atualizar a imagem"
    assert criada["em_andamento"] is True

    corpo = (await api.http.get("/api/status")).json()
    assert [m["id"] for m in corpo["manutencoes"]] == [criada["id"]]
    assert corpo["historico"][0]["titulo"] == "Manutenção agendada"

    assert (await api.http.delete(f"/api/status/manutencoes/{criada['id']}")).status_code == 400
    cancelar = await api.http.delete(f"/api/status/manutencoes/{criada['id']}?confirm=true")
    assert cancelar.status_code == 204
    again = await api.http.delete(f"/api/status/manutencoes/{criada['id']}?confirm=true")
    assert again.status_code == 404

    corpo = (await api.http.get("/api/status")).json()
    assert corpo["manutencoes"] == []
    async with session_scope(settings) as session:
        acoes = [linha.action for linha in await AuditLogRepository(session).list()]
    assert {"manutencao_agendada", "manutencao_cancelada"} <= set(acoes)


# ---------------------------------------------------------------------------
# Disponibilidade de 90 dias


async def test_sem_prometheus_a_secao_nao_existe(api):
    corpo = (await api.http.get("/api/status/disponibilidade")).json()
    assert corpo == {
        "configurada": False,
        "fonte": None,
        "dias": [],
        "media_pct": None,
        "erro": None,
    }


def test_montar_dias_marca_sem_historico_antes_do_primeiro_dado():
    fins = [datetime(2026, 12, d, tzinfo=BRASILIA) for d in (10, 11, 12, 13)]
    chaves = [int(f.timestamp()) for f in fins]
    ok = {chaves[1]: 288.0, chaves[3]: 144.0}
    n = {chaves[1]: 288.0, chaves[3]: 144.0}
    dias, media = st.montar_dias(ok, n, fins, (date(2026, 12, 13), 12.0, 12.0, 12.0))
    assert [d["pct"] for d in dias] == [None, 100.0, 0.0, 50.0, 100.0]
    assert [d["dia"] for d in dias][:2] == [date(2026, 12, 9), date(2026, 12, 10)]
    # 288 + 0 + 144 + 12 de 288 * 3 + 12 possiveis
    assert media == round((288 + 144 + 12) / (288 * 3 + 12) * 100, 3)


async def test_disponibilidade_consulta_o_prometheus(api, settings, monkeypatch):
    settings.prometheus_url = "http://prometheus.teste:9090"
    consultas: list[tuple[str, dict]] = []

    async def falso(url: str, caminho: str, params: dict) -> dict:
        consultas.append((caminho, params))
        if caminho == "query_range":
            valores = [[params["start"] + 86400 * k, "288"] for k in range(89)]
            return {"status": "success", "data": {"result": [{"values": valores}]}}
        return {"status": "success", "data": {"result": [{"value": [params["time"], "1"]}]}}

    monkeypatch.setattr(st, "consultar_prometheus", falso)
    corpo = (await api.http.get("/api/status/disponibilidade")).json()
    assert corpo["configurada"] is True
    assert len(corpo["dias"]) == 90
    assert corpo["dias"][0]["pct"] == 100.0
    assert 'instance="crypto-local"' in consultas[0][1]["query"]
    assert "crypto_agente_saudavel" in consultas[0][1]["query"]


async def test_prometheus_fora_vira_erro_e_nao_500(api, settings, monkeypatch):
    settings.prometheus_url = "http://prometheus.teste:9090"

    async def falso(*_a: Any) -> dict:
        raise ConnectionError("recusou")

    monkeypatch.setattr(st, "consultar_prometheus", falso)
    corpo = (await api.http.get("/api/status/disponibilidade")).json()
    assert corpo["configurada"] is True
    assert "recusou" in corpo["erro"]


# ---------------------------------------------------------------------------
# Sonda de SMTP de verdade, contra um servidor local


async def _servidor(saudacao: bytes):
    recebido: list[bytes] = []

    async def atender(leitor: asyncio.StreamReader, escritor: asyncio.StreamWriter) -> None:
        escritor.write(saudacao)
        await escritor.drain()
        recebido.append(await leitor.readline())
        escritor.close()

    servidor = await asyncio.start_server(atender, "127.0.0.1", 0)
    porta = servidor.sockets[0].getsockname()[1]
    return servidor, porta, recebido


async def test_smtp_le_a_saudacao_e_sai_sem_login():
    servidor, porta, recebido = await _servidor(b"220 smtp.teste ESMTP\r\n")
    async with servidor:
        detalhe = await st.sondar_smtp("127.0.0.1", porta, tls_implicito=False)
        await asyncio.sleep(0.05)
    assert "220" in detalhe
    assert recebido == [b"QUIT\r\n"], "nada de EHLO, AUTH ou MAIL: so sair"


async def test_smtp_com_saudacao_de_erro_falha():
    servidor, porta, _ = await _servidor(b"554 nao atendo voce\r\n")
    async with servidor:
        with pytest.raises(RuntimeError, match="saudação inesperada"):
            await st.sondar_smtp("127.0.0.1", porta, tls_implicito=False)


# ---------------------------------------------------------------------------
# Postgres de verdade: a migracao 4 e o usuario da aplicacao
# ---------------------------------------------------------------------------
from test_migracoes import POSTGRES_TEST_URL, _banco_v1, _migrar, pg  # noqa: E402, F401

from crypto_traders.db.migracoes import VERSAO_ATUAL  # noqa: E402
from crypto_traders.db.repositories import ManutencaoRepository  # noqa: E402
from crypto_traders.db.session import dispose_engine, init_db  # noqa: E402


@pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL nao definida")
class TestManutencaoNoPostgres:
    async def test_banco_antigo_ganha_a_tabela_e_a_aplicacao_agenda_e_cancela(
        self,
        pg,  # noqa: F811 (a fixture vem de test_migracoes)
    ):
        url, url_app, usuario = pg["dono"], pg["app"], pg["usuario_app"]
        await _banco_v1(url)
        assert await _migrar(url, usuario) == 0
        assert VERSAO_ATUAL >= 4

        # O usuario da aplicacao (nao e dono) agenda, le e cancela.
        cfg = Settings(database_url=url_app)
        await init_db(cfg, migrar=False)
        agora = datetime(2099, 1, 10, 12, tzinfo=UTC)
        try:
            async with session_scope(cfg) as session:
                criada = await ManutencaoRepository(session).agendar(
                    inicio=agora + timedelta(hours=1),
                    fim=agora + timedelta(hours=3),
                    descricao="Trocar o servidor",
                )
                id_ = criada.id
            async with session_scope(cfg) as session:
                vigentes = await ManutencaoRepository(session).vigentes(agora)
                assert [m.id for m in vigentes] == [id_]
            async with session_scope(cfg) as session:
                assert await ManutencaoRepository(session).cancelar(id_, agora) is not None
            async with session_scope(cfg) as session:
                assert await ManutencaoRepository(session).vigentes(agora) == []
        finally:
            await dispose_engine()
