"""Сервис 7-дневной полудетерминированной компрессии и дистилляции БД (`HarnessMaintenanceService`).

Разделяет обслуживание базы знаний на два контура:
1. Детерминированный слой (бесплатный, быстрый): собирает недельный дайджест ошибок и частых
   промптов, дедуплицирует `session_compactions` (1 финальная сводка на сессию), удаляет
   `hook_events` старше `retention_days` дней и запускает `VACUUM`.
2. ИИ-слой: сохраняет компактный дайджест в Redis и 1 раз выводит баннер в `SessionStart`,
   чтобы агент/пользователь мог за минуту дистиллировать новые `memories` и правила.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from src.core.decision.hook_dialects import _extract_shell_result_error

if TYPE_CHECKING:
    from src.core.db.postgres import PostgresDatabase
    from src.core.db.redis_client import RedisSessionStore

logger = logging.getLogger("mcp_coop.core.services.maintenance")

DEFAULT_MAINTENANCE_INTERVAL_DAYS: int = 7
DEFAULT_HOOK_RETENTION_DAYS: int = 7
MIN_RETAINED_HOOK_EVENTS: int = 500
MAINTENANCE_REDIS_LAST_RUN_KEY: str = "maintenance:last_run_at"
MAINTENANCE_REDIS_DIGEST_KEY: str = "maintenance:weekly_digest"
MAINTENANCE_REDIS_BANNER_SHOWN_KEY: str = "maintenance:digest_banner_shown"
MAINTENANCE_DIGEST_TTL_SECONDS: int = 14 * 86400


class MaintenanceDigest(BaseModel):
    """Компактный недельный дайджест для ИИ-дистилляции в `memories` и `harness_components`."""

    model_config = ConfigDict(frozen=True)

    generated_at: str
    lookback_days: int = DEFAULT_MAINTENANCE_INTERVAL_DAYS
    db_size_mb: float = 0.0
    hook_events_total: int = 0
    top_shell_failures: tuple[dict[str, Any], ...] = ()
    top_recurring_prompts: tuple[dict[str, Any], ...] = ()
    unused_semantic_components: tuple[str, ...] = ()


class MaintenanceRunReport(BaseModel):
    """Итог выполнения детерминированной фазы 7-дневной компрессии."""

    model_config = ConfigDict(frozen=True)

    executed_at: str
    compactions_deleted: int = 0
    hook_events_deleted: int = 0
    db_size_before_mb: float = 0.0
    db_size_after_mb: float = 0.0
    vacuum_mode: str = "analyze"
    digest: MaintenanceDigest = Field(default_factory=lambda: MaintenanceDigest(generated_at=""))


class HarnessMaintenanceService:
    """Управляет 7-дневным циклом детерминированной компрессии и передачей дайджеста ИИ-слою."""

    def __init__(
        self,
        db: PostgresDatabase | None = None,
        redis: RedisSessionStore | None = None,
        *,
        interval_days: int = DEFAULT_MAINTENANCE_INTERVAL_DAYS,
        retention_days: int = DEFAULT_HOOK_RETENTION_DAYS,
    ) -> None:
        self._db = db
        self._redis = redis
        self._interval_days = max(1, interval_days)
        self._retention_days = max(1, retention_days)

    async def get_last_run_at(self) -> datetime | None:
        """Возвращает timestamp последней отсечки из Redis (или `None`, если ещё не выполнялась)."""
        if self._redis is None or not self._redis.is_connected:
            return None
        try:
            raw = await self._redis.client.get(MAINTENANCE_REDIS_LAST_RUN_KEY)
            if not raw:
                return None
            parsed = datetime.fromisoformat(str(raw))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to read maintenance last_run_at: %s", exc)
            return None

    async def is_maintenance_due(self) -> bool:
        """Возвращает `True`, если с последней отсечки прошло `>= interval_days` дней."""
        last_run = await self.get_last_run_at()
        if last_run is None:
            return True
        return datetime.now(timezone.utc) - last_run >= timedelta(days=self._interval_days)

    async def _get_db_size_mb(self) -> float:
        if self._db is None or not self._db.is_connected:
            return 0.0
        try:
            raw_bytes = await self._db.pool.fetchval("SELECT pg_database_size(current_database())")
            return round(int(raw_bytes or 0) / (1024 * 1024), 2)
        except Exception:  # noqa: BLE001
            return 0.0

    async def collect_weekly_digest(self, *, lookback_days: int | None = None) -> MaintenanceDigest:
        """Детерминированно собирает компактный дайджест ошибок и промптов за последние N дней."""
        days = max(1, lookback_days or self._interval_days)
        now_iso = datetime.now(timezone.utc).isoformat()
        if self._db is None or not self._db.is_connected:
            return MaintenanceDigest(generated_at=now_iso, lookback_days=days)

        db_size_mb = await self._get_db_size_mb()
        total_events = int(await self._db.pool.fetchval("SELECT count(*) FROM hook_events") or 0)

        # 1. Топ сбоев run_command за период
        shell_rows = await self._db.pool.fetch(
            """
            SELECT coalesce(payload->'toolCall'->'args'->>'CommandLine', '') AS cmd,
                   payload->'result' AS res
            FROM hook_events
            WHERE event_type = 'post-tool-use'
              AND tool_name = 'run_command'
              AND created_at >= NOW() - ($1::int * INTERVAL '1 day')
            ORDER BY id DESC
            LIMIT 1000
            """,
            days,
        )
        fail_buckets: dict[str, dict[str, Any]] = {}
        for r in shell_rows:
            err = _extract_shell_result_error("run_command", r["res"])
            if not err:
                continue
            cmd_key = str(r["cmd"]).strip()[:90] or "run_command"
            entry = fail_buckets.setdefault(cmd_key, {"command": cmd_key, "count": 0, "sample_error": err[:200]})
            entry["count"] += 1
        top_failures = tuple(sorted(fail_buckets.values(), key=lambda x: -int(x["count"]))[:8])

        # 2. Топ повторяющихся промптов за период
        prompt_rows = await self._db.pool.fetch(
            """
            WITH uniq AS (
              SELECT DISTINCT ON (conversation_id, left(trim(split_part(payload->>'lastUserInput', '<ADDITIONAL_METADATA>', 1)), 120))
                     lower(left(regexp_replace(trim(split_part(payload->>'lastUserInput', '<ADDITIONAL_METADATA>', 1)), '\\s+', ' ', 'g'), 100)) AS p
              FROM hook_events
              WHERE event_type = 'pre-invocation'
                AND created_at >= NOW() - ($1::int * INTERVAL '1 day')
                AND coalesce(payload->>'lastUserInput', '') <> ''
            )
            SELECT p, count(*) AS cnt
            FROM uniq
            WHERE length(p) >= 12
            GROUP BY p
            HAVING count(*) >= 2
            ORDER BY cnt DESC
            LIMIT 8
            """,
            days,
        )
        top_prompts = tuple({"prompt": str(r["p"]), "count": int(r["cnt"])} for r in prompt_rows)

        # 3. Семантические компоненты с нулевым usage_count
        unused_rows = await self._db.pool.fetch(
            """
            SELECT slug FROM harness_components
            WHERE status = 'composed'
              AND COALESCE(metadata->>'execution_mode', 'always') = 'semantic'
              AND usage_count = 0
            ORDER BY slug
            LIMIT 12
            """
        )
        unused_slugs = tuple(str(r["slug"]) for r in unused_rows)

        return MaintenanceDigest(
            generated_at=now_iso,
            lookback_days=days,
            db_size_mb=db_size_mb,
            hook_events_total=total_events,
            top_shell_failures=top_failures,
            top_recurring_prompts=top_prompts,
            unused_semantic_components=unused_slugs,
        )

    async def run_deterministic_maintenance(
        self,
        *,
        retention_days: int | None = None,
        deduplicate_compactions: bool = True,
        vacuum_full: bool = False,
    ) -> MaintenanceRunReport:
        """Выполняет детерминированную 7-дневную отсечку: дайджест -> дедуп /compact -> чистка логов -> VACUUM."""
        now_iso = datetime.now(timezone.utc).isoformat()
        ret_days = max(1, retention_days if retention_days is not None else self._retention_days)
        if self._db is None or not self._db.is_connected:
            return MaintenanceRunReport(executed_at=now_iso)

        db_before_mb = await self._get_db_size_mb()
        digest = await self.collect_weekly_digest(lookback_days=ret_days)

        compactions_deleted = 0
        if deduplicate_compactions:
            # Оставляем по 1 самой свежей финальной сводке на каждую сессию
            del_comp = await self._db.pool.execute(
                """
                WITH ranked AS (
                    SELECT id,
                           row_number() OVER (
                               PARTITION BY conversation_id
                               ORDER BY step_idx DESC, created_at DESC
                           ) AS rn
                    FROM session_compactions
                )
                DELETE FROM session_compactions
                WHERE id IN (SELECT id FROM ranked WHERE rn > 1)
                """
            )
            compactions_deleted = int(del_comp.rsplit(" ", maxsplit=1)[-1])

        # Удаляем старые hook_events старше retention_days, но сохраняем минимум MIN_RETAINED_HOOK_EVENTS свежих
        del_hooks = await self._db.pool.execute(
            """
            WITH protected AS (
                SELECT id FROM hook_events ORDER BY id DESC LIMIT $2
            )
            DELETE FROM hook_events
            WHERE created_at < NOW() - ($1::int * INTERVAL '1 day')
              AND id NOT IN (SELECT id FROM protected)
            """,
            ret_days,
            MIN_RETAINED_HOOK_EVENTS,
        )
        hook_events_deleted = int(del_hooks.rsplit(" ", maxsplit=1)[-1])

        vacuum_mode = "full" if vacuum_full else "analyze"
        try:
            async with self._db.pool.acquire() as conn:
                if vacuum_full:
                    await conn.execute("VACUUM FULL ANALYZE hook_events")
                    await conn.execute("VACUUM FULL ANALYZE session_compactions")
                else:
                    await conn.execute("VACUUM ANALYZE hook_events")
                    await conn.execute("VACUUM ANALYZE session_compactions")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Maintenance VACUUM (%s) failed: %s", vacuum_mode, exc)

        db_after_mb = await self._get_db_size_mb()

        if self._redis is not None and self._redis.is_connected:
            try:
                await self._redis.client.set(MAINTENANCE_REDIS_LAST_RUN_KEY, now_iso)
                await self._redis.client.set(
                    MAINTENANCE_REDIS_DIGEST_KEY,
                    digest.model_dump_json(),
                    ex=MAINTENANCE_DIGEST_TTL_SECONDS,
                )
                await self._redis.client.delete(MAINTENANCE_REDIS_BANNER_SHOWN_KEY)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed to persist maintenance state in Redis: %s", exc)

        return MaintenanceRunReport(
            executed_at=now_iso,
            compactions_deleted=compactions_deleted,
            hook_events_deleted=hook_events_deleted,
            db_size_before_mb=db_before_mb,
            db_size_after_mb=db_after_mb,
            vacuum_mode=vacuum_mode,
            digest=digest,
        )

    async def consume_pending_ai_digest_banner(self) -> str | None:
        """Возвращает одноразовый баннер для `SessionStart`, если готов дайджест для ИИ-дистилляции."""
        if self._redis is None or not self._redis.is_connected:
            return None
        try:
            already_shown = await self._redis.client.get(MAINTENANCE_REDIS_BANNER_SHOWN_KEY)
            if already_shown:
                return None
            raw_digest = await self._redis.client.get(MAINTENANCE_REDIS_DIGEST_KEY)
            if not raw_digest:
                return None
            digest = MaintenanceDigest.model_validate_json(str(raw_digest))
            if not digest.top_shell_failures and not digest.top_recurring_prompts:
                await self._redis.client.set(MAINTENANCE_REDIS_BANNER_SHOWN_KEY, "1", ex=MAINTENANCE_DIGEST_TTL_SECONDS)
                return None
            await self._redis.client.set(MAINTENANCE_REDIS_BANNER_SHOWN_KEY, "1", ex=MAINTENANCE_DIGEST_TTL_SECONDS)
            return (
                f"[MCP-COOP Weekly Maintenance Digest]: 7-day deterministic compression completed "
                f"(DB: {digest.db_size_mb} MB). Ready for AI distillation: "
                f"{len(digest.top_shell_failures)} recurring command failures, "
                f"{len(digest.top_recurring_prompts)} recurring prompt patterns. "
                f"Inspect via GET /api/maintenance/status to promote top insights into memories/rules."
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to read pending maintenance digest banner: %s", exc)
            return None

    async def get_status(self) -> dict[str, Any]:
        """Возвращает статус 7-дневного обслуживания, дату последней отсечки и сохранённый дайджест."""
        last_run = await self.get_last_run_at()
        is_due = await self.is_maintenance_due()
        db_size_mb = await self._get_db_size_mb()
        digest_data: dict[str, Any] | None = None
        if self._redis is not None and self._redis.is_connected:
            try:
                raw = await self._redis.client.get(MAINTENANCE_REDIS_DIGEST_KEY)
                if raw:
                    digest_data = json.loads(str(raw))
            except Exception:  # noqa: BLE001
                digest_data = None
        return {
            "interval_days": self._interval_days,
            "retention_days": self._retention_days,
            "last_run_at": last_run.isoformat() if last_run else None,
            "is_due": is_due,
            "db_size_mb": db_size_mb,
            "weekly_digest": digest_data,
        }


__all__ = [
    "DEFAULT_HOOK_RETENTION_DAYS",
    "DEFAULT_MAINTENANCE_INTERVAL_DAYS",
    "MAINTENANCE_REDIS_BANNER_SHOWN_KEY",
    "MAINTENANCE_REDIS_DIGEST_KEY",
    "MAINTENANCE_REDIS_LAST_RUN_KEY",
    "HarnessMaintenanceService",
    "MaintenanceDigest",
    "MaintenanceRunReport",
]
