from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.saved_opportunities.router import list_saved_opportunities


class _Result:
    def all(self):
        return []


class _Session:
    def __init__(self):
        self.statements = []

    def scalar(self, statement):
        self.statements.append(statement)
        return 0

    def execute(self, statement):
        self.statements.append(statement)
        return _Result()


def test_status_filter_uses_requested_ids_and_authenticated_owner():
    user_id = uuid4()
    db = _Session()

    response = list_saved_opportunities(
        db,
        SimpleNamespace(id=user_id),
        competition_id=[12, 34],
    )

    assert response.items == []
    assert response.total == 0
    assert len(db.statements) == 2
    compiled = str(db.statements[1].compile(dialect=postgresql.dialect()))
    params = db.statements[1].compile(dialect=postgresql.dialect()).params
    assert "saved_competitions.user_id" in compiled
    assert "saved_competitions.competition_id" in compiled
    assert user_id in params.values()
    assert any(value == [12, 34] for value in params.values())


@pytest.mark.parametrize("competition_ids", [[1, 1], [0], [-1], list(range(1, 52))])
def test_invalid_status_filters_fail_before_database_access(competition_ids):
    db = _Session()

    with pytest.raises(HTTPException) as error:
        list_saved_opportunities(
            db,
            SimpleNamespace(id=uuid4()),
            competition_id=competition_ids,
        )

    assert error.value.status_code == 422
    assert db.statements == []
