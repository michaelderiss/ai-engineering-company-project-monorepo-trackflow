# RFP response generation & evaluation (Milestone 9 · Part 2)

Dedicated LangGraph that turns Part 1's routing handoff into a first draft of every department's section of the pricing proposal. Each draft is evaluated automatically before a human sees it. It is separate from the intake graph and from the CX agent graph.

```
prepare (Part 1 handoff → per-department contexts)
  → section_loop × N   (parallel per department, LangGraph Send)
       generate ──► readability ─┐
                ├─► relevance  ──┼─► judge ─┬─ passed ──────────────► END
                └─► compliance ─┘          ├─ failed, iter < limit ──► generate (with feedback)
                                           └─ failed, iter = limit ──► needs_human_review (draft kept)
  → collect  (Part 3 approval handoff)
```

| Piece | Module |
| --- | --- |
| Generator agents (one per department) | `generators/warehouse.py` (Ana Whitfield), `generators/lastmile.py` (Carlos Vega), `generators/reverse.py` (Sofía Ramos) |
| Reviser (shared by the generators on retries) | `generators/reviser.py`: patches a failed draft based on its `EvaluationResult` |
| Evaluator agents | `evaluators.py`: readability (py-readability-metrics), relevance (Part 1 `key_aspects` / `open_questions` coverage), compliance (rules) |
| Company guidelines | `guidelines.py`: BRIEFING §5 rules plus three policy rules from the knowledge base (KB) |
| Policy and pricing source | `knowledge.py`: reads `docs/company-knowledge-base/*.en.md` |
| Background job | `runner.py`: `process_drafting(ticket_id)` and `process_ticket_and_draft(ticket_id)` |

## Entry: the Part 1 routing handoff

`rfp_store.claim_for_drafting()` takes a ticket only when it is `intake_complete` and has `ready_for_drafting = true`. The claim is a single locked update. It reads `rfp_tickets.handoff` (`trackflow.rfp_intake.handoff/v1`). The generators never read the PDF or the Markdown. Each generator gets the shared client metadata plus its own department's `key_aspects`, `open_questions`, `facts` and `source_extracts`.

When `RFP_AUTO_DRAFT` is on (the default), uploads chain into Part 2 automatically. `POST /api/rfp/tickets/{id}/draft` starts or re-runs Part 2 by hand. The CLI equivalent is `scripts/rfp_intake.py draft <ticket_id>`.

## Compliance rules (`compliance.rule_ids`)

| Rule id | Source | Check |
| --- | --- | --- |
| `brief-currency-by-country` | BRIEFING §5.1 | Prices are in USD for the US and EUR for Spain, based on `client_country`. No other currency appears. |
| `brief-ontime-sla-pct` | BRIEFING §5.2 | The section that owns the SLA states the on-time delivery SLA as a %. |
| `brief-returns-min-48h` | BRIEFING §5.3 | No returns processing promise under 48 hours. |
| `brief-volume-discount-table` | BRIEFING §5.4 | Every section includes a volume discount tier table. |
| `brief-no-carrier-rates` | BRIEFING §5.5 | No price appears next to a carrier name. |
| `kb-discount-approval` | KB storage pricing | Any discount above 10% names Miguel Torres's approval. |
| `kb-seasonal-sla-exception` | KB delivery SLA | Last-mile SLAs cite the high-demand exception (Nov 15 – Jan 10). |
| `kb-international-returns-manual` | KB returns policy | International returns are never described as "automatic". |

§5.2 (SLA %) is stated once per proposal. It goes in `lastmile` when that department is in scope. Otherwise `warehouse` states it, and the commitment covers on-time handover to the client's carrier. §5.4 (discount tiers) applies to every section, and each section uses tiers for its own unit:
- **Warehouse:** pallets, from the KB storage pricing.
- **Last mile:** shipments, from the client rate card.
- **Reverse:** returns, from the client rate card.

**Prices** come from the knowledge base:
- **Storage:** `trackflow-storage-pricing.en.md`.
- **Shipping and returns:** `trackflow-client-rate-card.en.md`. These are final list prices for clients, about the primary carrier or partner cost plus 20%. The commercial team approved them for this milestone. The rate card never names carriers or their costs.

The SLA % is not in the KB. It is a commercial parameter set with `RFP_ONTIME_SLA_PCT` (default `95`), and the department owner confirms it in Part 3.

## EvaluationResult (persisted per iteration)

```json
{
  "section_id": "reverse", "department_id": "reverse", "iteration": 1,
  "readability": {"pass": true, "score": 7.42, "details": {"word_count": 195, "max_grade": 14, "problems": []}},
  "relevance": {"pass": true, "missing_aspects": [], "coverage": [...]},
  "compliance": {"pass": true, "rule_ids": ["brief-currency-by-country", "..."], "violations": []},
  "overall_pass": true,
  "feedback_for_generator": ""
}
```

Readability is scored on the prose only (tables and markup are removed). A section passes when its Flesch-Kincaid grade is at most `RFP_READABILITY_MAX_GRADE` (default 14) and it has at least 60 words. Relevance requires that, for every Part 1 key aspect:
- at least 60% of its keywords appear in the draft;
- every figure it contains appears in the draft;
- any open questions are listed under "Information pending from the client".

## Statuses and persistence

**Ticket** (`rfp_tickets.status`, the same row as Part 1):
- `drafting` while any section is pending, drafting or revising.
- `under_evaluation` while evaluators run, and as the resting state when every section has passed.
- `needs_human_review` when at least one section used up `RFP_MAX_ITERATIONS` (default 3).

Part 3 statuses are never set here. The live step is shown in `stage`, for example `lastmile: revising (iteration 2)`.

**Section** (`rfp_department_sections`):
- `section_status` is one of `pending`, `drafting`, `under_evaluation`, `revising`, `passed`, `needs_human_review`.
- `iterations` counts the attempts so far.
- `draft_content` and `evaluation_results` hold the latest draft and its `EvaluationResult`.
- Every attempt is also stored in `rfp_section_evaluations`, with the draft, the `EvaluationResult` and the generator method.

All of these tables live on `DATABASE_URL` (Supabase PostgreSQL in deployed environments). Columns added since Part 1 are created at startup with `ALTER TABLE … ADD COLUMN`.

## Handoff to Part 3 (`trackflow.rfp_response.approval_handoff/v1`)

A ticket is ready for Part 3 when `rfp_tickets.ready_for_approval = true`. The queue is read with `rfp_store.tickets_ready_for_approval()`, and the payload is stored in `rfp_tickets.approval_handoff`. Every active department is included. Each one carries:
- `draft_content`
- `evaluation_result`
- `section_status` (`passed` or `needs_human_review`)
- `provisional`
- `iterations`
- `approver` (the department owner)

The handoff also lists `provisional_sections` and the `proposal_obligations`, and sets `next_stage: "waiting_for_approval"`. Part 3 sets that status.

## Design decisions

- **What each evaluator sees:** only the section it reviews, never the whole proposal.
  - Readability gets the section text.
  - Relevance gets the text plus that department's Part 1 key aspects and open questions.
  - Compliance gets the text plus the currency and the obligations that section owns.
- **Parallel writes:** each evaluator writes to its own state key (`readability`, `relevance`, `compliance`), and `judge` waits for all three in the same superstep. Department loops are separate `Send` branches that only append to the reducer list `sections`. In the database, each event updates one section row. The ticket status is then recomputed from all section rows in the same transaction.
- **How Sales sees provisional drafts:** the ticket status becomes `needs_human_review`, and the approval handoff lists `provisional_sections`. In the UI, each section is marked "Provisional draft … must review it", with its last `EvaluationResult` and every attempt's feedback.
- **Feedback quality:** feedback is built from the violated rule (id, message, fix, evidence), the Part 1 aspect that was not covered (including the missing figures), and the readability numbers. It is never a general opinion. On a retry, the generator gets this feedback, its previous draft and the structured `EvaluationResult`:
  - **With `OPENAI_API_KEY` set:** the LLM rewrites the draft using the feedback.
  - **Otherwise (or when the LLM call fails):** `reviser.py` fixes the draft directly:
    1. It removes the exact lines the rule flags: carrier rates, returns under 48 h, wrong currency, "automatic" international returns.
    2. It fills any uncovered RFP aspect with the department's real KB block that matches it best (pricing table, carriers, SLA).
    3. It re-runs the rules and adds only what is still missing (tier table, SLA %, seasonal exception, approval note).
    4. It splits long sentences.

  In testing, a draft that leaked carrier rates and promised 24-hour returns passed on iteration 2 with no LLM. Gaps that need data the generator doesn't have, such as an unknown client country, cannot be fixed. Those sections end in `needs_human_review` instead of looping forever.
- **Knowledge base:** drafts use real rate cards, delivery windows and returns timings. `knowledge.py` never returns carrier rates, so a generator cannot leak them.
- **Crashes:** if a job fails, the ticket keeps its Part 2 status with `stage = failed` and the error, and `ready_for_approval` stays false. Retry with `POST …/draft`. At startup, Part 2 jobs that were interrupted are marked failed.
