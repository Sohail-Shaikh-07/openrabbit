export interface RepositoryLearningItem {
  id: number;
  repository: string;
  scope: string;
  instruction: string;
  source_pr_number: number | null;
  source_comment_id: number | null;
  source_url: string;
  author: string;
  created_at: string;
  active: boolean;
}

export interface PatternFeedbackStatsItem {
  key: string;
  category: string;
  rule_id: string | null;
  upvotes: number;
  downvotes: number;
  distinct_downvoters: number;
  net_score: number;
  approval_ratio: number;
  confidence_multiplier: number;
  auto_suppressed: boolean;
  protected_security: boolean;
}

export interface FeedbackSummaryResponse {
  repository: string;
  total_patterns: number;
  suppressed_count: number;
  protected_count: number;
  category_multipliers: Record<string, number>;
  patterns: PatternFeedbackStatsItem[];
}

export interface GraphSymbolItem {
  symbol_id: string;
  name: string;
  qualified_name: string;
  kind: "function" | "method" | "class" | string;
  path: string;
  language: string;
  start_line: number;
  end_line: number;
  signature: string;
  calls: string[];
  error_contracts: string[];
}

export interface GraphImportItem {
  source_path: string;
  specifier: string;
  imported_symbols: string[];
  resolved_path: string | null;
}

export interface GraphOverviewResponse {
  repository: string;
  is_default: boolean;
  total_symbols: number;
  total_imports: number;
  languages: string[];
  symbols: GraphSymbolItem[];
  imports: GraphImportItem[];
}

export interface SymbolRippleResponse {
  repository: string;
  query: string;
  max_hops: number;
  definitions: GraphSymbolItem[];
  upstream_callers: {
    hop: number;
    callee_name: string;
    caller: GraphSymbolItem;
  }[];
  downstream_callees: GraphSymbolItem[];
  module_importers: GraphImportItem[];
}
