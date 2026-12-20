import hashlib
import io
import json
import logging
import uuid as _uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone

from app.config import settings
from app.db.postgres import get_pool
from app.db.s3 import get_s3, snapshot_key
from app.services.analyzer import analyze_daily_events, analyze_weekly
from app.services.curator import monthly_audit, pre_daily_filter, pre_weekly_check
from app.services.ingestor import get_unprocessed_events, mark_events_processed
from app.services.operative import index_domain_vectors

log = logging.getLogger(__name__)

# Потолок выборки для месячного аудита: столько записей уходит в промпт.
# Без него в модель отправлялся весь домен целиком, включая депрекированную
# историю — а платится это каждый месяц.
AUDIT_MAX_ITEMS = 200


@asynccontextmanager
async def _advisory_lock(lock_name: str):
    """Postgres advisory lock — атомарный, освобождается при дисконнекте.
    Защита от двойной консолидации при N>1 инстансах API.
    Yield True если lock взят, False если уже занят."""
    pool = await get_pool()
    conn = await pool.acquire()
    acquired = False
    try:
        # hashtext возвращает int4, advisory_lock принимает int8
        row = await conn.fetchrow("SELECT pg_try_advisory_lock(hashtext($1)) AS got", lock_name)
        acquired = bool(row["got"])
        yield acquired
    finally:
        if acquired:
            try:
                await conn.execute("SELECT pg_advisory_unlock(hashtext($1))", lock_name)
            except Exception:
                pass
        await pool.release(conn)


def _to_uuid(val) -> _uuid.UUID:
    """Конвертирует значение в UUID, обрабатывая оба типа."""
    if isinstance(val, _uuid.UUID):
        return val
    return _uuid.UUID(str(val))


def _confidence_of(content) -> float:
    """Уверенность записи из её содержимого.

    Модель кладёт её под разными именами, а иногда не кладёт вовсе. Отсутствие
    трактуем как 0.5 — «не заявлено», а не «плохо»: иначе порог отбраковывал бы
    всё, что просто не заполнило поле.
    """
    if not isinstance(content, dict):
        return 0.5
    for key in ("confidence", "avg_confidence", "confidence_score"):
        if key in content:
            try:
                return float(content[key])
            except (ValueError, TypeError):
                pass
    return 0.5


async def daily_consolidate(
    since_hours: int | None = None,
    domain: str | None = None,
    backfill: bool = False,
    max_domains: int = 5,
    max_events_per_domain: int = 60,
    stale_tail_days: int = 30,
) -> dict:
    """L1 → L2: фильтрация + анализ + сохранение дневного буфера.
    Защищён advisory lock — при параллельном вызове на тот же domain
    второй вернёт {status: 'lock_held'} вместо дубля.

    backfill=True — догоняющий режим: снимает временное окно и разгребает
    накопленный хвост пачками (см. _daily_consolidate_impl).
    """
    lock_key = f"daily:{domain or 'all'}"
    async with _advisory_lock(lock_key) as got:
        if not got:
            return {"status": "lock_held", "domain": domain, "lock": lock_key}
        return await _daily_consolidate_impl(
            since_hours, domain, backfill, max_domains, max_events_per_domain,
            stale_tail_days,
        )


async def _daily_consolidate_impl(
    since_hours: int | None = None,
    domain: str | None = None,
    backfill: bool = False,
    max_domains: int = 5,
    max_events_per_domain: int = 60,
    stale_tail_days: int = 30,
) -> dict:
    # Обычный режим смотрит на окно последних daily_hours часов. У этого окна
    # есть структурный изъян: событие, не попавшее в консолидацию за сутки,
    # выпадает из него НАВСЕГДА. Вместе с порогом MIN_EVENTS_FOR_DAILY (домен
    # с 1-2 событиями в день скипается) это давало ловушку — на проде так
    # накопилось 585 необработанных L1 с мая, при исправно работающем таймере.
    #
    # backfill снимает окно (берём весь хвост) и режет работу на порции, чтобы
    # один прогон не выжег LLM-бюджет и не упёрся в таймаут: не более
    # max_domains доменов за раз, и не более max_events_per_domain событий на
    # домен. Остаток догоняется следующими прогонами — очередь тает ступенями.
    hours = 365 * 24 if backfill else (since_hours or settings.daily_hours)
    events = await get_unprocessed_events(hours, domain)
    if not events:
        return {"status": "no_events", "buffer_id": None}

    # Свёртка строится ПО ВЛАДЕЛЬЦУ, а не только по домену. Раньше группировка
    # шла лишь по домену, и владелец в L2/L3 не попадал вовсе — все знания,
    # произведённые конвейером, оседали с owner_user_id = NULL. Для
    # owner-скоупного поиска это означало, что их нет: на проде 2026-08-11 из
    # 269 активных записей L3 недостижимы были 159 (59 %), а домены
    # frontend_errors и media_analysis не находились целиком.
    groups: dict[tuple[str, str | None], list] = {}
    for e in events:
        groups.setdefault((e["domain"], e.get("owner_user_id")), []).append(e)
    if backfill:
        # Сначала группы с самым длинным хвостом — очередь тает быстрее.
        by_size = sorted(groups, key=lambda g: len(groups[g]), reverse=True)
        groups = {g: groups[g] for g in by_size[:max_domains]}
    results = []

    for (dom, owner) in groups:
        # Per-domain isolation: один сбойный домен (LLM timeout, баг в анализаторе,
        # DB-конфликт) НЕ должен обрывать весь dailylet цикла. Раньше: первый
        # raise в pre_daily_filter/analyze_daily_events/INSERT выкидывал ВСЕХ
        # последующих доменов даже если они здоровые. Теперь: failure пишется
        # в results и цикл идёт дальше. weekly/monthly уже работают так.
        try:
            dom_events = groups[(dom, owner)]
            if backfill and len(dom_events) > max_events_per_domain:
                # Разгребаем с самых старых — они дольше всех ждут и первыми
                # рискуют упереться в 90-дневный потолок хранения.
                dom_events = sorted(dom_events, key=lambda e: e["timestamp"])[:max_events_per_domain]

            # Шаг 1: Куратор — фильтрация шума
            stale_tail = False
            if backfill and len(dom_events) < settings.min_events_for_daily:
                # «Длинный хвост»: десятки доменов с 1-3 событиями, лежащими
                # месяцами. Порог MIN_EVENTS_FOR_DAILY ждёт накопления, но домен
                # неактивен — накопления не будет никогда, а через 90 дней
                # события удалит retention, и опыт потеряется. Если весь хвост
                # домена старше stale_tail_days, консолидируем что есть:
                # буфер из одного события лучше потерянного события.
                oldest = min(e["timestamp"] for e in dom_events)
                age_days = (datetime.now(timezone.utc) - oldest).days
                stale_tail = age_days >= stale_tail_days
            if stale_tail:
                curator_result = {
                    "skip": False,
                    "filtered_event_ids": [str(e["id"]) for e in dom_events],
                    "noise_event_ids": [],
                    "reason": f"stale tail ({len(dom_events)} events, older than {stale_tail_days}d)",
                }
            else:
                curator_result = await pre_daily_filter(dom_events, dom)
            if curator_result.get("skip"):
                # skip означает «ждём накопления» — события остаются в очереди.
                # Но для СТАРОГО хвоста ждать нечего: куратор уже вынес вердикт
                # («одинаковые e2e-маркеры без результата — шум»), а события
                # висят месяцами и каждый прогон backfill снова платит LLM за
                # их разбор. Помечаем как пройденные конвейер (в L2 они не
                # идут, в L1 лежат до обычного retention — данные не теряются).
                drained = 0
                if backfill:
                    oldest = min(e["timestamp"] for e in dom_events)
                    if (datetime.now(timezone.utc) - oldest).days >= stale_tail_days:
                        await mark_events_processed([e["id"] for e in dom_events])
                        drained = len(dom_events)
                results.append({
                    "domain": dom, "owner": owner, "status": "skipped",
                    "reason": curator_result.get("reason"),
                    **({"drained_as_noise": drained} if drained else {}),
                })
                continue

            filtered_ids = set(curator_result.get("filtered_event_ids", []))
            filtered_events = [e for e in dom_events if str(e["id"]) in filtered_ids]

            if not filtered_events:
                # Используем все события если куратор ничего не оставил
                filtered_events = dom_events

            # Шаг 2: Анализ
            analysis = await analyze_daily_events(filtered_events, dom)

            # Шаги 3+4 в одной транзакции: INSERT L2-буфера И mark_events_processed
            # должны коммититься атомарно. Иначе сбой между ними оставлял события
            # помеченными как обработанные при пустом L2 (или, наоборот, рождал
            # дубль L2 на следующем цикле — ON CONFLICT DO UPDATE склеивал бы
            # source_event_ids и портил confidence).
            buffer_id = _uuid.uuid4()
            today = date.today()
            now = datetime.now(timezone.utc)
            filtered_event_ids = [e["id"] for e in filtered_events]
            pool = await get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    # Конфликт разрешается в границах ВЛАДЕЛЬЦА (индекс
                    # idx_l2_date_domain_owner, миграция 0019). По старому
                    # ключу (date, domain) свёртки двух владельцев склеивались
                    # бы в одну строку с усреднённым confidence.
                    await conn.execute(
                        """
                        INSERT INTO l2_daily_buffers (id, date, domain, owner_user_id,
                                                      summary, source_event_ids, confidence, created_at)
                        VALUES ($1, $2, $3, $8::uuid, $4, $5, $6, $7)
                        ON CONFLICT (date, domain, owner_user_id) DO UPDATE
                        SET summary = EXCLUDED.summary,
                            source_event_ids = l2_daily_buffers.source_event_ids || EXCLUDED.source_event_ids,
                            confidence = (l2_daily_buffers.confidence + EXCLUDED.confidence) / 2,
                            created_at = EXCLUDED.created_at
                        """,
                        buffer_id, today, dom, json.dumps(analysis, ensure_ascii=False),
                        filtered_event_ids,
                        analysis.get("confidence", 0.5),
                        now, owner,
                    )
                    # Помечаем обработанными ВСЕ рассмотренные события, а не
                    # только попавшие в буфер. Куратор часть отбраковывает как
                    # шум (noise_event_ids) — раньше они оставались
                    # processed_to_l2=false и возвращались в каждый следующий
                    # прогон: LLM снова и снова платил за их разбор, а очередь
                    # не убывала (на проде backfill обработал 40 событий, а
                    # счётчик упал на 8). processed_to_l2 означает «прошло
                    # через конвейер», а не «попало в L2».
                    noise_ids = [
                        e["id"] for e in dom_events
                        if str(e["id"]) in set(curator_result.get("noise_event_ids", []))
                    ]
                    await mark_events_processed(filtered_event_ids + noise_ids, conn=conn)

            results.append({
                "domain": dom, "owner": owner,
                "status": "consolidated", "buffer_id": str(buffer_id),
            })
        except Exception as e:
            log.warning("daily consolidation failed domain=%s owner=%s err=%s: %s",
                        dom, owner, type(e).__name__, e)
            results.append({"domain": dom, "owner": owner, "status": "error",
                            "error": f"{type(e).__name__}: {e}"})

    return {"status": "ok", "results": results}


async def weekly_consolidate(domain: str) -> dict:
    """L2 → L3: проверка качества + синтез + L4-снапшот.
    Защищён advisory lock от параллельных запусков на тот же domain."""
    async with _advisory_lock(f"weekly:{domain}") as got:
        if not got:
            return {"status": "lock_held", "domain": domain}
        return await _weekly_consolidate_impl(domain)


def _max_per_owner(buffers: list[dict]) -> int:
    """Сколько буферов у самого «богатого» владельца.

    Повтор считается внутри одного владельца: буферы разных владельцев не
    складываются, их знание не смешивается (см. разбиение by_owner). Поэтому
    решать о расширении окна по сумме на домен нельзя — домен из двух буферов
    разных владельцев выглядел бы достаточным, хотя у каждого по одному.
    """
    counts: dict = {}
    for b in buffers:
        k = b.get("owner_user_id")
        counts[k] = counts.get(k, 0) + 1
    return max(counts.values(), default=0)


async def _fetch_l2_window(conn, domain: str, days: int) -> list[dict]:
    """L2-буферы домена за последние `days` дней, по возрастанию даты."""
    rows = await conn.fetch(
        """
        SELECT id, date, domain, owner_user_id::text AS owner_user_id,
               summary, source_event_ids, confidence
        FROM l2_daily_buffers
        WHERE domain = $1
          AND date >= CURRENT_DATE - $2::int
        ORDER BY date
        """,
        domain, days,
    )
    return [dict(r) for r in rows]


async def _weekly_consolidate_impl(domain: str) -> dict:
    """L2 → L3 по домену, отдельно для каждого владельца.

    Синтез идёт В ГРАНИЦАХ ВЛАДЕЛЬЦА: его буферы, его действующие знания, его
    инструменты. Иначе LLM смешала бы опыт разных тенантов в одну запись, а
    результат осел бы без владельца и не нашёлся бы поиском — ровно это и
    произошло с 59 % базы знаний (проверено на проде 2026-08-11).

    Сигнатура намеренно прежняя: вызывающие (worker, API, MCP) не меняются,
    разбиение по владельцам происходит внутри.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Загружаем L2 буферы за неделю — вместе с владельцем
        all_buffers = await _fetch_l2_window(conn, domain, settings.weekly_days)
        # Порог повторяемости (min_l2_repetitions_for_l3=2) куратор проверяет по
        # тем буферам, что мы ему передали, а окно — weekly_days=7. Домен,
        # роняющий один буфер в месяц, КАЖДУЮ неделю выглядит как «один буфер»:
        # паттерн не может повториться, и L3 у него не появится никогда. На
        # 06.09 так застряли ~30 доменов из 51 (l2=1 при l3_active=0), из-за
        # чего l3_coverage_pct = 27.5. У daily догоняющий режим есть (backfill,
        # stale_tail_days), у weekly не было.
        # Расширяем окно ТОЛЬКО когда материала не хватает на повтор: домены,
        # которые и так проходят, второго запроса не делают и работают как раньше.
        if _max_per_owner(all_buffers) < settings.min_l2_repetitions_for_l3:
            wide = await _fetch_l2_window(conn, domain, settings.weekly_backfill_days)
            if len(wide) > len(all_buffers):
                log.info("weekly window widened domain=%s buffers %d->%d (%dd->%dd)",
                         domain, len(all_buffers), len(wide),
                         settings.weekly_days, settings.weekly_backfill_days)
                all_buffers = wide

    if not all_buffers:
        return {"status": "no_buffers"}

    by_owner: dict[str | None, list] = {}
    for b in all_buffers:
        by_owner.setdefault(b.get("owner_user_id"), []).append(b)

    per_owner: list[dict] = []
    for owner, l2_buffers in by_owner.items():
        try:
            res = await _weekly_for_owner(domain, owner, l2_buffers)
            per_owner.append({"owner": owner, **res})
        except Exception as e:
            log.warning("weekly failed domain=%s owner=%s err=%s: %s",
                        domain, owner, type(e).__name__, e)
            per_owner.append({"owner": owner, "status": "error",
                              "error": f"{type(e).__name__}: {e}"})

    # Снапшот и переиндексация — по домену целиком, они не owner-специфичны.
    snapshot_id = await _maybe_snapshot(domain)
    index_result = await index_domain_vectors(domain)

    ok = [r for r in per_owner if r.get("status") == "consolidated"]
    # Сбои куратора собираем отдельно: они не мешают статусу, но по ним видно,
    # что домен остался без L3 из-за недоступной LLM, а не по существу.
    curator_errors = [
        {"owner": r.get("owner"), "error": r["curator_error"]}
        for r in per_owner if r.get("curator_error")
    ]
    # «no_buffers», когда буферы были и мы их сознательно не понесли в LLM, —
    # это ложь в отчёте: ровно такой невнятный сигнал стоил сегодня разбора.
    insufficient = [r for r in per_owner if r.get("status") == "insufficient_repetition"]
    return {
        "status": "consolidated" if ok else ("insufficient_repetition" if insufficient else "no_buffers"),
        "curator_errors": curator_errors,
        "owners": per_owner,
        "new_items": sum(r.get("new_items", 0) for r in ok),
        "deprecated": sum(r.get("deprecated", 0) for r in ok),
        "tools_added": sum(r.get("tools_added", 0) for r in ok),
        "quality": ok[0].get("quality") if ok else None,
        "snapshot_id": str(snapshot_id) if snapshot_id else None,
        "vectors_indexed": index_result["total"],
    }


async def _weekly_for_owner(domain: str, owner: str | None, l2_buffers: list) -> dict:
    """Синтез L2 → L3 для одного владельца в одном домене."""
    # Порог повторяемости держим КОДОМ, а не просьбой в промпте. 06.09 прогон по
    # 35 застрявшим доменам поднял l3_coverage_pct 27.5 → 94.1, но куратор
    # проигнорировал правило prompts.py:282 («паттерн в < min_repetitions буферах
    # → рано в L3») и наплодил «знания» из ОДНОГО буфера: домен tests получил три
    # записи вида «необходимо фиксировать инструменты». Просьба в промпте — не
    # гарантия. Гарантия — не звать модель вовсе: заодно не платим за вызов.
    if len(l2_buffers) < settings.min_l2_repetitions_for_l3:
        log.info("weekly: недостаточно повторов domain=%s owner=%s buffers=%d < %d",
                 domain, owner, len(l2_buffers), settings.min_l2_repetitions_for_l3)
        return {"status": "insufficient_repetition", "buffers": len(l2_buffers)}
    window = sorted(l2_buffers, key=lambda buf: str(buf["id"]))
    payload = json.dumps([domain, owner, window], sort_keys=True, default=str)
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()
    applied = {"status": "consolidated", "already_applied": True, "new_items": 0, "deprecated": 0, "tools_added": 0}
    pool = await get_pool()
    async with pool.acquire() as conn:
        if await conn.fetchval("SELECT 1 FROM weekly_applied_windows WHERE fingerprint=$1", fingerprint):
            return applied
        # Действующие знания владельца
        l3_rows = await conn.fetch(
            """
            SELECT id, domain, knowledge_type, content, version, derived_from_l2_ids
            FROM l3_master_knowledge
            WHERE domain = $1 AND effective_to IS NULL
              AND owner_user_id IS NOT DISTINCT FROM $2::uuid
            """,
            domain, owner,
        )
        current_l3 = [dict(r) for r in l3_rows]

        # Инструменты владельца
        tool_rows = await conn.fetch(
            """
            SELECT id, domain, tool_name, tool_type, description, config_schema, usage_patterns
            FROM l3_tools_registry
            WHERE domain = $1 AND effective_to IS NULL AND NOT owner_managed
              AND owner_user_id IS NOT DISTINCT FROM $2::uuid
            """,
            domain, owner,
        )
        current_tools = [dict(r) for r in tool_rows]

    # Шаг 1: Куратор качества
    quality = await pre_weekly_check(domain, current_l3, l2_buffers)

    # Шаг 2: LLM-синтез
    synthesis = await analyze_weekly(domain, current_l3, current_tools, l2_buffers)

    # Шаг 3: Применяем изменения
    now = datetime.now(timezone.utc)
    rejected_low_confidence = 0
    existing = {k["id"]: k for k in current_l3}
    retire_ids = {_to_uuid(k) for k in synthesis.get("deprecated_l3_ids", [])}
    if not retire_ids <= existing.keys():
        raise ValueError("Unknown L3 retirement target")
    blocked_retirements = set()
    replaced = set()
    source_ids = [b["id"] for b in l2_buffers]
    async with pool.acquire() as conn, conn.transaction():
        # A validated no-change proposal is also a completed window. A missing
        # model response raises in analyze_weekly before this transaction.
        claimed = await conn.fetchval(
            """INSERT INTO weekly_applied_windows(fingerprint) VALUES ($1)
               ON CONFLICT DO NOTHING RETURNING fingerprint""",
            fingerprint,
        )
        if not claimed:
            return applied
        # Новые/обновлённые знания
        for item in synthesis.get("new_or_updated", []):
            new_id = _uuid.uuid4()
            content = item.get("content", {})
            knowledge_type = item.get("type", "rule")
            merge_id = item.get("merge_with_l3_id")
            if merge_id:
                merge_id = _to_uuid(merge_id)
                if merge_id not in existing:
                    raise ValueError("Unknown L3 merge target")

            # Порог уверенности применяется В КОДЕ, а не только в тексте промпта.
            # settings.min_confidence_for_l3 существует с самого начала, но
            # попадал лишь в инструкцию куратору (curator.py:49) — то есть был
            # пожеланием к модели, а не правилом системы. Модель его нарушала
            # молча, и слабые выводы оседали в долговременной памяти наравне с
            # проверенными.
            confidence = _confidence_of(content)
            if confidence < settings.min_confidence_for_l3:
                rejected_low_confidence += 1
                if merge_id in retire_ids:
                    blocked_retirements.add(merge_id)
                log.info(
                    "L3 отклонено по уверенности: домен=%s тип=%s confidence=%.2f < %.2f",
                    domain, knowledge_type, confidence, settings.min_confidence_for_l3,
                )
                continue

            if merge_id and merge_id not in retire_ids:
                # Обновляем существующее
                updated = await conn.execute(
                    """
                    UPDATE l3_master_knowledge
                    SET content = $1, version = version + 1,
                        derived_from_l2_ids = ARRAY(SELECT DISTINCT source_id FROM
                            unnest(derived_from_l2_ids || $3::uuid[]) AS source_id)
                    WHERE id = $2 AND version = $4 AND effective_to IS NULL
                    """,
                    json.dumps(content, ensure_ascii=False),
                    merge_id, source_ids, existing[merge_id]["version"],
                )
                if updated != "UPDATE 1":
                    raise ValueError("L3 merge target changed during synthesis")
            else:
                # Если модель одновременно исправляет и снимает один ID,
                # сохраняем исправление отдельно, а исходник остаётся в истории.
                version = 1
                sources = source_ids
                if merge_id:
                    if merge_id in replaced:
                        raise ValueError("Multiple replacements for the same L3 merge target")
                    replaced.add(merge_id)
                    version = existing[merge_id]["version"] + 1
                    sources = list(dict.fromkeys([*(existing[merge_id]["derived_from_l2_ids"] or []), *source_ids]))
                await conn.execute(
                    """
                    INSERT INTO l3_master_knowledge
                        (id, domain, knowledge_type, content, version, derived_from_l2_ids,
                         effective_from, created_at, owner_user_id)
                    VALUES ($1, $2, $3, $4, $9, $5, $6, $7, $8::uuid)
                    """,
                    new_id, domain, knowledge_type,
                    json.dumps(content, ensure_ascii=False),
                    sources, now, now, owner, version,
                )

        # Депрекация устаревшего
        retire_ids -= blocked_retirements - replaced
        for dep_id in retire_ids:
            retired = await conn.execute(
                """UPDATE l3_master_knowledge SET effective_to = $1
                   WHERE id = $2 AND version = $3 AND effective_to IS NULL""",
                now, dep_id, existing[dep_id]["version"],
            )
            if retired != "UPDATE 1":
                raise ValueError("L3 retirement target changed during synthesis")

        # Инструменты
        VALID_TOOL_TYPES = {"api", "script", "prompt", "library", "service"}
        tools_written = 0
        for tool in synthesis.get("tools", []):
            tool_id = _uuid.uuid4()
            raw_type = tool.get("tool_type", "service")
            safe_type = raw_type if raw_type in VALID_TOOL_TYPES else "service"
            written = await conn.fetchval(
                """
                -- Конфликт разрешается по (домен, имя, владелец) среди
                -- ДЕЙСТВУЮЩИХ записей — индекс idx_l3_tools_unique_active,
                -- миграция 0021. Раньше здесь стояло `ON CONFLICT DO NOTHING`
                -- на первичном ключе со свежим uuid: конфликт не наступал
                -- никогда, и каждая недельная свёртка добавляла ещё по копии
                -- каждого инструмента (на проде накопилось 2604 записи при 145
                -- уникальных). Теперь повторная встреча инструмента обновляет
                -- описание и поднимает версию, а не плодит близнеца.
                INSERT INTO l3_tools_registry
                    (id, domain, tool_name, tool_type, description, config_schema,
                     usage_patterns, version, effective_from, created_at, owner_user_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7, 1, $8, $9, $10::uuid)
                ON CONFLICT (domain, tool_name, owner_user_id) WHERE effective_to IS NULL
                DO UPDATE SET description = EXCLUDED.description,
                              usage_patterns = EXCLUDED.usage_patterns,
                              version = l3_tools_registry.version + 1
                WHERE NOT l3_tools_registry.owner_managed
                RETURNING id
                """,
                tool_id, domain,
                tool.get("tool_name", "unknown"),
                safe_type,
                tool.get("usage_pattern", ""),
                "{}",
                json.dumps({"pattern": tool.get("usage_pattern", "")}, ensure_ascii=False),
                now, now, owner,
            )
            tools_written += int(written is not None)

    # Снапшот и переиндексация делаются один раз на домен в вызывающей функции —
    # они не owner-специфичны, и повторять их на каждого владельца значило бы
    # переиндексировать домен столько раз, сколько в нём тенантов.
    return {
        "status": "consolidated",
        # new_items — сколько РЕАЛЬНО записано, а не сколько предложила модель:
        # отклонённые по уверенности сюда не входят, иначе цифра в отчёте
        # расходилась бы с содержимым базы.
        "new_items": len(synthesis.get("new_or_updated", [])) - rejected_low_confidence,
        "rejected_low_confidence": rejected_low_confidence,
        "deprecated": len(retire_ids),
        "tools_added": tools_written,
        "quality": quality,
        # Наверх, а не только внутрь quality: сбой куратора должен быть виден
        # без раскопок, иначе «LLM не ответил» читается как «нечего продвигать».
        "curator_error": (quality or {}).get("curator_error"),
    }


async def _maybe_snapshot(domain: str) -> _uuid.UUID | None:
    """Создаёт L4-снапшот если достаточно изменений или интервал превышен."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Последний снапшот ЭТОГО домена.
        #
        # Раньше условия `WHERE domain` тут не было вовсе: выбирался последний
        # снапшот вообще, по всей системе. Из-за этого свежий снапшот одного
        # домена подавлял создание снапшотов ВСЕХ остальных на весь интервал —
        # то есть резервные копии молча не делались там, где были нужнее всего.
        #
        # У таблицы l4_snapshots нет колонки domain (см. миграцию 0001), зато
        # домен присутствует в ключе объекта: `l4/{domain}/{id}.json`, а с
        # multi-tenant префиксом — `l4/{owner}/{domain}/{id}.json`. Отбираем по
        # нему: это не требует миграции и работает для обоих форматов.
        last = await conn.fetchrow(
            """
            SELECT snapshot_time, l3_content_hash
            FROM l4_snapshots
            WHERE snapshot_type = 'full'
              AND s3_path LIKE '%/' || $1 || '/%'
            ORDER BY snapshot_time DESC
            LIMIT 1
            """,
            domain,
        )

        # Текущие L3 данные
        knowledge_rows = await conn.fetch(
            "SELECT * FROM l3_master_knowledge WHERE domain = $1 AND effective_to IS NULL ORDER BY id", domain
        )
        tool_rows = await conn.fetch(
            "SELECT * FROM l3_tools_registry WHERE domain = $1 AND effective_to IS NULL ORDER BY id", domain
        )

    knowledge = [dict(row) for row in knowledge_rows]
    tools = [dict(row) for row in tool_rows]
    knowledge_data = json.dumps(knowledge, ensure_ascii=False, default=str)
    tools_data = json.dumps(tools, ensure_ascii=False, default=str)
    content_hash = hashlib.sha256((knowledge_data + tools_data).encode("utf-8")).hexdigest()

    # Проверяем изменения
    if last:
        last_time = last["snapshot_time"]
        weeks_elapsed = (datetime.now(timezone.utc) - last_time).days / 7
        # Old rows have no separate change fingerprint. Write a new snapshot
        # without altering the integrity metadata of the previous backup.
        hash_changed = last["l3_content_hash"] != content_hash

        if weeks_elapsed < settings.l4_full_snapshot_interval_weeks and not hash_changed:
            # Раньше — тихий None: /health показывал «last_l4_snapshot 13 дней
            # назад», operator не понимал, баг это или by-design. Теперь явно
            # логируем причину, чтобы не было ложной паники в инцидент-чате.
            log.info(
                "l4_snapshot_skipped domain=%s weeks_elapsed=%.2f "
                "interval_weeks=%d hash_changed=%s",
                domain, weeks_elapsed,
                settings.l4_full_snapshot_interval_weeks, hash_changed,
            )
            return None

    # Создаём полный снапшот
    snapshot_id = _uuid.uuid4()
    now = datetime.now(timezone.utc)
    s3_path = snapshot_key(domain, str(snapshot_id))
    s3 = get_s3()
    snapshot_blob = json.dumps({
        "format_version": 2,
        "knowledge": knowledge,
        "tools": tools,
        "hash": content_hash,
        "created_at": now.isoformat(),
    }, ensure_ascii=False, default=str).encode("utf-8")
    snapshot_hash = hashlib.sha256(snapshot_blob).hexdigest()

    s3.put_object(
        bucket_name=settings.s3_bucket,
        object_name=s3_path,
        data=io.BytesIO(snapshot_blob),
        length=len(snapshot_blob),
    )

    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO l4_snapshots
                (id, snapshot_time, snapshot_type, l3_knowledge_snapshot, l3_tools_snapshot,
                 total_knowledge_records, total_tools, changed_knowledge_records, changed_tools,
                 snapshot_hash, l3_content_hash, s3_path, is_verified, comment)
            VALUES ($1, $2, 'full', $3, $4, $5, $6, $7, $8, $9, $10, $11, false, 'weekly snapshot')
            """,
            snapshot_id, now,
            knowledge_data, tools_data,
            len(knowledge), len(tools),
            len(knowledge), len(tools),
            snapshot_hash, content_hash, s3_path,
        )

    return snapshot_id


def _pick_duplicate_losers(l3_knowledge: list[dict], pairs: list) -> list[_uuid.UUID]:
    """Кого снять из каждой пары дублей, найденной аудитором.

    Модель только указывает на пару; кто остаётся — решают данные: большая
    confidence, при равенстве — старшая запись (она уже прошла больше
    прогонов). Пара засчитывается, только если ОБА id — действующие знания
    этого домена из переданного списка: инструменты, чужие домены и
    выдуманные id (модель их умеет) молча пропускаются. Запись, уже снятая
    одной парой, не участвует в следующей — иначе цепочка a~b, b~c сняла бы всё.
    """
    by_id: dict[_uuid.UUID, dict] = {}
    for k in l3_knowledge:
        try:
            by_id[_to_uuid(k["id"])] = k
        except (KeyError, ValueError, TypeError):
            continue

    def _conf(k: dict) -> float:
        content = k.get("content") or {}
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                content = {}
        try:
            return float(content.get("confidence") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _since(k: dict):
        return k.get("effective_from") or datetime.min.replace(tzinfo=timezone.utc)

    losers: list[_uuid.UUID] = []
    gone: set[_uuid.UUID] = set()
    for pair in pairs:
        ids = pair.get("ids") if isinstance(pair, dict) else pair
        if not isinstance(ids, (list, tuple)) or len(ids) != 2:
            continue
        try:
            a, b = _to_uuid(ids[0]), _to_uuid(ids[1])
        except (ValueError, TypeError):
            continue
        if a == b or a not in by_id or b not in by_id or a in gone or b in gone:
            continue
        ka, kb = by_id[a], by_id[b]
        # Остаётся: выше confidence; при равенстве — старшая (раньше effective_from).
        keep_a = (_conf(ka), -_since(ka).timestamp()) >= (_conf(kb), -_since(kb).timestamp())
        loser = b if keep_a else a
        losers.append(loser)
        gone.add(loser)
    return losers


async def run_monthly_audit(domain: str) -> dict:
    """Ежемесячная ревизия L3."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Берём только ДЕЙСТВУЮЩИЕ записи и с лимитом. Раньше здесь стояло
        # `SELECT *` по всему домену без ограничений, и весь результат уходил в
        # промпт: вместе с депрекированной историей и дублями инструментов
        # (на проде их было 2604 при 145 уникальных) это раздувало запрос к
        # модели на порядок и оплачивалось каждый месяц.
        knowledge_rows = await conn.fetch(
            "SELECT * FROM l3_master_knowledge "
            "WHERE domain = $1 AND effective_to IS NULL "
            "ORDER BY effective_from DESC LIMIT $2",
            domain, AUDIT_MAX_ITEMS,
        )
        tool_rows = await conn.fetch(
            "SELECT * FROM l3_tools_registry "
            "WHERE domain = $1 AND effective_to IS NULL AND NOT owner_managed "
            "ORDER BY created_at DESC LIMIT $2",
            domain, AUDIT_MAX_ITEMS,
        )

    l3_knowledge = [dict(r) for r in knowledge_rows]
    l3_tools = [dict(r) for r in tool_rows]

    result = await monthly_audit(domain, l3_knowledge, l3_tools)

    # Дубли: аудитор их находил всегда (duplicate_pairs в схеме с v0.1), но
    # код применял только stale/dead — пары уходили в отчёт и там умирали.
    # 04.11.2026 cognitive_core после повторного синтеза: 8 пар на 67 записей,
    # health 0.62. Снимаем проигравшего в паре по данным, не по мнению модели.
    losers = _pick_duplicate_losers(l3_knowledge, result.get("duplicate_pairs") or [])
    result["duplicates_retired"] = [str(x) for x in losers]

    # Применяем рекомендации
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        for stale_id in result.get("stale_knowledge_ids", []):
            await conn.execute(
                "UPDATE l3_master_knowledge SET effective_to = $1 WHERE id = $2",
                now, _to_uuid(stale_id),
            )
        for dup_id in losers:
            await conn.execute(
                "UPDATE l3_master_knowledge SET effective_to = $1 "
                "WHERE id = $2 AND domain = $3 AND effective_to IS NULL",
                now, dup_id, domain,
            )
        candidates = {t["id"] for t in l3_tools}
        retired_tools = []
        for dead_id in result.get("dead_tool_ids", []):
            tool_id = _to_uuid(dead_id)
            if tool_id in candidates:
                retired = await conn.fetchval(
                    "UPDATE l3_tools_registry SET effective_to=$1 WHERE id=$2 AND domain=$3 "
                    "AND effective_to IS NULL AND NOT owner_managed RETURNING id",
                    now, tool_id, domain,
                )
                if retired:
                    retired_tools.append(str(retired))
        result["dead_tool_ids"] = retired_tools

    # Переиндексация векторов после очистки
    from app.services.operative import _remove_indexed_vectors
    stale_strs = [str(s) for s in result.get("stale_knowledge_ids", [])]
    dead_strs = [str(d) for d in result.get("dead_tool_ids", [])]
    await _remove_indexed_vectors(stale_strs + dead_strs + result["duplicates_retired"])
    index_result = await index_domain_vectors(domain)
    result["vectors_indexed"] = index_result["total"]

    return result
