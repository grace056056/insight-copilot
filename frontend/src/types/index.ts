/**
 * types/index.ts
 *
 * TypeScript types mirroring the backend Pydantic schemas.
 * These ensure type safety across the API boundary.
 */

// --- Enums ---

export type DType =
  | "numeric"
  | "categorical"
  | "datetime"
  | "text"
  | "identifier";

export type SemanticRole =
  | "revenue"
  | "quantity"
  | "customer_id"
  | "order_id"
  | "product"
  | "category"
  | "date"
  | "discount"
  | "region"
  | "channel"
  | "status"
  | "other";

export type Priority = "high" | "medium" | "low";
export type ChartType = "bar" | "line" | "pie" | "metric" | "horizontal_bar";
export type FeedbackType = "useful" | "not_useful" | "wrong";

// --- Column Profile ---

export interface TopValue {
  value: string;
  count: number;
  percentage: number;
}

export interface ColumnStats {
  nullable_pct: number;
  unique_count: number;
  total_count: number;
  min?: number | null;
  max?: number | null;
  mean?: number | null;
  median?: number | null;
  std?: number | null;
  top_values?: TopValue[] | null;
}

export interface ColumnProfile {
  name: string;
  dtype: DType;
  semantic_role: SemanticRole;
  stats: ColumnStats;
  is_dimension: boolean;
  is_measure: boolean;
}

// --- Dataset Profile ---

export interface DateRange {
  start: string;
  end: string;
  span_days: number;
}

export interface HealthFlag {
  column: string;
  issue: string;
  detail: string;
  severity: "info" | "warning";
}

export interface DataProfile {
  filename: string;
  row_count: number;
  column_count: number;
  date_range: DateRange | null;
  grain: string | null;
  summary: string | null;
  columns: ColumnProfile[];
  health_flags: HealthFlag[];
}

// --- Evidence ---

export interface Evidence {
  template_used: string;
  description: string;
  data: Record<string, unknown>[];
  chart_type: ChartType;
  x_key: string;
  y_key: string;
  group_key?: string | null;
  highlight?: string | null;
}

// --- Insight ---

export interface Insight {
  id: string;
  text: string;
  priority: Priority;
  confidence: number;
  category: string;
  recommendation: string;
  evidence: Evidence;
  feedback: FeedbackType | null;
}

// --- API Responses ---

export interface UploadResponse {
  profile: DataProfile;
}

export interface InsightsResponse {
  insight_count: number;
  insights: Insight[];
}

// --- Coach (conversational agent) ---

export interface CoachStep {
  tool: string;
  label: string;
  ok: boolean;
}

export interface CoachEvidence {
  id: string; // "E1", "E2", ... unique within one reply
  title: string;
  evidence: Evidence;
}

export interface CoachReply {
  answer: string;
  next_step: string | null;
  evidence: CoachEvidence[];
  steps: CoachStep[];
  /** True when every number in the answer was found in the evidence. */
  grounded: boolean;
  unverified_numbers: string[];
  suggestions: string[];
  mode: "claude" | "mock";
}

export interface CoachBriefing {
  suggestions: string[];
  mode: "claude" | "mock";
}

export interface CoachFocus {
  category: string;
  text: string;
}

export interface ChatTurn {
  role: "user" | "assistant";
  content: string;
}

// --- Deep dive (Pip investigates a goal over several steps) ---

export interface PlanStep {
  id: number;
  question: string;
  why: string;
  /** "follow_up" steps were added after Pip saw the first results. */
  origin: "plan" | "follow_up";
}

export interface Finding {
  step_id: number;
  question: string;
  answer: string;
  evidence_ids: string[];
  /** False when the step produced no evidence; it is left out of the report. */
  ok: boolean;
  grounded: boolean;
}

export interface DeepDiveReport {
  goal: string;
  headline: string;
  summary: string;
  recommendation: string | null;
  limits: string | null;
  plan: PlanStep[];
  findings: Finding[];
  evidence: CoachEvidence[];
  /** True when every number in the report was found in the evidence. */
  grounded: boolean;
  unverified_numbers: string[];
  model_calls: number;
  /** True when the model-call budget ran out before the plan finished. */
  stopped_early: boolean;
  mode: "claude" | "mock";
}
