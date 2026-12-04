"""RFP approval workflow (Milestone 9 Part 3).

Human-in-the-loop approval per department with checkpointer-based resumability,
parallel department branches that don't block each other, arbitration for
detectable conflicts, and automatic final document generation.
"""

from data.pipelines.rfp_approval.graph import build_approval_graph, run_approval

__all__ = ["build_approval_graph", "run_approval"]