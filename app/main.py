import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import text
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, RedirectResponse

from app.core.config import settings
from app.core.database import docker_engine
from app.core.exception_handler import register_exception_handlers
from app.core.logger import setup_logging
from app.core.middleware import RequestIdMiddleware
from app.core.redis import redis_client
from app.modules.notification.consumer import run_notification_consumer
from app.modules.notification.outbox_relay import run_outbox_relay
from app.shared.schemas import ApiResponse
from app.modules.skill.router import router as skill_router
from app.modules.member.router import router as member_router
from app.modules.project.router import router as project_router
from app.modules.work.router import work_router, project_work_router, project_work_files_router
from app.modules.submission.router import router as submission_router
from app.modules.coordination.router import router as coordination_router
from app.modules.revisions.router import router as revisions_router
from app.modules.notice.router import router as notice_router
from app.modules.chat.router import router as chat_router
from app.modules.notification.router import router as notification_router
from app.modules.skill.models import Skill
from app.modules.member.models import Member
from app.modules.favorite.models import Favorite
from app.modules.notice.models import Notice
from app.modules.notification.models import Notification
from app.modules.notification.models import NotificationRecipient
from app.modules.notification.models import OutboxEvent
from app.modules.project.models import Project
from app.modules.resource.models import Resource
from app.modules.work.models import Work
from app.modules.chat.models import ChatRoom, ChatRoomMember, ChatMessage

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    outbox_relay_task = asyncio.create_task(run_outbox_relay())
    consumer_task = asyncio.create_task(run_notification_consumer())

    yield

    outbox_relay_task.cancel()
    consumer_task.cancel()
    await asyncio.gather(outbox_relay_task, consumer_task, return_exceptions=True)

class HealthOut(BaseModel):
    status: str = Field(example="ok")
    app: str = Field(example="teampling-api")
    env: str = Field(example="dev")
    dependencies: dict[str, str] = Field(default_factory=dict, example={"database": "ok", "redis": "ok"})

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "status": "ok",
                "app": "teampling-api",
                "env": "dev",
                "dependencies": {"database": "ok", "redis": "ok"},
            }
        }
    )


async def _check_database() -> str:
    try:
        async with asyncio.timeout(2):
            async with docker_engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        return "ok"
    except Exception:
        logger.warning("health check: 데이터베이스 연결 실패", exc_info=True)
        return "error"


async def _check_redis() -> str:
    try:
        async with asyncio.timeout(2):
            await redis_client.ping()
        return "ok"
    except Exception:
        logger.warning("health check: Redis 연결 실패", exc_info=True)
        return "error"


def create_app() -> FastAPI:
    setup_logging()
    app = FastAPI(title=settings.APP_NAME, lifespan=lifespan)

    # Exception Handler 등록
    register_exception_handlers(app)

    # Router 등록
    app.include_router(skill_router)
    app.include_router(member_router)
    app.include_router(project_router)
    app.include_router(work_router)
    app.include_router(project_work_files_router)
    app.include_router(project_work_router)
    app.include_router(submission_router)
    app.include_router(coordination_router)
    app.include_router(revisions_router)
    app.include_router(notice_router)
    app.include_router(chat_router)
    app.include_router(notification_router)

    # 예전 정적 화면은 제거했어요. 옛 링크로 들어오면 새 프론트엔드로 보내요.
    @app.get("/", include_in_schema=False)
    async def read_index():
        return RedirectResponse(url=settings.FRONTEND_URL.rstrip("/") + "/")

    @app.get("/{page}.html", include_in_schema=False)
    async def read_html(page: str):
        return RedirectResponse(url=settings.FRONTEND_URL.rstrip("/") + "/")

    @app.get("/project/invite/accept", include_in_schema=False)
    async def invite_accept_page(token: str | None = None):
        base = settings.FRONTEND_URL.rstrip("/")
        if token:
            return RedirectResponse(url=f"{base}/#invite/{token}")
        return RedirectResponse(url=base + "/")

    # Middleware
    app.add_middleware(RequestIdMiddleware)

    # CORS
    origins = [o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.get("/public/contact", response_model=ApiResponse[dict[str, str | None]])
    def public_contact():
        return ApiResponse(data={"email": settings.PUBLIC_CONTACT_EMAIL}, code="CONTACT_OK", message="서비스 문의")

    @app.get("/health", response_model=ApiResponse[HealthOut])
    async def health():
        database, redis_status = await asyncio.gather(_check_database(), _check_redis())
        dependencies = {"database": database, "redis": redis_status}
        healthy = all(value == "ok" for value in dependencies.values())
        body = ApiResponse(
            data=HealthOut(
                status="ok" if healthy else "degraded",
                app=settings.APP_NAME,
                env=settings.APP_ENV,
                dependencies=dependencies,
            ),
            code="HEALTH_OK" if healthy else "HEALTH_DEGRADED",
            message="서비스가 정상 동작 중이에요." if healthy else "일부 연결에 문제가 있어요.",
        )
        return JSONResponse(status_code=200 if healthy else 503, content=body.model_dump())

    return app

app = create_app()
