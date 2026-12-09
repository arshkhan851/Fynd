# Migration target safety

Online Alembic commands (including `current`) require process configuration. The
migration path does not load `.env`, use `DATABASE_URL` or application defaults,
or import the application engine. Do not put credentials in command arguments.

Use `python -m app.migration_runner` for project migrations, for example
`python -m app.migration_runner upgrade head` or
`python -m app.migration_runner downgrade <revision>`. This runner rejects
`check` and `revision --autogenerate` before Alembic starts. Direct `alembic`
commands and arbitrary Python calls to Alembic bypass this command boundary;
they are unsupported and must not be used for Fynd migrations. `env.py` still
enforces the verified target preflight for ordinary online migration commands.

Required variables:

- `FYND_MIGRATION_TARGET`: `development`, `test`, or `production`.
- `FYND_MIGRATION_URL`: explicit PostgreSQL URL, with an encoded password.
- `FYND_MIGRATION_EXPECTED_HOST`: URL host expected independently of the URL.
- `FYND_MIGRATION_EXPECTED_HOST_PORT`: canonical decimal host port, 1?65535.
- `FYND_MIGRATION_EXPECTED_DATABASE`: expected database name.
- `FYND_MIGRATION_EXPECTED_USER`: expected connected database user.
- `FYND_MIGRATION_EXPECTED_SERVER_ADDR`: expected PostgreSQL server IP.
- `FYND_MIGRATION_EXPECTED_SERVER_PORT`: internal PostgreSQL server port.

Obtain expected values from independently approved instance/deployment records.
A target name is an explicit operator selection, not proof of isolation. Development
and production both require complete explicit identity; no infrastructure or
credentials are assumed for either. Supply production values through deployment
configuration. Supported drivers are `postgresql` and `postgresql+psycopg`.
URL query parameters and nonempty ambient `PG*` variables are rejected. This
conservative policy also rejects unrelated PG-prefixed settings; clear them only
in the dedicated migration process. TLS query options are consequently unsupported
in this first version; deployments requiring them need a reviewed configuration
extension before using this entry point. Never bypass verification to work around it.

Test mode additionally requires `FYND_TEST_PG_HOST_PORT` and
`FYND_TEST_PG_SERVER_ADDR` matching the independent migration expectations. It
requires loopback host, database `fynd_test`, user `fynd_test_user`, and internal
port 5432. Verify disposable container ownership, storage and isolation separately
before migration: SQL identity alone cannot prove storage is disposable. The existing
integration-test guard is unchanged and still independently protects tests.

One NullPool connection is opened, verified in a read-only transaction, rolled
back, checked for recognized revision stamps, then passed directly into Alembic.
An empty database is permitted. Known older stamps are permitted; unknown stamps
stop execution. This is not a schema-drift check. Migration operations still need
explicit authorization; the preflight is not a deployment approval system.

`heads` and `history` inspect the graph without loading env.py by default.
Offline SQL generation uses a credential-free PostgreSQL dialect and never creates
an engine. Generated SQL is not proof of a live target's identity or schema.
Autogeneration is deliberately rejected: current application metadata imports create
an application engine. A separate reviewed metadata-loading change is needed to
support it safely. Historical migrations and application database behavior are unchanged.

Driver and migration exceptions are replaced by generic sanitized failure messages;
raw exception details are deliberately unavailable through this entry point. Migration
code is trusted repository code; this cannot prevent a malicious migration from printing
secrets or issuing arbitrary SQL. Independent live migration verification remains required.
