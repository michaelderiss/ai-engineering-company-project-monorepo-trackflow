import { apiFetch, isObject } from "./auth";

export type RfpStatus =
  | "analyzing"
  | "discarded"
  | "intake_complete"
  | "drafting"
  | "under_evaluation"
  | "needs_human_review"
  | "waiting_for_approval"
  | "done";

export type RfpTicketSummary = {
  ticket_id: string;
  rfp_id: string;
  status: RfpStatus;
  stage: string;
  error: string | null;
  attempts: number;
  original_filename: string;
  raw_pdf_path: string;
  ready_for_drafting: boolean;
  ready_for_approval: boolean;
  running: boolean;
  client_name: string | null;
  client_country: string | null;
  departments_needed: string[];
  created_at: string | null;
  updated_at: string | null;
};

export type EvaluationResult = {
  section_id: string;
  department_id: string;
  iteration: number;
  readability: { pass: boolean; score: number | null; details: { word_count: number; max_grade: number; problems: string[] } };
  relevance: { pass: boolean; missing_aspects: string[] };
  compliance: { pass: boolean; rule_ids: string[]; violations: { rule_id: string; message: string; fix: string; evidence: string }[] };
  overall_pass: boolean;
  feedback_for_generator: string;
};

export type SectionAttempt = {
  iteration: number;
  generator_method: string;
  overall_pass: boolean;
  feedback_for_generator: string;
};

export type ApprovalInfo = {
  approval_status: string;
  approved_at: string | null;
  disapproval_reason: string | null;
  approver: string | null;
};

export type ArbitrationEvent = {
  conflict_type: string;
  arbiter: string;
  resolution: string | null;
  affected_sections: string[];
  timestamp: string;
};

export type TraceEvent = {
  node: string;
  timestamp: string;
  input_status: string;
  output_status: string;
};

export type RfpSection = {
  department_id: string;
  department_name: string;
  owner: string;
  key_aspects: string[];
  open_questions: string[];
  facts: Record<string, unknown>;
  source_extracts: string[];
  worker_method: string;
  section_status: string;
  iterations: number;
  draft_content: string | null;
  evaluation_results: EvaluationResult | null;
  approval_status?: string;
  approved_at?: string | null;
  disapproval_reason?: string | null;
  approver?: string | null;
};

export type RfpReadability = {
  word_count?: number;
  sentence_count?: number;
  estimated_tokens?: number;
  processing_cost_tier?: string;
  flesch_kincaid_grade?: number;
  flesch_reading_ease?: number;
  gunning_fog?: number;
  method?: string;
  low_confidence?: boolean;
};

export type RfpMetadata = {
  client_name: string | null;
  client_country: string | null;
  currency: string | null;
  services_requested: string[];
  monthly_volume: number | null;
  deadline: string | null;
  budget_range: string | null;
  departments_needed: string[];
  readability: RfpReadability;
  extra: {
    deadline_kind?: string | null;
    client_reference?: string | null;
    industry?: string | null;
    contact?: { name: string | null; role: string | null; email: string | null };
  };
};

export type RfpSalesSummary = {
  headline: string;
  not_involved: { department_id: string; department_name: string; owner: string; reason: string }[];
  unassigned_requirements: { requirement: string; escalate_to: string; reason: string }[];
  conflicts: { fact: string; values: Record<string, unknown>; resolution: string }[];
  open_questions_for_client: string[];
};

export type RfpTicketDetail = RfpTicketSummary & {
  classification: { is_rfp: boolean; confidence: number; reason: string; method: string; overridden_by_human?: boolean } | null;
  metadata: RfpMetadata | null;
  sections: RfpSection[];
  sales_summary: RfpSalesSummary | null;
  handoff: Record<string, unknown> | null;
  approval_handoff: { provisional_sections: string[]; iteration_limit: number } | null;
  section_history: Record<string, SectionAttempt[]>;
};

const isTicket = (value: unknown): value is RfpTicketSummary =>
  isObject(value) && typeof value.ticket_id === "string" && typeof value.status === "string";

export function isPolling(ticket: Pick<RfpTicketSummary, "running">): boolean {
  return ticket.running;
}

export function draftRfpTicket(ticketId: string): Promise<unknown> {
  return apiFetch(`/api/rfp/tickets/${encodeURIComponent(ticketId)}/draft`, { method: "POST" }, isObject);
}

export function uploadRfp(file: File): Promise<{ ticket_id: string; rfp_id: string; status: RfpStatus }> {
  const body = new FormData();
  body.append("file", file);
  return apiFetch("/api/rfp/tickets", { method: "POST", body }, isTicket);
}

export function listRfpTickets(): Promise<RfpTicketSummary[]> {
  return apiFetch("/api/rfp/tickets", {}, (value) => Array.isArray(value) && value.every(isTicket));
}

export function getRfpTicket(ticketId: string): Promise<RfpTicketDetail> {
  return apiFetch(`/api/rfp/tickets/${encodeURIComponent(ticketId)}`, {}, isTicket);
}

export function reprocessRfpTicket(ticketId: string, overrideClassification = false): Promise<unknown> {
  return apiFetch(
    `/api/rfp/tickets/${encodeURIComponent(ticketId)}/reprocess`,
    { method: "POST", body: JSON.stringify({ override_classification: overrideClassification }) },
    isObject,
  );
}

/* ── Approval Workflow ────────────────────────────────────────── */

/** Start the approval (Part 3) workflow for a ticket. */
export function startApproval(ticketId: string): Promise<void> {
  return apiFetch(
    `/api/rfp/tickets/${encodeURIComponent(ticketId)}/approval/start`,
    { method: "POST" },
  );
}

/** Approve or reject a single department section. */
export function submitSectionApproval(
  ticketId: string,
  departmentId: string,
  approved: boolean,
  _disapprovalReason?: string,
): Promise<void> {
  return apiFetch(
    `/api/rfp/tickets/${encodeURIComponent(ticketId)}/approve`,
    {
      method: "POST",
      body: JSON.stringify({
        department_id: departmentId,
        approval_status: approved ? "approved" : "rejected",
      }),
    },
  );
}

export type FinalDocumentResponse = {
  ticket_id: string;
  content: string;
  content_type: string;
};

/** Get the final consolidated proposal document. */
export function getFinalDocument(ticketId: string): Promise<FinalDocumentResponse | null> {
  return apiFetch(
    `/api/rfp/tickets/${encodeURIComponent(ticketId)}/final-document`,
  );
}
