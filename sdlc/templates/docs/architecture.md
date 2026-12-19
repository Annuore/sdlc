# Architecture: <system>

- Status: Draft | Reviewed | Approved | Superseded
- Last updated: YYYY-MM-DD
- Owner: dayo
- Related: requirements, ADRs, interface contracts

## 1. Context

What the system does, its users, its external systems, and the boundary of this document. A context
diagram (Mermaid or C4) belongs here.

## 2. Architecture overview

The major components and how requests and data move between them, with a diagram that matches the text.

## 3. Components

For each component: responsibility, technology, where it runs, what it owns and delegates, scaling and
failure behavior.

## 4. Data

Key entities and their owners, storage choices, consistency and transactional boundaries, retention,
backup, and migration approach.

## 5. Interfaces

Every external boundary, linking to its interface contract in `../api/`. Producer, consumer, transport,
synchronous or asynchronous. Do not restate a contract here.

## 6. Cross-cutting concerns

- Security: trust boundaries, authentication and authorization model, secret handling, data
  classification, network exposure, audit.
- Observability: structured logs with correlation IDs, request rate, error, and latency metrics per
  service, distributed traces propagated across boundaries, and where dashboards and alerts live.
- Reliability: failure modes, timeouts, retries and idempotency, degradation, recovery objectives.
- Performance and scale: expected load, budgets, caching, scaling approach.

## 7. Deployment model

Environments, runtime platform, build and release flow, configuration and secrets delivery, rollback.

## 8. Alternatives, trade-offs, and risks

Options considered and why they lost, known risks with mitigations, cost implications, open questions.
