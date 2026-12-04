# RFP intake pipeline (Milestone 9 · Part 1)

Dedicated LangGraph for RFP intake and routing. It is separate from the CX agent graph in `services/agent`.

```
convert (MarkItDown PDF→Markdown + readability)
  → classify ──(not an RFP)──► discard            → ticket.status = discarded
        └──(RFP)──► extract_metadata → orchestrate
                    → department_worker × N  (parallel, LangGraph Send)
                    → synthesize → route_handoff   → ticket.status = intake_complete
```

| Agent | Module | Job |
| --- | --- | --- |
| Classifier | `classifier.py` | Decides whether the document is a client RFP sent to TrackFlow. |
| Metadata extractor | `metadata.py` | Pulls out client, country→currency (US→USD, ES→EUR), services, monthly volume, deadline, budget, and contact. |
| Orchestrator | `orchestrator.py` | Creates one subtask for each department that is needed (`warehouse`, `lastmile`, `reverse`). |
| Workers | `workers.py` | Return key aspects, open questions, and facts for one department owner. |
| Synthesizer | `synthesizer.py` | Writes the Sales summary ("what to ask whom"), flags conflicts, and builds the handoff contract. |

- **API:** `services/api/routes/rfp.py` on the existing FastAPI app. `POST /api/rfp/tickets` returns 202 and starts the pipeline as a background task. Use `GET /api/rfp/tickets[/{id}]` to poll, `GET .../{id}/handoff` to read the handoff, and `POST .../{id}/reprocess` to run a ticket again.
- **Persistence:** `services/api/rfp_models.py` and `rfp_store.py` define the `rfp_tickets`, `rfp_metadata`, and `rfp_department_sections` tables. They are stored through SQLModel on `DATABASE_URL` (Supabase PostgreSQL in deployed environments).
- **Uploads:** saved as `data/raw/rfp_intake/<ticket_id>__<file>.pdf`. This is a runtime artifact and is git-ignored.
- **LLM:** set `OPENAI_API_KEY` to have the classifier and workers ask the model first (`RFP_INTAKE_MODEL`, default `gpt-4o-mini`). If the key is missing, the model call fails, or the model returns an invalid answer, they use deterministic rules. Set `RFP_INTAKE_LLM=off` to force the rules.
- **CLI:** `uv run python scripts/rfp_intake.py run <pdf>` runs a smoke test with no database writes. `... reprocess <ticket_id> [--override]` runs a stored ticket again.

## Handoff contract to Part 2 (`trackflow.rfp_intake.handoff/v1`)

A ticket is ready for Part 2 when `rfp_tickets.status = 'intake_complete' AND ready_for_drafting = true`. The queue flag is that `ready_for_drafting` column, and `rfp_store.tickets_ready_for_drafting()` returns the matching tickets. The payload is stored in `rfp_tickets.handoff`, and the Markdown is stored in `rfp_tickets.markdown_content`, so Part 2 never parses the PDF again:

```json
{
  "contract": "trackflow.rfp_intake.handoff/v1",
  "ticket_id": "…", "rfp_id": "RFP-YYYYMMDD-XXXXXX",
  "status": "intake_complete", "next_stage": "drafting",
  "client": {"name": "…", "country": "ES", "currency": "EUR", "contact": {…}},
  "currency": "EUR", "deadline": {"value": "2026-08-28", "kind": "proposal_due"},
  "monthly_volume": null,
  "departments": [{"department_id": "warehouse", "owner": "Ana Whitfield",
                   "key_aspects": […], "open_questions": […], "facts": {…}, "source_extracts": […]}],
  "skipped_departments": ["lastmile"], "unassigned_requirements": [], "conflicts": []
}
```

## Design decisions

- **Departments that are not in the BRIEFING:** the orchestrator only creates subtasks for the three registered departments. Requests that none of them own (customs, freight forwarding, cold chain, installation) go into `unassigned_requirements` and are escalated to Miguel Torres. The pipeline never creates a new department.
- **What each worker sees:** shared metadata plus the passages that matter to its department, not the whole document. If a figure is missing, the worker records an open question. Figures from an LLM that do not appear in the subtask are dropped by `workers.grounded()`.
- **When a document is not an RFP:** it is rejected if it has no request for a proposal or quote, asks for none of TrackFlow's services, or has more vendor-pitch signals than request signals. If an RFP is rejected by mistake, the ticket stays `discarded` with its reason and Markdown. A manager can then reprocess it with `override_classification=true`, which is recorded as `overridden_by_human`.
- **Workers that disagree:** if two workers report different values for the same fact, the synthesizer lists it under `conflicts` with the values from each department and escalates it to Miguel Torres. The pipeline never picks one value. The arbiter for these conflicts is Part 3.
- **Where async work runs and what happens on a crash:** the pipeline runs as an in-process FastAPI background task, one isolated run per ticket. If a job fails, the ticket stays `analyzing`, `stage` is set to `failed`, and the stage and error are recorded, so the ticket never shows a false completion. Results are written in one transaction. At startup, `analyzing` tickets that have not been updated for more than 10 minutes are marked failed. The ticket can then be retried from the UI or the CLI.
