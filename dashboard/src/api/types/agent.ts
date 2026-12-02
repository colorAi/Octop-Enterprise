export type ProcessProtocolVersion = "v1" | "v2" | "v3";

export interface AgentRequest {
  input: unknown;
  session_id?: string | null;
  user_id?: string | null;
  channel?: string | null;
  [key: string]: unknown;
}

export interface TurnInput {
  role?: string;
  content: unknown;
  metadata?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface TurnRequest {
  turn_id?: string | null;
  inputs: TurnInput[];
  stream?: boolean;
  session_id?: string | null;
  user_id?: string | null;
  peer_user_id?: string | null;
  canonical_user_id?: string | null;
  channel?: string | null;
  model?: string | null;
  top_p?: number | null;
  temperature?: number | null;
  max_tokens?: number | null;
  tools?: unknown;
  context?: Record<string, unknown> | null;
  delivery?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface TurnEvent {
  type: string;
  turn_id: string;
  sequence_number?: number | null;
  message_id?: string | null;
  role?: string | null;
  delta?: unknown;
  content?: unknown[];
  data?: unknown;
  usage?: Record<string, unknown> | null;
  metadata?: Record<string, unknown> | null;
  error?: Record<string, unknown> | string | null;
  [key: string]: unknown;
}

export interface AgentsRunningConfig {
  max_iters: number;
  max_input_length: number;
}

export interface HeartbeatConfig {
  enabled: boolean;
  every: string;
  target: string;
  active_hours_enabled: boolean;
  active_hours_start: string;
  active_hours_end: string;
}
