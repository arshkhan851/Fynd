"""Guard every online Alembic invocation before migration execution."""

import os
from logging.config import fileConfig

from alembic import context

from app.migration_safety import run_verified_migrations

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

if context.is_offline_mode():
    # A PostgreSQL dialect needs no URL, credentials, application engine or dotenv.
    context.configure(dialect_name="postgresql", literal_binds=True,
                      dialect_opts={"paramstyle": "named"}, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    run_verified_migrations(config, context, os.environ)
