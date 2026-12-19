"""Status page (CRYP-119): servicos, dependencias, incidentes e disponibilidade.

Decisoes do Paulo (13/12/2026) que moldam este modulo:

- **Incidentes vem do proprio sistema**, sem Grafana: o estado de agora (o
  `health()` e a `vitalidade()` do orquestrador, as dependencias) e o historico
  do `audit_log` (circuit breaker, silencio do motor, watchdog, ordem sem
  desfecho, abertura sem stop). Funciona em dev e em producao sem nada novo.
- **Dependencias sem efeito colateral nem cota.** Binance: o relogio publico
  (`fetch_time`, peso 1), da mesma rede do modo (testnet ou a real). SMTP: so a
  saudacao `220`, sem login e sem mensagem. WhatsApp: le o proprio numero na
  Graph API, sem enviar nada. Coin Metrics (fonte do MVRV desde o CRYP-120): so
  a conexao TLS -- o endpoint devolve a serie inteira desde 2010 --, mais o
  resultado da ultima busca que o sistema ja faz e a idade da serie no banco.
  Timeout curto (`TIMEOUT_S`) e resultado guardado por `VALIDADE_S`: a tela
  atualiza sozinha e varias abas abertas nao viram rajada.
- **Disponibilidade de 90 dias so com Prometheus** (`PROMETHEUS_URL`); sem ele a
  secao some. Disponivel = os agentes criticos saudaveis, nao so o processo de pe.

As funcoes `sondar_*` sao o unico lugar que fala com a rede; os testes as trocam.
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import text

from .config import Settings
from .db.session import session_scope
from .domain.enums import TradingMode
from .logging_setup import get_logger
from .notifications.channels import GRAPH_API_VERSION, EmailChannel, WhatsAppChannel
from .onchain import IDADE_MAXIMA_MVRV, MVRV_URL, OnChainProvider
from .silencio import BRASILIA

log = get_logger(__name__)

#: Quanto cada sonda pode demorar antes de contar como fora.
TIMEOUT_S = 4.0

#: Por quanto tempo o resultado das sondas vale (a tela atualiza a cada 15 s).
VALIDADE_S = 30.0

#: Por quanto tempo vale a disponibilidade de 90 dias (muda devagar).
VALIDADE_DISPONIBILIDADE_S = 300.0

#: Os mesmos da `Orchestrator.vitalidade` (sem importar o orquestrador aqui).
AGENTES_CRITICOS = ("market_data", "risk_manager", "execution", "portfolio")

ROTULOS_DOS_AGENTES = {
    "market_data": "Coleta de mercado",
    "strategy": "Estratégias",
    "risk_manager": "Gestor de risco",
    "execution": "Execução de ordens",
    "portfolio": "Carteira",
}
ROTULOS_DAS_TAREFAS = {
    "watchdog": "Watchdog (vigia interno)",
    "alert-listener": "Envio de alertas",
    "onchain-refresher": "Atualização do MVRV",
}

#: Falha de entrega de alerta mais velha que isto nao e mais incidente aberto.
JANELA_FALHA_DE_ENTREGA = timedelta(hours=24)

#: O historico recente da tela.
JANELA_HISTORICO = timedelta(days=30)
LIMITE_HISTORICO = 40

OPERACIONAL = "operacional"
DEGRADADO = "degradado"
FORA = "fora"
PAUSADO = "pausado"
NAO_CONFIGURADO = "nao_configurado"

CRITICO = "critico"
AVISO = "aviso"
RESOLVIDO = "resolvido"
INFO = "info"


# ---------------------------------------------------------------------------
# Sondas: o unico codigo que vai a rede.


async def sondar_banco(settings: Settings) -> str:
    async with session_scope(settings) as session:
        await session.execute(text("SELECT 1"))
    return "respondeu ao SELECT 1"


async def sondar_redis(url: str) -> str:
    from redis.asyncio import Redis  # extra opcional `redis`

    cliente = Redis.from_url(url)
    try:
        await cliente.ping()
    finally:
        await cliente.aclose()
    return "respondeu ao PING"


async def sondar_binance(exchange_id: str, testnet: bool) -> str:
    """O relogio publico da exchange: sem chave, sem ordem, peso 1."""
    import ccxt.async_support as ccxt

    cliente: Any = getattr(ccxt, exchange_id)(
        {"enableRateLimit": False, "timeout": int(TIMEOUT_S * 1000)}
    )
    try:
        if testnet:
            cliente.set_sandbox_mode(True)
        await cliente.fetch_time()
    finally:
        await cliente.close()
    return "o relógio do servidor respondeu"


async def sondar_coinbase() -> str:
    """O relogio publico da Coinbase Advanced Trade: sem chave, sem ordem."""
    import ccxt.async_support as ccxt

    cliente: Any = ccxt.coinbase({"enableRateLimit": False, "timeout": int(TIMEOUT_S * 1000)})
    try:
        await cliente.fetch_time()
    finally:
        await cliente.close()
    return "o relógio do servidor respondeu"


async def sondar_tls(host: str, porta: int = 443) -> str:
    """Abre e fecha uma conexao TLS: alcance e certificado, sem pedido HTTP."""
    _, escritor = await asyncio.open_connection(
        host, porta, ssl=ssl.create_default_context(), server_hostname=host
    )
    escritor.close()
    with contextlib.suppress(OSError, ssl.SSLError):
        await escritor.wait_closed()
    return "conexão TLS aberta"


async def sondar_smtp(host: str, porta: int, tls_implicito: bool) -> str:
    """So a saudacao `220` do servidor e um QUIT: sem login, sem mensagem."""
    contexto = ssl.create_default_context() if tls_implicito else None
    leitor, escritor = await asyncio.open_connection(
        host, porta, ssl=contexto, server_hostname=host if contexto else None
    )
    try:
        saudacao = await leitor.readline()
        escritor.write(b"QUIT\r\n")
        await escritor.drain()
    finally:
        escritor.close()
        with contextlib.suppress(OSError, ssl.SSLError):
            await escritor.wait_closed()
    if not saudacao.startswith(b"220"):
        raise RuntimeError(f"saudação inesperada: {saudacao[:60]!r}")
    return "o servidor saudou (220)"


async def sondar_whatsapp(phone_number_id: str, token: str) -> str:
    """Le o proprio numero na Graph API: confere alcance e token sem enviar nada."""
    async with httpx.AsyncClient(timeout=TIMEOUT_S) as http:
        resposta = await http.get(
            f"https://graph.facebook.com/{GRAPH_API_VERSION}/{phone_number_id}",
            params={"fields": "id"},
            headers={"Authorization": f"Bearer {token}"},
        )
    if resposta.status_code != 200:
        raise RuntimeError(f"a Meta respondeu {resposta.status_code} ao ler o número")
    return "token e número aceitos pela Meta"


# ---------------------------------------------------------------------------
# Checagens


@dataclass
class Checagem:
    nome: str
    rotulo: str
    estado: str
    detalhe: str
    verificado_em: datetime
    latencia_ms: float | None = None
    conta_no_geral: bool = True
    """Se a falha desta dependencia degrada o estado geral (canal nao configurado nao)."""
    serie_velha: bool = False
    """So o MVRV: o ultimo ponto passou de `IDADE_MAXIMA_MVRV` (ou nao ha serie)."""
    ultimo_ponto: date | None = None
    """So o MVRV: o dia do ponto mais novo em cache."""


async def _medir(
    nome: str,
    rotulo: str,
    sonda: Callable[[], Awaitable[str]],
    *,
    conta_no_geral: bool = True,
) -> Checagem:
    inicio = time.perf_counter()
    try:
        detalhe = await asyncio.wait_for(sonda(), TIMEOUT_S)
        estado = OPERACIONAL
    except TimeoutError:
        detalhe, estado = f"sem resposta em {TIMEOUT_S:.0f} s", FORA
    except Exception as exc:
        detalhe, estado = (str(exc) or type(exc).__name__)[:240], FORA
    latencia = round((time.perf_counter() - inicio) * 1000, 1)
    if estado == FORA:
        log.warning("status.dependencia_fora", dependencia=nome, detail=detalhe)
    return Checagem(
        nome=nome,
        rotulo=rotulo,
        estado=estado,
        detalhe=detalhe,
        verificado_em=datetime.now(UTC),
        latencia_ms=latencia,
        conta_no_geral=conta_no_geral,
    )


def _nao_configurado(nome: str, rotulo: str, faltam: Sequence[str]) -> Checagem:
    return Checagem(
        nome=nome,
        rotulo=rotulo,
        estado=NAO_CONFIGURADO,
        detalhe="não configurado" + (f" (faltam {', '.join(faltam)})" if faltam else ""),
        verificado_em=datetime.now(UTC),
        conta_no_geral=False,
    )


def _rotulo_binance(settings: Settings) -> str:
    nome = settings.exchange.capitalize()
    if settings.trading_mode is TradingMode.TESTNET:
        return f"{nome} Spot Testnet"
    if settings.trading_mode is TradingMode.LIVE:
        return f"{nome} (conta real)"
    return f"{nome} (dados de mercado, público)"


ROTULO_COINBASE = "Coinbase Advanced Trade (preço real, ordens de papel)"


async def checar_coinbase(settings: Settings, orchestrator: Any | None) -> Checagem:
    """A Coinbase (CRYP-118): fora da execucao (com o motivo) ou a saude dela na mesa.

    Sem chave nao e falha: a Coinbase so nao opera, e a tela diz que segue so a
    Binance. Com chave, a sonda e o relogio publico e o detalhe vem da mesa -- a
    taxa (da conta ou de reserva), os pares que ela lista e a idade do ultimo preco.
    """
    motivo = settings.motivo_fora_da_execucao("coinbase")
    if motivo is not None:
        return Checagem(
            nome="coinbase",
            rotulo="Coinbase Advanced Trade",
            estado=NAO_CONFIGURADO,
            detalhe=f"não opera: {motivo}",
            verificado_em=datetime.now(UTC),
            conta_no_geral=False,
        )
    checagem = await _medir("coinbase", ROTULO_COINBASE, sondar_coinbase)
    mesa = getattr(orchestrator, "mesa", None)
    estados = mesa.estado() if mesa is not None else []
    estado = next((item for item in estados if item["nome"] == "coinbase"), None)
    if estado is None:
        return checagem
    partes = [checagem.detalhe] if checagem.estado == FORA else []
    taxa = Decimal(str(estado["taxa"])) * 100
    origem = (
        "da conta"
        if estado["origem_da_taxa"] == "conta"
        else "de reserva (sem leitura da conta)"
    )
    partes.append(f"taxa {taxa:.3f}% {origem}".replace(".", ","))
    if estado["pares_listados"] is not None:
        ausentes = estado["pares_ausentes"]
        partes.append(
            "todos os pares negociados listados"
            if not ausentes
            else f"sem {', '.join(ausentes)} (ficam só na Binance)"
        )
    if estado["no_ar"]:
        partes.append("preço corrente em dia")
    else:
        partes.append(f"fora da escolha de compras: {estado['motivo_fora']}")
    situacao = checagem.estado
    if situacao == OPERACIONAL and (not estado["no_ar"] or estado["origem_da_taxa"] != "conta"):
        situacao = DEGRADADO
    return Checagem(
        nome="coinbase",
        rotulo=checagem.rotulo,
        estado=situacao,
        detalhe="; ".join(partes),
        verificado_em=checagem.verificado_em,
        latencia_ms=checagem.latencia_ms,
        conta_no_geral=True,
    )


def _rotulo_banco(settings: Settings) -> str:
    return "Postgres" if settings.database_url.startswith("postgresql") else "SQLite"


async def checar_mvrv(provedor: OnChainProvider, filtro_ligado: bool, agora: datetime) -> Checagem:
    """Fonte do MVRV sem baixar a serie: TLS, ultima busca do sistema e idade da serie."""
    host = httpx.URL(MVRV_URL).host
    conexao = await _medir("mvrv", "Coin Metrics (MVRV)", lambda: sondar_tls(host))
    partes: list[str] = []
    estado = conexao.estado
    if estado == FORA:
        partes.append(conexao.detalhe)
    try:
        ultimo = await provedor.ultimo_ponto_mvrv()
    except Exception as exc:
        ultimo = None
        partes.append(f"série ilegível no banco ({exc})")
    hoje = agora.astimezone(UTC).date()
    velha = ultimo is None or hoje - ultimo > IDADE_MAXIMA_MVRV
    if ultimo is None:
        partes.append("sem série no banco")
    else:
        idade = (hoje - ultimo).days
        partes.append(f"último ponto {ultimo.isoformat()} ({idade} d)")
    if velha and estado != FORA:
        estado = DEGRADADO
    busca = provedor.ultima_busca
    if busca is not None:
        quando = busca["em"]
        hora = (
            quando.astimezone(BRASILIA).strftime("%d/%m %H:%M")
            if isinstance(quando, datetime)
            else "?"
        )
        if busca.get("ok"):
            partes.append(f"última busca {hora} ok")
        else:
            partes.append(f"última busca {hora} falhou: {busca.get('erro')}")
            estado = estado if estado == FORA else DEGRADADO
    partes.append("filtro MVRV ligado" if filtro_ligado else "filtro MVRV desligado")
    return Checagem(
        nome="mvrv",
        rotulo=conexao.rotulo,
        estado=estado,
        detalhe="; ".join(partes),
        verificado_em=conexao.verificado_em,
        latencia_ms=conexao.latencia_ms,
        conta_no_geral=filtro_ligado,
        serie_velha=velha,
        ultimo_ponto=ultimo,
    )


async def checar_dependencias(settings: Settings, orchestrator: Any | None) -> list[Checagem]:
    """Todas as dependencias externas, em paralelo, cada uma com seu timeout."""
    agora = datetime.now(UTC)
    tarefas: list[Awaitable[Checagem]] = [
        _medir("banco", _rotulo_banco(settings), lambda: sondar_banco(settings)),
        _medir(
            "binance",
            _rotulo_binance(settings),
            lambda: sondar_binance(settings.exchange, settings.trading_mode is TradingMode.TESTNET),
        ),
        checar_coinbase(settings, orchestrator),
    ]
    if settings.event_bus == "redis":
        tarefas.append(_medir("redis", "Redis Streams", lambda: sondar_redis(settings.redis_url)))

    provedor = getattr(orchestrator, "onchain", None) or OnChainProvider(settings)
    risco = getattr(orchestrator, "risk_manager", None)
    limites = risco.limits if risco is not None else settings.risk
    tarefas.append(checar_mvrv(provedor, limites.mvrv_max_percentile < 1.0, agora))

    email = EmailChannel(settings)
    if email.configured:
        tarefas.append(
            _medir(
                "smtp",
                f"E-mail (SMTP {settings.smtp_host})",
                lambda: sondar_smtp(
                    settings.smtp_host, settings.smtp_port, settings.smtp_port == 465
                ),
            )
        )
    else:
        tarefas.append(_pronta(_nao_configurado("smtp", "E-mail (SMTP)", email.missing_settings())))

    whatsapp = WhatsAppChannel(settings)
    if whatsapp.configured and settings.whatsapp_access_token is not None:
        token = settings.whatsapp_access_token.get_secret_value()
        tarefas.append(
            _medir(
                "whatsapp",
                "WhatsApp (Meta Graph API)",
                lambda: sondar_whatsapp(settings.whatsapp_phone_number_id, token),
            )
        )
    else:
        tarefas.append(
            _pronta(
                _nao_configurado(
                    "whatsapp", "WhatsApp (Meta Graph API)", whatsapp.missing_settings()
                )
            )
        )
    return list(await asyncio.gather(*tarefas))


async def _pronta(checagem: Checagem) -> Checagem:
    return checagem


class Guardado:
    """Um resultado caro guardado por `validade` segundos, calculado uma vez por vez.

    A trava nasce no primeiro uso, dentro do event loop que a usa (um
    `asyncio.Lock` criado fora dele se prende a outro loop).
    """

    def __init__(self, validade: float) -> None:
        self.validade = validade
        self._valor: Any = None
        self._quando = 0.0
        self._trava: asyncio.Lock | None = None

    def _fresco(self) -> bool:
        return self._valor is not None and time.monotonic() - self._quando < self.validade

    async def obter(self, produzir: Callable[[], Awaitable[Any]]) -> Any:
        if self._fresco():
            return self._valor
        if self._trava is None:
            self._trava = asyncio.Lock()
        async with self._trava:
            if not self._fresco():
                self._valor = await produzir()
                self._quando = time.monotonic()
        return self._valor


# ---------------------------------------------------------------------------
# Servicos (agentes e tarefas do orquestrador)


def servicos(saude: dict[str, Any], problemas: Sequence[str]) -> list[dict[str, Any]]:
    """Uma linha por agente e por tarefa interna, com o estado que a tela pinta."""
    agora = datetime.now(UTC)
    linhas: list[dict[str, Any]] = []
    for nome, agente in saude.get("agents", {}).items():
        problema = next((p for p in problemas if p.startswith(f"{nome}:")), None)
        if agente.get("given_up"):
            estado, detalhe = FORA, "o watchdog desistiu de reiniciar este agente"
        elif not agente.get("running"):
            estado, detalhe = FORA, "tarefa parada"
        elif problema is not None:
            estado, detalhe = FORA, problema.split(":", 1)[1].strip()
        elif agente.get("stale") or str(agente.get("state")) == "error":
            estado, detalhe = DEGRADADO, agente.get("last_error") or "sem sinal de vida recente"
        elif agente.get("paused"):
            estado, detalhe = PAUSADO, "pausado"
        elif agente.get("openings_blocked"):
            estado, detalhe = OPERACIONAL, f"abertura bloqueada: {agente['openings_blocked']}"
        else:
            estado = OPERACIONAL
            detalhe = agente.get("idle_detail") or "rodando"
        linhas.append(
            {
                "nome": nome,
                "rotulo": ROTULOS_DOS_AGENTES.get(nome, nome),
                "tipo": "agente",
                "critico": nome in AGENTES_CRITICOS,
                "estado": estado,
                "detalhe": detalhe,
                "ultimo_sinal": agente.get("last_heartbeat"),
                "verificado_em": agora,
            }
        )
    for nome, viva in saude.get("tasks", {}).items():
        linhas.append(
            {
                "nome": nome,
                "rotulo": ROTULOS_DAS_TAREFAS.get(nome, nome),
                "tipo": "tarefa",
                "critico": nome in ("watchdog", "alert-listener"),
                "estado": OPERACIONAL if viva else FORA,
                "detalhe": "de pé" if viva else "tarefa parada",
                "ultimo_sinal": None,
                "verificado_em": agora,
            }
        )
    return linhas


# ---------------------------------------------------------------------------
# Incidentes


@dataclass
class Incidente:
    tipo: str
    titulo: str
    severidade: str
    detalhe: str | None = None
    desde: datetime | None = None


#: Acoes do `audit_log` que contam a historia dos incidentes.
ACOES_DE_SILENCIO = ("silence_no_candles", "silence_no_evaluations", "silence_resolved")
ACOES_DE_BREAKER = ("circuit_breaker_tripped", "circuit_breaker_reset")
ACOES_DO_CICLO = ("system_started", "system_stopped")
ACOES_DO_HISTORICO = (
    *ACOES_DE_BREAKER,
    *ACOES_DE_SILENCIO,
    *ACOES_DO_CICLO,
    "all_agents_paused",
    "all_agents_resumed",
    "order_outcome_unknown",
    "opening_without_stop_loss",
    "manutencao_agendada",
    "manutencao_cancelada",
)

_TITULOS_DO_SILENCIO = {
    "silence_no_candles": "Motor sem candle novo",
    "silence_no_evaluations": "Candles chegando, motor sem avaliar",
}


def _instante(valor: Any) -> datetime | None:
    if isinstance(valor, datetime):
        return valor if valor.tzinfo else valor.replace(tzinfo=UTC)
    if isinstance(valor, str) and valor:
        try:
            return _instante(datetime.fromisoformat(valor))
        except ValueError:
            return None
    return None


def incidentes_abertos(
    saude: dict[str, Any] | None,
    problemas: Sequence[str],
    checagens: Iterable[Checagem],
    *,
    ultimo_silencio: Any | None,
    ultimo_breaker: Any | None,
    agora: datetime,
) -> list[Incidente]:
    """O que esta errado AGORA, do mais grave para o menos grave."""
    abertos: list[Incidente] = []
    if saude is None:
        abertos.append(
            Incidente(
                "agentes_parados",
                "Agentes parados",
                CRITICO,
                "A API está no ar sem o orquestrador: nada negocia e nada protege a carteira.",
            )
        )
    else:
        if problemas:
            abertos.append(
                Incidente(
                    "vitalidade",
                    "O sistema não está protegendo a carteira",
                    CRITICO,
                    "; ".join(problemas),
                )
            )
        if saude.get("circuit_breaker_active"):
            abertos.append(
                Incidente(
                    "circuit_breaker",
                    "Circuit breaker armado: aberturas bloqueadas",
                    CRITICO,
                    getattr(ultimo_breaker, "detail", None)
                    if getattr(ultimo_breaker, "action", None) == "circuit_breaker_tripped"
                    else None,
                    _instante(getattr(ultimo_breaker, "timestamp", None))
                    if getattr(ultimo_breaker, "action", None) == "circuit_breaker_tripped"
                    else None,
                )
            )
        if saude.get("instancia_unica") == "perdida":
            abertos.append(
                Incidente(
                    "instancia_unica",
                    "Trava de instância única perdida: aberturas barradas",
                    CRITICO,
                    "o processo perdeu o bloqueio no Postgres e não abre posição até retomá-lo",
                )
            )
        for nome, agente in saude.get("agents", {}).items():
            if nome in AGENTES_CRITICOS:
                continue  # a vitalidade ja fala deles
            if agente.get("given_up") or not agente.get("running") or agente.get("stale"):
                abertos.append(
                    Incidente(
                        f"agente_{nome}",
                        f"{ROTULOS_DOS_AGENTES.get(nome, nome)} com problema",
                        AVISO,
                        agente.get("last_error") or "parado ou sem sinal de vida",
                    )
                )
        tarefas = saude.get("tasks", {})
        if tarefas.get("onchain-refresher") is False:
            abertos.append(
                Incidente("tarefa_onchain", "Atualização do MVRV parada", AVISO, "tarefa morta")
            )
        falha = (saude.get("alert_delivery") or {}).get("ultima_falha")
        quando_falhou = _instante((falha or {}).get("quando"))
        if quando_falhou is not None and agora - quando_falhou < JANELA_FALHA_DE_ENTREGA:
            abertos.append(
                Incidente(
                    "entrega_de_alertas",
                    f"Alerta não entregue pelo canal {falha.get('canal')}",
                    AVISO,
                    falha.get("detalhe"),
                    quando_falhou,
                )
            )
        acao = getattr(ultimo_silencio, "action", None)
        if acao in _TITULOS_DO_SILENCIO:
            abertos.append(
                Incidente(
                    "silencio",
                    _TITULOS_DO_SILENCIO[acao],
                    AVISO,
                    getattr(ultimo_silencio, "detail", None),
                    _instante(getattr(ultimo_silencio, "timestamp", None)),
                )
            )
    live = saude is not None and saude.get("mode") == str(TradingMode.LIVE)
    checagens = list(checagens)
    for checagem in checagens:
        if checagem.nome == "mvrv" and checagem.serie_velha and not checagem.conta_no_geral:
            # Filtro desligado: nada deixou de agir, entao nao notifica (o alerta
            # `mvrv_stale` so sai com o filtro ligado), mas a serie parada aparece
            # aqui com a data do ultimo ponto (decisao do Paulo, CRYP-120). Com o
            # filtro ligado, o incidente da dependencia abaixo ja cobre.
            quando = (
                checagem.ultimo_ponto.strftime("%d/%m/%Y")
                if checagem.ultimo_ponto is not None
                else "nenhum"
            )
            abertos.append(
                Incidente(
                    "serie_mvrv_velha",
                    f"Série MVRV parada: último ponto {quando}",
                    AVISO,
                    f"{checagem.detalhe}. Com o filtro desligado, nada deixou de agir.",
                )
            )
    for checagem in checagens:
        if not checagem.conta_no_geral or checagem.estado in (OPERACIONAL, NAO_CONFIGURADO):
            continue
        grave = checagem.nome == "banco" or (checagem.nome == "binance" and live)
        abertos.append(
            Incidente(
                f"dependencia_{checagem.nome}",
                f"{checagem.rotulo}: {'fora' if checagem.estado == FORA else 'degradado'}",
                CRITICO if grave and checagem.estado == FORA else AVISO,
                checagem.detalhe,
            )
        )
    abertos.sort(key=lambda i: 0 if i.severidade == CRITICO else 1)
    return abertos


def estado_geral(
    saude: dict[str, Any] | None,
    problemas: Sequence[str],
    checagens: Iterable[Checagem],
    incidentes: Sequence[Incidente],
) -> tuple[str, str]:
    """`(estado, resumo)` da faixa do topo: operacional, degradado ou fora."""
    banco_fora = any(c.nome == "banco" and c.estado == FORA for c in checagens)
    if saude is None or problemas or banco_fora:
        criticos = [i.titulo for i in incidentes if i.severidade == CRITICO]
        return FORA, criticos[0] if criticos else "Sistema fora"
    if incidentes:
        n = len(incidentes)
        return DEGRADADO, f"{n} ponto{'s' if n > 1 else ''} de atenção: {incidentes[0].titulo}"
    return OPERACIONAL, "Todos os serviços e dependências operando"


# ---------------------------------------------------------------------------
# Historico recente (audit_log)


@dataclass
class Evento:
    quando: datetime
    acao: str
    titulo: str
    severidade: str
    detalhe: str | None = None


def historico(linhas: Sequence[Any], limite: int = LIMITE_HISTORICO) -> list[Evento]:
    """As linhas do `audit_log` (da mais velha para a mais nova) como linha do tempo.

    Subida e parada limpas nao entram: o processo sobe dezenas de vezes por mes e
    isso esconderia o resto. Entra a subida SEM a parada antes dela: o processo
    morreu sem desligar (queda, OOM, energia).
    """
    eventos: list[Evento] = []
    ciclo_anterior: str | None = None
    for linha in linhas:
        acao = linha.action
        quando = _instante(linha.timestamp) or datetime.now(UTC)
        detalhe = linha.detail
        if acao in ACOES_DO_CICLO:
            if acao == "system_started" and ciclo_anterior == "system_started":
                eventos.append(
                    Evento(
                        quando,
                        acao,
                        "Subiu de novo sem desligamento limpo",
                        AVISO,
                        "o processo anterior caiu sem registrar a parada",
                    )
                )
            ciclo_anterior = acao
            continue
        if acao == "circuit_breaker_tripped":
            eventos.append(Evento(quando, acao, "Circuit breaker armado", CRITICO, detalhe))
        elif acao == "circuit_breaker_reset":
            eventos.append(Evento(quando, acao, "Circuit breaker rearmado", RESOLVIDO, detalhe))
        elif acao in _TITULOS_DO_SILENCIO:
            eventos.append(Evento(quando, acao, _TITULOS_DO_SILENCIO[acao], AVISO, detalhe))
        elif acao == "silence_resolved":
            eventos.append(Evento(quando, acao, "Fluxo do motor voltou", RESOLVIDO, detalhe))
        elif acao == "all_agents_paused":
            if linha.actor == "watchdog":
                eventos.append(
                    Evento(quando, acao, "Watchdog suspendeu a operação", CRITICO, detalhe)
                )
            else:
                eventos.append(
                    Evento(quando, acao, "Operação pausada pelo operador", INFO, detalhe)
                )
        elif acao == "all_agents_resumed":
            eventos.append(Evento(quando, acao, "Operação retomada", RESOLVIDO, detalhe))
        elif acao == "order_outcome_unknown":
            eventos.append(Evento(quando, acao, "Ordem sem desfecho conhecido", CRITICO, detalhe))
        elif acao == "opening_without_stop_loss":
            eventos.append(Evento(quando, acao, "Posição aberta sem stop-loss", CRITICO, detalhe))
        elif acao == "manutencao_agendada":
            eventos.append(Evento(quando, acao, "Manutenção agendada", INFO, detalhe))
        elif acao == "manutencao_cancelada":
            eventos.append(Evento(quando, acao, "Manutenção cancelada", INFO, detalhe))
    eventos.reverse()
    return eventos[:limite]


# ---------------------------------------------------------------------------
# Disponibilidade de 90 dias (Prometheus)

DIAS = 90
PASSO_S = 300  # 5 min: o mesmo passo da subconsulta
AMOSTRAS_POR_DIA = 86400 // PASSO_S


@dataclass
class Disponibilidade:
    configurada: bool
    fonte: str | None = None
    dias: list[dict[str, Any]] = field(default_factory=list)
    media_pct: float | None = None
    erro: str | None = None


def expressao_de_saude(ambiente: str) -> str:
    """1 quando TODOS os agentes criticos estao saudaveis (`crypto_agente_saudavel`)."""
    agentes = "|".join(AGENTES_CRITICOS)
    return (
        f'min(crypto_agente_saudavel{{job="crypto",instance="crypto-{ambiente}",'
        f'agente=~"{agentes}"}})'
    )


def montar_dias(
    ok_por_fim: dict[int, float],
    n_por_fim: dict[int, float],
    fins: Sequence[datetime],
    hoje: tuple[date, float, float, float] | None,
) -> tuple[list[dict[str, Any]], float | None]:
    """Junta as series por dia. Dias antes do primeiro com dado ficam `None` (sem historico).

    `fins` sao as meias-noites (Brasilia) que FECHAM cada dia completo; `hoje` e
    `(dia, amostras_ok, amostras_com_dado, amostras_esperadas)` do dia corrente.
    Dia depois do primeiro com dado e sem amostra nenhuma conta 0%: o processo
    estava fora.
    """
    dias: list[dict[str, Any]] = []
    total_ok = 0.0
    total_esperado = 0.0
    comecou = False
    for fim in fins:
        chave = int(fim.timestamp())
        ok = ok_por_fim.get(chave, 0.0)
        n = n_por_fim.get(chave, 0.0)
        dia = (fim - timedelta(days=1)).date()
        if not comecou and n <= 0:
            dias.append({"dia": dia, "pct": None})
            continue
        comecou = True
        pct = min(ok / AMOSTRAS_POR_DIA, 1.0)
        dias.append({"dia": dia, "pct": round(pct * 100, 2)})
        total_ok += min(ok, AMOSTRAS_POR_DIA)
        total_esperado += AMOSTRAS_POR_DIA
    if hoje is not None:
        dia, ok, n, esperado = hoje
        if (comecou or n > 0) and esperado > 0:
            dias.append({"dia": dia, "pct": round(min(ok / esperado, 1.0) * 100, 2)})
            total_ok += min(ok, esperado)
            total_esperado += esperado
        else:
            dias.append({"dia": dia, "pct": None})
    media = round(total_ok / total_esperado * 100, 3) if total_esperado else None
    return dias, media


def _serie(resposta: dict[str, Any]) -> dict[int, float]:
    resultado = (resposta.get("data") or {}).get("result") or []
    if not resultado:
        return {}
    primeiro = resultado[0]
    if "values" in primeiro:
        return {int(float(t)): float(v) for t, v in primeiro["values"]}
    t, v = primeiro["value"]
    return {int(float(t)): float(v)}


async def consultar_prometheus(url: str, caminho: str, params: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=8.0) as http:
        resposta = await http.get(f"{url.rstrip('/')}/api/v1/{caminho}", params=params)
        resposta.raise_for_status()
        corpo = resposta.json()
    if corpo.get("status") != "success":
        raise RuntimeError(corpo.get("error") or "o Prometheus recusou a consulta")
    return corpo


async def disponibilidade(settings: Settings, agora: datetime | None = None) -> Disponibilidade:
    """Disponibilidade diaria dos ultimos 90 dias, ou `configurada=False` sem Prometheus."""
    url = settings.prometheus_url.strip()
    if not url:
        return Disponibilidade(configurada=False)
    agora = agora or datetime.now(UTC)
    local = agora.astimezone(BRASILIA)
    meia_noite = local.replace(hour=0, minute=0, second=0, microsecond=0)
    fins = [meia_noite - timedelta(days=k) for k in range(DIAS - 2, -1, -1)]
    saude = expressao_de_saude(settings.environment)
    ok_expr = f"sum_over_time((({saude}) == bool 1)[1d:5m])"
    n_expr = f"count_over_time(({saude})[1d:5m])"
    faixa = {
        "start": fins[0].timestamp(),
        "end": fins[-1].timestamp(),
        "step": 86400,
    }
    decorrido = max(int((agora - meia_noite).total_seconds()) // PASSO_S * PASSO_S, PASSO_S)
    hoje_ok = f"sum_over_time((({saude}) == bool 1)[{decorrido}s:5m])"
    hoje_n = f"count_over_time(({saude})[{decorrido}s:5m])"
    try:
        ok, n, ok_hoje, n_hoje = await asyncio.gather(
            consultar_prometheus(url, "query_range", {"query": ok_expr, **faixa}),
            consultar_prometheus(url, "query_range", {"query": n_expr, **faixa}),
            consultar_prometheus(url, "query", {"query": hoje_ok, "time": agora.timestamp()}),
            consultar_prometheus(url, "query", {"query": hoje_n, "time": agora.timestamp()}),
        )
    except Exception as exc:
        log.warning("status.prometheus_falhou", url=url, error=str(exc))
        return Disponibilidade(configurada=True, fonte=url, erro=str(exc) or type(exc).__name__)
    valor_hoje_ok = next(iter(_serie(ok_hoje).values()), 0.0)
    valor_hoje_n = next(iter(_serie(n_hoje).values()), 0.0)
    dias, media = montar_dias(
        _serie(ok),
        _serie(n),
        fins,
        (meia_noite.date(), valor_hoje_ok, valor_hoje_n, decorrido / PASSO_S),
    )
    return Disponibilidade(configurada=True, fonte=url, dias=dias, media_pct=media)


def como_dict(objeto: Any) -> dict[str, Any]:
    return asdict(objeto)
