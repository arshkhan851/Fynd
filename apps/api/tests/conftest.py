"""Require verified isolated PostgreSQL identity before integration tests."""

import pytest
from integration_database_guard import guard_isolated_postgres_integration_tests

_integration_database_verified = False


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Guard every marked integration test before its fixtures can connect."""
    global _integration_database_verified
    if item.get_closest_marker("integration") and not _integration_database_verified:
        guard_isolated_postgres_integration_tests()
        _integration_database_verified = True
