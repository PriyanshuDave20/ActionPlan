export type EffortLevel = "small" | "medium" | "large" | "high";
export type Priority = "low" | "medium" | "high";
export type TaskStatus = "pending" | "ready" | "in_progress" | "completed" | "blocked" | "cancelled";
export type RequirementCategory =
  | "policy"
  | "process"
  | "approval"
  | "evidence"
  | "definition";

export interface Person {
  name: string;
  role: string;
}

export interface WorkRequestInput {
  title?: string | null;
  goal: string;
  people_involved?: Person[];
  deadline?: string | null;
  priority?: Priority;
  current_status?: string | null;
  constraints?: string[];
  resources?: string[];
  success_criteria?: string[];
}

export interface WorkRequest {
  title?: string | null;
  goal: string;
  people: Person[];
  roles: string[];
  deadline: string | null;
  priority: Priority;
  current_status: string | null;
  constraints: string[];
  resources: string[];
  success_criteria: string[];
}

export interface Evidence {
  content: string;
  source: string | null;
  page: number | null;
  document_type: string | null;
}

export interface Requirement {
  id: string;
  category: RequirementCategory;
  text: string;
  rationale: string | null;
  relevant_tasks: string[];
  covered: boolean;
}

export interface CandidateTask {
  task_id: string;
  description: string;
  requirement_id: string | null;
  procedure_id: string | null;
  effort: EffortLevel;
  dependencies: string[];
}

export interface CandidatePlan {
  rationale: string;
  assumptions: string[];
  tasks: CandidateTask[];
}

export interface ValidationIssue {
  code: string;
  message: string;
  task_id: string | null;
}

export interface PlanValidationResult {
  valid: boolean;
  summary: string;
  errors: ValidationIssue[];
  warnings: ValidationIssue[];
  invalid_dependencies: string[];
  missing_approvals: string[];
  sequencing_violations: string[];
  uncovered_requirements: string[];
  revision_count: number;
}

export interface Task {
  id: string;
  title?: string | null;
  description: string;
  completion_criteria?: string[];
  deliverable?: string | null;
  deliverable_refs?: string[];
  assumptions?: string[];
  dependencies: string[];
  status: TaskStatus;
  effort: EffortLevel;
  priority?: "low" | "medium" | "high" | null;
  role: string | null;
  owner: string | null;
  mandatory: boolean;
  required_information: string[];
  required_approvals: string[];
  requirement_ids: string[];
  procedure_sources: string[];
  evidence: Evidence[];
  notes?: TaskNote[];
  acceptance_criteria?: string[];
  readiness?: string;
}

export interface TaskNote {
  content: string;
  created_at: string;
  actor: string;
}

export interface ProcedureOption {
  command: string;
  description: string;
  flags: string[];
}

export interface ProcedureStep {
  order: number;
  action: string;
  required_information: string[];
  optional: boolean;
  options: ProcedureOption[];
}

export interface Procedure {
  id: string;
  name: string;
  source: string | null;
  summary: string | null;
  steps: ProcedureStep[];
}

export interface BlockedTask {
  task_id: string;
  reason: string;
  plan: string[];
  evidence: Evidence[];
}

export interface Recommendation {
  recommendation_id?: string;
  status?: string;
  assumptions?: string[];
  action: string;
  reason: string;
  priority: string;
  affected_task: string | null;
  blocked_by: string | null;
  requirement_id: string | null;
  role: string | null;
  critical_path: string[];
  deadline_pressure: string;
  evidence: string[];
  decision_reason?: string | null;
}

export interface OptimizationResult {
  summary: string;
  critical_path: string[];
  critical_path_effort: number;
  parallel_chains: string[][];
  days_until_deadline: number | null;
  deadline_feasible: boolean | null;
  deadline_notes: string | null;
  notes: string[];
}

export interface ObjectiveAnalysis {
  objective: string;
  current_situation: string | null;
  success_criteria: string[];
  constraints: string[];
  stakeholders: string[];
  decision_makers: string[];
  external_dependencies: string[];
  timeline_flags: string[];
  priority_flags: string[];
  notes: string | null;
}

export interface Blocker {
  task_id: string;
  type: string;
  message: string;
  affected_task_ids?: string[];
}

/** Response of POST /goals and GET /workflows/{id}. Mirrors WorkflowState. */
export interface WorkflowState {
  workflow_id: string;
  project_title?: string | null;
  original_goal: string;
  work_request: WorkRequest | null;
  objective_analysis: ObjectiveAnalysis | null;
  goal_analysis: Record<string, unknown> | null;
  planner_steps: string[];
  procedure_analysis: Record<string, unknown> | null;
  procedures: Procedure[];
  requirements: Requirement[];
  candidate_plan: CandidatePlan | null;
  plan_validation: PlanValidationResult | null;
  plan_revision_count: number;
  optimization: OptimizationResult | null;
  tasks: Task[];
  completed_tasks: string[];
  blocked_tasks: string[];
  current_task: string | null;
  current_state: Record<string, unknown>;
  retrieved_documents: Evidence[];
  detected_blockers: Blocker[];
  recommendation: Recommendation | null;
  memory_context: string[];
  execution_metadata: { documents?: string[]; [key: string]: unknown };
  version: number;
  last_assessed_at?: string | null;
  execution_state: "queued" | "running" | "needs_review" | "completed" | "failed";
  execution_error: string | null;
  overview?: ProjectOverview | null;
}

export interface WorkflowSummary {
  workflow_id: string;
  title?: string;
  goal: string;
  updated_at: string;
  version: number;
  last_assessed_at?: string | null;
  deadline: string | null;
  priority: Priority;
  execution_state: "queued" | "running" | "needs_review" | "completed" | "failed";
  project_status?: "planning" | "ready_to_begin" | "in_progress" | "awaiting_input" | "blocked" | "completed" | "attention";
  progress_percent?: number;
  total_tasks: number;
  completed_tasks: number;
  blocker_count: number;
  recommendation_action: string | null;
}

export interface ProjectOverview {
  status: "planning" | "ready_to_begin" | "in_progress" | "awaiting_input" | "blocked" | "completed" | "attention";
  status_label: string;
  status_reason: string;
  progress_percent: number;
  task_counts: {
    total: number;
    completed: number;
    active: number;
    remaining: number;
    blocked: number;
    cancelled: number;
  };
  next_action: {
    title: string;
    reason: string;
    outcome?: string | null;
    enables: string[];
    requires: string[];
    task_title?: string | null;
    task_id?: string | null;
    recommendation_id?: string | null;
    status: "open" | "accepted" | "rejected" | "revision_requested" | "stale";
    can_start: boolean;
    parallel_tasks: string[];
  } | null;
  next_milestone: {
    title: string;
    task_title?: string | null;
    task_id?: string | null;
  } | null;
  blockers: {
    title: string;
    explanation: string;
    action_needed: string;
    affected_task_titles: string[];
    prerequisite_task_title?: string | null;
  }[];
  documents: {
    name: string;
    status: "uploaded" | "processing" | "indexed" | "failed";
    chunks?: number | null;
  }[];
  validation: {
    valid: boolean;
    summary: string;
    errors: string[];
    warnings: string[];
  };
  insights: {
    critical_path: string[];
    relative_effort: number;
    parallel_tasks: string[][];
    deadline?: string | null;
    days_until_deadline?: number | null;
    deadline_note?: string | null;
    assumptions: string[];
    missing_information: string[];
    planning_notes: string[];
  };
}

export interface WorkflowEvent { event_id: string; event_type: string; occurred_at: string; entity_id?: string | null; details: Record<string, unknown>; actor: string; version?: number; }
export interface WorkflowEvidence { content: string; source: string; page?: number | null; document_type: string; provenance: string; }

export interface IngestResponse {
  filename: string;
  chunks: number;
}
