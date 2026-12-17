# Teampling Backend

팀플링 백엔드 API 서버입니다. FastAPI + PostgreSQL + Redis로 구성되어 있고, 웹 화면은 Teampling/Frontend 저장소에서 제공합니다.

## 로컬 실행

1. 환경변수를 준비합니다.

   ```bash
   cp .env.example .env
   ```

   `.env`에서 최소 `POSTGRES_PASSWORD`와 `JWT_SECRET`은 로컬용 값으로 바꿔 주세요. 실제 비밀값은 커밋하지 마세요.

2. 데이터베이스와 Redis를 실행합니다.

   ```bash
   docker compose up -d db redis
   ```

3. 의존성을 설치하고 서버를 실행합니다. (Poetry 사용)

   ```bash
   poetry install
   poetry run uvicorn app.main:app --reload --port 8000
   ```

   또는 전체를 Docker로 실행할 수 있습니다.

   ```bash
   docker compose up --build
   ```

4. 프론트엔드는 Frontend 저장소에서 `npm run dev`로 실행합니다. 기본 주소는 http://localhost:5173 이고, 초대 링크 등에 쓰는 `FRONTEND_URL` 기본값도 이 주소입니다.

## 확인

- 상태 확인: `GET /health` — 데이터베이스·Redis 연결까지 확인해 `ok` 또는 `degraded`(503)를 반환합니다.
- API 문서: http://localhost:8000/docs
- 루트(`/`)와 예전 정적 화면 경로(`*.html`)는 새 프론트엔드로 리다이렉트됩니다.

## 테스트

전용 테스트 데이터베이스가 필요합니다. `APP_ENV=test`이고 데이터베이스 이름이 `test_`로 시작하거나 `_test`로 끝나는 로컬 DB를 준비한 뒤 실행하세요.

```bash
poetry run pytest
```

## 문서

- 협업 및 작업 흐름: [docs/workflow.md](docs/workflow.md)
- Git / PR 규칙: [docs/git-convention.md](docs/git-convention.md)
