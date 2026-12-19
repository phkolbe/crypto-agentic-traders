"""Schemas da API.

Valores monetarios trafegam como **string**, nao float. JSON nao tem decimal, e
`0.1 + 0.2` em JavaScript da `0.30000000000000004` -- em uma tela que mostra
dinheiro, isso vira centavo errado. O frontend converte com precisao onde
precisa e formata para exibicao.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)


class MoneyModel(BaseModel):
    """Base que serializa todo `Decimal` como string."""

    model_config = ConfigDict(from_attributes=True)

    @field_serializer("*", when_used="json")
    def _decimals_as_string(self, value: Any) -> Any:
        return str(value) if isinstance(value, Decimal) else value


# ---------------------------------------------------------------------------
class PositionOut(MoneyModel):
    asset: str
    quantity: Decimal
    average_price: Decimal | None = None
    current_price: Decimal | None = None
    market_value: Decimal = Decimal(0)
    unrealized_pnl: Decimal = Decimal(0)
    por_exchange: dict[str, Decimal] = Field(default_factory=dict)
    """Quanto da posicao esta em cada exchange (CRYP-118); vazio = so a de referencia."""


class PortfolioOut(MoneyModel):
    timestamp: datetime
    total_value: Decimal
    cash_value: Decimal
    positions_value: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    allocations: dict[str, float]
    positions: list[PositionOut]
    mode: str


class EquityPoint(MoneyModel):
    """Um ponto da serie: o ultimo retrato de uma faixa de tempo (o "fechamento")."""

    timestamp: datetime
    total_value: Decimal
    cash_value: Decimal | None = None
    positions_value: Decimal | None = None
    realized_pnl: Decimal | None = None
    unrealized_pnl: Decimal | None = None
    allocations: dict[str, float] = Field(default_factory=dict)


class FechamentoBenchmark(MoneyModel):
    timestamp: datetime
    close: Decimal


class BenchmarkOut(MoneyModel):
    simbolo: str
    """Ex.: `BTC/USDC` -- o BTC na moeda de cotacao do sistema."""
    fechamentos: list[FechamentoBenchmark]


class ResultadoParOut(MoneyModel):
    simbolo: str
    moeda: str
    realizado: Decimal
    vendas: int
    ganhos: int
    perdas: int
    compras: int
    taxas: Decimal
    vendas_sem_base: int


class MotivoOut(BaseModel):
    motivo: str
    """Canonico: par, ativo e numeros trocados por marcadores (<par>, <ativo>, <n>)."""
    total: int
    exemplo: str


class RiscoOut(BaseModel):
    aprovadas: int
    rejeitadas: int
    motivos: list[MotivoOut]


class AnaliseOut(MoneyModel):
    """Tudo o que a tela Portfolio precisa alem da serie amostrada."""

    inicio: datetime
    fim: datetime
    moeda: str
    modo: str
    fechamentos_diarios: list[EquityPoint]
    """Ultimo retrato de cada dia UTC, desde o dia ANTERIOR ao inicio (base do
    primeiro retorno diario)."""
    benchmark: BenchmarkOut | None
    pares: list[ResultadoParOut]
    risco: RiscoOut


class PortfolioSummary(MoneyModel):
    """Cards do topo do dashboard."""

    current: PortfolioOut | None
    change_24h_pct: float | None = None
    change_7d_pct: float | None = None
    change_since_start_pct: float | None = None
    trades_today: int = 0


# ---------------------------------------------------------------------------
class TradeOut(MoneyModel):
    id: str
    executed_at: datetime
    exchange: str
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    notional: Decimal
    fee: Decimal
    fee_currency: str | None
    origin: str
    strategy: str | None
    signal_id: str | None
    mode: str
    realized_pnl: Decimal | None
    notes: str | None


class TradePage(BaseModel):
    items: list[TradeOut]
    total: int
    limit: int
    offset: int


class ManualTradeIn(BaseModel):
    """Lancamento de uma operacao feita fora do sistema (app da exchange).

    Entra na mesma tabela `trades` com `origin=manual`, mantendo um historico
    unico -- e alimentando o calculo de preco medio junto com as operacoes dos
    agentes.

    Esse preco medio e a base do stop e do alvo. Por isso o lancamento tem as
    travas de uma mutacao de dinheiro (auditoria de 09/11/2026, P0 #12): um
    zero a menos no preco levava o stop do BTC de ~92 mil para ~51 mil sem
    aviso. `extra="forbid"` pelo mesmo motivo dos outros `*In`: um typo em
    `aceitar_preco_fora_do_mercado` nao pode virar "nao enviei".
    """

    model_config = ConfigDict(extra="forbid")

    # `AwareDatetime`: sem fuso, "15:00" de Brasilia seria gravado como 15:00 UTC,
    # tres horas fora de lugar na ordem que reapura o custo medio.
    executed_at: AwareDatetime
    exchange: str = Field(min_length=1, max_length=32)
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,12}/[A-Z0-9]{2,12}$")
    side: str = Field(pattern="^(buy|sell)$")
    quantity: Decimal = Field(gt=0)
    price: Decimal = Field(gt=0)
    fee: Decimal = Field(default=Decimal(0), ge=0)
    fee_currency: str | None = None
    notes: str | None = Field(default=None, max_length=500)

    confirm: bool = Field(
        default=False,
        description=(
            "Confirmacao explicita: o lancamento entra no preco medio, que define "
            "o stop e o alvo da posicao."
        ),
    )
    aceitar_preco_fora_do_mercado: bool = Field(
        default=False,
        description=(
            "Registra mesmo com o preco longe do ultimo preco conhecido do par "
            "(operacao antiga, de outra epoca de preco). Sem isto a rota devolve 409."
        ),
    )

    @field_validator("executed_at")
    @classmethod
    def _nao_no_futuro(cls, valor: datetime) -> datetime:
        # Folga de alguns minutos para relogios desalinhados entre o aparelho
        # do operador e o servidor; mais que isso e digitacao errada.
        if valor > datetime.now(UTC) + timedelta(minutes=5):
            raise ValueError("executed_at esta no futuro")
        return valor


# ---------------------------------------------------------------------------
class SignalOut(MoneyModel):
    id: str
    created_at: datetime
    exchange: str
    symbol: str
    timeframe: str
    strategy: str
    direction: str
    confidence: float
    reason: str
    reference_price: Decimal
    indicators: dict[str, Any]


class RiskEventOut(MoneyModel):
    id: str
    created_at: datetime
    event_type: str
    signal_id: str | None
    decision: str | None
    reasons: list[str]
    approved_quantity: Decimal | None
    approved_notional: Decimal | None
    stop_loss: Decimal | None
    take_profit: Decimal | None
    snapshot: dict[str, Any]


class OrderOut(MoneyModel):
    id: str
    created_at: datetime
    client_order_id: str
    exchange_order_id: str | None
    symbol: str
    side: str
    order_type: str
    quantity: Decimal
    price: Decimal | None
    notional: Decimal
    stop_loss: Decimal | None
    take_profit: Decimal | None
    status: str
    filled_quantity: Decimal
    average_price: Decimal | None
    strategy: str | None
    mode: str
    error: str | None


class AuditEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    timestamp: datetime
    actor: str
    action: str
    target: str | None
    detail: str | None
    before: dict[str, Any]
    after: dict[str, Any]


class AtividadeOut(BaseModel):
    """Um item do feed "Atividade em tempo real", lido do banco.

    `event` e `data` tem a forma da mensagem do WebSocket (`routes/ws.py`), para a
    tela descrever historico e tempo real com a mesma funcao e reconhecer o mesmo
    evento vindo pelos dois caminhos. `system` so existe aqui: subida e parada
    ficam no `audit_log` e nao passam pelo barramento. O dinheiro em `data` ja
    chega como string (D7), montado pelos `*Out` de cada fonte.
    """

    event: Literal["signal", "risk_assessment", "order_result", "alert", "system"]
    at: AwareDatetime
    data: dict[str, Any]


# ---------------------------------------------------------------------------
class RiskConfigOut(MoneyModel):
    max_order_notional: Decimal | None
    max_order_pct_portfolio: float
    max_asset_exposure_pct: float
    max_open_positions: int | None
    min_order_notional: Decimal
    stop_loss_pct: float
    take_profit_pct: float
    daily_loss_limit_pct: float
    weekly_loss_limit_pct: float
    min_signal_confidence: float
    asset_whitelist: list[str]
    symbol_whitelist: list[str]
    cooldown_seconds: int
    mvrv_max_percentile: float
    authorized_capital: Decimal | None = None
    authorized_capital_coinbase: Decimal | None = None
    circuit_breaker_active: bool = False
    circuit_breaker_reason: str | None = None


class RiskConfigIn(BaseModel):
    """Atualizacao parcial: apenas os campos enviados sao alterados."""

    model_config = ConfigDict(extra="forbid")

    max_order_notional: Decimal | None = Field(default=None, gt=0)
    clear_max_order_notional: bool = Field(
        default=False,
        description=(
            "Remove o teto absoluto por ordem, deixando o percentual mandar. "
            "Existe como campo proprio porque num PUT parcial `null` significa "
            "'nao enviei', e nao 'apague'."
        ),
    )
    max_order_pct_portfolio: float | None = Field(default=None, gt=0, le=1)
    max_asset_exposure_pct: float | None = Field(default=None, gt=0, le=1)
    max_open_positions: int | None = Field(default=None, ge=1)
    clear_max_open_positions: bool = Field(
        default=False, description="Remove o limite de posicoes; o caixa passa a limitar."
    )
    min_order_notional: Decimal | None = Field(default=None, gt=0)
    stop_loss_pct: float | None = Field(default=None, gt=0, lt=1)
    take_profit_pct: float | None = Field(default=None, gt=0, lt=5)
    daily_loss_limit_pct: float | None = Field(default=None, gt=0, le=1)
    weekly_loss_limit_pct: float | None = Field(default=None, gt=0, le=1)
    min_signal_confidence: float | None = Field(default=None, ge=0, le=1)
    asset_whitelist: list[str] | None = None
    symbol_whitelist: list[str] | None = None
    cooldown_seconds: int | None = Field(default=None, ge=0)
    mvrv_max_percentile: float | None = Field(
        default=None,
        gt=0,
        le=1,
        description="1.0 desliga o filtro de regime. Ver docs/SEGURANCA.md antes de baixar.",
    )
    authorized_capital: Decimal | None = Field(
        default=None,
        ge=0,
        description="Capital que o sistema pode por para trabalhar, na moeda de cotacao.",
    )
    clear_authorized_capital: bool = Field(
        default=False,
        description=(
            "Remove o portao de autorizacao: todo o patrimonio, INCLUSIVE "
            "depositos futuros, fica disponivel sem novo aval."
        ),
    )
    authorized_capital_coinbase: Decimal | None = Field(
        default=None,
        ge=0,
        description="Capital autorizado na conta da Coinbase (CRYP-118, um por exchange).",
    )
    clear_authorized_capital_coinbase: bool = Field(
        default=False,
        description="Remove o portao da conta da Coinbase (todo o saldo dela fica disponivel).",
    )

    confirm: bool = Field(
        default=False,
        description="Confirmacao explicita: alterar limites afeta dinheiro real.",
    )


class CapitalExchangeOut(MoneyModel):
    """O portao de capital de UMA conta (CRYP-118)."""

    exchange: str
    total_value: Decimal
    authorized_capital: Decimal | None
    unauthorized_value: Decimal
    gate_active: bool


class CapitalStatusOut(MoneyModel):
    """Quanto capital esta autorizado, e quanto esta parado esperando aval.

    Com mais de uma exchange operando, `authorized_capital` e a SOMA dos tetos (ou
    `None` se alguma conta esta sem portao) e `por_exchange` traz cada conta.
    """

    total_value: Decimal
    authorized_capital: Decimal | None
    unauthorized_value: Decimal
    gate_active: bool
    quote_currency: str
    por_exchange: list[CapitalExchangeOut] = Field(default_factory=list)


class CapitalAuthorizationIn(BaseModel):
    """Corpo de `POST /api/risk/capital/authorize`.

    Existe porque autorizar capital E afrouxar um limite de risco: e o unico
    numero que decide quanto do patrimonio o sistema pode por para trabalhar.
    Antes esta rota nao tinha corpo nenhum -- medido, com o portao do ensaio
    real em 29,29 USDC e um aporte de 5.000 na conta, um POST vazio devolvia
    200 e deixava `authorized_capital=5000`: 170x mais dinheiro autorizado por
    um clique, enquanto a rota irma (`PUT /api/risk/config`), que edita o MESMO
    campo, recusava com 400 sem `confirm=true`.
    """

    model_config = ConfigDict(extra="forbid")

    confirm: bool = Field(
        default=False,
        description="Confirmacao explicita: autorizar capital afeta dinheiro real.",
    )
    expected_total_value: Decimal | None = Field(
        default=None,
        ge=0,
        description=(
            "Patrimonio que a pessoa viu na tela ao clicar. Quando enviado, a "
            "rota recusa se o valor apurado mudou -- autorizar passa a ser um "
            "ato sobre um numero conhecido, e nao sobre o que aparecer na hora."
        ),
    )


class CircuitBreakerResetIn(BaseModel):
    """Corpo de `POST /api/risk/circuit-breaker/reset`.

    Rearmar a trava devolve ao sistema a permissao de abrir posicao depois de
    algo ter saido do esperado. Mesma razao da rota de limites: nao pode ser
    efeito colateral de um clique -- nem de um POST disparado por uma aba
    qualquer aberta na maquina.
    """

    model_config = ConfigDict(extra="forbid")

    confirm: bool = Field(
        default=False,
        description="Confirmacao explicita: rearmar libera novas posicoes.",
    )


# ---------------------------------------------------------------------------
class TradingConfigOut(MoneyModel):
    """Configuracao de negocio vigente. Vem do banco, nunca do `.env`."""

    quote_currency: str
    symbols: list[str]
    timeframe: str
    strategies: list[str]
    candle_history_limit: int
    market_data_interval_seconds: int
    portfolio_interval_seconds: int
    signal_batch_window_seconds: float
    radar_retention_days: int
    radar_silence_slack_pct: Decimal
    discovery_min_quote_volume_24h: Decimal
    discovery_max_symbols: int
    discovery_exclude_assets: list[str]
    discovery_refresh_hours: int
    paper_initial_balance: Decimal
    paper_initial_balance_coinbase: Decimal
    paper_fee_pct: Decimal
    paper_slippage_pct: Decimal

    discovery_enabled: bool
    """Derivado: `symbols` vazio liga a descoberta automatica."""

    available_strategies: dict[str, str] = Field(default_factory=dict)
    """Nome -> descricao, para a interface montar a lista sem adivinhar."""


class TradingConfigIn(BaseModel):
    """Atualizacao parcial: apenas os campos enviados sao alterados.

    `symbols` aceita lista vazia -- e como se liga a descoberta automatica --
    entao o "nao enviado" precisa ser `None`, e nao `[]`.
    """

    model_config = ConfigDict(extra="forbid")

    quote_currency: str | None = Field(default=None, min_length=2)
    symbols: list[str] | None = None
    timeframe: str | None = Field(default=None, min_length=2)
    strategies: list[str] | None = None
    candle_history_limit: int | None = Field(default=None, ge=50, le=1000)
    market_data_interval_seconds: int | None = Field(default=None, ge=5)
    portfolio_interval_seconds: int | None = Field(default=None, ge=5)
    signal_batch_window_seconds: float | None = Field(default=None, ge=0)
    radar_retention_days: int | None = Field(default=None, ge=1, le=3660)
    radar_silence_slack_pct: Decimal | None = Field(default=None, ge=0, le=100)
    discovery_min_quote_volume_24h: Decimal | None = Field(default=None, gt=0)
    discovery_max_symbols: int | None = Field(default=None, ge=1, le=50)
    discovery_exclude_assets: list[str] | None = None
    discovery_refresh_hours: int | None = Field(default=None, ge=1)
    paper_initial_balance: Decimal | None = Field(default=None, gt=0)
    paper_initial_balance_coinbase: Decimal | None = Field(default=None, gt=0)
    paper_fee_pct: Decimal | None = Field(default=None, ge=0, lt=1)
    paper_slippage_pct: Decimal | None = Field(default=None, ge=0, lt=1)

    confirm: bool = Field(
        default=False,
        description=(
            "Confirmacao explicita. Trocar pares, moeda de cotacao ou "
            "estrategias muda o que o sistema negocia com dinheiro real."
        ),
    )


# ---------------------------------------------------------------------------
class AgentStatusOut(BaseModel):
    state: str
    running: bool
    paused: bool
    last_heartbeat: datetime | None
    stale: bool
    last_error: str | None
    given_up: bool = False
    """O vigia interno desistiu de reiniciar este agente (retomar pela tela o reabilita)."""

    openings_blocked: str | None = None
    """Motivo do bloqueio de abertura (so o agente de execucao informa)."""


class AlertDeliveryOut(BaseModel):
    """Se os alertas estao chegando aos canais. Canal que recusa nao levanta excecao,
    entao "enviado" e "recebido" so se distinguem por aqui (auditoria 09/11/2026)."""

    model_config = ConfigDict(extra="allow")


class ExchangeOut(BaseModel):
    """Uma exchange que o sistema conhece, e como ela esta (CRYP-118)."""

    model_config = ConfigDict(extra="allow")

    nome: str
    referencia: bool = False
    operando: bool = True
    """False = fora da execucao por configuracao (sem chave, modo); ver `motivo_fora`."""

    no_ar: bool = False
    motivo_fora: str | None = None
    taxa: str | None = None
    origem_da_taxa: str | None = None
    pares_listados: int | None = None
    pares_ausentes: list[str] = Field(default_factory=list)
    ultima_leitura: datetime | None = None


class HealthOut(BaseModel):
    mode: str
    exchange: str
    exchanges: list[ExchangeOut] = Field(default_factory=list)
    """As exchanges de execucao e as que estao de fora, com o motivo (CRYP-118)."""

    symbols: list[str]
    symbols_source: str = "configurado"
    """`configurado` (SYMBOLS no .env) ou `descoberta` (varredura de mercado)."""

    strategies: list[str]
    started_at: datetime | None
    circuit_breaker_active: bool
    sizing_feasible: bool = True
    """False quando patrimonio e limites tornam qualquer ordem impossivel."""

    sizing_detail: str | None = None
    agents: dict[str, AgentStatusOut]
    alert_delivery: AlertDeliveryOut | None = None
    instancia_unica: str | None = None
    """`mantida`, `perdida` (abertura barrada ate retomar) ou None sem Postgres."""


class StrategyOut(BaseModel):
    name: str
    description: str
    active: bool


# ---------------------------------------------------------------------------
class NotificationChannelStatus(BaseModel):
    """Se os SEGREDOS do canal estao no `.env`. Nunca devolve o valor deles."""

    configured: bool
    missing_settings: list[str] = Field(default_factory=list)


class NotificationConfigOut(BaseModel):
    email_enabled: bool
    email_to: str | None
    whatsapp_enabled: bool
    whatsapp_to: str | None
    email: NotificationChannelStatus
    whatsapp: NotificationChannelStatus


class NotificationConfigIn(BaseModel):
    """Atualizacao parcial dos canais. Segredos nao passam por aqui."""

    model_config = ConfigDict(extra="forbid")

    email_enabled: bool | None = None
    # Formato minimo (algo@dominio.tld), nao validacao de caixa postal. Sem ele,
    # "paulo.exemplo.com" gravava com 200 e o canal aparecia ligado na tela, com
    # o alerta de stop e de circuit breaker indo para lugar nenhum.
    email_to: str | None = Field(
        default=None, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
    )
    whatsapp_enabled: bool | None = None
    whatsapp_to: str | None = Field(
        default=None,
        max_length=32,
        description="Numero em formato internacional, ex.: 5511999999999",
    )

    @field_validator("whatsapp_to")
    @classmethod
    def _numero_internacional(cls, valor: str | None) -> str | None:
        """Pontuacao de telefone passa (o canal tira o que nao e digito); o numero
        precisa ter de 10 a 15 digitos (E.164: pais + DDD + numero)."""
        if valor is None:
            return None
        if not re.fullmatch(r"[\d\s()+-]+", valor):
            raise ValueError("use so digitos, no formato internacional: 5511999999999")
        digitos = re.sub(r"\D", "", valor)
        if not 10 <= len(digitos) <= 15:
            raise ValueError(
                "numero com pais e DDD, de 10 a 15 digitos: 55 + DDD + numero"
            )
        return valor


class NotificationTestOut(BaseModel):
    results: list[dict[str, Any]]
    detail: str = ""


# ---------------------------------------------------------------------------
class BacktestIn(BaseModel):
    # Como os outros `*In`: `dias` no lugar de `days` era ignorado e o backtest
    # rodava os 90 dias padrao sem aviso.
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(pattern=r"^[A-Z0-9]{2,12}/[A-Z0-9]{2,12}$")
    strategy: str
    timeframe: str = "1h"
    days: int = Field(default=90, ge=1, le=365)
    initial_balance: Decimal = Field(default=Decimal("1000"), gt=0)


class BacktestSummaryOut(MoneyModel):
    """Resumo do backtest.

    Tipado campo a campo de proposito. Enquanto era `dict[str, Any]`, dinheiro
    saia como number no JSON: medido, `initial_balance: 1000.0`,
    `final_value: 1000.0` e cada ponto da curva de capital. Um `dict[str, Any]`
    nao tem como o `MoneyModel` saber que aquele valor e dinheiro -- e sem tipo
    nenhum a regra D7 nao tinha onde ser aplicada nem onde quebrar em teste.
    """

    strategy: str
    symbol: str
    timeframe: str
    start: str
    end: str
    initial_balance: Decimal
    final_value: Decimal
    total_return_pct: float
    buy_and_hold_pct: float
    max_drawdown_pct: float
    trades: int
    closed_trades: int
    win_rate: float
    profit_factor: float
    signals_generated: int
    signals_rejected: int
    top_rejection_reasons: list[tuple[str, int]]


class BacktestEquityPoint(MoneyModel):
    timestamp: str
    value: Decimal


class BacktestTradeOut(MoneyModel):
    timestamp: str
    side: str
    quantity: Decimal
    price: Decimal
    notional: Decimal
    fee: Decimal
    reason: str
    realized_pnl: Decimal | None = None


class BacktestOut(BaseModel):
    summary: BacktestSummaryOut
    equity_curve: list[BacktestEquityPoint]
    trades: list[BacktestTradeOut]


# ---------------------------------------------------------------------------
# Radar (CRYP-101): o registro das avaliacoes das estrategias e o funil das
# decisoes. Contrato descrito em `docs/RADAR.md`; quem consome e o card "pulso
# do motor" do Dashboard (CRYP-102) e a tela Radar (CRYP-103).


class AvaliacaoOut(BaseModel):
    """Uma avaliacao de par x estrategia x candle fechado."""

    model_config = ConfigDict(from_attributes=True)

    exchange: str
    symbol: str
    timeframe: str
    strategy: str
    candle_time: AwareDatetime
    """`open_time` do candle avaliado."""
    evaluated_at: AwareDatetime
    result: str
    """aquecendo | sem_gatilho | perto | janela_estreita | sinal | janela_recusada | erro"""
    trigger_side: str | None = None
    """compra | venda: o lado do proximo gatilho que `distance` mede."""
    distance: float | None = None
    threshold: float | None = None
    """O movimento de UM candle tipico, na unidade de `distance`."""
    distance_unit: str | None = None
    """pct_preco | pontos_rsi | percent_b"""
    proximity: float | None = None
    """`distance / threshold` do gatilho de compra; <= 1 e "perto"."""
    detail: str | None = None
    signal_id: str | None = None
    indicators: dict[str, Any] = Field(default_factory=dict)


class UltimoCandleOut(BaseModel):
    symbol: str
    timeframe: str
    open_time: AwareDatetime


class UltimoSinalOut(BaseModel):
    id: str
    created_at: AwareDatetime
    symbol: str
    strategy: str
    direction: str
    confidence: float
    reason: str


class ContagemRiscoOut(BaseModel):
    aprovados: int = 0
    rejeitados: int = 0
    motivos: list[MotivoOut] = Field(default_factory=list)
    """Motivos de rejeicao, do mais frequente ao menos (ate 10)."""


class ContagensRadarOut(BaseModel):
    """Os numeros de um periodo, juntando as quatro fontes."""

    avaliacoes: int
    por_resultado: dict[str, int]
    """Uma chave para cada resultado, inclusive os zerados."""
    gatilhos_tocados: int
    """Avaliacoes em que o gatilho disparou: `sinal` + `janela_estreita`."""
    recusas: dict[str, int]
    """Por motivo: janela_estreita, janela_recusada, aquecendo, erro, risco."""
    sinais: int
    sinais_por_direcao: dict[str, int]
    risco: ContagemRiscoOut
    ordens_executadas: int
    ordens_por_lado: dict[str, int]


class PulsoOut(BaseModel):
    """O card "pulso do motor": o motor esta vivo, avaliando, e perto de operar?"""

    inicio: AwareDatetime
    fim: AwareDatetime
    timeframe: str
    estrategias: list[str]
    ultimo_candle: UltimoCandleOut | None
    ultima_avaliacao: AvaliacaoOut | None
    ultimo_sinal: UltimoSinalOut | None
    contagens: ContagensRadarOut
    mais_perto: AvaliacaoOut | None
    """Da matriz atual, a avaliacao de menor `proximity` (gatilho de compra)."""
    folga_alerta_segundos: int
    """A folga do alerta de silencio no timeframe (CRYP-104): o card acusa defeito no
    mesmo instante em que o alerta sai (um candle mais esta folga)."""


class EtapaFunilOut(BaseModel):
    etapa: str
    rotulo: str
    total: int


class GrupoResultadoOut(BaseModel):
    symbol: str
    strategy: str
    result: str
    total: int


class FunilOut(BaseModel):
    """Do candle avaliado a ordem executada, no periodo."""

    inicio: AwareDatetime
    fim: AwareDatetime
    symbol: str | None
    strategy: str | None
    etapas: list[EtapaFunilOut]
    contagens: ContagensRadarOut
    por_par_estrategia: list[GrupoResultadoOut]


class MatrizOut(BaseModel):
    """A ultima avaliacao de cada par x estrategia no timeframe."""

    timeframe: str
    estrategias: list[str]
    """As estrategias configuradas agora (a matriz pode ter linhas de antigas)."""
    celulas: list[AvaliacaoOut]


class CandleRadarOut(MoneyModel):
    open_time: AwareDatetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


class AvaliacoesParOut(MoneyModel):
    """As avaliacoes de um par no periodo e os candles, para o grafico do Radar."""

    symbol: str
    timeframe: str
    inicio: AwareDatetime
    fim: AwareDatetime
    truncado: bool
    """Havia mais avaliacoes ou candles que o `limite`: vieram os mais novos."""
    avaliacoes: list[AvaliacaoOut]
    candles: list[CandleRadarOut]


# ---------------------------------------------------------------------------
# Radar (CRYP-103): "E se tivesse comprado?" e o historico de silencios.
# Contrato em `docs/RADAR.md`; as contas estao em `crypto_traders/radar.py`.


class PremissasESeOut(BaseModel):
    """O que a simulacao supoe, em fracao (0.001 = 0,1%)."""

    taxa: float
    deslizamento: float
    stop: float
    alvo: float
    horizonte: int
    """Teto em candles depois do candle do gatilho."""


class ResumoESeOut(BaseModel):
    grupo: str
    """janela_estreita | risco | perto"""
    rotulo: str
    total: int
    encerradas: int
    em_aberto: int
    sem_candles: int
    positivas: int
    negativas: int
    por_saida: dict[str, int]
    """{stop, alvo, teto}: como as encerradas sairam."""
    media_pct: float | None
    """Media do resultado liquido das encerradas, em %."""
    media_em_aberto_pct: float | None
    melhor_pct: float | None
    pior_pct: float | None


class EntradaESeOut(MoneyModel):
    grupo: str
    symbol: str
    strategy: str
    candle_time: AwareDatetime
    """`open_time` do candle do gatilho; a compra seria no fechamento dele."""
    preco_gatilho: Decimal
    """O fechamento do candle do gatilho (sem deslizamento)."""
    preco_entrada: Decimal
    preco_saida: Decimal | None
    saida: str
    """stop | alvo | teto | em_aberto | sem_candles"""
    candle_saida: AwareDatetime | None
    candles: int
    resultado_pct: float | None
    """Liquido das taxas e do deslizamento, em % do custo."""
    motivo: str | None
    """Por que nao comprou: o detalhe da avaliacao ou os motivos do Risco."""


class ESeOut(BaseModel):
    """O resultado, apos as taxas, das entradas recusadas no periodo."""

    inicio: AwareDatetime
    fim: AwareDatetime
    timeframe: str
    symbol: str | None
    strategy: str | None
    premissas: PremissasESeOut
    grupos: list[ResumoESeOut]
    entradas: list[EntradaESeOut]
    """As mais novas primeiro, ate `limite`."""
    truncado: bool
    """Havia mais entradas que o teto da consulta ou que `limite`."""


class SilencioOut(BaseModel):
    tipo: str
    """dado (candle que nao chegou) | motor (candle que ninguem avaliou)"""
    inicio: AwareDatetime
    fim: AwareDatetime
    candles: int
    em_curso: bool


class AlertaRadarOut(BaseModel):
    criado_em: AwareDatetime
    tipo: str
    """circuit_breaker_tripped | circuit_breaker_reset | silence_no_candles |
    silence_no_evaluations | silence_resolved (os tres ultimos: CRYP-104)"""
    detalhe: str


class SilenciosOut(BaseModel):
    """Trechos sem dado ou sem avaliacao, e os alertas do periodo."""

    inicio: AwareDatetime
    fim: AwareDatetime
    timeframe: str
    registro_desde: AwareDatetime | None
    """O candle avaliado mais velho: antes dele nao ha como medir o motor."""
    ultimo_candle: AwareDatetime | None
    silencios: list[SilencioOut]
    """Do mais novo ao mais velho."""
    alertas: list[AlertaRadarOut]
    """Do mais novo ao mais velho."""
    prazo_alerta_segundos: int
    """Prazo do alerta de silencio no timeframe (CRYP-104): um candle mais a folga."""
    alerta_aberto: AlertaRadarOut | None = None
    """O episodio de silencio em curso (o ultimo alerta, se nao foi o da volta), ou `null`."""


# ---------------------------------------------------------------------------
# Status page (CRYP-119)
class VersaoOut(BaseModel):
    """Contrato comum de versao dos produtos (Pampufa, Nagare, ArchSmith, Crypto)."""

    servico: str
    versao: str
    """`local` no desenvolvimento, sem as variaveis `APP_*`."""

    commit: str | None
    data_build: str | None
    no_ar_desde: str | None
    ambiente: str


class ChecagemOut(BaseModel):
    nome: str
    rotulo: str
    estado: Literal["operacional", "degradado", "fora", "nao_configurado"]
    detalhe: str
    latencia_ms: float | None
    verificado_em: datetime
    conta_no_geral: bool


class ServicoOut(BaseModel):
    nome: str
    rotulo: str
    tipo: Literal["agente", "tarefa"]
    critico: bool
    estado: Literal["operacional", "degradado", "fora", "pausado"]
    detalhe: str
    ultimo_sinal: datetime | None
    verificado_em: datetime


class IncidenteOut(BaseModel):
    tipo: str
    titulo: str
    severidade: Literal["critico", "aviso"]
    detalhe: str | None
    desde: datetime | None


class EventoOut(BaseModel):
    quando: datetime
    acao: str
    titulo: str
    severidade: Literal["critico", "aviso", "resolvido", "info"]
    detalhe: str | None


class ManutencaoOut(BaseModel):
    id: int
    inicio: datetime
    fim: datetime
    descricao: str
    em_andamento: bool


class ManutencaoIn(BaseModel):
    inicio: AwareDatetime
    fim: AwareDatetime
    descricao: str = Field(min_length=3, max_length=500)
    confirm: bool = Field(
        default=False,
        description="Confirmacao explicita: a manutencao aparece para quem abre a tela Status.",
    )

    @field_validator("descricao")
    @classmethod
    def _sem_espacos_nas_pontas(cls, valor: str) -> str:
        valor = valor.strip()
        if len(valor) < 3:
            raise ValueError("descreva a manutencao em pelo menos 3 letras")
        return valor


class NotaDaVersaoOut(BaseModel):
    versao: str
    data: str | None
    itens: list[str]


class StatusOut(BaseModel):
    gerado_em: datetime
    estado: Literal["operacional", "degradado", "fora"]
    resumo: str
    modo: str | None
    """`dry_run`, `testnet` ou `live`; None com os agentes parados."""

    exchange: str
    versao: VersaoOut
    versao_codigo: str
    """A versao do codigo (`pyproject.toml`), ao lado do `versao` da imagem."""

    processo_no_ar_desde: datetime | None
    servicos: list[ServicoOut]
    dependencias: list[ChecagemOut]
    incidentes: list[IncidenteOut]
    historico: list[EventoOut]
    manutencoes: list[ManutencaoOut]
    notas: list[NotaDaVersaoOut]
    disponibilidade_configurada: bool
    saude: HealthOut | None
    """O `GET /api/health` de sempre, junto; None com os agentes parados."""


class DiaDisponivelOut(BaseModel):
    dia: date
    pct: float | None
    """Percentual do dia com os agentes criticos saudaveis; None antes do historico."""


class DisponibilidadeOut(BaseModel):
    configurada: bool
    fonte: str | None
    dias: list[DiaDisponivelOut]
    media_pct: float | None
    erro: str | None
