"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import {
  draftRfpTicket,
  getFinalDocument,
  getRfpTicket,
  isPolling,
  listRfpTickets,
  reprocessRfpTicket,
  RfpSection,
  RfpTicketDetail,
  RfpTicketSummary,
  SectionAttempt,
  startApproval,
  submitSectionApproval,
  uploadRfp,
} from "../../lib/rfp";
import { RfpTicketCreatedEvent, SseEvent, subscribeToSse } from "../../lib/sse";

const POLL_MS = 2000;

const STATUS_LABELS: Record<string, string> = {
  analyzing: "Analyzing",
  discarded: "Discarded",
  intake_complete: "Intake complete",
  drafting: "Drafting",
  under_evaluation: "Under evaluation",
  needs_human_review: "Needs human review",
  waiting_for_approval: "Waiting for department approval",
  done: "Done — final document ready",
};
const PART2_STATUSES = ["drafting", "under_evaluation", "needs_human_review"];

function statusText(ticket: Pick<RfpTicketSummary, "status" | "stage" | "running">): string {
  const label = STATUS_LABELS[ticket.status] ?? ticket.status;
  if (ticket.stage === "failed") return `${label} — failed`;
  if (!ticket.running) return label;
  return `${label} — ${ticket.stage.replace(/_/g, " ")}`;
}

function SectionDraft({ section, attempts, limit }: { section: RfpSection; attempts: SectionAttempt[]; limit?: number }) {
  const evaluation = section.evaluation_results;
  const provisional = section.section_status === "needs_human_review";
  return (
    <article className="panel">
      <h4>
        {section.department_name} — {section.owner} · {section.section_status.replace(/_/g, " ")}
        {section.iterations > 0 && ` · iteration ${section.iterations}${limit ? `/${limit}` : ""}`}
      </h4>
      {provisional && (
        <p className="error" role="alert">
          Provisional draft: it did not pass evaluation within the iteration limit. {section.owner} must review it
          before it is sent.
        </p>
      )}
      {evaluation && (
        <ul>
          <li>
            Readability: {evaluation.readability.pass ? "pass" : "fail"} (Flesch-Kincaid grade {evaluation.readability.score ?? "n/a"}, max{" "}
            {evaluation.readability.details.max_grade})
            {evaluation.readability.details.problems.map((problem) => ` — ${problem}`)}
          </li>
          <li>
            Relevance: {evaluation.relevance.pass ? "pass" : "fail"}
            {evaluation.relevance.missing_aspects.length > 0 && ` — missing: ${evaluation.relevance.missing_aspects.join("; ")}`}
          </li>
          <li>
            Compliance: {evaluation.compliance.pass ? "pass" : "fail"} ({evaluation.compliance.rule_ids.length} rules checked)
            {evaluation.compliance.violations.map((v) => (
              <div key={v.rule_id + v.evidence}>
                [{v.rule_id}] {v.message}
              </div>
            ))}
          </li>
        </ul>
      )}
      {section.draft_content && (
        <details open={provisional}>
          <summary>Draft section</summary>
          <pre style={{ whiteSpace: "pre-wrap" }}>{section.draft_content}</pre>
        </details>
      )}
      {attempts.length > 1 && (
        <details>
          <summary>Generator-evaluator attempts ({attempts.length})</summary>
          <ol>
            {attempts.map((attempt) => (
              <li key={attempt.iteration}>
                {attempt.overall_pass ? "Passed" : "Failed"} ({attempt.generator_method})
                {attempt.feedback_for_generator && <pre style={{ whiteSpace: "pre-wrap" }}>{attempt.feedback_for_generator}</pre>}
              </li>
            ))}
          </ol>
        </details>
      )}
    </article>
  );
}

function FinalDocumentLink({ ticketId }: { ticketId: string }) {
  const [content, setContent] = useState<string | null>(null);

  useEffect(() => {
    void (async () => {
      try {
        const result = await getFinalDocument(ticketId);
        setContent(result?.content ?? null);
      } catch {
        setContent(null);
      }
    })();
  }, [ticketId]);

  if (!content) return <p><em>Final document is not yet available.</em></p>;

  return (
    <details>
      <summary><strong>Final proposal document — view below</strong></summary>
      <pre style={{ whiteSpace: "pre-wrap", maxHeight: 600, overflow: "auto" }}>
        {content}
      </pre>
    </details>
  );
}

function ApprovalPanel({
  ticketId,
  sections,
  onRefresh,
}: {
  ticketId: string;
  sections: RfpSection[];
  onRefresh: () => Promise<void>;
}) {
  const [approving, setApproving] = useState<string | null>(null);

  async function handleApprove(departmentId: string) {
    setApproving(departmentId);
    try {
      await submitSectionApproval(ticketId, departmentId, true);
      await onRefresh();
    } catch {
      // error handled by parent
    } finally {
      setApproving(null);
    }
  }

  async function handleReject(departmentId: string) {
    setApproving(departmentId);
    try {
      await submitSectionApproval(ticketId, departmentId, false);
      await onRefresh();
    } catch {
      // error handled by parent
    } finally {
      setApproving(null);
    }
  }

  const needsDecision = sections.filter(
    (s) => s.section_status !== "pending" && s.approval_status === "pending",
  );
  const decided = sections.filter(
    (s) => s.approval_status && s.approval_status !== "pending",
  );

  if (needsDecision.length === 0 && decided.length === 0) return null;

  return (
    <>
      <h3>Department approvals (Part 3)</h3>

      {needsDecision.length > 0 && (
        <>
          <p>Each department head must approve or reject their section before the final document is generated.</p>
          {needsDecision.map((section) => (
            <article key={`approval-${section.department_id}`} className="panel">
              <h4>{section.department_name} — {section.owner}</h4>
              <div className="actions" style={{ display: "flex", gap: "0.5rem", alignItems: "center", flexWrap: "wrap" }}>
                <button
                  type="button"
                  disabled={approving === section.department_id}
                  onClick={() => void handleApprove(section.department_id)}
                >
                  {approving === section.department_id ? "Submitting…" : "✓ Approve"}
                </button>
                <button
                  type="button"
                  disabled={approving === section.department_id}
                  onClick={() => void handleReject(section.department_id)}
                >
                  {approving === section.department_id ? "Submitting…" : "✗ Reject"}
                </button>
              </div>
            </article>
          ))}
        </>
      )}

      {decided.length > 0 && (
        <table>
          <thead>
            <tr><th>Department</th><th>Owner</th><th>Status</th><th>Approver</th><th>When</th><th>Note</th></tr>
          </thead>
          <tbody>
            {decided.map((section) => (
              <tr key={`decided-${section.department_id}`}>
                <td>{section.department_name}</td>
                <td>{section.owner}</td>
                <td>{section.approval_status === "approved" ? "✓ Approved" : "✗ Rejected"}</td>
                <td>{section.approver ?? "—"}</td>
                <td>{section.approved_at ? new Date(section.approved_at).toLocaleString() : "—"}</td>
                <td>{section.disapproval_reason || "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}

function TicketDetail({
  ticket,
  onRetry,
  onDraft,
  onRefresh,
}: {
  ticket: RfpTicketDetail;
  onRetry: (override: boolean) => void;
  onDraft: () => void;
  onRefresh: () => Promise<void>;
}) {
  const metadata = ticket.metadata;
  const summary = ticket.sales_summary;
  const readability = metadata?.readability;
  const contact = metadata?.extra?.contact;
  const isPart2 = PART2_STATUSES.includes(ticket.status);
  const isApproval = ticket.status === "waiting_for_approval";
  const isDone = ticket.status === "done";
  const provisional = ticket.approval_handoff?.provisional_sections ?? [];
  const [startApprovalButton, setStartApprovalButton] = useState(false);

  async function handleStartApproval() {
    setStartApprovalButton(true);
    try {
      await startApproval(ticket.ticket_id);
      await onRefresh();
    } catch {
      setStartApprovalButton(false);
    }
  }

  return (
    <section className="panel" aria-live="polite">
      <h2>
        {ticket.rfp_id} · {ticket.original_filename}
      </h2>
      <p>
        <strong>Status:</strong> {statusText(ticket)}
        {ticket.ready_for_drafting && " · queued for drafting (Part 2)"}
        {ticket.ready_for_approval && " · handed off for department approval (Part 3)"}
      </p>
      {ticket.error && <p className="error">{ticket.error}</p>}
      {ticket.status === "analyzing" && ticket.stage === "failed" && (
        <div className="actions">
          <button type="button" onClick={() => onRetry(false)}>Retry analysis</button>
        </div>
      )}
      {!ticket.running && (ticket.status === "intake_complete" || isPart2) && (
        <div className="actions">
          <button type="button" onClick={onDraft}>
            {ticket.status === "intake_complete" ? "Generate proposal drafts" : "Regenerate proposal drafts"}
          </button>
        </div>
      )}
      {!isApproval && !isDone && ticket.sections.some((s) => s.section_status !== "pending") && (
        <div className="actions">
          <button type="button" disabled={startApprovalButton} onClick={() => void handleStartApproval()}>
            {startApprovalButton ? "Starting…" : "Start department approval workflow"}
          </button>
        </div>
      )}
      {provisional.length > 0 && (
        <p className="error" role="alert">
          Provisional sections needing human review: {provisional.join(", ")}.
        </p>
      )}

      {ticket.classification && (
        <p>
          <strong>Classifier ({ticket.classification.method}):</strong>{" "}
          {ticket.classification.is_rfp ? "Valid TrackFlow RFP" : "Not an RFP"} —{" "}
          {ticket.classification.reason} (confidence {Math.round(ticket.classification.confidence * 100)}%)
        </p>
      )}
      {ticket.status === "discarded" && (
        <div className="actions">
          <button type="button" onClick={() => onRetry(true)}>Accept anyway (manager override)</button>
        </div>
      )}

      {summary && (
        <>
          <h3>Sales summary</h3>
          <p>{summary.headline}</p>
          {metadata && (
            <table>
              <tbody>
                <tr><td>Client</td><td>{metadata.client_name ?? "Not stated"}</td></tr>
                <tr><td>Country / currency</td><td>{metadata.client_country ?? "?"} / {metadata.currency ?? "?"}</td></tr>
                <tr><td>Services</td><td>{metadata.services_requested.join(", ") || "None detected"}</td></tr>
                <tr><td>Monthly volume</td><td>{metadata.monthly_volume?.toLocaleString() ?? "Not stated in the RFP"}</td></tr>
                <tr>
                  <td>Deadline</td>
                  <td>
                    {metadata.deadline ?? "Not stated"}
                    {metadata.extra?.deadline_kind ? ` (${metadata.extra.deadline_kind.replace(/_/g, " ")})` : ""}
                  </td>
                </tr>
                <tr><td>Budget</td><td>{metadata.budget_range ?? "Not stated"}</td></tr>
                <tr>
                  <td>Client contact</td>
                  <td>{[contact?.name, contact?.role, contact?.email].filter(Boolean).join(" · ") || "Not stated"}</td>
                </tr>
                {readability && (
                  <tr>
                    <td>Processing cost</td>
                    <td>
                      ~{readability.estimated_tokens} tokens ({readability.processing_cost_tier}) · {readability.word_count} words ·
                      FK grade {readability.flesch_kincaid_grade} · Fog {readability.gunning_fog}
                      {readability.low_confidence ? " (short text, low confidence)" : ""}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          )}

          <h3>What to ask whom</h3>
          {ticket.sections.map((section) => (
            <article key={section.department_id} className="panel">
              <h4>
                {section.department_name} — ask {section.owner}
              </h4>
              <ul>
                {section.key_aspects.map((aspect) => <li key={aspect}>{aspect}</li>)}
              </ul>
              {section.open_questions.length > 0 && (
                <>
                  <p><strong>Missing from the RFP (ask the client):</strong></p>
                  <ul>
                    {section.open_questions.map((question) => <li key={question}>{question}</li>)}
                  </ul>
                </>
              )}
            </article>
          ))}

          {summary.not_involved.length > 0 && (
            <>
              <h3>Not involved</h3>
              <ul>
                {summary.not_involved.map((item) => (
                  <li key={item.department_id}>{item.department_name} ({item.owner}): {item.reason}</li>
                ))}
              </ul>
            </>
          )}
          {summary.unassigned_requirements.length > 0 && (
            <>
              <h3>No owning department — escalate</h3>
              <ul>
                {summary.unassigned_requirements.map((item) => (
                  <li key={item.requirement}>{item.requirement} → {item.escalate_to}</li>
                ))}
              </ul>
            </>
          )}
          {summary.conflicts.length > 0 && (
            <>
              <h3>Conflicts</h3>
              <ul>
                {summary.conflicts.map((item) => (
                  <li key={item.fact}>{item.fact}: {JSON.stringify(item.values)} — {item.resolution}</li>
                ))}
              </ul>
            </>
          )}
        </>
      )}

      {ticket.sections.some((section) => section.section_status !== "pending") && (
        <>
          <h3>Proposal drafts (Part 2)</h3>
          {ticket.sections.map((section) => (
            <SectionDraft
              key={`draft-${section.department_id}`}
              section={section}
              attempts={ticket.section_history[section.department_id] ?? []}
              limit={ticket.approval_handoff?.iteration_limit}
            />
          ))}
        </>
      )}

            {(isApproval || isDone) && (
              <ApprovalPanel
                ticketId={ticket.ticket_id}
                sections={ticket.sections}
                onRefresh={onRefresh}
              />
            )}

            {isDone && <FinalDocumentLink ticketId={ticket.ticket_id} />}
    </section>
  );
}

export default function RfpIntakePage() {
  const [file, setFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [tickets, setTickets] = useState<RfpTicketSummary[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<RfpTicketDetail | null>(null);
  // ── SSE live notifications ──────────────────────────────────────────
  const [notifications, setNotifications] = useState<RfpTicketCreatedEvent[]>([]);
  const seenTicketIds = new Set<string>();

  const refresh = useCallback(async () => {
    try {
        const fresh = await listRfpTickets();
        setTickets(fresh);
        // Populate the dedup set so existing tickets are not re-notified
        // after a reconnect. This is part of the refetch‑then‑SSE recovery
        // strategy: on reconnect the caller refetches the full ticket list
        // (populating seenTicketIds), then SSE only fires for subsequent
        // new tickets.
        fresh.forEach((t) => seenTicketIds.add(t.ticket_id));
      if (selectedId) setDetail(await getRfpTicket(selectedId));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load RFP tickets.");
    }
  }, [selectedId]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const anyRunning = tickets.some(isPolling);
  useEffect(() => {
    if (!anyRunning) return;
    const timer = window.setInterval(() => void refresh(), POLL_MS);
    return () => window.clearInterval(timer);
  }, [anyRunning, refresh]);

    // ── SSE subscription ─────────────────────────────────────────────────
    useEffect(() => {
      const sub = subscribeToSse(
        // On reconnect: refetch the full ticket list to catch missed events.
        async () => {
          await refresh();
        },
        // On each incoming event:
        (event: SseEvent) => {
          if (event.event === "rfp_ticket_created") {
            const data = event.data;
            // Guard against duplicates — the same ticket_id arriving twice.
            if (seenTicketIds.has(data.ticket_id)) return;
            seenTicketIds.add(data.ticket_id);

            setNotifications((prev) => [data, ...prev]);
            // Also force a full refresh so the ticket table stays current.
            void refresh();
          }
        },
        (err) => {
          console.error("SSE error (will reconnect automatically):", err);
        },
      );
      return () => sub.unsubscribe();
    }, []);

  async function onUpload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    if (!file) {
      setError("Choose an RFP PDF to upload.");
      return;
    }
    setError(null);
    setUploading(true);
    try {
      const created = await uploadRfp(file);
      setSelectedId(created.ticket_id);
      setFile(null);
      form.reset();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Upload failed.");
    } finally {
      setUploading(false);
    }
  }

  async function onRetry(override: boolean) {
    if (!selectedId) return;
    setError(null);
    try {
      await reprocessRfpTicket(selectedId, override);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not reprocess the ticket.");
    }
  }

  async function onDraft() {
    if (!selectedId) return;
    setError(null);
    try {
      await draftRfpTicket(selectedId);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start drafting.");
    }
  }

  return (
    <main>
      <h1>RFP Intake</h1>
      <p>
        Upload a client RFP (PDF). Each upload becomes a ticket: the classifier checks it is a real TrackFlow RFP,
        then Warehouse, Last Mile and Reverse Logistics workers extract what Sales needs to ask each owner.
      </p>

      <section className="panel">
        <form onSubmit={onUpload}>
          <label htmlFor="rfpPdf">RFP PDF</label>
          <br />
          <input
            id="rfpPdf"
            type="file"
            accept=".pdf,application/pdf"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
          />
          <div className="actions">
            <button type="submit" disabled={uploading}>{uploading ? "Uploading..." : "Upload RFP"}</button>
            <a href="/" className="launcher-link">Back to launcher</a>
          </div>
        </form>
        {error && <p className="error">{error}</p>}
      </section>

              {/* ── Live SSE notifications ────────────────────────────────── */}
              {notifications.length > 0 && (
                <section className="panel" style={{ borderLeft: "4px solid #2563eb", background: "#edf4ff" }} aria-live="polite">
                  <h3 style={{ margin: 0 }}>New RFP ticket(s) arriving</h3>
                  <ul style={{ margin: "0.5rem 0 0", paddingLeft: "1.2rem" }}>
                    {notifications.map((n) => (
                      <li key={n.ticket_id}>
                        <strong>{n.rfp_id}</strong> — {n.client_name ?? "Unknown client"}
                        {n.services_requested.length > 0 && ` (${n.services_requested.join(", ")})`}
                        <span style={{ color: "var(--muted)", fontSize: "0.85rem" }}>
                          {" "}· {n.status.replace(/_/g, " ")} · {new Date(n.created_at).toLocaleTimeString()}
                        </span>
                      </li>
                    ))}
                  </ul>
                  <p style={{ margin: "0.3rem 0 0", fontSize: "0.85rem", color: "var(--muted)" }}>
                    Live — new tickets appear automatically without refreshing.
                  </p>
                </section>
              )}

      <section className="panel">
        <h2>Tickets</h2>
        {tickets.length === 0 ? (
          <p>No RFPs uploaded yet.</p>
        ) : (
          <table>
            <thead>
              <tr><th>RFP</th><th>File</th><th>Status</th><th>Client</th><th>Departments</th><th></th></tr>
            </thead>
            <tbody>
              {tickets.map((ticket) => (
                <tr key={ticket.ticket_id}>
                  <td>{ticket.rfp_id}</td>
                  <td>{ticket.original_filename}</td>
                  <td>{statusText(ticket)}</td>
                  <td>{ticket.client_name ? `${ticket.client_name} (${ticket.client_country ?? "?"})` : "—"}</td>
                  <td>{ticket.departments_needed.join(", ") || "—"}</td>
                  <td>
                    <button type="button" onClick={() => setSelectedId(ticket.ticket_id)}>
                      {ticket.ticket_id === selectedId ? "Viewing" : "View"}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      {detail && detail.ticket_id === selectedId && (
              <TicketDetail ticket={detail} onRetry={(o) => void onRetry(o)} onDraft={() => void onDraft()} onRefresh={refresh} />
      )}
    </main>
  );
}
