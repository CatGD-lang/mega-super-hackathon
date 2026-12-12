-- 004_stats_daily_org_scope: организации в stats_daily больше не смешиваются.
--
-- Дефект старой сетки: роллап группировал events по (chat_id, verdict) и брал
-- MAX(e.org_id), а PK был (chat_id, day, verdict). Если у чата за день были
-- события нескольких организаций (или событие переехало в другую организацию),
-- один MAX(org_id) приписывал все числа одной организации, а ON CONFLICT
-- (chat_id, day, verdict) затирал строку соседней организации. Удаление
-- (prune) тоже не различало организации и могло снести чужую строку.
--
-- Новая сетка: (chat_id, org_id, day, verdict). org_id остаётся nullable:
-- NULL — это «организация не назначена», отдельное значение, а не «любая».
-- UNIQUE NULLS NOT DISTINCT (PG15+, целевая версия — PG16) не даёт двум
-- NULL-строкам задублироваться при повторном upsert.
--
-- Cutover на живой базе
-- ---------------------
-- 1. До запуска мигратора остановите старые rollup writers (cron/worker/
--    скрипты со старым rollup_day). Старый SQL делает ON CONFLICT
--    (chat_id, day, verdict): после смены ключа такой upsert упадёт, а до неё
--    успеет записать смешанную строку, которую эта миграция уже не увидит.
-- 2. Первый исполняемый оператор миграции — LOCK TABLE ... ACCESS EXCLUSIVE.
--    Он берётся до снимка/очистки и держится до COMMIT транзакции runner'а,
--    поэтому между CREATE TABLE AS, DELETE и сменой constraint не может
--    пройти ни одна запись старого агрегата: читатели и писатели ждут лок.
-- 3. Оценка блокировки: ACCESS EXCLUSIVE ждёт завершения текущих транзакций
--    stats_daily, затем DDL перестраивает уникальный индекс. Объём —
--    O(строк stats_daily) (чаты × дни × вердикты), а не O(events). Смотрите
--    pg_stat_activity (длительность текущих транзакций) и pg_locks по
--    relation stats_daily. Если задан lock_timeout и лок не взят, runner
--    откатывает весь batch: полуприменённого состояния не остаётся.
--
-- Старые агрегаты. Их org_id получен через MAX(org_id), поэтому доверять
-- привязке нельзя. Миграция не переносит такие строки в новую сетку: она
-- сохраняет их как есть в stats_daily_legacy_004 (если строки были) и очищает
-- stats_daily. Дашборд после этого читает fallback COUNT(*) по events.
--
-- Ограниченная пересборка (bounded rebuild). Окно берётся из операционного
-- окна дашборда в UTC (например, MAX_DASHBOARD_DAYS = 90 или stats_keep_days),
-- а не из скана events за min/max. Каждый rollup_day — отдельная транзакция,
-- поэтому пересборку можно прервать и продолжить:
--
--   from datetime import date, timedelta
--   from app.db.pg.rollups import rollup_day
--
--   day = date(2026, 1, 1)      # начало окна дашборда (UTC)
--   last = date(2026, 3, 31)    # конец окна дашборда (UTC)
--   while day <= last:
--       await rollup_day(conn, day=day)
--       day += timedelta(days=1)
--
-- Важно: analytics читает stats_daily, если в окне есть хотя бы одна строка,
-- и только при полном отсутствии строк уходит в fallback по events. Поэтому
-- частично пересобранное окно даёт неполные суммы, а не полный fallback.
-- analytics меняется отдельно; fallback нельзя обещать как страховку при
-- частичной пересборке. Пересоберите всё окно дашборда до включения чтения из
-- stats_daily, иначе держите экраны отключёнными.
--
-- Откат
-- -----
-- Штатного «удалить версию из ledger и накатить заново» нет: plan() и
-- apply_registry() проверяют checksum и историю, а правка этого файла меняет
-- checksum и даёт HistoryError. Откат оформляется новой forward-миграцией 005
-- (или восстановлением из backup); ledger вручную не редактируется.
--
-- Снимок stats_daily_legacy_004 не переносите обратно в рабочую таблицу: его
-- строки могли быть смешаны. Если возвращаете старый код, сначала TRUNCATE
-- stats_daily, и только потом ADD PRIMARY KEY (chat_id, day, verdict): при
-- живых строках двух организаций добавление PK упадёт. Рабочую таблицу
-- оставьте пустой — старый код пересоберёт её из events. Снимка может не быть
-- (свежая база без старых строк) — это нормально.
--
-- Прежний портальный read mode (чтение stats_daily) включайте только после
-- безопасной проверки: снимок сверяется с пересборкой из events по
-- (chat_id, org_id, day, verdict) и cnt. Совпало полностью — можно; иначе
-- оставьте портал/дашборд отключённым или на fallback, смешанные строки не
-- восстанавливайте.
--
-- Свежий baseline по-прежнему создаёт старый PK: db/pg/schema.sql не меняется,
-- мигратор приводит и новую, и старую базу к этой версии.

LOCK TABLE stats_daily IN ACCESS EXCLUSIVE MODE;

DO $$
DECLARE
    pk_name text;
BEGIN
    -- Строки, посчитанные под старым ключом, не переносим: их org_id мог быть
    -- взят MAX() из нескольких организаций. Снимок нужен только для сверки.
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'stats_daily'::regclass
          AND conname = 'stats_daily_chat_org_day_verdict_key'
    ) AND EXISTS (SELECT 1 FROM stats_daily) THEN
        CREATE TABLE IF NOT EXISTS stats_daily_legacy_004 AS
            SELECT * FROM stats_daily;
        DELETE FROM stats_daily;
    END IF;

    -- Старый PK больше не выражает уникальность: организации различаются.
    SELECT conname INTO pk_name
    FROM pg_constraint
    WHERE conrelid = 'stats_daily'::regclass
      AND contype = 'p';
    IF pk_name IS NOT NULL THEN
        EXECUTE format('ALTER TABLE stats_daily DROP CONSTRAINT %I', pk_name);
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'stats_daily'::regclass
          AND conname = 'stats_daily_chat_org_day_verdict_key'
    ) THEN
        ALTER TABLE stats_daily
            ADD CONSTRAINT stats_daily_chat_org_day_verdict_key
            UNIQUE NULLS NOT DISTINCT (chat_id, org_id, day, verdict);
    END IF;
END;
$$;