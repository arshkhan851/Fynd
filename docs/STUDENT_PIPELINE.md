# Private student pipeline backend

Routes are under `/api/v1/me/pipeline`: POST and GET collection; GET, PATCH and DELETE `/{id}`; GET `/{id}/history`.
POST accepts `competition_id` and optional `status` (default considering). PATCH requires `expected_revision` and permits status, nullable note (4000 characters maximum), and archived boolean. DELETE requires expected_revision as a query parameter. Lists use limit (1-50), offset, optional status and archived (default false). History is paginated. Authentication is mandatory; ownership always comes from the session. Foreign-owner identifiers return 404.

Statuses are considering, preparing, registered, participating, completed and not_pursuing. All transitions are manual, including backwards transitions. No-op updates do not increment revision or write history. Status does not attest external registration. Saved is independent.

An active (unarchived) linked entry is unique per owner and competition. Multiple archived records are allowed; restoring one while another active record exists returns 409. Concurrent creation is resolved by a PostgreSQL partial unique index. Record updates lock the owner-scoped row and commit with history atomically. History contains only private changes, never canonical titles, descriptions or source details.

Competition deletion sets the reference to null, preserving multiple orphan records. Unpublication leaves records intact. Entry deletion cascades to its private history; archiving does not. User deletion cascades to private records. Canonical details are deliberately omitted from these responses; a later frontend must retrieve eligible public details through existing catalog endpoints.

Migration b730e45f8c31 follows a619d34e7b20. It is additive and refuses downgrade when either new table contains data. No existing Saved or authentication behavior is changed. CORS permits PATCH for the new endpoint.

Offline tests use mocked sessions and inspect constraints/migration operations. Actual PostgreSQL constraint enforcement, concurrent creation, restore conflicts, transaction rollback, FK cascades and orphan survival require a separately authorized disposable PostgreSQL acceptance run. No migration has been applied during implementation. Frontend and date-change notifications are outside this foundation.
