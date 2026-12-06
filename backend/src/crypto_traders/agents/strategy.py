"""Strategy / Signal Agent.

Reage a candles fechados, roda as estrategias configuradas e publica `Signal`.

Este agente **nunca** executa ordens e nem sequer conhece o broker. Ele responde
apenas "para onde e com quanta convicção"; tamanho, stop e take-profit sao
decisao exclusiva do Risk Manager.

Cada candle fechado deixa uma linha por estrategia configurada em
`strategy_evaluations` (o registro do Radar, CRYP-101): o que ela concluiu
(`strategies.base.Resultado`), os indicadores, quanto falta para o gatilho de
compra e o id do sinal quando houve. Inclusive a estrategia muda por
aquecimento, a janela recusada e a estrategia que levantou excecao -- antes,
essas tres so existiam no log, e "o motor avaliou e nao viu entrada" era
indistinguivel de "o motor parou".
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ..bus import EventBus, Topics
from ..config import Settings
from ..db.repositories import (
    CandleRepository,
    SignalRepository,
    StrategyEvaluationRepository,
)
from ..db.session import session_scope
from ..domain.models import Candle, Signal
from ..strategies import Diagnostico, MarketFrame, Resultado, Strategy
from .base import BaseAgent

#: De quanto em quanto tempo podar o registro do Radar pela retencao.
INTERVALO_DA_PODA = timedelta(days=1)


class StrategyAgent(BaseAgent):
    name = "strategy"

    def __init__(self, bus: EventBus, strategies: list[Strategy], settings: Settings) -> None:
        super().__init__(bus)
        self._strategies = strategies
        self._settings = settings
        self._fetch_candles = self._greediest_warmup(strategies)
        self._muted: dict[str, tuple[str, ...]] = {}
        """Ultima combinacao de estrategias mudas por aquecimento, por simbolo.

        Existe so para nao repetir a mesma linha de log a cada candle. O
        projeto ja pagou por log repetitivo: o watchdog alertou 1.440 vezes por
        dia sobre o mesmo agente ocioso e o ruido virou cegueira."""
        self._ultima_poda: datetime | None = None

    @staticmethod
    def _greediest_warmup(strategies: list[Strategy]) -> int:
        """Quantos candles buscar: o suficiente para a estrategia mais exigente.

        Isto dimensiona a BUSCA, e nao mais a decisao. Antes, o mesmo maximo
        tambem era a porta de entrada: o agente saia sem avaliar NENHUMA
        estrategia quando o simbolo tinha menos candles que o maximo, e so
        registrava em `log.debug` -- invisivel com `LOG_LEVEL=INFO`. Habilitar
        `macd_trend` pela interface eleva a exigencia de 26 para 105 candles;
        em 1d, um par recem-descoberto ficava meses sem nenhuma estrategia,
        inclusive as que ja tinham aquecimento sobrando, e nada no log em nivel
        operacional dizia isso. E a mesma familia de defeito do reindex
        assimetrico: o sistema segue verde operando com menos estrategias do
        que as configuradas.
        """
        return max((s.min_candles for s in strategies), default=50)

    @property
    def strategy_names(self) -> list[str]:
        return [s.name for s in self._strategies]

    def replace_strategies(self, strategies: list[Strategy]) -> None:
        """Troca as estrategias ativas sem reiniciar o agente.

        Alterar a lista pela interface precisa valer no proximo candle, nao no
        proximo restart -- se exigisse restart, a tela mostraria uma
        configuracao que o sistema nao esta usando, que e o modo de falha que
        esta separacao de ambiente e negocio existe para eliminar.
        """
        self._strategies = strategies
        self._fetch_candles = self._greediest_warmup(strategies)
        self._muted.clear()  # a proxima recusa por aquecimento volta a ser dita
        self.log.info("strategy.replaced", estrategias=self.strategy_names)

    async def _run(self) -> None:
        async for candle in self.bus.subscribe(Topics.CANDLES):
            await self.wait_if_paused()
            try:
                await self._on_candle(candle)
            except Exception as exc:
                # Um erro em uma estrategia nao pode encerrar a assinatura do
                # bus -- isso silenciaria todos os sinais dali em diante.
                self.log.exception("strategy.evaluation_failed", error=str(exc))
            await self.heartbeat()

    async def _on_candle(self, candle: Candle) -> None:
        if not candle.closed:
            return

        async with session_scope(self._settings) as session:
            candles = await CandleRepository(session).recent(
                str(candle.exchange),
                candle.symbol,
                candle.timeframe,
                max(self._fetch_candles + 10, self._settings.trading.candle_history_limit),
            )

        # Cada estrategia e julgada pelo PROPRIO aquecimento. Uma exigente nao
        # pode calar as outras: `ma_crossover` precisa de 26 candles e nao tem
        # por que emudecer porque `macd_trend`, habilitada ao lado, precisa de
        # 105. (A propria `evaluate` reconfere via `_has_warmup`; aqui o ponto e
        # nao descartar o simbolo inteiro, e dizer quem ficou de fora.)
        prontas = [s for s in self._strategies if len(candles) >= s.min_candles]
        mudas = tuple(s.name for s in self._strategies if len(candles) < s.min_candles)
        if mudas and self._muted.get(candle.symbol) != mudas:
            # Nivel INFO, nao DEBUG: "o sistema esta operando com menos
            # estrategias do que as configuradas" e informacao operacional, e em
            # DEBUG ela nao aparece com o `LOG_LEVEL` de producao.
            self.log.info(
                "strategy.warmup_incompleto",
                symbol=candle.symbol,
                timeframe=candle.timeframe,
                candles=len(candles),
                mudas=list(mudas),
                avaliando=[s.name for s in prontas],
                motivo="candles insuficientes para o aquecimento declarado",
            )
        self._muted[candle.symbol] = mudas

        diagnosticos: dict[str, Diagnostico] = {
            s.name: Diagnostico.aquecendo(len(candles), s.min_candles)
            for s in self._strategies
            if s not in prontas
        }
        market: MarketFrame | None = None
        if prontas:
            try:
                market = MarketFrame.from_candles(candles)
            except ValueError as exc:
                # Janela recusada pelo dado (hoje: `open_time` repetido). Recusar e
                # o comportamento certo, mas recusa calada faz o agente parecer
                # ocioso -- e o nivel tem que ser visivel com `LOG_LEVEL=INFO`.
                self.log.warning(
                    "strategy.janela_recusada",
                    symbol=candle.symbol,
                    timeframe=candle.timeframe,
                    candles=len(candles),
                    motivo=str(exc),
                )
                for strategy in prontas:
                    diagnosticos[strategy.name] = Diagnostico(
                        Resultado.JANELA_RECUSADA, detalhe=str(exc)
                    )

        signals: list[Signal] = []
        if market is not None:
            for strategy in prontas:
                try:
                    diagnostico = strategy.diagnose(market)
                except Exception as exc:
                    self.log.exception(
                        "strategy.failed",
                        strategy=strategy.name,
                        symbol=candle.symbol,
                        error=str(exc),
                    )
                    diagnostico = Diagnostico(
                        Resultado.ERRO, detalhe=f"{type(exc).__name__}: {exc}"
                    )
                diagnosticos[strategy.name] = diagnostico
                if diagnostico.signal is not None:
                    signals.append(diagnostico.signal)

        if signals:
            await self._publicar(signals)
        await self._registrar(candle, diagnosticos)

    async def _publicar(self, signals: list[Signal]) -> None:

        # Persistimos antes de publicar: um sinal que chega ao Risk Manager e
        # some do banco por causa de um crash quebraria a auditoria.
        async with session_scope(self._settings) as session:
            repository = SignalRepository(session)
            for signal in signals:
                await repository.save(signal)

        for signal in signals:
            self.log.info(
                "strategy.signal",
                strategy=signal.strategy,
                symbol=signal.symbol,
                direction=str(signal.direction),
                confidence=round(signal.confidence, 3),
                reason=signal.reason,
            )
            await self.bus.publish(Topics.SIGNALS, signal)

    async def _registrar(self, candle: Candle, diagnosticos: dict[str, Diagnostico]) -> None:
        """Grava uma linha por estrategia no registro do Radar, e poda 1x por dia.

        Depois de publicar os sinais, e em transacao propria: o registro e
        diagnostico, e uma falha ao grava-lo nao pode atrasar nem desfazer um
        sinal. Falha aqui vai para o log em nivel de erro (o Radar mostraria
        um buraco), e o agente segue.
        """
        agora = datetime.now(UTC)
        linhas = [
            {
                "exchange": str(candle.exchange),
                "symbol": candle.symbol,
                "timeframe": candle.timeframe,
                "strategy": nome,
                "candle_time": candle.open_time,
                "evaluated_at": agora,
                "result": str(d.resultado),
                "trigger_side": str(d.gatilho) if d.gatilho is not None else None,
                "distance": d.distancia,
                "threshold": d.limiar,
                "distance_unit": d.unidade,
                "proximity": d.proximidade,
                "indicators": dict(d.indicadores),
                "detail": d.detalhe,
                "signal_id": d.signal.id if d.signal is not None else None,
            }
            for nome, d in diagnosticos.items()
        ]
        try:
            async with session_scope(self._settings) as session:
                repository = StrategyEvaluationRepository(session)
                await repository.save_many(linhas)
                podadas = await self._podar_se_for_hora(repository, agora)
        except Exception as exc:
            self.log.exception(
                "strategy.registro_falhou",
                symbol=candle.symbol,
                timeframe=candle.timeframe,
                avaliacoes=len(linhas),
                error=str(exc),
            )
            return
        if podadas:
            self.log.info(
                "strategy.registro_podado",
                linhas=podadas,
                retencao_dias=self._settings.trading.radar_retention_days,
            )

    async def _podar_se_for_hora(
        self, repository: StrategyEvaluationRepository, agora: datetime
    ) -> int:
        """Retencao do registro: apaga candles mais velhos que `radar_retention_days`.

        Uma vez por dia por processo (a primeira no primeiro candle depois de
        subir). A retencao e de negocio e vem do banco, entao vale a de agora:
        reduzir na tela poda no proximo dia.
        """
        if self._ultima_poda is not None and agora - self._ultima_poda < INTERVALO_DA_PODA:
            return 0
        self._ultima_poda = agora
        dias = self._settings.trading.radar_retention_days
        return await repository.prune(agora - timedelta(days=dias))
