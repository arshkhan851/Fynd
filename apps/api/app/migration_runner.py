"""Supported Alembic command boundary for Fynd migrations."""

from __future__ import annotations

import sys

from alembic import command
from alembic.config import CommandLine, Config

from app.migration_safety import MigrationSafetyError

_AUTOGENERATION_ERROR = (
    "Autogeneration requires a separately reviewed metadata workflow"
)


def reject_unsupported(name: str, *, autogenerate: bool = False) -> None:
    if name == "check" or (name == "revision" and autogenerate):
        raise MigrationSafetyError(_AUTOGENERATION_ERROR)


def revision(config: Config, **kwargs):
    reject_unsupported("revision", autogenerate=kwargs.get("autogenerate", False))
    return command.revision(config, **kwargs)


def check(config: Config) -> None:
    reject_unsupported("check")


def cli(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    parser = CommandLine()
    parsed = parser.parser.parse_args(args)
    command_name = getattr(getattr(parsed, "cmd", (None,))[0], "__name__", "")
    auto = bool(getattr(parsed, "autogenerate", False))
    reject_unsupported(command_name, autogenerate=auto)
    parser.main(argv=args)


if __name__ == "__main__":
    cli()
