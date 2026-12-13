from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import NullPool
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlmodel import SQLModel

from app.core.config import settings
from app.modules.skill.models import Skill
from app.modules.skill.repository import SkillRepository
from app.modules.skill.router import get_skill_service, router
from app.modules.skill.service import SkillService
from app.shared.storage.oci_object_storage import OCIObjectStorageClient


@pytest_asyncio.fixture(scope="session")
async def engine():
    engine = create_async_engine(
        settings.LOCAL_DATABASE_URL,
        echo=False,
        poolclass=NullPool
    )
    yield engine
    await engine.dispose()

@pytest_asyncio.fixture(scope="session", autouse=True)
async def prepare_database(engine):
    # This fixture calls drop_all; refuse non-test databases before touching the schema.
    url = engine.url
    if (settings.APP_ENV != "test" or url.host not in {"localhost", "127.0.0.1", "::1"}
            or not url.database or not (url.database.startswith("test_")
                                       or url.database.endswith("_test") or url.database == "testdb"
                                       or url.database in {"teamtest", "worktest", "talktest", "noticetest"} and url.port == 55486)):
        pytest.exit("A dedicated local test database is required", returncode=2)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    yield

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)

@pytest_asyncio.fixture
async def session(engine):
    SessionLocal = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with SessionLocal() as session:
        yield session
        await session.rollback()

@pytest.fixture
def mock_session():
    session = AsyncMock(spec=AsyncSession)
    return session

@pytest.fixture
def mock_storage():
    storage = AsyncMock(spec=OCIObjectStorageClient)
    return storage

@pytest.fixture
def app(mock_skill_service):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_skill_service] = lambda: mock_skill_service
    return app

@pytest.fixture
def client(app):
    return TestClient(app)

@pytest_asyncio.fixture
async def skill_repo(session: AsyncSession):
    from app.modules.skill.repository import SkillRepository
    return SkillRepository(session)

@pytest_asyncio.fixture
async def skill_service(mock_session: AsyncSession, mock_storage: OCIObjectStorageClient):
    from app.modules.skill.service import SkillService
    service = SkillService(mock_session, mock_storage)
    service.repo = AsyncMock(spec=SkillRepository)
    return service

@pytest.fixture
def mock_skill_service():
    return AsyncMock(spec=SkillService)

@pytest_asyncio.fixture
async def skill_factory(session: AsyncSession):
    async def _create(
            *,
            name: str,
            img_url: str,
            is_deleted: bool = False,
    ) -> Skill:
        skill = Skill(
            name=name,
            img_url=img_url,
            is_deleted=is_deleted,
        )
        session.add(skill)
        await session.flush()
        await session.refresh(skill)
        return skill
    return _create

@pytest.fixture
def make_skill():
    def _make_skill(
        *,
        name: str = "Python",
        img_url: str = "https://example.com/python.png",
        skill_id=None,
        is_deleted: bool = False,
    ):
        return Skill(
            id=skill_id or uuid4(),
            name=name,
            img_url=img_url,
            is_deleted=is_deleted,
        )
    return _make_skill