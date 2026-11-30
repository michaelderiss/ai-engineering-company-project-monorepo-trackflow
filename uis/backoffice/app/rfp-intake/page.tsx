"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import {
  getRfpTicket,
  isPolling,
  listRfpTickets,
  reprocessRfpTicket,
  RfpTicketDetail,
  RfpTicketSummary,
  uploadRfp,
} from "../../lib/rfp";

const POLL_MS = 2000;

const STATUS_LABELS: Record<string, string> = {
  analyzing: "Analyzing",
  discarded: "Discarded",
  intake_complete: "Intake complete",
};

function statusText(ticket: Pick<RfpTicketSummary, "status" | "stage">): string {
  const label = STATUS_LABELS[ticket.status] ?? ticket.status;
  if (ticket.status !== "analyzing") return label;
  return ticket.stage === "failed" ? `${label} — failed` : `${label} — ${ticket.stage.replace(/_/g, " ")}`;
}

function TicketDetail({ ticket, onRetry }: { ticket: RfpTicketDetail; onRetry: (override: boolean) => void }) {
  const metadata = ticket.metadata;
  const summary = ticket.sales_summary;
  const readability = metadata?.readability;
  const contact = metadata?.extra?.contact;

  return (
    <section className="panel" aria-live="polite">
      <h2>
        {ticket.rfp_id} · {ticket.original_filename}
      </h2>
      <p>
        <strong>Status:</strong> {statusText(ticket)}
        {ticket.ready_for_drafting && " · handed off to Part 2 (drafting)"}
      </p>
      {ticket.error && <p className="error">{ticket.error}</p>}
      {ticket.status === "analyzing" && ticket.stage === "failed" && (
        <div className="actions">
          <button type="button" onClick={() => onRetry(false)}>Retry analysis</button>
        </div>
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

  const refresh = useCallback(async () => {
    try {
      setTickets(await listRfpTickets());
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

      {detail && detail.ticket_id === selectedId && <TicketDetail ticket={detail} onRetry={(o) => void onRetry(o)} />}
    </main>
  );
}
