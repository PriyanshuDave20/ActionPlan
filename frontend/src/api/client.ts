import type {
  IngestResponse,
  WorkRequestInput,
  WorkflowState,
  WorkflowSummary,
  WorkflowEvent,
  WorkflowEvidence,
} from "./workflow-types";

// Local Vite development can run without a frontend/.env file. Keep the
// default aligned with backend/scripts/run_api.py while allowing deployments
// to provide their own API URL at build time.
const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/$/, "");

export type BackendStatus = "checking" | "active" | "inactive" | "error";

export class ApiError extends Error {
  status: number;
  type: "network" | "http" | "cors" | "unknown";

  constructor(status: number, message: string, type: "network" | "http" | "cors" | "unknown" = "unknown") {
    super(message);
    this.status = status;
    this.type = type;
  }
}

export async function checkBackendHealth(): Promise<BackendStatus> {
  try {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    const response = await fetch(`${API_BASE_URL}/health`, {
      method: "GET",
      signal: controller.signal,
    });
    clearTimeout(timeout);
    if (response.ok) {
      const data = await response.json();
      if (data.status === "ok") {
        return "active";
      }
      return "inactive";
    }
    return "inactive";
  } catch (err: unknown) {
    if (err instanceof TypeError && err.message.includes("fetch")) {
      return "error";
    }
    return "error";
  }
}

async function requestJson<T>(path: string, init?: RequestInit, timeoutMs?: number): Promise<T> {
  let signal = init?.signal;
  let clearTimer: (() => void) | undefined;
  if (timeoutMs !== undefined) {
    // Manual AbortController + setTimeout (rather than AbortSignal.timeout)
    // for broader browser compatibility. A hung connection aborts the fetch,
    // which throws and maps to the network ApiError below.
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    clearTimer = () => clearTimeout(timer);
    if (signal) {
      // Merge a caller-supplied signal with the timeout so either one aborts
      // the request. Nothing currently passes init.signal.
      if (signal.aborted) {
        controller.abort();
      } else {
        signal.addEventListener("abort", () => controller.abort(), { once: true });
      }
    }
    signal = controller.signal;
  }
  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, { ...init, signal });
  } catch {
    throw new ApiError(0, `Cannot reach the backend at ${API_BASE_URL}. Is the API running?`, "network");
  } finally {
    clearTimer?.();
  }
  if (!response.ok) {
    let detail = `Request failed with status ${response.status}`;
    try {
      const body = await response.json();
      if (typeof body?.detail === "string") {
        detail = body.detail;
      }
    } catch {
      // fall through with the default message
    }
    const errorType: "http" | "cors" | "unknown" = response.status === 403 ? "cors" : "http";
    throw new ApiError(response.status, detail, errorType);
  }
  return (await response.json()) as T;
}

function jsonInit(method: string, body: unknown): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

export function createGoalRequest(
  input: WorkRequestInput,
  sync = false,
): Promise<WorkflowState> {
  return requestJson<WorkflowState>(`/goals?sync=${sync}`, jsonInit("POST", input));
}

export async function getWorkflowStatusRequest(
  workflowId: string,
): Promise<{ workflow_id: string; execution_state: string; execution_error: string | null; updated_at: string | null }> {
  return requestJson(`/goals/${encodeURIComponent(workflowId)}/status`, undefined, 10_000);
}

export function continueGoalRequest(
  workflowId: string,
  completedTaskIds: string[],
): Promise<WorkflowState> {
  return requestJson<WorkflowState>(
    `/goals/${encodeURIComponent(workflowId)}/continue`,
    jsonInit("POST", { completed_task_ids: completedTaskIds }),
  );
}

export function getWorkflowRequest(workflowId: string): Promise<WorkflowState> {
  return requestJson<WorkflowState>(
    `/workflows/${encodeURIComponent(workflowId)}`,
    undefined,
    30_000,
  );
}

export function updateProjectDetailsRequest(workflowId: string, title: string, version: number): Promise<WorkflowState> {
  return requestJson<WorkflowState>(
    `/workflows/${encodeURIComponent(workflowId)}`,
    jsonInit("PATCH", { title, version }),
  );
}

export function listWorkflowsRequest(): Promise<WorkflowSummary[]> {
  return requestJson<WorkflowSummary[]>("/workflows");
}

export async function ingestDocumentRequest(
  file: File,
  workflowId?: string,
): Promise<IngestResponse> {
  const body = new FormData();
  body.append("file", file);
  if (workflowId) body.append("workflow_id", workflowId);
  return requestJson<IngestResponse>("/documents/ingest", {
    method: "POST",
    body,
  });
}

export function refreshWorkflowRequest(workflowId: string): Promise<WorkflowState> {
  return requestJson<WorkflowState>(
    `/workflows/${encodeURIComponent(workflowId)}/refresh`,
    { method: "POST" },
  );
}

export function transitionTaskRequest(workflowId: string, taskId: string, status: string, version: number, reason?: string): Promise<WorkflowState> {
  return requestJson(`/workflows/${encodeURIComponent(workflowId)}/tasks/${encodeURIComponent(taskId)}/transition`, jsonInit("POST", { status, version, reason }));
}
export function patchTaskRequest(workflowId: string, taskId: string, payload: { description?: string; notes?: string[] }, version: number): Promise<WorkflowState> {
  return requestJson(`/workflows/${encodeURIComponent(workflowId)}/tasks/${encodeURIComponent(taskId)}`, jsonInit("PATCH", { ...payload, version }));
}
export function addTaskNoteRequest(workflowId: string, taskId: string, content: string, version: number): Promise<WorkflowState> {
  return requestJson(`/workflows/${encodeURIComponent(workflowId)}/tasks/${encodeURIComponent(taskId)}/notes`, jsonInit("POST", { content, version }));
}
export function submitUpdateRequest(workflowId: string, text: string, version: number): Promise<WorkflowState> {
  return requestJson(`/workflows/${encodeURIComponent(workflowId)}/updates`, jsonInit("POST", { text, version }));
}
export function listEventsRequest(workflowId: string): Promise<WorkflowEvent[]> { return requestJson(`/workflows/${encodeURIComponent(workflowId)}/events`); }
export function listEvidenceRequest(workflowId: string): Promise<WorkflowEvidence[]> { return requestJson(`/workflows/${encodeURIComponent(workflowId)}/evidence`); }
export function decideRecommendationRequest(workflowId: string, recommendationId: string, decision: string, version: number, reason?: string): Promise<WorkflowState> {
  return requestJson(`/workflows/${encodeURIComponent(workflowId)}/recommendations/${encodeURIComponent(recommendationId)}/decision`, jsonInit("POST", { decision, version, reason }));
}

export function executeRecommendationRequest(
  workflowId: string,
  recommendationId: string,
  payload: {
    version: number;
    message?: string;
    channel?: string;
    jira_project?: string;
    jira_issue_type?: string;
    notify_slack?: boolean;
    create_jira_issue?: boolean;
  },
): Promise<WorkflowState> {
  return requestJson(
    `/workflows/${encodeURIComponent(workflowId)}/recommendations/${encodeURIComponent(recommendationId)}/execute`,
    jsonInit("POST", payload),
  );
}
