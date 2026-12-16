"""Published discovery; cancelled detail; withdrawn saved entries remain tombstones."""

from sqlalchemy.sql.elements import ColumnElement

from app.models import Competition


def public_competition_visibility_predicate(*, detail=False) -> ColumnElement[bool]:
    states = ("published", "cancelled") if detail else ("published",)
    return (
        Competition.publication_state.in_(states)
        & Competition.title.is_not(None)
        & Competition.duplicate_of_id.is_(None)
    )


def available_details(competition):
    return (
        competition.publication_state in {"published", "cancelled"}
        and competition.title is not None
        and competition.duplicate_of_id is None
    )
