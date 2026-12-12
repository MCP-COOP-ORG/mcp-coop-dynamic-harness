---
type: Entity
class: Module
id: mod-docker-stack
name: Инфраструктура контейнеризации и изоляции (Docker Compose + pgvector + Redis)
status: Active
stack: [docker, postgresql, pgvector, redis]
files:
  - .gitignore
  - .dockerignore
  - docker/Dockerfile
  - docker/docker-compose.yml
depends_on:
  - "[[mod-python-core]]"
implements: []
governed_by:
  - "[[adr-001-clean-host-global-docker]]"
---

# Инфраструктура контейнеризации и изоляции (`mod-docker-stack`)

Модуль реализует **Слой 2 (Глобальное Docker-ядро)** архитектуры `mcp-coop-dynamic-harness`, обеспечивая полную изоляцию аналитического Python-ядра, векторного хранилища PostgreSQL и оперативного кэша Redis от хост-машины разработчика.

## Архитектурная роль и состав модуля

1. **`.gitignore`**: защищает репозиторий от попадания секретов (`.env`), артефактов сборки Bun/TypeScript (`node_modules/`, `dist/`) и кэшей Python (`__pycache__/`, `.venv/`, `.pytest_cache/`).
2. **`.dockerignore`**: минимизирует контекст сборки образа `mcp-coop-dynamic-harness-core`, отсекая архивный CLI (`src/cli`, `node_modules`), историю `.git`, локальные хуки `.agents` и документацию `*.md` (с сохранением `!README.md` для корректной сборки пакета из `pyproject.toml`).
3. **`docker/Dockerfile`**:
   - Базируется на легковесном образе `python:3.12-slim` (без тяжёлых локальных ML-фреймворков).
   - Настраивает переменные `PYTHONDONTWRITEBYTECODE=1`, `PYTHONUNBUFFERED=1`, `PIP_NO_CACHE_DIR=1`.
   - Исполняет процесс от непривилегированного системного пользователя `appuser` (UID `10001`).
   - Использует нативный `HEALTHCHECK` к `http://127.0.0.1:8787/health` через встроенный модуль `urllib.request`, избавляя образ от необходимости установки `curl` или `wget`.
4. **`docker/docker-compose.yml`**:
   - Оркеструет 3 контейнера в изолированной сети `mcp-coop-dynamic-harness-net`: `mcp-coop-dynamic-harness-core`, `mcp-coop-dynamic-harness-postgres` (`pgvector/pgvector:pg18` с маунтом тома в `/var/lib/postgresql`, БД `mcp_coop_dynamic_harness`, том `mcp_coop_dynamic_harness_pgdata`) и `mcp-coop-dynamic-harness-redis` (`redis:7-alpine` с AOF-персистентностью, том `mcp_coop_dynamic_harness_redisdata`).
   - Жёстко привязывает сетевые порты к loopback-интерфейсу хоста (`127.0.0.1:${PORT:-8787}:8787`, а также неконфликтующие сдвинутые хост-порты `127.0.0.1:${POSTGRES_PORT:-54329}:5432` и `127.0.0.1:${REDIS_PORT:-63799}:6379`), исключая внешний доступ из локальной сети и коллизии с локальными сервисами разработчика.
   - Координирует порядок запуска через `depends_on` с условием `condition: service_healthy` на основе проверок `pg_isready` и `redis-cli ping`.
   - Пробрасывает настройки OAuth 2.1 и защиты `/mcp` (`AUTH_MODE`, `JWT_SECRET`, `JWT_ALGORITHM`, `ACCESS_TOKEN_TTL_SECONDS`, `REFRESH_TOKEN_TTL_SECONDS`, `PUBLIC_BASE_URL`, `MCP_ALLOWED_HOSTS`, `DEFAULT_TENANT_ID`) с безопасным `dev`-режимом по умолчанию и блокировкой небезопасного секрета при `AUTH_MODE=oauth`.

## Логи контекста (AI Traces)
- 2026-10-24: Создан инфраструктурный скелет Слой 2 (`.gitignore`, `.dockerignore`, `docker/Dockerfile`, `docker/docker-compose.yml`) по стандартам безопасности и легковесности 2026 года с подробными русскоязычными комментариями.
- 2026-10-24: Имена контейнеров, томов и сети унифицированы для изоляции от других проектов, а `vendor` в `Dockerfile` установлен в `MCP-COOP`.
- 2026-10-24: Выполнено обновление до `pgvector/pgvector:pg18` (с адаптацией маунта тома `/var/lib/postgresql` под структуру PostgreSQL 18+) и перенос дефолтных хост-портов БД и кэша на неконфликтующие значения (`54329:5432` и `63799:6379`).
- 2026-10-25: В `docker/docker-compose.yml` включён `init: true` (`tini`) для защиты от процессов-зомби при запуске подпроцессов микро-агентов и проброшены опциональные переменные окружения `ANTIGRAVITY_*`.
- 2026-10-25: Проставлена связь `governed_by: ["[[adr-001-clean-host-global-docker]]"]` после декомпозиции спецификации v1 в граф `.context/`.
- 2026-10-26: Оптимизирован интервал `healthcheck` сервиса `core` в `docker/docker-compose.yml` и `docker/Dockerfile` (`start_period: 15s`, `start_interval: 2s`, `interval: 1h`) для быстрой проверки на старте без спама `GET /health` в логах.
- 2026-10-26: В `docker/Dockerfile` добавлено копирование директории `COPY seeds ./seeds` внутрь образа `core` для загрузки `seeds/harness-seed.json` и `seeds/prompts-config.json` при старте контейнера.
- 2026-10-27: В `.gitignore` и `.dockerignore` добавлено исключение директории локальных слепков базы данных `.backups/`.
- 2026-12-12: В `docker/docker-compose.yml` добавлены переменные окружения OAuth 2.1, мультитенантности и защиты Streamable HTTP (`AUTH_MODE`, `JWT_SECRET`, `JWT_ALGORITHM`, `ACCESS_TOKEN_TTL_SECONDS`, `REFRESH_TOKEN_TTL_SECONDS`, `PUBLIC_BASE_URL`, `MCP_ALLOWED_HOSTS`, `DEFAULT_TENANT_ID`) с комментарием по безопасности продовой замены `JWT_SECRET`.
- 2026-12-12: Выполнен ребрендинг Docker-стека, `Dockerfile`, томов, сети и БД на `mcp-coop-dynamic-harness-*` (`mcp_coop_dynamic_harness_pgdata`, БД `mcp_coop_dynamic_harness`).


