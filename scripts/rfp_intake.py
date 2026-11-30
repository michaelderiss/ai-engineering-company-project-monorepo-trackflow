"""Standalone RFP intake CLI (no HTTP server).

  uv run python scripts/rfp_intake.py run rfp-requests/trackflow/trackflow-request-1.pdf
      Smoke-run the intake graph on a PDF and print the result (no DB writes).
  uv run python scripts/rfp_intake.py reprocess <ticket_id> [--override]
      Re-run a stored ticket (e.g. after a crash, or a manager override of a
      false-negative rejection). Uses DATABASE_URL like the API.
"""

from __future__ import annotations

import argparse
import json
import sys
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

warnings.filterwarnings("ignore", category=SyntaxWarning)


def run(pdf: str) -> int:
    from data.pipelines.rfp_intake import run_intake

    state = run_intake(pdf_path=pdf, on_stage=lambda stage: print(f"[stage] {stage}", file=sys.stderr))
    output = {
        "status": state.get("status"),
        "trace": state.get("trace"),
        "classification": state.get("classification"),
        "readability": state.get("readability"),
        "sales_summary": state.get("sales_summary"),
    }
    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


def reprocess(ticket_id: str, override: bool) -> int:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    from data.pipelines.rfp_intake.runner import process_ticket
    from services.api import rfp_store

    rfp_store.initialize_rfp_database()
    if rfp_store.start_attempt(ticket_id) is None:
        print(f"Ticket {ticket_id} not found.", file=sys.stderr)
        return 1
    status = process_ticket(ticket_id, override_classification=override)
    print(json.dumps(rfp_store.get_ticket_detail(ticket_id), indent=2, ensure_ascii=False, default=str))
    return 0 if status else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("pdf")
    reprocess_parser = sub.add_parser("reprocess")
    reprocess_parser.add_argument("ticket_id")
    reprocess_parser.add_argument("--override", action="store_true", help="Accept despite classifier rejection.")
    args = parser.parse_args()
    if args.command == "run":
        return run(args.pdf)
    return reprocess(args.ticket_id, args.override)


if __name__ == "__main__":
    raise SystemExit(main())
