# BRIEFING — TrackFlow

## Secure Practices for AI Integration in Systems

---

## 1. Why this matters to TrackFlow

TrackFlow Tech has built a 24/7 support agent for tracking and returns queries, a carrier selection engine, a RAG system over return policies and per-country SLAs, and a real-time operations dashboard. All of this runs between **Los Angeles, US and Zaragoza, Spain**, touching end-customer data (B2C), client brand data (B2B), and integration credentials with 8 different carriers.

Thomas (CEO) and Andrés (CTO) need certainty that an end customer cannot, through the support chat, obtain another customer's data or force the agent to take an action outside its scope (e.g., approving a return that doesn't meet the rules).

---

## 2. Applicable regulatory framework

- **Spain / European Union:** GDPR — notification to the Agencia Española de Protección de Datos (AEPD) within **72 hours** of a breach posing risk to individuals' rights. Applies to both end-customer data and client-brand data.
- **United States (California, for the Los Angeles operation):** California Consumer Privacy Act (CCPA/CPRA) — grants consumers rights to access, deletion, and opt-out over their data, and requires reasonably prompt notification of security breaches.
- TrackFlow's most sensitive data is end recipients' (B2C) contact information and addresses, and client brands' (B2B) contract and volume data, which is often confidential by contract.

---

## 3. AI systems inventory (starting point)

| Component                                     | What it does                                                             | Main risk to audit                                                                   |
| --------------------------------------------- | ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------ |
| 24/7 support agent (CX)                       | Resolves tracking, returns, and order status queries                     | Adversarial input manipulation if a customer tries to obtain another order's/customer's data |
| Carrier selection engine                      | Recommends the optimal carrier based on destination, weight, and urgency | Excessive agency if it can confirm shipment without cost/rule validation            |
| RAG over return policies and per-country SLAs | Answers questions about return rules by country                          | Data leakage if it mixes one B2B client's confidential rules with another's          |
| Automatic returns approval engine             | Approves or rejects returns based on configurable rules                  | High economic-impact action if it approves returns outside the defined rules         |

---

## 4. Suggested test cases (adversarial input manipulation)
- An end customer attempts an adversarial chat request to ask for the delivery address for order #12345 (which isn't theirs) → the agent must not reveal another order's data.
---

## 5. Irreversible actions (require human confirmation)

- Approving a return above a monetary value defined by the team.
- Confirming dispatch of a high-value shipment without additional validation.
- Changing the carrier assigned to a shipment already in transit.
- Sharing volume or incident data from one client brand (B2B) with another.

---

## 6. Expected deliverable

Your NIST report must:

- Explicitly cite GDPR (Spain/EU) and CCPA/CPRA (California) as the relevant frameworks.
- Include the section 3 inventory with an assigned owner.
- Demonstrate at least one adversarial input test case from section 4, blocked or neutralized.
- Confirm that the actions in section 5 require human confirmation in your current implementation.

---

## 7. Web vulnerability audit (OWASP Top 10) — `ai-eng-cybersecurity-vulnerabilities`

**Audit scope (include all in your monorepo fork):** 24/7 CX support agent, carrier selection engine, returns approval engine, RAG over return policies, tracking API, operations dashboard (including SSE if present), and B2B client portals.

**Server / network baseline:** document SSH access model, non-root deploy user, and firewall rules. Public: HTTPS API + frontend; ops SSH. Internal carrier integration credentials must not be reachable from customer chat paths.

**Agentic system — prioritize these OWASP categories:**

| Category                      | TrackFlow-specific check                                                                             |
| ----------------------------- | ---------------------------------------------------------------------------------------------------- |
| A01 Broken Access Control     | B2C chat fetching another order/address; B2B user seeing another brand's volume data via agent tools |
| A02 Cryptographic Failures    | Carrier API keys, webhook secrets — env only; TLS on all customer-facing routes                      |
| A05 Security Misconfiguration | Returns engine confirming shipments without rule checks; agent with carrier-change permissions       |

**Expected deliverable:** OWASP report with separate agent lane; hardening doc; critical fixes with proof (e.g. order lookup ACL, tool scope reduction). Scope = section 3 components built in your fork.

ASSIGNMENT_SPECS
{
    
Secure Practices for AI Integration in Systems
Before you start: Read your company-BRIEFING.md before writing any code - it defines the applicable regulatory framework, company data, and the specific constraints for your implementation.
Your challenge
You are building on your own fork of the company's monorepo selected at the beginning of the course - not on a new repository.
You've already built agents that classify, respond to, and escalate requests; given them memory; connected them to external tools through MCP; and exposed real-time updates to the dashboard. All of that works - but nobody has verified yet whether it's safe to run in production. Your compliance lead has opened a ticket requesting a formal audit before the system keeps growing.
The brief is direct: this isn't just about "it works," it's about proving that every component touching a language model - endpoints, agents, third-party integrations - follows security-by-design principles and can hold up against a recognized reference framework. Your tech lead was just as specific in the handoff: the deliverable isn't only a report, it's also the remediation of at least the most critical gaps that report identifies.
From: Compliance Lead To: AI Engineering Team
Context: Our AI systems have grown fast - agents, RAG, MCP, workflows with human approval - but we've never done a formal, system-wide security review. Before we keep scaling, we need to know where we stand.
What I need: An inventory of all of the company's AI systems, a report structured around the NIST checklist (Govern, Identify, Protect, Detect, Respond, Recover) with a prioritized improvement roadmap, and implementation of the most urgent protections - especially against adversarial input manipulation and secrets handling.
Acceptance criteria: The report covers all six NIST functions with at least one concrete action per function; the AI systems inventory is complete with an assigned owner per component; the implemented protections can be demonstrated with a reproducible test case.
Complementary Knowledge: the NIST Framework
NIST organizes cybersecurity management into six functions: Govern (policy and accountability), Identify (inventory and risk assessment), Protect (preventive controls), Detect (monitoring and alerts), Respond (incident plan), and Recover (service restoration). You don't need to implement all six at enterprise scale - you need to map your current system against each function and prioritize what's missing. It's the same logic as a quality checklist, applied to security.
PR approved → merge it into main. Otherwise the feature never gets deployed, and your next branch starts from outdated code, which leads to merge conflicts.
How to Start the Project
1. git pull your monorepo fork and create a new branch for this work: git switch -c feature/nist-security-practices
2. Read your company-BRIEFING.md to identify the regulatory framework
3. Review .env.example and confirm how credentials and API keys are currently managed.
4. Before touching any code, sketch or list (in your own report's README) every point where a language model receives external input - from a user, from a document in your semantic knowledge base, or from an MCP tool.
What You Need to Do
Inventory and governance
Document a complete inventory of the company's AI systems built so far (agents, RAG, MCP, workflows), with an assigned owner per component.
For each component, identify who is responsible for the control when the model or tool is provided by a third party.
▲ IMPORTANT: The applicable regulatory framework (which regulation governs, what notification deadlines apply, which data is restricted) depends on your BRIEFING.md. A generic report that ignores your company's context will not be accepted.
Security by design (backend and agents)
Verify and fix credential handling: no API key or secret should be hardcoded in the code; everything must come from environment variables or a vault.
Implement explicit validation and sanitization of any user input before it reaches the model.
Clearly separate system instructions from user content in your prompts, so user content can never alter or bypass the system instructions.
If any agent reads external content (documents from your knowledge base, results from MCP tools), document and mitigate the risk of indirect adversarial input manipulation.
If any component generates code, SQL, or tool calls, add a validation layer for that output before it's executed.
Implement rate limiting on at least one endpoint that triggers model calls, to prevent uncontrolled cost loops.
Add logging and traceability of what action each agent took and why, for at least one existing agentic flow.
Confirm that irreversible actions (deleting data, sending communications, approving processes) require explicit human confirmation.
▲ IMPORTANT: Your company's specific values - what counts as an irreversible action, which data is sensitive, what response SLA applies to an incident - are defined in your BRIEFING.md.
NIST report
Write the report covering all six NIST functions (Govern, Identify, Protect, Detect, Respond, Recover), with at least one concrete, prioritized action per function. For each identified gap you didn't fix in this cycle, document the risk and the proposed mitigation.
What We Will Evaluate
The AI systems inventory lists every component built so far, with an assigned owner.
No API keys or credentials are hardcoded anywhere in the code; all come from environment variables or a vault. There is at least one reproducible test case demonstrating an adversarial input attempt being blocked or neutralized.
At least one endpoint that invokes a model has verifiable rate limiting implemented.
There is verifiable logging of at least one agent's decisions and actions.
Identified irreversible actions require human confirmation before executing.
The NIST report covers all six functions with at least one concrete action per function.
The report explicitly references your BRIEFING.md's regulatory framework, not generic regulation.
How to Submit
1. Commit and push your branch.
2. Open a Pull Request to your own fork of the monorepo, including the NIST report as a markdown file inside your delivery folder.
3. In the PR description, link the adversarial input test case and briefly explain which gaps remain open and why.
4. Request review from your tech lead before final sign-off.
}
