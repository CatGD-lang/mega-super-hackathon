-- Один durable permit на действие, привязанный к аренде, начавшей выполнение.
-- При истечении аренды или неопределённом результате permit переживает очистку lease_id.
ALTER TABLE sync_outbox ADD COLUMN execution_lease_id UUID,
    ADD CONSTRAINT sync_outbox_execution_hold_state CHECK (
        execution_lease_id IS NULL OR status = 'dead' OR
        (status = 'running' AND lease_id IS NOT DISTINCT FROM execution_lease_id)
    );

CREATE INDEX idx_sync_outbox_execution_chat ON sync_outbox (chat_id)
    WHERE execution_lease_id IS NOT NULL;

-- При выдаче permit хранилище создаёт новую версию строки chats.
-- В READ COMMITTED AFTER-триггер ожидающего переноса получает свежий снимок;
-- в REPEATABLE READ/SERIALIZABLE перенос со старым снимком не сможет изменить строку.
CREATE FUNCTION guard_sync_execution_chat() RETURNS trigger
LANGUAGE plpgsql VOLATILE
AS $$
DECLARE
    held boolean;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.org_id IS NOT DISTINCT FROM OLD.org_id AND NEW.chat_id = OLD.chat_id THEN
            RETURN NULL;
        END IF;
    END IF;

    IF TG_OP = 'TRUNCATE' THEN
        -- TRUNCATE не проверяет версии строк; старый снимок мог бы пропустить permit.
        IF current_setting('transaction_isolation') NOT IN ('read committed', 'read uncommitted') THEN
            RAISE EXCEPTION 'cannot truncate chats with a fixed snapshot' USING ERRCODE = '55000';
        END IF;
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I.sync_outbox WHERE execution_lease_id IS NOT NULL)',
                       TG_TABLE_SCHEMA) INTO held;
    ELSE
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I.sync_outbox '
                       'WHERE chat_id = $1 AND execution_lease_id IS NOT NULL)',
                       TG_TABLE_SCHEMA) INTO held USING OLD.chat_id;
    END IF;

    IF held THEN
        RAISE EXCEPTION 'chat has a sync execution hold' USING ERRCODE = '55000';
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER sync_execution_chat_guard
    AFTER UPDATE OR DELETE ON chats FOR EACH ROW EXECUTE FUNCTION guard_sync_execution_chat();
CREATE TRIGGER sync_execution_chat_truncate_guard
    BEFORE TRUNCATE ON chats FOR EACH STATEMENT EXECUTE FUNCTION guard_sync_execution_chat();
