/**
 * Tipos espelhando os schemas da API.
 *
 * Valores monetarios chegam como `string`, nao `number` — de proposito.
 * JSON nao tem decimal e o `number` do JavaScript e float64: `0.1 + 0.2` da
 * `0.30000000000000004`. Numa tela que mostra dinheiro isso vira centavo errado.
 * A conversao acontece apenas na formatacao (`format.ts`), nunca no transporte.
 */

/** Valor monetario. O alias existe para deixar explicito o que e dinheiro. */
export type Money = string

export interface Position {
  asset: string
  quantity: Money
  average_price: Money | null
  current_price: Money | null
  market_value: Money
  unrealized_pnl: Money
  /** Quanto da posição está em cada exchange (CRYP-118); vazio = só a de referência. */
  por_exchange?: Record<string, Money>
}

export interface Portfolio {
  timestamp: string
  total_value: Money
  cash_value: Money
  positions_value: Money
  realized_pnl: Money
  unrealized_pnl: Money
  allocations: Record<string, number>
  positions: Position[]
  mode: string
}

export interface PortfolioSummary {
  current: Portfolio | null
  change_24h_pct: number | null
  change_7d_pct: number | null
  change_since_start_pct: number | null
  trades_today: number
}

/** Ultimo retrato de uma faixa de tempo (o "fechamento" dela). */
export interface EquityPoint {
  timestamp: string
  total_value: Money
  cash_value?: Money | null
  positions_value?: Money | null
  realized_pnl?: Money | null
  unrealized_pnl?: Money | null
  allocations?: Record<string, number>
}

export interface ResultadoDoPar {
  simbolo: string
  moeda: string
  realizado: Money
  vendas: number
  ganhos: number
  perdas: number
  compras: number
  taxas: Money
  vendas_sem_base: number
}

export interface AnalisePortfolio {
  inicio: string
  fim: string
  moeda: string
  modo: string
  /** Um por dia UTC, desde o dia anterior ao inicio (base do 1o retorno). */
  fechamentos_diarios: EquityPoint[]
  benchmark: { simbolo: string; fechamentos: { timestamp: string; close: Money }[] } | null
  pares: ResultadoDoPar[]
  risco: {
    aprovadas: number
    rejeitadas: number
    motivos: { motivo: string; total: number; exemplo: string }[]
  }
}

export interface Trade {
  id: string
  executed_at: string
  exchange: string
  symbol: string
  side: 'buy' | 'sell'
  quantity: Money
  price: Money
  notional: Money
  fee: Money
  fee_currency: string | null
  origin: 'agent' | 'manual'
  strategy: string | null
  signal_id: string | null
  mode: string
  realized_pnl: Money | null
  notes: string | null
}

export interface TradePage {
  items: Trade[]
  total: number
  limit: number
  offset: number
}

export interface Signal {
  id: string
  created_at: string
  exchange: string
  symbol: string
  timeframe: string
  strategy: string
  direction: 'long' | 'short' | 'flat'
  confidence: number
  reason: string
  reference_price: Money
  indicators: Record<string, number | null>
}

export interface RiskEvent {
  id: string
  created_at: string
  event_type: string
  signal_id: string | null
  decision: 'approved' | 'rejected' | null
  reasons: string[]
  approved_quantity: Money | null
  approved_notional: Money | null
  stop_loss: Money | null
  take_profit: Money | null
  snapshot: Record<string, unknown>
}

export interface Order {
  id: string
  created_at: string
  client_order_id: string
  exchange_order_id: string | null
  symbol: string
  side: string
  order_type: string
  quantity: Money
  price: Money | null
  notional: Money
  stop_loss: Money | null
  take_profit: Money | null
  status: string
  filled_quantity: Money
  average_price: Money | null
  strategy: string | null
  mode: string
  error: string | null
}

/** O portão de capital de uma conta (CRYP-118: um por exchange). */
export interface CapitalExchange {
  exchange: string
  total_value: Money
  authorized_capital: Money | null
  unauthorized_value: Money
  gate_active: boolean
}

/** Capital autorizado a operar, e quanto está parado esperando aval. */
export interface CapitalStatus {
  total_value: Money
  authorized_capital: Money | null
  unauthorized_value: Money
  gate_active: boolean
  quote_currency: string
  /** Cada conta, quando mais de uma exchange opera. */
  por_exchange?: CapitalExchange[]
}

export interface RiskConfig {
  max_order_notional: Money | null
  max_order_pct_portfolio: number
  max_asset_exposure_pct: number
  max_open_positions: number | null
  min_order_notional: Money
  stop_loss_pct: number
  take_profit_pct: number
  daily_loss_limit_pct: number
  weekly_loss_limit_pct: number
  min_signal_confidence: number
  asset_whitelist: string[]
  symbol_whitelist: string[]
  cooldown_seconds: number
  mvrv_max_percentile: number
  authorized_capital: Money | null
  authorized_capital_coinbase: Money | null
  circuit_breaker_active: boolean
  circuit_breaker_reason: string | null
}

/**
 * Configuração de negócio: o que negociar e com que cadência.
 *
 * Vem do banco, nunca do `.env` — o arquivo de ambiente descreve a instalação
 * (credenciais, banco, portas), e escrever uma variável de negócio nele faz o
 * backend recusar subir.
 */
export interface TradingConfig {
  quote_currency: string
  symbols: string[]
  timeframe: string
  strategies: string[]
  candle_history_limit: number
  market_data_interval_seconds: number
  portfolio_interval_seconds: number
  signal_batch_window_seconds: number
  radar_retention_days: number
  /** Folga do alerta de silencio, em % do candle (CRYP-104); Decimal como texto. */
  radar_silence_slack_pct: Money
  discovery_min_quote_volume_24h: Money
  discovery_max_symbols: number
  discovery_exclude_assets: string[]
  discovery_refresh_hours: number
  paper_initial_balance: Money
  paper_initial_balance_coinbase: Money
  paper_fee_pct: Money
  paper_slippage_pct: Money
  discovery_enabled: boolean
  available_strategies: Record<string, string>
}

export interface AgentStatus {
  state: string
  running: boolean
  paused: boolean
  last_heartbeat: string | null
  stale: boolean
  last_error: string | null
}

export interface NotificationChannelStatus {
  configured: boolean
  missing_settings: string[]
}

export interface NotificationConfig {
  email_enabled: boolean
  email_to: string | null
  whatsapp_enabled: boolean
  whatsapp_to: string | null
  email: NotificationChannelStatus
  whatsapp: NotificationChannelStatus
}

export interface NotificationTestResult {
  channel: string
  ok: boolean
  detail: string
}

export interface Health {
  mode: 'dry_run' | 'testnet' | 'live'
  exchange: string
  symbols: string[]
  /** `configurado` (SYMBOLS no .env) ou `descoberta` (varredura de mercado). */
  symbols_source: string
  strategies: string[]
  started_at: string | null
  circuit_breaker_active: boolean
  /** False quando patrimônio e limites tornam qualquer ordem impossível. */
  sizing_feasible: boolean
  sizing_detail: string | null
  agents: Record<string, AgentStatus>
}

export interface StrategyInfo {
  name: string
  description: string
  active: boolean
}

export interface AuditEntry {
  id: number
  timestamp: string
  actor: string
  action: string
  target: string | null
  detail: string | null
  before: Record<string, unknown>
  after: Record<string, unknown>
}

export interface BacktestResult {
  summary: {
    strategy: string
    symbol: string
    timeframe: string
    start: string
    end: string
    initial_balance: number
    final_value: number
    total_return_pct: number
    buy_and_hold_pct: number
    max_drawdown_pct: number
    trades: number
    closed_trades: number
    win_rate: number
    profit_factor: number
    signals_generated: number
    signals_rejected: number
    top_rejection_reasons: [string, number][]
  }
  equity_curve: { timestamp: string; value: number }[]
  trades: {
    timestamp: string
    side: string
    quantity: number
    price: number
    notional: number
    fee: number
    reason: string
    realized_pnl: number | null
  }[]
}
