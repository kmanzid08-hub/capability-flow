import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.repositories.people import PersonRepository, search_terms


def test_alternatives() -> None:
    assert search_terms("Water, WATER, sanitation, ") == ["water", "sanitation"]
    with pytest.raises(ValueError):
        search_terms("a,b,c,d,e,f,g,h,i")


async def test_tenant_and_filters_on_page_and_count() -> None:
    session = AsyncMock()
    session.scalars.return_value = []
    session.scalar.return_value = 0
    tenant = uuid.uuid4()
    await PersonRepository(session, tenant).list(
        limit=25, offset=25, education="Water, sanitation", experience="TVET, 100%",
    )
    for call in (session.scalars, session.scalar):
        query = call.call_args.args[0].compile(dialect=postgresql.dialect())
        sql = str(query)
        assert sql.count("EXISTS") == 3
        assert sql.count("organization_id =") == 4
        assert sql.count("person_id =") == 3
        assert "field_of_study" in sql and "project_name" in sql and "job_title" in sql
        assert "100/%" in query.params.values()
        assert list(query.params.values()).count(tenant) == 4
