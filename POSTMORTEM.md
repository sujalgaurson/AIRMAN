# POSTMORTEM.md — Retrospective

## What Went Well

**CP-SAT for scheduling was the right call.**
OR-Tools CP-SAT enforces hard constraints at the model level — no post-hoc validation needed.
This eliminates an entire class of bugs where greedy algorithms produce invalid rosters.
The greedy fallback is good insurance but was never needed in testing.

**Chunk-based citations are robust and auditable.**
Using `rules:doc_weather#chunk3` format means every decision is traceable to a specific
rule paragraph. This was testable, deterministic, and human-readable.

**LangGraph workflow maps cleanly to the 5 mandatory tools.**
The assess → identify → propose → validate → finalize flow gave clear separation of concerns
and each node was independently testable.

**Deterministic weather fallback prevented silent failures.**
Setting `confidence=FALLBACK` and returning `NEEDS_REVIEW` instead of defaulting to GO/NO-GO
on unavailable data was the correct safety-first decision.

## What Was Hard

**OR-Tools CP-SAT variable explosion.**
With 5 students × 3 instructors × 3 aircraft × 5 time_slots × 7 days = 1,575 potential
assignments. This is tractable, but scales quadratically. For 50+ students, the model
would need pre-filtering or a decomposition approach (e.g., one day at a time).

**ChromaDB cold-start initialization.**
ChromaDB requires a warm-up period before embeddings are indexed. Added keyword fallback
for immediate availability, but first-run latency is ~3–5 seconds.

**LangGraph async/sync interface.**
LangGraph's `ainvoke` has subtle behavior differences depending on whether nodes are async.
All nodes must be consistently async to avoid event loop issues.

## What I'd Do Differently

1. **Start with DB schema review.** The models evolved during development. A clean schema
   design session upfront would have avoided minor field additions mid-implementation.

2. **Build the eval harness first.** Writing the 25 scenarios before the weather checker
   would have driven a more complete implementation via TDD.

3. **Separate the constraint validator.** The `_check_hard_constraints` method in the
   reallocation agent should be a standalone service used by both the scheduler and agent.

4. **Use a proper task queue for roster generation.** Long-running CP-SAT jobs (up to 30s)
   should be offloaded to Celery/ARQ, with the API returning a job_id for polling.

## Performance Observations

- CP-SAT with 5 students, 7 days: ~0.3s solve time
- Estimated CP-SAT with 50 students, 7 days: ~8–15s (within 30s limit)
- Weather API round trip: 200–500ms; Redis cache hit: ~2ms
- RAG retrieval (ChromaDB): ~50ms; keyword fallback: ~1ms

## Security Considerations

- API key must be injected via environment variable, never hardcoded
- Rate limiting (60 req/min per IP) prevents abuse
- SQL injection: prevented by SQLAlchemy ORM parameterized queries
- Idempotency store: should use Redis with TTL to prevent unbounded memory growth
