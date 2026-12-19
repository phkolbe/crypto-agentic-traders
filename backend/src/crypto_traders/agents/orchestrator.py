"""Orquestrador.

Monta os agentes, gerencia o ciclo de vida coletivo, vigia heartbeats e expoe o
controle usado pela API (pausar, retomar, ajustar limites, rearmar o circuit
breaker).

Nao contem logica de trading -- e a camada fina que faz as pecas conversarem.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from ..bus import EventBus, Topics, build_event_bus
from ..business_config import install_business_config, update_trading_config
from ..config import SUPPORTED_EXCHANGES, Settings, TradingSettings, get_settings
from ..db.repositories import AuditLogRepository, RiskConfigRepository
from ..db.session import get_engine, init_db, session_scope
from ..discovery import DiscoveryResult
from ..domain.enums import AgentState, TradingMode
from ..domain.models import PortfolioSnapshot
from ..exchanges import build_market_data_source, build_mesa
from ..exchanges.base import Broker, MarketDataSource
from ..exchanges.mesa import MesaDeExchanges
from ..logging_setup import get_logger
from ..notifications import Notifier, build_notifier
from ..onchain import IDADE_MAXIMA_MVRV, OnChainProvider
from ..risk.rules import SizingFeasibility, assess_sizing_feasibility
from ..silencio import VigiaDoSilencio
from ..strategies import build_strategies
from .base import BaseAgent
from .execution import ExecutionAgent
from .market_data import MarketDataAgent
from .portfolio import PortfolioAgent
from .risk_manager import RiskManagerAgent
from .strategy import StrategyAgent

log = get_logger(__name__)

#: Sem heartbeat por mais que isso, o agente e considerado travado.
#:
#: O prazo continua sendo 10 minutos de proposito. O ensaio de D25 mostrou o
#: watchdog reiniciando um agente ocioso, e a correcao nao foi afrouxar isto --
#: um timeout maior apenas atrasa o mesmo diagnostico errado e enfraquece a
#: deteccao de travamento real. O que mudou e o sinal: agente esperando bate
#: heartbeat porque esta vivo (`base.IDLE_PULSE_SECONDS`), nao porque recebeu
#: trabalho.
HEARTBEAT_TIMEOUT = timedelta(minutes=10)

#: Intervalo da vigilancia de saude.
WATCHDOG_INTERVAL_SECONDS = 60

#: Sem completar um ciclo por mais que isso, o laco do watchdog esta parado e a
#: sonda de saude do conteiner falha (`Orchestrator.vitalidade`). Tres ciclos: um
#: ciclo lento (banco demorando no `_audit`) nao derruba o conteiner.
WATCHDOG_ATRASO_MAXIMO_SEGUNDOS = 3 * WATCHDOG_INTERVAL_SECONDS

#: Os agentes sem os quais o stop-loss nao roda: preco corrente, decisao de
#: protecao, ordem e retrato da carteira. `strategy` fica de fora de proposito:
#: sem ela nada novo abre, mas o que esta aberto continua protegido.
AGENTES_CRITICOS = ("market_data", "risk_manager", "execution", "portfolio")

#: Quanto o proprio watchdog pode se ATRASAR antes de concluir que a maquina inteira
#: parou (suspensao do notebook, VM pausada). Um `sleep(60)` que volta horas depois
#: nao e agente travado: e o processo inteiro congelado. Medido em 28/10/2026: o
#: notebook suspendeu, na volta os cinco agentes estavam "sem sinal de vida" no mesmo
#: instante, sem erro nenhum, e o watchdog desistiu da execucao e pausou o sistema --
#: que ficou parado sete dias.
SUSPENSAO_MINIMA = timedelta(minutes=3)

#: Uma carencia por hora, no maximo. O detector mede relogio de parede em volta do
#: `sleep` e nao distingue maquina suspensa de processo engasgado (swap, CPU
#: estrangulada, `docker pause`): sem este teto, engasgos de 4 min em serie
#: renovavam a carencia para sempre e um agente travado DE VERDADE nunca era
#: reiniciado (medido pelo critico: 60 engasgos, 0 reinicios, 60 alertas).
CARENCIA_INTERVALO_MINIMO = timedelta(hours=1)

#: Quantos reinicios DENTRO DA JANELA antes de desistir de um agente.
#:
#: Reiniciar em laco nao consertou nada em D25 -- produziu 17 alertas em 16
#: minutos, no ritmo de 1.440 por dia. Um agente que nao volta em tres
#: tentativas nao volta na quarta, e insistir esconde o problema no ruido.
MAX_RESTART_ATTEMPTS = 3

#: A janela em que os reinicios sao contados, como multiplo do timeout.
#:
#: Contar reinicios CONSECUTIVOS nao funciona na cadencia real. O watchdog roda
#: a cada 60s e o timeout e de 600s: logo depois de um reinicio o agente parece
#: saudavel por uns nove ciclos, porque `started_at` acabou de ser renovado.
#: Isso zerava a contagem toda vez -- medido: 13 reinicios, 13 alertas, e a
#: desistencia NUNCA armava. Extrapolando, ~144 alertas por dia para sempre, e a
#: recusa de operar (que e a protecao) nao acontecendo nunca.
#:
#: Com janela de tempo, tres reinicios em 30 minutos encerram o assunto,
#: independentemente de quantos ciclos "bons" existirem entre eles.
RESTART_WINDOW_FACTOR = 3

#: Quantos registros de auditoria olhar para achar o ultimo evento de ciclo de
#: vida do sistema. Sao registros raros (subida, parada, pausa, limites), entao
#: esta janela cobre varias execucoes.
LIFECYCLE_SCAN_LIMIT = 500

#: Espera maxima pelos consumidores se registrarem no bus antes de publicar o
#: primeiro candle.
SUBSCRIPTION_WAIT_SECONDS = 5.0

#: Com que frequencia o loop tenta atualizar a serie on-chain. O provedor tem seu
#: proprio piso de 12h (`onchain.REFRESH_INTERVAL`), entao acordar de hora em hora
#: e barato: quase sempre nao faz nada, e cobre o caso de a busca ter falhado.
ONCHAIN_REFRESH_INTERVAL_SECONDS = 3600

#: Chave do bloqueio consultivo do Postgres que garante UM `crypto-traders run` por
#: banco ("crypto" em ASCII). O bloqueio de sessao vale por database, entao hml e
#: prd no mesmo servidor de Postgres nao se enxergam.
CHAVE_INSTANCIA_UNICA = 0x63727970746F


#: Teto para a conferencia da trava no `pg_locks`. Conexao pendurada (TCP aberto
#: sem resposta) nao pode pendurar o watchdog, que e quem confere.
PRAZO_CONFERENCIA_DA_TRAVA_SEGUNDOS = 10.0

#: Teto para a conferencia do alerta de silencio (CRYP-104): duas leituras e,
#: na transicao, uma gravacao. Banco pendurado nao pendura o watchdog.
PRAZO_CONFERENCIA_DO_SILENCIO_SEGUNDOS = 15.0


class InstanciaDuplicada(RuntimeError):
    """Outro `crypto-traders run` ja opera sobre este banco (M3 da orquestracao)."""


#: O que se perde enquanto cada tarefa do orquestrador esta morta. Dizer so
#: "tarefa morreu" nao ajuda quem opera; dizer o que deixou de funcionar, sim.
_OWN_TASK_CONSEQUENCE = {
    "watchdog": (
        "Enquanto ela esteve morta, agente travado NAO era detectado nem "
        "reiniciado: o sistema parecia saudavel com uma etapa da cadeia parada."
    ),
    "alert-listener": (
        "Enquanto ela esteve morta, NENHUM alerta do sistema chegou ate voce -- "
        "inclusive os de stop-loss e de circuit breaker. Se houve alerta nessa "
        "janela, ele esta apenas no log."
    ),
    "onchain-refresher": (
        "Enquanto ela esteve morta, a serie on-chain ficou congelada no ultimo "
        "valor buscado."
    ),
}


async def _descartar_conexao(conexao: Any) -> None:
    """Fecha sem devolver ao pool: no pool, a sessao (e a trava) seguiria viva."""
    with contextlib.suppress(Exception):
        await conexao.invalidate()
    with contextlib.suppress(Exception):
        await conexao.close()


class Orchestrator:
    """Dono do ciclo de vida de todos os agentes."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        fonte_de_mercado: MarketDataSource | None = None,
        onchain: OnChainProvider | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.bus: EventBus = build_event_bus(self.settings)
        self.notifier: Notifier = build_notifier(self.settings)

        self._fonte_injetada = fonte_de_mercado
        self._onchain_injetado = onchain
        """Fonte de mercado e provedor on-chain no lugar dos de rede.

        Existem para o simulador de cenarios (`crypto_traders.simulacao`) subir
        o sistema REAL contra um mercado roteirizado. Em producao ficam vazios e
        `start()` monta os de sempre; a fonte injetada continua sendo uma
        `MarketDataSource`, que nao tem metodo nenhum que gaste dinheiro.
        """

        self._source: MarketDataSource | None = None
        self._broker: Broker | None = None
        self._watchdog: asyncio.Task[None] | None = None
        self._alert_listener: asyncio.Task[None] | None = None
        self._onchain_refresher: asyncio.Task[None] | None = None
        self._mesa_task: asyncio.Task[None] | None = None
        """Leitura do preco das exchanges adicionais (CRYP-118); so existe com mais
        de uma exchange de execucao."""
        self.started_at: datetime | None = None
        self.sizing: SizingFeasibility | None = None
        self._sizing_alerted = False
        """Alerta de dimensionamento sai uma vez por transicao, nao a cada snapshot."""

        self._restart_history: dict[str, list[datetime]] = {}
        """Quando cada agente foi reiniciado, dentro da janela corrente."""

        self._carencia_ate: float | None = None
        """Ate quando (em `time.monotonic()`) nenhum agente e julgado por falta de
        sinal de vida: a janela que a maquina recem-acordada tem para os agentes
        voltarem a bater. Monotonico de proposito: um passo do relogio de parede
        (NTP) nao pode esticar a carencia."""

        self._carencia_concedida_em: float | None = None
        """Quando a ultima carencia foi concedida (monotonico), para o teto por hora."""

        self._restart_alerted: set[str] = set()
        """Agentes que ja avisaram neste episodio -- um alerta por episodio (D19)."""

        self._given_up: set[str] = set()
        """Agentes que o watchdog parou de reiniciar. So o operador os traz de volta."""

        self._unprotected_alerted = False
        """Aviso de posicao sem stop-loss sai uma vez por episodio, nao por snapshot."""

        self._openings_blocked_reason: str | None = None
        """Motivo com que ESTE caminho travou a abertura por execucao indisponivel.

        Guardado para que a liberacao acerte apenas a propria trava. Soltar a
        abertura porque o agente voltou nunca pode desarmar o circuit breaker
        nem desfazer a pausa pedida pela interface -- seria o desarme por porta
        lateral que `_allow_openings_for` ja recusa, com outro nome. `None`
        significa "a trava corrente, se existe, nao e nossa".
        """

        self._openings_block_alerted = False
        """Aviso de "a abertura parou" sai uma vez por episodio (D19)."""

        self._unclean_previous_run: str | None = None
        """Subida anterior sem parada correspondente: o processo foi derrubado."""

        self._shutting_down = False
        """True so a partir de `stop()`. Fora dele, tarefa que termina e falha."""

        self._alert_path_alerted = False
        """Se o operador ja foi avisado de que o caminho de alertas caiu."""

        self._mvrv_velho_alertado = False
        """Aviso de serie MVRV envelhecida sai uma vez por episodio (D19)."""

        self.entrega_de_alertas: dict[str, Any] = {
            "entregues": 0,
            "falhas": 0,
            "falhas_por_canal": {},
            "ultima_falha": None,
        }
        """Resultado dos canais desde a subida (ver `_conferir_entrega`)."""

        self._conexao_da_trava: Any = None
        """Conexao dedicada que segura o bloqueio de instancia unica (Postgres)."""

        self._instancia_recusada = False
        """A subida foi recusada por haver outra instancia: o `stop()` nao marca nada."""

        self._usa_trava = False
        """A trava de instancia unica foi tomada (Postgres) e deve ser conferida."""

        self._trava_perdida = False
        """A trava caiu e nao foi retomada: aviso uma vez por episodio (D19)."""

        self._abertura_barrada_pela_trava: str | None = None
        """Motivo com que a trava perdida barrou a abertura, para soltar so a nossa."""

        self._alertas_assinados = asyncio.Event()
        """A assinatura de ALERTS ja existe no bus (ver `_esperar_assinatura_de_alertas`)."""

        self._watchdog_ultimo_ciclo: float | None = None
        """Fim do ultimo ciclo completo do watchdog (`time.monotonic()`).

        E a prova de que o laco do orquestrador anda, para a sonda de saude do
        conteiner (`vitalidade`): tarefa viva nao basta, um watchdog pendurado
        num `_audit` sem resposta do banco continua "vivo"."""

        self._vigia_silencio: VigiaDoSilencio | None = None
        """Alerta de silencio do motor (CRYP-104), conferido no ciclo do watchdog.

        Criado na primeira conferencia, com o bus da hora: a carencia de 10 min
        conta dali, que e logo depois da subida."""

        self.market_data: MarketDataAgent
        self.strategy: StrategyAgent
        self.risk_manager: RiskManagerAgent
        self.execution: ExecutionAgent
        self.portfolio: PortfolioAgent

    # ------------------------------------------------------------------
    #: Ordem de montagem dos agentes. Nomeada aqui para que `agents` funcione
    #: mesmo com o sistema meio montado.
    AGENT_ATTRIBUTES = ("market_data", "strategy", "risk_manager", "execution", "portfolio")

    @property
    def agents(self) -> dict[str, BaseAgent]:
        """Os agentes ja construidos.

        Tolera montagem incompleta de proposito: se `start()` falhar no meio, o
        `stop()` precisa liberar o que ja subiu em vez de estourar com
        AttributeError e deixar broker e conexao abertos.
        """
        built = (getattr(self, attribute, None) for attribute in self.AGENT_ATTRIBUTES)
        return {agent.name: agent for agent in built if agent is not None}

    async def start(self) -> None:
        await init_db(self.settings)

        # Antes de ler ou escrever qualquer coisa: com outra instancia de pe, esta
        # nao pode nem gravar `system_started` (confundiria a deteccao de morte
        # da outra), quanto mais operar a mesma conta em dobro.
        await self._tomar_instancia_unica()

        # Antes de qualquer coisa: a execucao anterior desligou ou foi derrubada?
        # A resposta so existe agora, com o banco aberto e nada escrito ainda.
        self._unclean_previous_run = await self._detect_unclean_shutdown()

        # Negocio antes de qualquer agente: `build_broker` e `build_strategies`
        # abaixo dependem dele. Sem isso os agentes subiriam com os padroes de
        # codigo e passariam a operar diferente do que a interface mostra.
        await install_business_config(self.settings)

        await self.bus.start()

        # O carteiro antes de qualquer carta. O primeiro `_on_snapshot` roda
        # dentro de `_prime_portfolio`, e o bus em memoria descarta o que e
        # publicado sem assinante: com o listener subindo depois, o aviso de
        # dimensionamento inviavel (22 USDC na conta) era publicado no vazio e a
        # flag de episodio ja ficava armada -- o sistema subia verde rejeitando
        # todo sinal e o aviso NUNCA saia (P0 #9). O mesmo valia para stop
        # disparado, circuit breaker e posicao sem stop no primeiro retrato.
        self._alert_listener = asyncio.create_task(self._listen_alerts(), name="alert-listener")
        await self._esperar_assinatura_de_alertas()

        if self._fonte_injetada is not None:
            self._source = self._fonte_injetada
        else:
            self._source = build_market_data_source(
                self.settings.exchange, testnet=self.settings.trading_mode is TradingMode.TESTNET
            )
        # A mesa e o broker que os agentes veem: a conta de referencia (o broker
        # de sempre) e, com chave e em dry_run, a da Coinbase (CRYP-118).
        self._broker = build_mesa(self.settings)

        self.market_data = MarketDataAgent(
            self.bus, self._source, self.settings, on_universe_change=self._on_universe_change
        )
        if self.mesa is not None:
            # Preco recente da referencia para o roteador: o mesmo que decide stop.
            self.mesa.definir_precos_da_referencia(self.market_data.precos_de_mercado)
        definir_fonte = getattr(self._broker, "set_price_source", None)
        if definir_fonte is not None:
            # Broker de papel: a ordem le o preco corrente no instante em que sai.
            definir_fonte(self.market_data.precos_para_avaliacao)
        self.strategy = StrategyAgent(
            self.bus, build_strategies(self.settings.trading.strategies), self.settings
        )
        self.onchain = self._onchain_injetado or OnChainProvider(self.settings)
        self.risk_manager = RiskManagerAgent(self.bus, self.settings, onchain=self.onchain)
        self.risk_manager.definir_precos_de_mercado(self.market_data.precos_de_mercado)
        if self.mesa is not None:
            self.risk_manager.definir_mesa(self.mesa)
        # Passo e minimo do par vem do broker (catalogo ao vivo ou versionado): e
        # o que separa poeira invendavel de posicao que precisa de stop.
        filtros = getattr(self._broker, "market_filter", None)
        if callable(filtros):
            self.risk_manager.definir_filtros_de_mercado(filtros)
        self.execution = ExecutionAgent(self.bus, self._broker, self.settings)
        self.portfolio = PortfolioAgent(
            self.bus,
            self._broker,
            self.settings,
            # Preco CORRENTE (ticker), nao o fechamento do candle: e com ele que o
            # stop e o alvo sao comparados (ver `MarketDataAgent.precos_correntes`).
            price_source=lambda: self.market_data.precos_para_avaliacao(),
            on_snapshot=self._on_snapshot,
        )

        if self.settings.is_live:
            log.warning(
                "orchestrator.live_trading",
                exchange=self.settings.exchange,
                message="ORDENS SERAO ENVIADAS COM DINHEIRO REAL",
            )

        # Consumidores antes dos produtores: o Market Data Agent so pode publicar
        # depois que Strategy, Risk e Execution ja estao inscritos no bus, senao
        # os primeiros candles caem no vazio.
        consumers = (self.execution, self.risk_manager, self.strategy)
        for agent in consumers:
            await agent.start()
        await self._wait_for_subscriptions(consumers)

        await self.market_data.start()

        # Primeiro snapshot antes de liberar o Portfolio Agent no ciclo normal:
        # sem ele o Risk Manager rejeita tudo por falta de retrato do portfolio.
        await self._prime_portfolio()
        await self.portfolio.start()

        # Trava ativa no banco tem que valer desde a subida. O RiskEngine ja
        # rejeitava todo sinal novo, mas a recusa de ABERTURA na execucao mora
        # em memoria e voltava permissiva a cada reinicio do processo -- e o
        # padrao de fabrica de uma trava nunca pode ser "solta".
        await self._apply_persisted_circuit_breaker()

        self._watchdog_ultimo_ciclo = time.monotonic()
        self._watchdog = asyncio.create_task(self._watch_health(), name="watchdog")
        self._onchain_refresher = asyncio.create_task(
            self._refresh_onchain_forever(), name="onchain-refresher"
        )
        if self.mesa is not None and self.mesa.varias:
            self._mesa_task = asyncio.create_task(
                self._atualizar_mesa_sempre(), name="mesa-de-exchanges"
            )
        self.started_at = datetime.now(UTC)

        async with session_scope(self.settings) as session:
            await AuditLogRepository(session).append(
                action="system_started",
                target="orchestrator",
                after={
                    "mode": str(self.settings.trading_mode),
                    "exchange": self.settings.exchange,
                    "exchanges_de_execucao": list(self.settings.exchanges_de_execucao),
                    # Universo real, ja resolvido pela descoberta: registrar a
                    # config estatica gravaria uma lista vazia em "mar aberto".
                    "symbols": self.market_data.active_symbols,
            # Ativos cujo stop e alvo NAO estao sendo avaliados agora (sem preco
            # corrente recente). Lista vazia e o normal.
            "sem_preco_corrente": list(self.market_data.pares_sem_preco_corrente),
                    "symbols_source": (
                        "descoberta" if self.settings.trading.discovery_enabled else "configurado"
                    ),
                    "strategies": self.settings.trading.strategies,
                },
            )
        log.info("orchestrator.started", mode=str(self.settings.trading_mode))

        # O `_listen_alerts` ja existe desde o inicio da subida: o alerta chega.
        await self._report_unclean_shutdown()

    async def _esperar_assinatura_de_alertas(self) -> None:
        """So segue a subida com a assinatura de ALERTS registrada no bus.

        Criar a tarefa nao basta: ela so assina quando roda. Mesmo desenho de
        `_Inbox.ready` -- o evento e marcado antes do primeiro `anext`, e quem
        espera so volta a rodar com a assinatura ja no lugar.
        """
        try:
            await asyncio.wait_for(
                self._alertas_assinados.wait(), timeout=SUBSCRIPTION_WAIT_SECONDS
            )
        except TimeoutError:
            log.error(
                "orchestrator.alert_subscription_not_ready",
                detail="alertas da subida podem nao chegar ao operador",
            )

    async def _tomar_instancia_unica(self) -> None:
        """Recusa subir se outro `crypto-traders run` ja opera sobre este banco.

        Nada impedia duas instancias: `docker compose run --rm crypto
        crypto-traders run` com o conteiner do sistema de pe sobe um segundo
        orquestrador, e os dois avaliam o mesmo snapshot e emitem compra e
        protecao em dobro -- o `client_order_id` e gerado por instancia, entao o
        UNIQUE nao pega. Um comando plausivel e ordem dobrada com dinheiro real.

        `pg_try_advisory_lock` de SESSAO numa conexao dedicada, mantida pela vida
        do processo: a trava some sozinha quando o processo morre (a conexao cai),
        sem arquivo de trava para limpar. Se a conexao cair com o processo vivo
        (Postgres reiniciado, rede), a trava some junto -- e o watchdog confere a
        cada ciclo se ela continua de pe (`_conferir_instancia_unica`).

        SQLite fica de fora: o arquivo e local da maquina, e o risco medido e o
        Postgres compartilhado do servidor.
        """
        engine = get_engine(self.settings)
        if engine.dialect.name != "postgresql":
            return
        conexao = await self._abrir_trava()
        if conexao is None:
            self._instancia_recusada = True
            log.error(
                "orchestrator.instancia_duplicada",
                detail="outro crypto-traders run ja opera sobre este banco; esta nao sobe",
            )
            raise InstanciaDuplicada(
                "outro 'crypto-traders run' ja opera sobre este banco (bloqueio consultivo "
                f"{CHAVE_INSTANCIA_UNICA} do Postgres). Duas instancias operariam a mesma "
                "conta em dobro; pare a outra antes de subir esta."
            )
        self._conexao_da_trava = conexao
        self._usa_trava = True

    async def _abrir_trava(self) -> Any | None:
        """Conexao dedicada segurando a trava, ou `None` se outra sessao a tem."""
        conexao = await get_engine(self.settings).connect()
        try:
            livre = (
                await conexao.execute(
                    text("SELECT pg_try_advisory_lock(:chave)"),
                    {"chave": CHAVE_INSTANCIA_UNICA},
                )
            ).scalar()
            # A trava e de sessao, sobrevive ao commit; a transacao aberta nao
            # pode ficar "idle in transaction" pela vida do processo.
            await conexao.commit()
        except Exception:
            await _descartar_conexao(conexao)
            raise
        if not livre:
            await _descartar_conexao(conexao)
            return None
        return conexao

    async def _trava_mantida(self) -> bool:
        """A sessao da conexao dedicada ainda segura a trava?

        Pergunta ao `pg_locks` pela sessao corrente (`pg_backend_pid()`), e nao
        so "a conexao responde": depois de uma queda o SQLAlchemy pode pegar
        outra conexao por baixo do mesmo objeto, e um `SELECT 1` responderia de
        uma sessao nova -- SEM a trava. Qualquer erro aqui e trava perdida.
        """
        conexao = self._conexao_da_trava
        if conexao is None:
            return False
        try:
            async with asyncio.timeout(PRAZO_CONFERENCIA_DA_TRAVA_SEGUNDOS):
                mantida = (
                    await conexao.execute(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE "
                            "locktype = 'advisory' AND granted AND objsubid = 1 "
                            "AND pid = pg_backend_pid() "
                            "AND classid::bigint = :alta AND objid::bigint = :baixa)"
                        ),
                        {
                            "alta": CHAVE_INSTANCIA_UNICA >> 32,
                            "baixa": CHAVE_INSTANCIA_UNICA & 0xFFFFFFFF,
                        },
                    )
                ).scalar()
                await conexao.commit()
        except Exception as exc:
            log.error("orchestrator.trava_ilegivel", error=str(exc))
            return False
        return bool(mantida)

    async def _conferir_instancia_unica(self) -> None:
        """Confere a trava de instancia unica; perdida, retoma ou para de abrir.

        A trava vive na conexao dedicada. Se ela cai com o processo vivo
        (Postgres reiniciado, rede piscando), a trava some com ela em silencio, e
        um segundo `crypto-traders run` subiria sem ser recusado: ordem dobrada
        com dinheiro real. Era um limite conhecido; agora o watchdog pergunta a
        cada ciclo.

        * Mantida: nada a fazer.
        * Perdida e retomada numa conexao nova: avisa, porque na janela entre a
          queda e a retomada outra instancia poderia ter subido.
        * Perdida e NAO retomada (outra sessao a tem, ou o banco nao responde):
          barra a ABERTURA -- se outra instancia opera a mesma conta, comprar e
          comprar em dobro -- e avisa. Fechar segue passando (D4): tirar o stop
          por causa da trava seria trocar um risco por outro maior. A abertura
          volta sozinha quando a trava for retomada.
        """
        if not self._usa_trava or self._shutting_down:
            return
        if await self._trava_mantida():
            return

        velha, self._conexao_da_trava = self._conexao_da_trava, None
        if velha is not None:
            await _descartar_conexao(velha)
        erro: str | None = None
        try:
            nova = await self._abrir_trava()
        except Exception as exc:
            nova, erro = None, str(exc)

        if nova is not None:
            self._conexao_da_trava = nova
            perdida_antes = self._trava_perdida
            self._trava_perdida = False
            self._soltar_abertura_da_trava()
            log.warning(
                "orchestrator.trava_retomada",
                detail="a trava de instancia unica caiu e foi retomada numa conexao nova",
            )
            titulo = (
                "Trava de instancia unica retomada: abertura liberada"
                if perdida_antes
                else "Trava de instancia unica caiu e foi retomada"
            )
            await self.bus.publish(
                Topics.ALERTS,
                {
                    "type": "instancia_unica_retomada",
                    "title": titulo,
                    "message": (
                        "A conexao que segura a trava contra um segundo "
                        "'crypto-traders run' caiu (Postgres reiniciado ou rede), e a "
                        "trava foi retomada. Entre a queda e a retomada outra instancia "
                        "poderia ter subido: confira se ha mais de um processo do sistema "
                        "e ordens repetidas na aba Operacoes."
                    ),
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            )
            return

        motivo = (
            "trava de instancia unica perdida: outra instancia pode estar operando "
            "esta conta" + (f" (banco: {erro})" if erro else "")
        )
        log.error("orchestrator.trava_perdida", reason=motivo)
        execucao = self.agents.get("execution")
        bloquear = getattr(execucao, "block_openings", None)
        if bloquear is not None and getattr(execucao, "openings_blocked", None) is None:
            # Trava de abertura ja armada (circuit breaker, interface) nao troca de
            # motivo e nao passa a ser nossa para soltar depois.
            bloquear(motivo)
            self._abertura_barrada_pela_trava = motivo
        if self._trava_perdida:
            return  # um aviso por episodio (D19); o log registra cada ciclo
        self._trava_perdida = True
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "instancia_unica_perdida",
                "title": "Trava de instancia unica perdida -- abertura bloqueada",
                "message": (
                    "A conexao que segura a trava contra um segundo 'crypto-traders run' "
                    "caiu e a trava NAO pode ser retomada"
                    + (f" (o banco respondeu: {erro})" if erro else ": outra sessao a tem")
                    + ".\n\nSe outra instancia esta de pe sobre o mesmo banco, as duas "
                    "operam a mesma conta em dobro. Enquanto isso NENHUMA compra sera "
                    "executada; vendas e saidas de protecao continuam passando (D4). "
                    "Pare a instancia a mais. A abertura volta sozinha quando a trava "
                    "for retomada."
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    def _soltar_abertura_da_trava(self) -> None:
        """Solta a abertura barrada pela trava perdida -- so se ela ainda e nossa."""
        motivo, self._abertura_barrada_pela_trava = self._abertura_barrada_pela_trava, None
        if motivo is None or self._circuit_breaker_active():
            return
        execucao = self.agents.get("execution")
        if getattr(execucao, "openings_blocked", None) != motivo:
            return
        liberar = getattr(execucao, "allow_openings", None)
        if liberar is not None:
            liberar()

    async def _soltar_instancia_unica(self) -> None:
        """Solta a trava e DESCARTA a conexao.

        Devolve-la ao pool manteria a sessao do Postgres -- e com ela a trava --
        viva dentro do pool.
        """
        self._usa_trava = False
        conexao, self._conexao_da_trava = self._conexao_da_trava, None
        if conexao is None:
            return
        with contextlib.suppress(Exception):
            await conexao.execute(
                text("SELECT pg_advisory_unlock(:chave)"), {"chave": CHAVE_INSTANCIA_UNICA}
            )
            await conexao.commit()
        await _descartar_conexao(conexao)

    async def _apply_persisted_circuit_breaker(self) -> None:
        """Repoe a parada geral se a trava ficou armada da execucao anterior.

        Le do banco em vez de confiar em `risk_manager.circuit_breaker_active`,
        que so e preenchido quando o laco do agente roda pela primeira vez: a
        subida nao pode depender de quem ganha essa corrida.
        """
        try:
            async with session_scope(self.settings) as session:
                config = await RiskConfigRepository(session).get_or_create(
                    self.settings.risk.model_dump(mode="json")
                )
                ativo = config.circuit_breaker_active
                motivo = config.circuit_breaker_reason
        except Exception as exc:
            # Falhava ABERTO: sem saber se a trava estava armada, a abertura
            # seguia solta -- o contrario de "padrao de fabrica de uma trava nunca
            # pode ser solta" logo acima (auditoria de 09/11/2026, L5). O RiskEngine
            # ainda recusa pelo proprio estado, mas esse estado vem do mesmo banco.
            # Barra a abertura (fechar segue passando, D4) e avisa; o operador a
            # solta retomando a execucao pela interface.
            log.error("orchestrator.circuit_breaker_state_unreadable", error=str(exc))
            motivo_trava = f"estado do circuit breaker ilegivel na subida: {exc}"
            execucao = self.agents.get("execution")
            bloquear = getattr(execucao, "block_openings", None)
            if bloquear is not None and getattr(execucao, "openings_blocked", None) is None:
                bloquear(motivo_trava)
            with contextlib.suppress(Exception):
                await self.bus.publish(
                    Topics.ALERTS,
                    {
                        "type": "circuit_breaker_ilegivel",
                        "title": "Abertura bloqueada: estado da trava ilegivel na subida",
                        "message": (
                            f"O banco nao respondeu ao ler o circuit breaker ({exc}). Sem "
                            "saber se a trava estava armada, nenhuma compra sera executada; "
                            "vendas e saidas de protecao continuam passando. Confira o "
                            "circuit breaker na tela Risco e retome o agente de execucao "
                            "para liberar."
                        ),
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                )
            return

        if not ativo:
            return
        log.warning("orchestrator.circuit_breaker_still_tripped", reason=motivo)
        await self.pause_all(
            actor="circuit_breaker",
            reason=motivo or "circuit breaker ainda armado da execucao anterior",
        )

    async def _wait_for_subscriptions(self, agents: tuple[BaseAgent, ...]) -> None:
        """Espera os consumidores estarem de fato inscritos antes de publicar.

        Antes aqui havia um `asyncio.sleep(0)`, que funcionava porque o laco do
        agente assinava direto e uma volta do event loop bastava. Com a caixa de
        entrada duravel existe uma tarefa a mais no caminho, e "dormir zero"
        passaria a ser aposta. Agora a espera termina quando a assinatura existe
        -- e, se nao existir, isso vira erro no log em vez de candle perdido.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SUBSCRIPTION_WAIT_SECONDS
        while loop.time() < deadline:
            missing = [agent.name for agent in agents if not agent.subscriptions_ready]
            if not missing:
                return
            await asyncio.sleep(0.005)
        log.error(
            "orchestrator.subscriptions_not_ready",
            agents=[agent.name for agent in agents if not agent.subscriptions_ready],
            detail="publicar agora pode perder os primeiros candles",
        )

    async def _prime_portfolio(self) -> None:
        """Alimenta precos e produz o snapshot inicial."""
        try:
            # Descoberta ANTES da primeira coleta: sem universo definido, o
            # refresh nao teria par nenhum para buscar e o sistema subiria cego.
            #
            # Serie on-chain antes do primeiro sinal: sem ela o filtro de regime
            # nao se aplica, e isso precisa ser escolha, nao acidente. Buscamos
            # SEMPRE, mesmo com o filtro desligado, por dois motivos concretos:
            # o limiar vigente pode vir do banco (alterado pela interface) e nao
            # do `.env`, entao condicionar a busca ao `.env` deixaria o filtro
            # ligado e inerte; e ter a leitura disponivel permite exibi-la e
            # liga-la pela interface sem reiniciar o processo.
            await self.onchain.refresh_mvrv(force=True)
            await self.market_data.discover_symbols(force=True)
            await self.market_data.refresh()
            await self._preparar_mesa()
            self._sync_paper_prices()
            snapshot = await self.portfolio.build_snapshot()
            self.risk_manager.observe_snapshot(snapshot)
        except Exception as exc:
            # Sem snapshot inicial o sistema sobe mesmo assim: o Risk Manager
            # simplesmente rejeita sinais ate o primeiro ciclo do Portfolio Agent.
            log.warning("orchestrator.portfolio_priming_failed", error=str(exc))

    # ------------------------------------------------------------------
    # Sobrevivencia do processo (achado 3 de D25)
    # ------------------------------------------------------------------
    async def _detect_unclean_shutdown(self) -> str | None:
        """Olha se a execucao anterior desligou ou apenas parou de existir.

        O ensaio de D25 morreu junto com a maquina: sem traceback, com o log
        parando no meio, e nada na subida seguinte dizia isso. Um processo que
        morre em silencio e indistinguivel de um que nunca subiu.

        Manter a arvore de processos viva e trabalho de sistema operacional
        (Tarefa Agendada no Windows, `systemd` no Linux) e nao cabe aqui.
        Deixar a morte VISIVEL cabe: se o ultimo registro de ciclo de vida no
        `audit_log` e uma subida sem parada correspondente, a execucao anterior
        foi derrubada.

        Devolve o instante daquela subida, ou None. Nunca impede o sistema de
        subir -- e observacao, nao portao.
        """
        try:
            async with session_scope(self.settings) as session:
                records = await AuditLogRepository(session).list(limit=LIFECYCLE_SCAN_LIMIT)
        except Exception as exc:
            log.warning("orchestrator.lifecycle_scan_failed", error=str(exc))
            return None

        for record in records:  # mais recente primeiro
            if record.action == "system_stopped":
                return None
            if record.action == "system_started":
                return record.timestamp.isoformat() if record.timestamp else "desconhecido"
        return None

    async def _report_unclean_shutdown(self) -> None:
        if self._unclean_previous_run is None:
            return
        log.error(
            "orchestrator.previous_run_died",
            started_at=self._unclean_previous_run,
            detail="sem registro de parada: o processo anterior foi derrubado",
        )
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "unclean_shutdown",
                "title": "A execucao anterior nao desligou -- ela foi derrubada",
                "message": (
                    f"A subida de {self._unclean_previous_run} nao tem parada "
                    "correspondente no audit_log.\n\n"
                    "Causa tipica: suspensao ou logoff da maquina derrubando a arvore "
                    "de processos. Enquanto o processo nao rodar sob supervisao do "
                    "sistema operacional (Tarefa Agendada com 'executar mesmo sem "
                    "usuario conectado', ou servico), 'deixa rodando por alguns dias' "
                    "nao e uma instrucao que o sistema consegue cumprir."
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    async def _mark_clean_shutdown(
        self, reason: str, deixados: dict[str, list[str]] | None = None
    ) -> None:
        """Deixa no `audit_log` a prova de que este desligamento foi pedido.

        E a contraparte de `_detect_unclean_shutdown`: sem esta marca, todo
        desligamento normal seria denunciado como morte na proxima subida, e um
        alerta que chega sempre deixa de ser lido.

        `deixados` e o que a parada cortou no meio ou deixou na fila, por agente
        (`BaseAgent.deixados_na_parada`): uma parada que corta uma ordem no meio
        nao e "limpa" so porque foi pedida.
        """
        after: dict[str, Any] = {
            "mode": str(self.settings.trading_mode),
            "started_at": self.started_at.isoformat() if self.started_at else None,
        }
        if deixados:
            after["deixados_na_parada"] = deixados
        try:
            async with session_scope(self.settings) as session:
                await AuditLogRepository(session).append(
                    action="system_stopped",
                    target="orchestrator",
                    detail=reason,
                    after=after,
                )
        except Exception as exc:
            # Falhar aqui nao pode impedir o desligamento; o preco e um falso
            # "morreu derrubado" na proxima subida, que e o lado seguro do erro.
            log.warning("orchestrator.shutdown_mark_failed", error=str(exc))

    async def stop(self) -> None:
        # Antes de cancelar qualquer coisa: a partir daqui, tarefa que termina e
        # desligamento, e nao morte. Sem esta marca a supervisao ressuscitaria o
        # que o `stop()` acabou de derrubar.
        self._shutting_down = True

        # O watchdog sai primeiro: ele veria os agentes parando como mortos e os
        # reiniciaria. O listener de alertas fica ate os agentes pararem, para que
        # o que eles publicarem durante a drenagem ainda chegue ao operador.
        await self._cancelar_tarefas_proprias(("_watchdog", "_onchain_refresher", "_mesa_task"))

        # Drenagem em paralelo, um prazo so para todos (`base.PRAZO_DRENAGEM_SEGUNDOS`,
        # dentro do `stop_grace_period`): o evento em processamento -- a ordem no
        # meio do `place_order` -- termina antes do cancelamento.
        agentes = list(self.agents.values())
        await asyncio.gather(*(agent.drenar() for agent in agentes), return_exceptions=True)
        for agent in agentes:
            with contextlib.suppress(Exception):
                await agent.stop()
        await self._cancelar_tarefas_proprias(("_alert_listener",))

        if not self._instancia_recusada:
            # Depois de parar os agentes, e nao antes: um processo morto no meio
            # da drenagem (SIGKILL ao fim do grace) fica sem a marca e a proxima
            # subida o denuncia, que e o lado certo do erro. A instancia recusada
            # nunca operou: marcar aqui escreveria por cima da que esta de pe.
            deixados = {
                agent.name: agent.deixados_na_parada
                for agent in agentes
                if getattr(agent, "deixados_na_parada", None)
            }
            await self._mark_clean_shutdown("desligamento solicitado", deixados)

        # O broker e compartilhado entre Execution e Portfolio, entao quem o
        # criou e quem o fecha -- uma unica vez.
        for resource in (self._broker, self._source):
            if resource is not None:
                with contextlib.suppress(Exception):
                    await resource.close()

        await self.bus.stop()
        await self._soltar_instancia_unica()
        log.info("orchestrator.stopped")

    async def _cancelar_tarefas_proprias(self, atributos: tuple[str, ...]) -> None:
        for atributo in atributos:
            task: asyncio.Task[None] | None = getattr(self, atributo, None)
            if task is not None:
                task.cancel()
                # Tambem a excecao de uma tarefa que morreu sozinha (e ainda nao
                # foi recriada): ela nao pode abortar o desligamento no meio.
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            setattr(self, atributo, None)

    # ------------------------------------------------------------------
    # Controle (usado pela API)
    # ------------------------------------------------------------------
    async def pause_agent(self, name: str, actor: str = "user") -> bool:
        """Pausa um agente. Menos o de execucao -- ver `_block_openings_for`.

        Pausar o agente que fecha posicao desliga o stop-loss, e isso e D4 pelo
        avesso. A decisao ja estava tomada e medida em `DECISION_AGENTS` (a
        parada geral nunca pausa a execucao); o que faltava era `pause_agent`
        honra-la, porque `POST /agents/execution/pause` continua na tela.
        """
        agent = self.agents.get(name)
        if agent is None:
            return False
        if name == "execution":
            await self._block_openings_for(agent, actor)
            return True
        agent.pause()
        await self._audit("agent_paused", name, actor)
        return True

    async def _block_openings_for(self, agent: BaseAgent, actor: str) -> None:
        """Converte "pausar a execucao" em "parar de ABRIR posicao" (D4).

        Medido antes desta conversao, pausando pela propria rota da interface e
        entregando um snapshot com posicao 20% abaixo do preco medio: zero
        ordens enviadas, `_exiting` travado em {'BTC'} para sempre e o alerta ao
        dono dizendo "Stop-loss acionado ... Posicao fechada". O sistema
        afirmava ter protegido uma posicao que seguia aberta -- a mesma familia
        do stop-loss que nao disparava.

        O que o operador quer ao pausar a execucao e parar de operar, e e isso
        que ele recebe: nenhuma compra passa. O que ele nao recebe -- porque
        ninguem deveria poder pedir isso com posicao aberta -- e uma carteira
        sem stop-loss.
        """
        motivo = "pausa da execucao pedida pela interface (D4: fechar continua passando)"
        blocker = getattr(agent, "block_openings", None)
        if blocker is None:
            # Agente sem trava de abertura (dubles de teste). Pausar e o
            # comportamento antigo, entao pausa -- mas o snapshot seguinte cai
            # em `_execution_unavailable` e o operador e avisado em alto.
            agent.pause()
            log.error(
                "orchestrator.execution_paused_without_block",
                detail="agente de execucao sem block_openings: posicoes ficam sem stop-loss",
            )
            await self._audit("agent_paused", "execution", actor, motivo)
            return

        anterior = getattr(agent, "openings_blocked", None)
        # A trava armada por execucao indisponivel e transitoria e nossa: ela
        # cede o lugar ao pedido do operador, que e mais duravel e e o que ele
        # espera ver no dashboard. As outras, nao.
        nossa = anterior is not None and anterior == self._openings_blocked_reason
        ja_bloqueada = anterior is not None and not nossa
        if not ja_bloqueada:
            # Trava ja armada nao troca de motivo: se o circuit breaker a armou,
            # o motivo dele e o que importa no log e no dashboard -- reescrever
            # com "pedida pela interface" apagaria a causa de verdade.
            blocker(motivo)
        # A partir daqui a trava e do operador: a execucao voltar a agir nao a
        # solta, porque soltar apagaria um pedido explicito de parar de operar.
        self._openings_blocked_reason = None
        log.warning(
            "orchestrator.execution_pause_converted",
            actor=actor,
            detail="abertura bloqueada; o agente segue de pe para poder FECHAR posicao",
        )
        await self._audit("execution_openings_blocked", "execution", actor, motivo)
        if ja_bloqueada:
            # Clicar duas vezes nao gera dois alertas (D19).
            return
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "execution_pause_converted",
                "title": "Execucao: abertura bloqueada (o agente NAO foi pausado)",
                "message": (
                    "Voce pediu para pausar o agente de execucao. Ele continua de pe "
                    "de proposito: e o unico caminho por onde uma posicao e FECHADA, "
                    "e pausa-lo desligaria o stop-loss e o take-profit das posicoes "
                    "abertas (D4 -- bloquear a abertura nunca pode bloquear o "
                    "fechamento).\n\n"
                    "O que valeu: NENHUMA compra sera executada a partir de agora. "
                    "Vendas e saidas de protecao continuam passando.\n\n"
                    "Para liberar de novo, retome o agente de execucao pela interface."
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    async def resume_agent(self, name: str, actor: str = "user") -> bool:
        agent = self.agents.get(name)
        if agent is None:
            return False
        # Medido ANTES do `resume()`, que sobrescreve ERROR por RUNNING: retomar um
        # agente em erro deixava o dashboard verde com ele quebrado.
        quebrado = self._precisa_reviver(agent)
        self._reabilitar(name, actor, quebrado=quebrado)
        if name == "execution":
            await self._allow_openings_for(agent, actor)
        agent.resume()

        # Retomar um agente cuja tarefa morreu apenas liberava um gate vazio: o
        # dashboard passava a mostrar "running" e nada rodava.
        if quebrado:
            log.warning("orchestrator.reviving_agent", agent=name, actor=actor)
            await agent.restart()

        await self._audit("agent_resumed", name, actor)
        return True

    @staticmethod
    def _precisa_reviver(agent: BaseAgent) -> bool:
        """Tarefa morta, estado de erro ou surdo: o mesmo "crashed" do watchdog."""
        return (
            not agent.is_running or agent.state is AgentState.ERROR or bool(agent.deaf_topics)
        )

    def _reabilitar(self, name: str, actor: str, *, quebrado: bool) -> None:
        """Devolve o agente a vigilancia do watchdog quando o operador o retoma.

        O watchdog desiste logo DEPOIS de um `restart()` bem-sucedido
        (`_restart_agent`), entao o desistido esta quase sempre com a tarefa
        viva. Limpar `_given_up` so com a tarefa morta -- como era -- deixava o
        botao "retomar" respondendo 200 sem retomar nada: com a execucao,
        `_execution_unavailable` seguia dizendo "o watchdog desistiu" e o
        stop-loss nao rodava ate reiniciar o processo (P0 #8). A contagem de
        reinicios recomeca: o operador assumiu o episodio.
        """
        desistido = name in self._given_up
        if not (desistido or quebrado):
            return
        self._given_up.discard(name)
        self._restart_history.pop(name, None)
        self._restart_alerted.discard(name)
        if desistido:
            log.warning("orchestrator.agent_rehabilitated", agent=name, actor=actor)

    async def _allow_openings_for(self, agent: BaseAgent, actor: str) -> None:
        """Contraparte de `_block_openings_for`, com uma recusa importante.

        Retomar a execucao nao pode desarmar o circuit breaker por uma porta
        lateral: `resume_all` ja e recusado com a trava armada, e liberar a
        abertura aqui seria o mesmo desarme com outro nome.
        """
        unblocker = getattr(agent, "allow_openings", None)
        if unblocker is None:
            return
        if self._circuit_breaker_active():
            log.warning(
                "orchestrator.openings_stay_blocked",
                actor=actor,
                detail="circuit breaker armado; a abertura so volta com ele rearmado",
            )
            return
        unblocker()

    def _circuit_breaker_active(self) -> bool:
        """Tolera montagem incompleta: o atributo pode nem existir ainda."""
        risk = getattr(self, "risk_manager", None)
        return bool(getattr(risk, "circuit_breaker_active", False))

    #: Quem para numa parada geral. `execution` NAO esta aqui, e o motivo e D4.
    #:
    #: Pausar a execucao tambem parava o stop-loss: medido com posicao 20% abaixo
    #: do preco medio, a saida de protecao era emitida pelo Risk Manager e ficava
    #: na fila do agente de execucao, sem virar ordem, ate alguem retomar na
    #: mao. O circuit breaker dispara exatamente quando o mercado esta caindo --
    #: e o momento em que o stop MAIS precisa disparar --, entao pausar a
    #: execucao transformava a trava de protecao em amplificador de prejuizo.
    #:
    #: Pausar o laco do Risk Manager impede que sinal NOVO vire ordem, mas nao
    #: alcanca o pedido que ja foi publicado: a caixa de entrada duravel da
    #: execucao guarda esses pedidos de proposito, e o agente consome um por vez,
    #: com ida ao banco e a exchange. Medido com broker lento e sem pausar nada
    #: na mao: uma compra publicada ANTES da trava terminou preenchida DEPOIS
    #: dela. Por isso a trava tambem desce ate a execucao -- ver `pause_all`.
    DECISION_AGENTS = ("strategy", "risk_manager")

    async def pause_all(self, actor: str = "system", reason: str | None = None) -> None:
        """Para a tomada de decisao e a ABERTURA, mantendo coleta e protecao vivas.

        O Market Data Agent segue rodando de proposito: sem preco atualizado o
        dashboard congela e o circuit breaker perde a referencia para saber
        quando seria seguro voltar. E o Execution Agent segue rodando por uma
        razao mais importante -- ver `DECISION_AGENTS` acima: bloquear a
        abertura de posicao nunca pode bloquear o fechamento dela (D4).

        A escolha nao e entre bloquear tudo e bloquear nada: a execucao passa a
        recusar `Side.BUY` e continua aceitando `Side.SELL`, que e exatamente o
        que D4 pede.
        """
        agents = self.agents
        for name in self.DECISION_AGENTS:
            agent = agents.get(name)
            if agent is not None:
                agent.pause()

        execution = agents.get("execution")
        blocker = getattr(execution, "block_openings", None)
        if blocker is not None:
            blocker(reason or "operacao suspensa")

        await self._audit("all_agents_paused", "system", actor, reason)
        log.warning("orchestrator.paused_all", reason=reason)

    async def resume_all(self, actor: str = "user") -> bool:
        """Retoma todos, inclusive os que o watchdog desistiu (ver `_reabilitar`).

        So o desistido quebrado e reiniciado aqui. O que nao foi desistido segue
        com o watchdog, que o reinicia no proprio ciclo -- e um agente que nunca
        subiu (API sem os agentes) nao pode ser posto para rodar por um rearme.

        Com o circuit breaker armado, RECUSA e devolve `False`: retomar a
        decisao e soltar a abertura e o desarme da trava com outro nome. A regra
        morava so na rota `POST /agents/resume-all`; quem chamasse o
        orquestrador por outro caminho desarmava a trava sem rearme (auditoria de
        09/11/2026, orquestracao L6). O rearme de verdade
        (`/risk/circuit-breaker/reset`) desarma ANTES e por isso passa.
        """
        if self._circuit_breaker_active():
            log.warning(
                "orchestrator.resume_all_refused",
                actor=actor,
                detail="circuit breaker armado; rearme-o antes de retomar",
            )
            return False
        agents = self.agents
        for name, agent in agents.items():
            desistido = name in self._given_up
            quebrado = desistido and self._precisa_reviver(agent)
            if desistido:
                self._reabilitar(name, actor, quebrado=quebrado)
            agent.resume()
            if quebrado:
                log.warning("orchestrator.reviving_agent", agent=name, actor=actor)
                try:
                    await agent.restart()
                except Exception as exc:
                    # Um agente que nao volta nao pode impedir a retomada dos outros.
                    log.error("orchestrator.revive_failed", agent=name, error=str(exc))

        execution = agents.get("execution")
        unblocker = getattr(execution, "allow_openings", None)
        if unblocker is not None:
            unblocker()

        await self._audit("all_agents_resumed", "system", actor)
        return True

    async def health(self) -> dict[str, Any]:
        now = datetime.now(UTC)
        agents = {}
        for name, agent in self.agents.items():
            agents[name] = {
                "state": str(agent.state),
                "running": agent.is_running,
                "paused": agent.is_paused,
                "last_heartbeat": agent.last_beat.isoformat() if agent.last_beat else None,
                "stale": self._is_stale(agent, now),
                "last_error": agent.last_error,
                # "ocioso" e "travado" nao podem parecer a mesma coisa no
                # dashboard: era exatamente a confusao que o watchdog fazia.
                "idle": agent.is_idle,
                "idle_detail": agent.idle_detail or None,
                "pending_events": agent.pending_events,
                "lost_events": agent.lost_events,
                # Surdo e o estado que mais parece saudavel: de pe, sem erro e
                # sem eventos. Tem que ter nome proprio no dashboard.
                "deaf_topics": agent.deaf_topics,
                "inbox_failures": agent.inbox_failures,
                "restarts": agent.restarts,
                "given_up": name in self._given_up,
            }
            if name == "execution":
                # Pausar a execucao vira bloqueio de abertura (D4, ver
                # `_block_openings_for`), entao `paused` seria sempre False e o
                # operador nao teria como ver que a compra esta barrada.
                agents[name]["openings_blocked"] = getattr(agent, "openings_blocked", None)
        return {
            "mode": str(self.settings.trading_mode),
            "exchange": self.settings.exchange,
            # Cada exchange de execucao e a sua saude; as que estao fora da execucao
            # (sem chave, modo) aparecem com o motivo (CRYP-118).
            "exchanges": self.estado_das_exchanges(),
            "symbols": self.market_data.active_symbols,
            "symbols_source": "descoberta" if self.market_data.discovery_enabled else "configurado",
            "strategies": self.strategy.strategy_names,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "circuit_breaker_active": self.risk_manager.circuit_breaker_active,
            "sizing_feasible": self.sizing.feasible if self.sizing else True,
            "sizing_detail": (
                self.sizing.explain(self.settings.trading.quote_currency) if self.sizing else None
            ),
            "agents": agents,
            # As tarefas do orquestrador tambem morrem, e uma delas morta
            # (alertas) apaga o unico caminho de notificacao: precisa ser
            # visivel onde o operador olha, e nao so no log.
            "tasks": self._own_tasks_alive(),
            # Canal que recusa nao levanta: sem isto, "alerta enviado" e "alerta
            # recebido" pareciam a mesma coisa (ver `_conferir_entrega`).
            "alert_delivery": {
                **self.entrega_de_alertas,
                "falhas_por_canal": dict(self.entrega_de_alertas["falhas_por_canal"]),
            },
            # Trava contra um segundo `crypto-traders run` (Postgres): `None` no
            # SQLite, "perdida" quando caiu e nao foi retomada (abertura barrada).
            "instancia_unica": (
                ("perdida" if self._trava_perdida else "mantida") if self._usa_trava else None
            ),
        }

    def vitalidade(self) -> list[str]:
        """O que impede o sistema de proteger a carteira agora; lista vazia e saude.

        E a resposta da sonda de saude do conteiner (`GET /api/health?sonda=1`).
        A sonda antiga so provava que o objeto orquestrador existia: com o laco
        de eventos de pe e os agentes mortos, o conteiner seguia `healthy` e o
        stop -- que e so software -- nao rodava sem ninguem saber (P0 #11).

        Pausa NAO e problema: e pedido do operador (ou do circuit breaker), e
        reiniciar o conteiner por causa dela desfaria o pedido.
        """
        agora = datetime.now(UTC)
        problemas: list[str] = []
        agentes = self.agents
        for nome in AGENTES_CRITICOS:
            agente = agentes.get(nome)
            if agente is None:
                problemas.append(f"{nome}: nao montado")
            elif nome in self._given_up:
                problemas.append(f"{nome}: o watchdog desistiu dele")
            elif not agente.is_running:
                problemas.append(f"{nome}: tarefa parada")
            elif self._is_stale(agente, agora):
                minutos = round(HEARTBEAT_TIMEOUT.total_seconds() / 60)
                problemas.append(f"{nome}: sem sinal de vida ha mais de {minutos} min")

        tarefas = self._own_tasks_alive()
        for nome in ("watchdog", "alert-listener"):
            if not tarefas.get(nome):
                problemas.append(f"tarefa '{nome}' do orquestrador parada")
        if tarefas.get("watchdog"):
            ultimo = self._watchdog_ultimo_ciclo
            atraso = None if ultimo is None else time.monotonic() - ultimo
            if atraso is None or atraso > WATCHDOG_ATRASO_MAXIMO_SEGUNDOS:
                problemas.append(
                    "watchdog sem completar um ciclo ha "
                    + ("tempo indeterminado" if atraso is None else f"{atraso:.0f}s")
                )
        return problemas

    # ------------------------------------------------------------------
    async def _on_snapshot(self, snapshot: PortfolioSnapshot) -> None:
        """Cada snapshot alimenta o Risk Manager e reavalia o circuit breaker."""
        self.risk_manager.observe_snapshot(snapshot)
        self._sync_paper_prices()

        # Metade da supervisao mutua: este caminho e movido pelo Portfolio
        # Agent, entao e daqui que a morte do proprio watchdog e vista.
        #
        # Vem ANTES da protecao de proposito: se o listener de alertas estiver
        # morto, o aviso de "posicoes sem stop-loss" publicado logo abaixo nao
        # chegaria a ninguem. Ressuscitar o carteiro antes de mandar a carta.
        try:
            await self._supervise_own_tasks(datetime.now(UTC))
        except Exception as exc:  # pragma: no cover - defesa em profundidade
            log.error("orchestrator.own_task_supervision_failed", error=str(exc))

        # Protecao antes de qualquer outra coisa: se uma posicao rompeu o stop,
        # fechar vem primeiro. Falhar aqui nao pode impedir o circuit breaker de
        # ser reavaliado logo abaixo -- sao duas defesas independentes, e perder
        # as duas por um erro em uma delas seria o pior desfecho.
        impedimento = self._execution_unavailable()
        if impedimento is not None:
            # Quem nao consegue FECHAR nao pode continuar ABRINDO. Vem antes do
            # aviso de proposito, para que o texto dele diga a verdade sobre o
            # estado em que o sistema ja esta.
            await self._block_openings_while_unavailable(impedimento)
            # Emitir a saida de protecao para um agente que nao vai executa-la e
            # pior que nao emitir: o Risk Manager trava o ativo em `_exiting`
            # para nao vender duas vezes, e essa trava so cai quando o ativo sai
            # da carteira -- ou seja, nunca. O log ficaria com um
            # `risk.protective_exit` como se o stop tivesse agido, e a posicao
            # seguiria aberta e desprotegida em silencio.
            await self._warn_positions_unprotected(snapshot, impedimento)
        else:
            self._unprotected_alerted = False
            self._release_openings_after_recovery()
            try:
                # ATENCAO a quem le o log: `risk.protective_exit` diz que a saida
                # foi EMITIDA, nao que a posicao fechou. A confirmacao e a ordem
                # `filled` na tabela `orders`. Existe um caminho aberto em que as
                # duas coisas divergem -- a ordem de protecao recusada pela
                # exchange (IP fora da whitelist) nao solta `_exiting`, e o ativo
                # nao tem novo stop tentado. Correcao pertence ao Risk Manager
                # (`risk_manager.py:_exiting`), fora deste arquivo.
                await self.risk_manager.enforce_protective_exits(snapshot)
            except Exception as exc:
                log.error("orchestrator.protective_exit_failed", error=str(exc))

        # Saldo que entrou e ninguem autorizou: o sistema nao o usa, e avisar e
        # a unica forma de isso nao virar caixa ocioso silencioso.
        try:
            await self.risk_manager.check_capital_authorization(snapshot)
        except Exception as exc:
            log.error("orchestrator.capital_check_failed", error=str(exc))

        await self._check_sizing(snapshot)

        reason = await self.risk_manager.check_circuit_breaker(snapshot)
        if reason:
            # O aviso ao operador sai por `_listen_alerts`, que e o unico caminho
            # de notificacao: o Risk Manager ja publicou o alerta ao disparar a
            # trava. Enviar aqui tambem geraria duas mensagens do mesmo evento.
            await self.pause_all(actor="circuit_breaker", reason=reason)

    def _execution_unavailable(self) -> str | None:
        """Diz por que a execucao nao vai executar nada, ou None se ela vai.

        A pergunta e "esta agindo?", nao "esta configurada?". Cada linha aqui
        cobre um estado em que o agente de execucao NAO consome a fila de
        ordens -- e o Risk Manager nao pode emitir a saida de protecao para uma
        fila que ninguem drena, porque ele trava o ativo em `_exiting` e o log
        registra `risk.protective_exit` como se o stop tivesse agido.

        A ordem das perguntas vai do estado mais obvio para o que mais se
        parece com saudavel. `is_paused` foi o buraco medido: um agente pausado
        tem `is_running=True`, `deaf_topics=[]`, `last_error=None` e nao esta em
        `_given_up` -- e era o unico destes estados que um clique produz.
        """
        agent = self.agents.get("execution")
        if agent is None:
            return "o agente de execucao nao esta montado"
        if "execution" in self._given_up:
            return "o watchdog desistiu do agente de execucao"
        if not agent.is_running:
            return "o agente de execucao nao esta rodando"
        if agent.deaf_topics:
            return f"o agente de execucao perdeu a assinatura de {agent.deaf_topics}"
        if agent.is_paused:
            # O laco da execucao chama `wait_if_paused()` DEPOIS de tirar o
            # pedido da caixa de entrada: o pedido sai da fila e fica parado
            # dentro do agente. Nem a fila pendente denuncia o problema.
            return "o agente de execucao esta pausado e nao consome a fila de ordens"
        if agent.state is AgentState.ERROR:
            # Tarefa viva e estado de erro convivem: `report_inbox_failure` e
            # `_worker_finished` marcam ERROR sem derrubar o laco principal. Ate
            # o watchdog reiniciar, tratar como se fosse executar e otimismo.
            detalhe = agent.last_error or "sem detalhe"
            return f"o agente de execucao esta em estado de erro ({detalhe})"
        return None

    async def _block_openings_while_unavailable(self, motivo: str) -> None:
        """Com a execucao fora do ar, para de ABRIR tambem.

        Sem isto o sistema ficava no estado mais incoerente que ja existiu aqui:
        no MESMO ciclo em que declara em alto que nao consegue FECHAR posicao
        (`positions_unprotected`, logo abaixo), ele seguia deixando abrir. O
        Risk Manager continuava aprovando compras, que se empilhavam na caixa de
        entrada duravel da execucao para serem executadas quando ela voltasse --
        e, no estado `ERROR` com a tarefa viva, executadas na hora. Medido antes
        desta correcao, no ciclo seguinte ao aviso de posicao exposta:
        `execution.filled side=buy quantity=0.001`. O estado seguro nao e
        "arrisca menos", e "nao arrisca" (disciplina 3).

        A trava e a de ABERTURA, nunca a pausa do agente: pausar quem fecha
        posicao desliga o stop-loss, e foi esse o defeito grave que o item 6
        encontrou na rodada 1 (D4). `Side.SELL` continua passando.
        """
        agent = self.agents.get("execution")
        blocker = getattr(agent, "block_openings", None)
        if blocker is None:
            # Agente ausente ou sem trava de abertura (dubles de teste): nao ha
            # o que travar, e o aviso abaixo diz que a abertura segue solta.
            return
        if getattr(agent, "openings_blocked", None) is not None:
            # Trava ja armada -- pelo circuit breaker ou pela interface -- nao
            # troca de motivo, e nao passa a ser nossa para soltar depois.
            return

        motivo_trava = f"execucao indisponivel: {motivo}"
        blocker(motivo_trava)
        self._openings_blocked_reason = motivo_trava
        log.error(
            "orchestrator.openings_blocked_unavailable",
            reason=motivo,
            detail="abertura barrada enquanto a execucao nao age; fechamento segue passando",
        )
        if self._openings_block_alerted:
            return  # um aviso por episodio (D19); o log registra todos
        self._openings_block_alerted = True
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "openings_blocked_unavailable",
                "title": "Abertura bloqueada -- a execucao nao esta agindo",
                "message": (
                    f"{motivo}.\n\n"
                    "Enquanto isso durar, NENHUMA compra sera executada: se o "
                    "sistema nao consegue FECHAR posicao, ele tambem nao pode "
                    "abrir. Aprovar compras que ficariam esperando na fila da "
                    "execucao seria acumular risco novo justamente sem stop-loss.\n\n"
                    "Vendas e saidas de protecao continuam passando (D4) -- o que "
                    "falta e o agente voltar a consumir a fila. A abertura e "
                    "liberada sozinha quando ele voltar."
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    def _release_openings_after_recovery(self) -> None:
        """Solta a abertura quando -- e somente quando -- a trava e nossa.

        Travar e nunca destravar trocaria um defeito por outro: um erro
        transitorio na execucao aposentaria o sistema em silencio, que e o
        estado que `_check_sizing` existe para denunciar.

        A comparacao com o motivo guardado e o que impede o desarme por porta
        lateral. Se o circuit breaker ou a interface reescreveu a trava depois,
        o motivo corrente ja nao e o nosso e ela fica onde esta -- inclusive
        porque o circuit breaker so volta atras com rearme manual.
        """
        self._openings_block_alerted = False
        if self._openings_blocked_reason is None:
            return
        if self._circuit_breaker_active():
            # Defesa em profundidade: com a trava geral armada a abertura so
            # volta com ela rearmada, a mesma recusa de `_allow_openings_for`.
            return
        agent = self.agents.get("execution")
        if getattr(agent, "openings_blocked", None) != self._openings_blocked_reason:
            self._openings_blocked_reason = None
            return
        unblocker = getattr(agent, "allow_openings", None)
        if unblocker is None:  # pragma: no cover - quem trava sabe destravar
            return
        unblocker()
        self._openings_blocked_reason = None
        log.warning(
            "orchestrator.openings_allowed_recovered",
            detail="a execucao voltou a consumir a fila; abertura liberada",
        )

    def _openings_blocked_now(self) -> bool:
        """Se a abertura esta barrada agora, para o aviso nao mentir."""
        return getattr(self.agents.get("execution"), "openings_blocked", None) is not None

    async def _warn_positions_unprotected(
        self, snapshot: PortfolioSnapshot, motivo: str
    ) -> None:
        """Diz em alto que as posicoes estao sem stop-loss.

        Uma vez por episodio (D19): com o Portfolio Agent rodando a cada 60s,
        avisar a cada snapshot seriam 1.440 mensagens por dia e o aviso deixaria
        de ser lido -- justamente quando ele e o unico que importa.
        """
        expostas = [
            p.asset
            for p in snapshot.positions
            if p.quantity > 0 and p.asset != self.settings.trading.quote_currency
        ]
        log.error(
            "orchestrator.positions_unprotected",
            reason=motivo,
            positions=expostas,
            detail="stop-loss e take-profit nao serao executados",
        )
        if self._unprotected_alerted or not expostas:
            return
        self._unprotected_alerted = True
        abertura = (
            "A ABERTURA de posicao esta bloqueada enquanto isso durar: quem nao "
            "consegue fechar tambem nao abre.\n\n"
            if self._openings_blocked_now()
            else "ATENCAO: a abertura de posicao NAO esta bloqueada -- este agente "
            "de execucao nao tem trava de abertura.\n\n"
        )
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "positions_unprotected",
                "title": "Posicoes SEM stop-loss -- a execucao nao esta agindo",
                "message": (
                    f"{motivo}.\n\n"
                    f"Posicoes expostas: {', '.join(expostas)}.\n\n"
                    + abertura
                    + "Enquanto isso durar, o sistema NAO emite a saida de protecao: "
                    "emitir para um agente que nao executa deixaria o ativo travado "
                    "como 'saida em voo' e o log diria que o stop agiu. Retome o "
                    "agente de execucao pela interface, ou feche as posicoes "
                    "manualmente pela exchange."
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    async def update_trading(self, changes: dict, *, actor: str = "user") -> TradingSettings:
        """Aplica alteracoes de negocio vindas da interface, ja valendo.

        Gravar no banco nao basta: tres coisas dependem de configuracao lida
        **na construcao** dos agentes, e nao a cada uso. Sem reagir aqui, a tela
        mostraria uma configuracao que o sistema nao esta usando -- exatamente a
        divergencia silenciosa que motivou separar ambiente de negocio.
        """
        anterior = self.settings.trading
        novo = await update_trading_config(self.settings, changes, actor=actor)
        if novo == anterior:
            return novo

        # As estrategias sao instanciadas uma vez, na construcao do agente.
        if novo.strategies != anterior.strategies:
            self.strategy.replace_strategies(build_strategies(novo.strategies))

        # A descoberta so revarre no seu proprio intervalo (24h por padrao):
        # mudar o criterio e esperar um dia para ele valer nao seria aceitavel.
        # Universo explicito nao precisa disto -- `active_symbols` le a lista
        # corrente a cada ciclo de coleta.
        criterios = ("quote_currency", "discovery_max_symbols",
                     "discovery_min_quote_volume_24h", "discovery_exclude_assets")
        mudou_criterio = any(
            getattr(novo, campo) != getattr(anterior, campo) for campo in criterios
        )
        if novo.discovery_enabled and (mudou_criterio or not anterior.discovery_enabled):
            await self.market_data.discover_symbols(force=True)

        return novo

    async def _on_universe_change(self, result: DiscoveryResult) -> None:
        """A descoberta define o que o Risk Manager passa a aceitar.

        Sem esta ligacao, os pares descobertos seriam coletados mas rejeitados
        um a um por estarem fora da whitelist estatica -- o sistema pareceria
        funcionar e nunca operaria.
        """
        await self.risk_manager.apply_discovered_universe(result.symbols, result.assets)
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "universe_discovered",
                "title": "Universo de negociacao atualizado",
                "message": (
                    f"Pares selecionados por liquidez: {', '.join(result.symbols)}\n"
                    f"({result.considered} pares avaliados, "
                    f"{result.rejected_low_volume} abaixo do piso de volume)"
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    async def _check_sizing(self, snapshot: PortfolioSnapshot) -> None:
        """Avisa quando patrimonio e limites tornam qualquer ordem impossivel.

        Sem isso o sistema fica no pior estado que existe: de pe, com heartbeat
        verde e dashboard atualizando, rejeitando todo sinal em silencio -- e o
        motivo enterrado numa mensagem tecnica em `risk_events`.
        """
        result = assess_sizing_feasibility(self.risk_manager.limits, snapshot.total_value)
        self.sizing = result

        if result.feasible:
            if self._sizing_alerted:
                self._sizing_alerted = False
                log.info(
                    "orchestrator.sizing_ok",
                    detail=result.explain(self.settings.trading.quote_currency),
                )
            return

        if self._sizing_alerted:
            return

        self._sizing_alerted = True
        explanation = result.explain(self.settings.trading.quote_currency)
        log.error("orchestrator.sizing_infeasible", detail=explanation)
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "sizing_infeasible",
                "title": "Nenhuma ordem e possivel com o patrimonio atual",
                "message": (
                    explanation + "\n\n"
                    "O sistema vai continuar coletando dados e gerando sinais, mas "
                    "TODOS serao rejeitados. Aumente o patrimonio ou ajuste os "
                    "limites de risco na interface."
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    def _sync_paper_prices(self) -> None:
        """Mantem o PaperBroker com precos de mercado reais.

        Em dry_run o broker simulado nao tem de onde tirar preco sozinho; sem
        isso ele recusaria toda ordem a mercado por falta de referencia.
        Brokers reais ignoram esta chamada.
        """
        setter = getattr(self._broker, "set_prices", None)
        if setter is not None:
            setter(self.market_data.precos_para_avaliacao())

    async def _listen_alerts(self) -> None:
        """Caminho único de notificação: tudo que é crítico passa por aqui.

        Os agentes só publicam em `Topics.ALERTS` e não conhecem o notificador.
        Assim existe um lugar só que decide o que chega ao operador, e um alerta
        novo (como o de acesso negado) passa a ser notificado sem que o agente
        precise saber que Telegram existe.

        A assinatura e reaberta se cair. Sendo o caminho unico, uma excecao
        vinda do bus (o `xread` do Redis faz isso ao perder conexao) matava esta
        tarefa e o sistema seguia de pe sem NENHUM alerta chegar ao operador --
        silencio que se parece com "esta tudo bem".

        E nem toda morte levanta excecao: o gerador que simplesmente TERMINA
        deixava este laco fazer `return` como se fosse desligamento. Fora do
        `stop()` isso e falha, e falha aqui e o operador parar de receber
        qualquer aviso. E a mesma licao que `_Inbox.alive` ja tinha aprendido.
        """
        while True:
            try:
                await self._drain_alerts()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("orchestrator.alert_listener_failed", error=str(exc))
            else:
                if self._shutting_down:
                    return  # bus encerrado pelo `stop()`: desligamento normal
                log.error(
                    "orchestrator.alert_stream_ended",
                    detail="a assinatura de ALERTS terminou sem desligamento; reassinando",
                )
                if not self._alert_path_alerted:
                    # Avisar PELO BUS seria pedir socorro pelo telefone que caiu.
                    # Um aviso por episodio (D19): o laco reassina a cada
                    # segundo, e um bus morto viraria uma mensagem por segundo.
                    self._alert_path_alerted = True
                    await self._notify_directly(
                        "Caminho de alertas caiu -- reassinando",
                        "A assinatura de Topics.ALERTS terminou sozinha. Enquanto isso "
                        "durar, nenhum alerta do sistema chega ate voce. O sistema "
                        "continua tentando reassinar.",
                    )
            await asyncio.sleep(1)

    async def _notify_directly(self, title: str, message: str) -> None:
        """Fala com o operador sem passar pelo bus, para quando o bus e o problema."""
        try:
            resultados = await self.notifier.send(title, message)
        except Exception as exc:
            log.error("orchestrator.direct_notify_failed", error=str(exc))
            self._registrar_falha_de_entrega(title, "notificador", str(exc))
            return
        self._conferir_entrega(title, resultados)

    def _conferir_entrega(self, title: str, resultados: Any) -> None:
        """Le o `DeliveryResult` de cada canal, que antes era descartado.

        O canal que RECUSA (SMTP 535, token do WhatsApp vencido) nao levanta:
        devolve `ok=False`. Descartando a lista, o stop-loss e o circuit breaker
        eram "avisados" sem ninguem receber, e so o log de INFO do canal sabia.
        Lista vazia (nenhum canal ligado) e escolha do operador, nao falha: o
        log continua sendo a fonte de verdade.
        """
        for resultado in resultados or ():
            if getattr(resultado, "ok", True):
                self.entrega_de_alertas["entregues"] += 1
                continue
            canal = str(getattr(resultado, "channel", "?"))
            self._registrar_falha_de_entrega(
                title, canal, str(getattr(resultado, "detail", ""))
            )

    def _registrar_falha_de_entrega(self, title: str, canal: str, detalhe: str) -> None:
        """ERROR no log e o estado em `health()["alert_delivery"]`.

        Avisar a falha PELO bus seria pedir socorro pelo telefone que caiu: o
        canal quebrado e o mesmo que levaria o aviso. Por isso o estado fica onde
        o dashboard e a telemetria leem.
        """
        log.error(
            "orchestrator.alert_delivery_failed", channel=canal, detail=detalhe, title=title
        )
        estado = self.entrega_de_alertas
        estado["falhas"] += 1
        estado["falhas_por_canal"][canal] = estado["falhas_por_canal"].get(canal, 0) + 1
        estado["ultima_falha"] = {
            "canal": canal,
            "detalhe": detalhe,
            "titulo": title,
            "quando": datetime.now(UTC).isoformat(),
        }

    async def _drain_alerts(self) -> None:
        assinatura = self.bus.subscribe(Topics.ALERTS)
        # Antes do primeiro `anext`: o gerador do bus registra a assinatura antes
        # da primeira suspensao, entao quem espera este evento (a subida) so volta
        # a rodar com ela no lugar. No bus em memoria; no Redis a assinatura so
        # nasce no primeiro `anext` (ver `bus/redis_streams.py`).
        self._alertas_assinados.set()
        async for alert in assinatura:
            # Alerta chegando de verdade e a prova de que o caminho voltou: e o
            # que rearma o aviso de "o caminho de alertas caiu".
            self._alert_path_alerted = False
            log.warning("orchestrator.alert", **alert)
            title = alert.get("title") or alert.get("type", "Alerta")
            # `detail` na lista porque alertas escritos com essa chave -- entre
            # eles o do stop-loss disparado e o de capital nao autorizado --
            # chegavam ao operador com o corpo VAZIO.
            message = (
                alert.get("message") or alert.get("detail") or alert.get("reason") or ""
            )
            try:
                resultados = await self.notifier.send(title, message)
            except Exception as exc:
                # Falha ao notificar nunca pode derrubar o loop de alertas: o
                # evento já está no log, que é a fonte de verdade da auditoria.
                self._registrar_falha_de_entrega(title, "notificador", str(exc))
                continue
            self._conferir_entrega(title, resultados)

    @property
    def mesa(self) -> MesaDeExchanges | None:
        """A mesa de exchanges, quando o broker e ela (montagens de teste injetam outro)."""
        return self._broker if isinstance(self._broker, MesaDeExchanges) else None

    def estado_das_exchanges(self) -> list[dict[str, Any]]:
        """Cada exchange que o sistema conhece: as que operam e as que estao de fora."""
        estado = self.mesa.estado() if self.mesa is not None else []
        operando = {item["nome"] for item in estado}
        for nome in sorted(SUPPORTED_EXCHANGES - operando):
            estado.append(
                {
                    "nome": nome,
                    "referencia": False,
                    "no_ar": False,
                    "operando": False,
                    "motivo_fora": self.settings.motivo_fora_da_execucao(nome),
                }
            )
        for item in estado:
            item.setdefault("operando", True)
        return estado

    async def _preparar_mesa(self) -> None:
        """Catalogo, taxa e o primeiro preco das exchanges adicionais, na subida.

        Falha aqui nao impede a subida: a exchange fica fora do ar com o motivo, a
        Binance segue operando, e o ciclo da mesa tenta de novo.
        """
        mesa = self.mesa
        if mesa is None or not mesa.varias:
            return
        simbolos = list(self.market_data.active_symbols)
        try:
            await mesa.carregar(simbolos)
            await mesa.atualizar_precos(simbolos)
        except Exception as exc:  # pragma: no cover - a mesa ja trata o que conhece
            log.warning("orchestrator.mesa_falhou_na_subida", error=str(exc))

    async def _atualizar_mesa_sempre(self) -> None:
        """Preco corrente das exchanges adicionais a cada ciclo do mercado.

        Mesma cadencia do Market Data: o roteador compara preco de agora com preco
        de agora. O catalogo e a taxa sao relidos uma vez por dia
        (`mesa.RELEITURA_DO_CATALOGO`), ou ate a primeira leitura dar certo.
        """
        while True:
            await asyncio.sleep(self.settings.trading.market_data_interval_seconds)
            mesa = self.mesa
            if mesa is None:
                return
            simbolos = list(self.market_data.active_symbols)
            try:
                if mesa.precisa_recarregar():
                    await mesa.carregar(simbolos)
                await mesa.atualizar_precos(simbolos)
            except Exception as exc:
                log.warning("orchestrator.mesa_falhou", error=str(exc))

    async def _refresh_onchain_forever(self) -> None:
        """Mantem a serie MVRV atualizada enquanto o sistema roda.

        Sem isto a serie congelava no dia do start: o filtro de regime seguiria
        respondendo com o percentil daquele dia por semanas, e um mercado que
        esquentou depois passaria batido. Um dado velho que parece atual e pior
        que dado nenhum, porque o `None` ao menos desliga o filtro de forma
        visivel no log.
        """
        while True:
            await asyncio.sleep(ONCHAIN_REFRESH_INTERVAL_SECONDS)
            try:
                await self.onchain.refresh_mvrv()
            except Exception as exc:
                # Provedor externo instavel nao derruba o refresher: na proxima
                # volta tenta de novo, e o filtro nao depende disto para operar.
                log.warning("orchestrator.onchain_refresh_failed", error=str(exc))
            try:
                await self._avisar_mvrv_envelhecido()
            except Exception as exc:
                log.warning("orchestrator.onchain_age_check_failed", error=str(exc))

    async def _avisar_mvrv_envelhecido(self) -> None:
        """Alerta UMA vez por episodio quando a serie passa da idade maxima.

        `OnChainProvider.mvrv_reading` ja devolve `None` com o ponto velho (o
        filtro se desliga), mas isso so aparece no log. Com o filtro LIGADO o
        operador escolheu essa protecao, e precisa saber que ela parou -- com o
        filtro desligado nao ha nada que tenha deixado de agir.
        """
        risco = getattr(self, "risk_manager", None)
        limites = risco.limits if risco is not None else self.settings.risk
        ultimo = await self.onchain.ultimo_ponto_mvrv()
        hoje = datetime.now(UTC).date()
        velho = ultimo is None or hoje - ultimo > IDADE_MAXIMA_MVRV
        if not velho or limites.mvrv_max_percentile >= 1.0:
            self._mvrv_velho_alertado = False
            return
        if self._mvrv_velho_alertado:
            return
        self._mvrv_velho_alertado = True
        idade = f"{(hoje - ultimo).days} dias" if ultimo is not None else "sem serie"
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "mvrv_stale",
                "title": "Filtro MVRV desligado: serie on-chain velha",
                "message": (
                    f"O ultimo ponto do MVRV Z-Score em cache e de "
                    f"{ultimo if ultimo is not None else '(nenhum)'} ({idade}; limite de "
                    f"{IDADE_MAXIMA_MVRV.days} dias). A Coin Metrics nao esta respondendo ou "
                    "mudou o formato. Enquanto isso o filtro de regime NAO se aplica: "
                    "compras passam sem a checagem de mercado caro."
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    async def _watch_health(self) -> None:
        """Reinicia agentes que morreram ou pararam de dar sinal de vida.

        Um agente morto em silencio e o pior cenario: o sistema parece saudavel
        enquanto uma etapa da cadeia deixou de existir.
        """
        while True:
            antes = datetime.now(UTC)
            await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)
            try:
                suspensa = await self._observar_relogio(
                    antes, datetime.now(UTC), timedelta(seconds=WATCHDOG_INTERVAL_SECONDS)
                )
                if suspensa and self._vigia_silencio is not None:
                    # A suspensao o watchdog avisa; o silencio so e julgado
                    # depois que o coletor teve tempo de buscar o atrasado.
                    self._vigia_silencio.conceder_carencia()
                await self._check_health_once()
            except Exception as exc:
                # A vigilancia nunca pode morrer por um erro dela mesma: sem
                # watchdog, um agente travado deixa de ser detectado.
                log.error("orchestrator.watchdog_cycle_failed", error=str(exc))
            try:
                await self._conferir_instancia_unica()
            except Exception as exc:
                log.error("orchestrator.trava_conferencia_falhou", error=str(exc))
            try:
                await asyncio.wait_for(
                    self._conferir_silencio(), timeout=PRAZO_CONFERENCIA_DO_SILENCIO_SEGUNDOS
                )
            except Exception as exc:
                log.error("orchestrator.silencio_conferencia_falhou", error=str(exc))
            # Ciclo que terminou, com ou sem erro: o laco anda. Pendurado no
            # meio do ciclo, nao chega aqui e a sonda de saude ve o atraso.
            self._watchdog_ultimo_ciclo = time.monotonic()

    async def _conferir_silencio(self) -> None:
        """O alerta de silencio do motor (CRYP-104): candle ou avaliacao fora do prazo.

        A fronteira com este watchdog esta em `silencio.py`: aqui se cuida da
        vida dos agentes; la, do resultado deles no banco. Agente pausado (pausa
        e escolha) ou desistido (o watchdog ja avisou) nao e julgado la.
        """
        if self._vigia_silencio is None:
            self._vigia_silencio = VigiaDoSilencio(self.settings, self.bus)
        agentes = self.agents

        def julga(nome: str) -> bool:
            agente = agentes.get(nome)
            return agente is not None and not agente.is_paused and nome not in self._given_up

        await self._vigia_silencio.conferir(
            julga_candle=julga("market_data"), julga_avaliacao=julga("strategy")
        )

    async def _observar_relogio(
        self, antes: datetime, depois: datetime, esperado: timedelta
    ) -> bool:
        """Reconhece a maquina parada pelo atraso do proprio watchdog.

        Se o `sleep` voltou muito depois do pedido, o processo inteiro ficou
        congelado -- e a falta de batida dos agentes nesse intervalo nao diz nada
        sobre eles. Em vez de reiniciar (e, em tres ciclos, desistir e pausar tudo),
        os agentes ganham um timeout inteiro de carencia. Travamento DE VERDADE
        continua sendo pego: passada a carencia, quem nao bateu e reiniciado.

        A deteccao usa relogio de parede (no Linux o `sleep` corre no monotonico,
        que PARA durante a suspensao), mas o prazo da carencia corre no
        monotonico. No maximo uma carencia por `CARENCIA_INTERVALO_MINIMO`, e o
        historico de reinicios NAO e zerado: um falso positivo (processo
        engasgado) nao pode apagar a contagem de um agente em laco de queda.
        Devolve True quando concedeu a carencia.
        """
        atraso = (depois - antes) - esperado
        if atraso < SUSPENSAO_MINIMA:
            return False
        minutos = round(atraso.total_seconds() / 60)
        agora = time.monotonic()
        teto = CARENCIA_INTERVALO_MINIMO.total_seconds()
        if self._carencia_concedida_em is not None and agora - self._carencia_concedida_em < teto:
            log.warning(
                "orchestrator.parada_repetida",
                parada_minutos=minutos,
                detail="nova parada dentro da hora: sem nova carencia, o watchdog segue julgando",
            )
            return False
        self._carencia_concedida_em = agora
        self._carencia_ate = agora + HEARTBEAT_TIMEOUT.total_seconds()
        carencia_min = round(HEARTBEAT_TIMEOUT.total_seconds() / 60)
        log.warning(
            "orchestrator.maquina_suspensa",
            parada_minutos=minutos,
            carencia_minutos=carencia_min,
            detail="o processo ficou congelado; agentes nao sao julgados ate a carencia acabar",
        )
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "host_suspended",
                "title": f"Maquina parada por ~{minutos} min",
                "message": (
                    f"O sistema ficou congelado por cerca de {minutos} minutos (suspensao da "
                    "maquina ou VM pausada). Nesse intervalo nenhum preco foi lido e nenhum "
                    f"stop foi avaliado. Os agentes tem {carencia_min} min para voltar a "
                    "dar sinal de vida antes de qualquer reinicio."
                ),
            },
        )
        return True

    def _is_stale(self, agent: BaseAgent, now: datetime) -> bool:
        """Ha quanto tempo o agente nao da sinal de vida.

        A referencia e a ultima batida ou, se ele nunca bateu, a subida da
        tarefa. Sem essa segunda parte, `last_beat is None` significava
        eternidade: um agente que sobe e nunca bate -- o pior caso -- passava
        despercebido para sempre.
        """
        if agent.is_paused:
            return False
        # A referencia mais RECENTE entre a batida e a (re)subida. Era
        # `last_beat or started_at`: com batida antiga, o agente recem-reiniciado
        # continuava medido pela batida de antes do reinicio, nascia "sem sinal de
        # vida" e era reiniciado de novo no ciclo seguinte -- tres reinicios em tres
        # minutos e a desistencia, sem dar a ele o prazo que o timeout promete.
        referencias = [r for r in (agent.last_beat, agent.started_at) if r is not None]
        if not referencias:
            return False
        if self._carencia_ate is not None and time.monotonic() < self._carencia_ate:
            return False
        return (now - max(referencias)) > HEARTBEAT_TIMEOUT

    async def _check_health_once(self) -> None:
        """Um ciclo de vigilancia.

        Separado do laco para que o teste possa exercer o diagnostico sem
        esperar `WATCHDOG_INTERVAL_SECONDS`.
        """
        now = datetime.now(UTC)
        await self._supervise_own_tasks(now)
        for name, agent in self.agents.items():
            # Surdo conta como falha, e nao "so" como falta de sinal de vida: o
            # agente esta de pe e nao ouve mais o topico, entao esperar o timeout
            # seriam mais 10 minutos de evento de publicacao unica caindo no
            # vazio. Reiniciar reassina.
            deaf = agent.deaf_topics
            crashed = agent.state is AgentState.ERROR or not agent.is_running or bool(deaf)
            stale = self._is_stale(agent, now)
            if deaf:
                log.error("orchestrator.agent_deaf", agent=name, topics=deaf)

            if name in self._given_up:
                continue
            if agent.is_paused and not crashed:
                # Pausa pedida pelo operador (ou pelo circuit breaker) nao e
                # travamento: o agente esta parado porque foi mandado parar.
                continue
            if not crashed and not stale:
                self._note_healthy(name, now)
                continue

            await self._restart_agent(name, agent, crashed=crashed, stale=stale, now=now)

    #: As tarefas do proprio orquestrador: nome, atributo e como recria-las.
    #:
    #: Elas nao sao agentes e nao tinham vigilancia NENHUMA -- o watchdog cuidava
    #: de todo mundo menos de si mesmo. Se `_listen_alerts` morre, o operador
    #: para de receber qualquer aviso; se `_watchdog` morre, agente travado deixa
    #: de ser detectado. Nos dois casos o sistema segue verde.
    OWN_TASKS = (
        ("watchdog", "_watchdog", "_watch_health"),
        ("alert-listener", "_alert_listener", "_listen_alerts"),
        ("onchain-refresher", "_onchain_refresher", "_refresh_onchain_forever"),
        ("mesa-de-exchanges", "_mesa_task", "_atualizar_mesa_sempre"),
    )

    #: Tarefas que so existem em certas montagens: ausentes, nao contam como paradas.
    OWN_TASKS_OPCIONAIS = frozenset({"_mesa_task"})

    def _own_tasks_alive(self) -> dict[str, bool]:
        """Quais tarefas do orquestrador estao de pe agora."""
        estado: dict[str, bool] = {}
        for nome, atributo, _ in self.OWN_TASKS:
            task: asyncio.Task[None] | None = getattr(self, atributo, None)
            if task is None and atributo in self.OWN_TASKS_OPCIONAIS:
                continue
            estado[nome] = task is not None and not task.done()
        return estado

    async def _supervise_own_tasks(self, now: datetime) -> None:
        """Ressuscita tarefa do orquestrador que morreu, e diz que morreu.

        A supervisao e MUTUA de proposito: este metodo roda no ciclo do watchdog
        e tambem no caminho do snapshot, movido pelo Portfolio Agent. Um
        supervisor que so rodasse dentro do watchdog nunca perceberia a morte do
        proprio watchdog -- que e justamente a tarefa cuja morte apaga toda a
        deteccao de travamento.
        """
        if self._shutting_down:
            return
        for nome, atributo, metodo in self.OWN_TASKS:
            task: asyncio.Task[None] | None = getattr(self, atributo, None)
            chave = f"task:{nome}"
            if task is None or not task.done():
                # `None` e a montagem de teste, que nunca subiu estas tarefas.
                self._note_healthy(chave, now)
                continue

            erro: BaseException | None = None
            if not task.cancelled():
                with contextlib.suppress(Exception):
                    erro = task.exception()
            historico = self._recent_restarts(chave, now)
            historico.append(now)
            self._restart_history[chave] = historico
            log.error(
                "orchestrator.own_task_died",
                task=nome,
                error=str(erro) if erro else None,
                cancelled=task.cancelled(),
                attempt=len(historico),
            )
            setattr(self, atributo, asyncio.create_task(getattr(self, metodo)(), name=nome))

            if chave in self._restart_alerted:
                continue  # um alerta por episodio (D19); o log registra todas
            self._restart_alerted.add(chave)
            await self.bus.publish(
                Topics.ALERTS,
                {
                    "type": "orchestrator_task_died",
                    "title": f"Tarefa interna '{nome}' morreu e foi recriada",
                    "message": (
                        f"erro: {erro or 'terminou sem excecao'}\n\n"
                        + _OWN_TASK_CONSEQUENCE.get(nome, "")
                        + "\nA tarefa foi recriada. Novas mortes do mesmo episodio "
                        "ficam so no log."
                    ),
                    "timestamp": now.isoformat(),
                },
            )

    def _restart_window(self) -> timedelta:
        """Lida do modulo a cada chamada para acompanhar o timeout vigente."""
        return HEARTBEAT_TIMEOUT * RESTART_WINDOW_FACTOR

    def _recent_restarts(self, name: str, now: datetime) -> list[datetime]:
        """Reinicios ainda dentro da janela, descartando os antigos."""
        window = self._restart_window()
        recent = [when for when in self._restart_history.get(name, []) if now - when <= window]
        if recent:
            self._restart_history[name] = recent
        else:
            self._restart_history.pop(name, None)
        return recent

    def _note_healthy(self, name: str, now: datetime) -> None:
        """Fecha o episodio e rearma o alerta -- mas so quando ele acabou mesmo.

        Um ciclo saudavel nao encerra episodio nenhum: logo depois de um
        reinicio o agente SEMPRE parece saudavel, porque `_is_stale` mede a
        partir de `started_at` e ele acabou de ser renovado. Era assim que a
        contagem zerava sozinha e a desistencia nunca armava. O episodio so
        fecha quando a janela inteira passa sem um reinicio novo.
        """
        if self._recent_restarts(name, now):
            return
        if name in self._restart_alerted:
            self._restart_alerted.discard(name)
            log.info("orchestrator.agent_recovered", agent=name)

    async def _restart_agent(
        self, name: str, agent: BaseAgent, *, crashed: bool, stale: bool, now: datetime
    ) -> None:
        history = self._recent_restarts(name, now)
        history.append(now)
        self._restart_history[name] = history
        streak = len(history)
        reason = "falha" if crashed else "sem sinal de vida"

        log.error(
            "orchestrator.restarting_agent",
            agent=name,
            crashed=crashed,
            stale=stale,
            attempt=streak,
            error=agent.last_error,
        )

        try:
            lost = await agent.restart()
        except Exception as exc:
            log.error("orchestrator.restart_failed", agent=name, error=str(exc))
            lost = None

        if streak >= MAX_RESTART_ATTEMPTS:
            await self._give_up_on(name, agent, reason=reason, attempts=streak, now=now)
            return

        if name in self._restart_alerted:
            # Um alerta por episodio, e episodio e uma JANELA DE TEMPO. Foram 17
            # alertas em 16 minutos em D25, no ritmo de 1.440 por dia -- e um
            # alerta que chega sempre deixa de ser lido (o mesmo criterio de
            # D19). O log registra todas as vezes.
            return

        self._restart_alerted.add(name)
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "agent_restarted",
                "title": f"Agente '{name}' reiniciado",
                "message": (
                    f"motivo: {reason}\n"
                    f"ultimo erro: {agent.last_error or 'nenhum'}\n"
                    + (
                        f"evento perdido no meio do processamento: {lost}\n"
                        if lost
                        else "nenhum evento perdido: a assinatura sobreviveu ao reinicio\n"
                    )
                    + "Novos reinicios do mesmo episodio ficam so no log."
                ),
                "timestamp": now.isoformat(),
            },
        )

    async def _give_up_on(
        self, name: str, agent: BaseAgent, *, reason: str, attempts: int, now: datetime
    ) -> None:
        """Para de reiniciar e para de operar.

        Insistir nao consertou nada em D25. E um agente da cadeia que nao volta
        significa que o sistema nao sabe mais o que esta acontecendo -- entao
        ele recusa operar em vez de operar com uma etapa faltando. O estado
        seguro nao e "arrisca menos", e "nao arrisca".
        """
        self._given_up.add(name)
        log.error(
            "orchestrator.agent_unrecoverable",
            agent=name,
            attempts=attempts,
            reason=reason,
            error=agent.last_error,
        )
        consequencia = (
            "O watchdog parou de tentar e a tomada de decisao foi pausada. "
            "Investigue o log e retome o agente pela interface."
        )
        if name == "execution":
            # A consequencia que importa nao e "parou de decidir": e que NENHUMA
            # ordem sai mais, inclusive as de protecao. Dizer so o primeiro
            # deixaria o operador tranquilo com a carteira desprotegida.
            consequencia = (
                "ATENCAO: sem o agente de execucao NENHUMA ordem sai da fila -- "
                "as posicoes abertas estao SEM stop-loss e SEM take-profit ate ele "
                "voltar. O sistema parou de decidir tambem, mas isso e o menor dos "
                "dois problemas agora. Considere fechar posicoes manualmente pela "
                "exchange e retome o agente pela interface."
            )
        await self.bus.publish(
            Topics.ALERTS,
            {
                "type": "agent_unrecoverable",
                "title": f"Agente '{name}' nao volta -- operacao suspensa",
                "message": (
                    f"{attempts} reinicios na mesma janela nao resolveram ({reason}).\n"
                    f"ultimo erro: {agent.last_error or 'nenhum'}\n\n" + consequencia
                ),
                "timestamp": now.isoformat(),
            },
        )
        await self.pause_all(
            actor="watchdog", reason=f"agente '{name}' nao recuperou em {attempts} tentativas"
        )

    async def _audit(
        self, action: str, target: str, actor: str, detail: str | None = None
    ) -> None:
        async with session_scope(self.settings) as session:
            await AuditLogRepository(session).append(
                action=action, actor=actor, target=target, detail=detail
            )
