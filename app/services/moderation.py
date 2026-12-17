"""Сервис модерации: собрать -> оценить -> решить -> применить.

Сервис не зависит от Telegram. Он получает уже собранное сообщение,
прогоняет его через ядро анализа, выбирает действие по режиму чата и
матрице наказаний, пишет событие в БД и возвращает план действий.
Применяет план исполнитель (``ActionExecutor``), поэтому конвейер
тестируется на фейках.

Режимы чата (``chats.mode``):

- ``off`` — бот ничего не делает;
- ``review`` — спорные сообщения уходят админам, бот сам не удаляет и не
  наказывает; исключение — ``force_action: block`` из чёрного списка;
- ``auto`` — ``review`` удаляется и уходит админам без страйка, ``block``
  удаляется и наказывается по матрице.

``review_no_punish`` (самоповреждение) никогда не удаляется и не
наказывается: админы получают уведомление, а в чат уходит текст помощи.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from html import escape

from app.analysis.base import AnalysisInput, Finding, Verdict, VerdictAction, aggregate
from app.analysis.manager import AnalysisContext, AnalysisManager
from app.analysis.normalize import normalize_text
from app.db.event_provenance import positive_bot_id, record_event
from app.db.incident_text_store import IncidentTextFacet, store_incident_text
from app.db.repositories import Chat, EventRepository, Repositories
from app.keyboards import admin as review_keys
from app.services.actions import (
    ActionExecutor,
    ActionKind,
    ModerationAction,
    action_label,
    apply_actions,
)
from app.services.cooldown import Cooldown
from app.services.dedup import DedupCache
from app.services.review import ReviewQueue
from app.services.stopwords import StopwordService
from app.services.strikes import (
    DEFAULT_WARN_TTL,
    Punishment,
    StrikeDecision,
    StrikePolicy,
    format_duration,
    render_template,
)
from app.texts import labels, ru
from app.utils.duration import normalize_punishment_duration

logger = logging.getLogger(__name__)

# Наказания, которые попадают в реестр ``punishments`` (основа для unmute/unban,
# unmuteall/unbanall и журнала). Варн живёт в ``warnings``.


@dataclass(frozen=True, slots=True)
class ModerationRequest:
    """Сообщение, уже собранное из update Telegram-слоем."""

    chat_id: int
    message_id: int | None = None
    user_id: int | None = None
    text: str = ""
    normalized: str = ""
    urls: tuple[str, ...] = ()
    forwarded: dict | None = None
    entities: tuple[dict, ...] = ()
    forward_from: str | None = None
    author_name: str | None = None
    username: str | None = None
    is_first_message: bool = False
    is_edit: bool = False
    #: Доверенный ``Bot.id`` (его кладёт хендлер из aiogram ``Bot``, не из
    #: payload). Пишется в PostgreSQL как provenance события.
    bot_id: int | None = None
    #: Автор — реальный админ/владелец этого чата по данным Telegram.
    #: Такие сообщения не модерируются вообще (фильтры, варны, события,
    #: действия), но лента их по-прежнему захватывает.
    sender_is_admin: bool = False


@dataclass(frozen=True, slots=True)
class ModerationOutcome:
    """Результат обработки: вердикт, план действий и запись в БД."""

    verdict: Verdict | None = None
    actions: tuple[ModerationAction, ...] = ()
    punishment: Punishment = Punishment.NONE
    event_id: int | None = None
    review_event_id: int | None = None
    skipped: str | None = None

    @property
    def triggered(self) -> bool:
        return self.verdict is not None and self.verdict.triggered


@dataclass(frozen=True, slots=True)
class ReviewResolution:
    """Решение админа по событию ручной проверки."""

    event_id: int
    action: str
    actions: tuple[ModerationAction, ...] = ()
    # False — данных не хватило (нет автора/сообщения), санкция не применена.
    applied: bool = True


class ModerationService:
    """Оркестратор модерации одного сообщения."""

    def __init__(
        self,
        manager: AnalysisManager,
        repos: Repositories,
        *,
        executor: ActionExecutor | None = None,
        dedup: DedupCache | None = None,
        review: ReviewQueue | None = None,
        notify_cooldown: Cooldown | None = None,
        warn_ttl: int = DEFAULT_WARN_TTL,
        clock: Callable[[], float] = time.time,
        incident_texts: IncidentTextFacet | None = None,
    ) -> None:
        self.manager = manager
        self.repos = repos
        self.executor = executor
        self.dedup = dedup if dedup is not None else DedupCache()
        self.review = review if review is not None else ReviewQueue(clock=clock)
        self.notify_cooldown = notify_cooldown
        self.warn_ttl = warn_ttl
        self.clock = clock
        #: Явный узкий порт ``incident_texts`` (SQLite или PostgreSQL).
        #: ``None`` — старый путь через ``app.services.queue`` (совместимость).
        self.incident_texts = incident_texts
        # Стоп-слова чата читаются из chat_filters и подмешиваются к находкам ядра.
        self.stopwords = StopwordService(repos.filters)

    async def handle(
        self,
        request: ModerationRequest,
        *,
        chat: Chat | None = None,
    ) -> ModerationOutcome:
        """Обработать одно сообщение и вернуть план действий."""
        if chat is None:
            chat = await self.repos.chats.get_or_create(request.chat_id)

        if not chat.enabled:
            return ModerationOutcome(skipped="chat_disabled")
        if chat.mode == "off":
            return ModerationOutcome(skipped="mode_off")
        if request.sender_is_admin:
            # Владелец/админ чата — не участник для модерации: ни фильтров,
            # ни варнов, ни событий, ни действий. Проверка стоит до анализа и
            # до белого списка, чтобы не тратить ни запросов, ни записей.
            return ModerationOutcome(skipped="chat_admin")
        if request.is_edit and chat.edit_policy == "ignore":
            return ModerationOutcome(skipped="edit_ignored")
        # Белый список и иммунитет снимают автобаны, но не отменяют
        # force_action: block из чёрного списка — это решается после анализа.
        skip_reason: str | None = None
        if request.user_id is not None:
            if await self.repos.whitelist.is_whitelisted(chat.chat_id, request.user_id):
                skip_reason = "whitelisted"
            # Иммунитет (/un): пока не истёк, автоматическая модерация не трогает автора.
            elif await self.repos.immunities.is_active(
                chat.chat_id, request.user_id, now=int(self.clock())
            ):
                skip_reason = "immune"

        normalized = request.normalized or normalize_text(request.text)
        duplicate = self._is_duplicate(chat, request, normalized)

        verdict = await self.manager.analyze(
            AnalysisContext(
                text=request.text,
                urls=request.urls,
                forwarded=request.forwarded,
                entities=request.entities,
                forward_from=request.forward_from,
                author_name=request.author_name,
                author_username=request.username,
                normalized=normalized,
                # Чат нужен LLM-эскалации: кеш, бюджет и метрики по чату.
                chat_id=chat.chat_id,
            )
        )
        # Ядро не смогло отработать (таймаут): решение неизвестно.
        degraded = verdict.degraded
        chat_findings = await self._chat_findings(chat.chat_id, request.text, normalized)
        # Пороги задаются чатом, а ядро анализа считает по умолчанию.
        verdict = aggregate(
            (*verdict.findings, *chat_findings),
            review_threshold=chat.review_threshold,
            block_threshold=chat.block_threshold,
        )
        if degraded:
            verdict = replace(verdict, action=VerdictAction.REVIEW, degraded=True)
        verdict = self._apply_first_message_policy(chat, request, verdict)

        if skip_reason is not None and not verdict.forced:
            return ModerationOutcome(verdict=verdict, skipped=skip_reason)

        policy = StrikePolicy.from_chat(chat, warn_ttl=self.warn_ttl)
        active_warnings = 0
        if request.user_id is not None:
            active_warnings = await self.repos.warnings.count_active(
                chat.chat_id,
                request.user_id,
                now=int(self.clock()),
            )
        decision = policy.decide(verdict, active_warnings)

        actions: list[ModerationAction] = []
        if degraded:
            # Не удаляем и не наказываем: анализ не дал ответа. Но и молча
            # не пропускаем — отдаём админам на ручную проверку.
            return await self._review_outcome(
                chat,
                request,
                verdict,
                actions,
                self._review_text(request, verdict, template=ru.REVIEW_DEGRADED_NOTIFY),
            )

        if request.is_edit and chat.edit_policy == "delete" and request.message_id is not None:
            self._add_delete(actions, request)

        if verdict.no_punish:
            return await self._handle_help(chat, request, verdict, actions)

        if verdict.action is VerdictAction.ALLOW:
            await self._apply(actions)
            # Чистый повтор не наказываем и не удаляем, но помечаем: админ
            # видит в журнале, что решение по нему уже принималось.
            return ModerationOutcome(
                verdict=verdict,
                actions=tuple(actions),
                skipped="duplicate" if duplicate else None,
            )

        # В ручном режиме бот не наказывает сам, кроме force_action.
        if chat.mode == "review" and not verdict.forced:
            return await self._review_outcome(
                chat, request, verdict, actions, self._review_text(request, verdict)
            )

        if duplicate:
            # Повтор того же текста: страйк уже был за первое сообщение,
            # но само сообщение всё равно удаляем — иначе спам остаётся.
            if request.message_id is not None:
                self._add_delete(actions, request)
            event_id = await self._safe_record(chat, request, verdict, actions)
            await self._apply(actions, auto_event_id=event_id)
            return ModerationOutcome(
                verdict=verdict,
                actions=tuple(actions),
                event_id=event_id,
                skipped="duplicate",
            )

        if request.message_id is not None:
            self._add_delete(actions, request)

        warning_recorded = False
        if decision.punishment is not Punishment.NONE and request.user_id is not None:
            actions.append(self._strike_action(request, decision))
            warning_recorded = await self._add_warning(chat, request, verdict, decision)

        notify_text = self._review_text(request, verdict, template=ru.AUTO_MODERATION_NOTIFY)
        notify = self._notify(request, chat, notify_text)
        if notify is not None:
            actions.append(notify)

        event_id = await self._safe_record(chat, request, verdict, actions)
        # Уведомление остаётся в плане события, но отправляется после результата санкции.
        applied = await self._apply(
            actions[:-1] if notify is not None else actions, auto_event_id=event_id
        )
        sanction_recorded = (
            warning_recorded if decision.punishment is Punishment.WARN
            else any(action.kind.value == decision.punishment.value for action in applied)
        )
        if notify is not None:
            if sanction_recorded:
                notify = replace(notify, text=self._strike_text(request, verdict, decision, policy))
            elif decision.punishment is not Punishment.NONE:
                notify = replace(notify, text=f"{notify_text}\n{ru.AUTO_SANCTION_UNCONFIRMED}")
            actions[-1] = notify
            await self._apply([notify])
        if request.user_id is not None and sanction_recorded:
            await self._record_punishment(
                chat.chat_id,
                request.user_id,
                decision.punishment.value,
                duration=decision.duration,
                source="auto",
                reason=decision.reason,
                event_id=event_id,
            )
        return ModerationOutcome(
            verdict=verdict,
            actions=tuple(actions),
            punishment=decision.punishment,
            event_id=event_id,
        )

    async def preview(self, text: str, *, chat: Chat) -> Verdict:
        """Вердикт по тексту без действий, записи в БД и страйков.

        Нужен для команды ``/check``: админ видит, как сработают правила
        с порогами именно этого чата, но сообщение никуда не уходит.
        """
        verdict = await self.manager.analyze(AnalysisContext(text=text, chat_id=chat.chat_id))
        chat_findings = await self._chat_findings(chat.chat_id, text, normalize_text(text))
        result = aggregate(
            (*verdict.findings, *chat_findings),
            review_threshold=chat.review_threshold,
            block_threshold=chat.block_threshold,
        )
        if verdict.degraded:
            # Parity с боевым путём: если ядро не успело, /check не должен
            # отвечать «чисто» — иначе проверка расходится с реальным решением.
            return replace(result, action=VerdictAction.REVIEW, degraded=True)
        return result

    async def _chat_findings(
        self,
        chat_id: int,
        text: str,
        normalized: str,
    ) -> tuple[Finding, ...]:
        """Находки правил самого чата (стоп-слова); пусто, если у чата их нет."""
        detector = await self.stopwords.detector_for(chat_id)
        if detector is None:
            return ()
        return tuple(detector.detect(AnalysisInput(text=text, normalized=normalized)))

    async def resolve_review(
        self,
        event_id: int,
        action: str,
        *,
        moderator_id: int | None = None,
    ) -> ReviewResolution | None:
        """Применить решение админа по событию ручной проверки.

        ``None`` — событие не найдено, уже обработано или устарело.
        Повторный клик по кнопке безопасен: ``events.action`` атомарно
        получает метку ``manual:*``. Если запись выпала из очереди после
        перезапуска, данные берутся из таблицы ``events``.
        """
        if action not in review_keys.REVIEW_ACTIONS:
            raise ValueError(f"неизвестное действие проверки: {action}")

        event = await self.repos.events.get(event_id)
        if event is None or event.action.startswith("manual:"):
            return None
        if not await self.repos.events.mark_action(event_id, action):
            return None

        item = self.review.pop(event_id)
        chat = await self.repos.chats.get_or_create(
            item.chat_id if item is not None else event.chat_id
        )
        message_id = item.message_id if item is not None else event.message_id
        user_id = item.user_id if item is not None else event.user_id

        actions: list[ModerationAction] = []
        applied = True

        # Сравнивать нужно через ==: действие приходит из callback_data и
        # строки там не интернированы, поэтому `is` давал False всегда.
        if action == review_keys.WHITELIST:
            if user_id is None:
                applied = False
            else:
                await self.repos.whitelist.add(
                    chat.chat_id,
                    user_id,
                    added_by=moderator_id,
                    reason="review",
                )
        elif action != review_keys.KEEP:
            if user_id is None:
                applied = False
            if message_id is not None:
                actions.append(
                    ModerationAction(
                        kind=ActionKind.DELETE,
                        chat_id=chat.chat_id,
                        message_id=message_id,
                        user_id=user_id,
                    )
                )
            if action == review_keys.WARN and user_id is not None:
                await self.repos.warnings.add(
                    chat.chat_id,
                    user_id,
                    moderator_id=moderator_id,
                    rule_id=event.rule_id,
                    reason="review",
                    ttl_seconds=self.warn_ttl,
                    now=int(self.clock()),
                )
                await self._record_punishment(
                    chat.chat_id,
                    user_id,
                    "warn",
                    duration=0,
                    source="manual",
                    reason="review",
                    event_id=event_id,
                    moderator_id=moderator_id,
                )
            elif (
                action in {review_keys.MUTE, review_keys.KICK, review_keys.BAN}
                and user_id is not None
            ):
                duration = self._manual_duration(chat, action)
                actions.append(
                    ModerationAction(
                        kind=ActionKind(action),
                        chat_id=chat.chat_id,
                        user_id=user_id,
                        message_id=message_id,
                        duration=duration,
                    )
                )
        executed = await self._apply(actions)
        for sanction in executed:
            if sanction.kind.value == action and sanction.user_id is not None and action in {
                review_keys.MUTE, review_keys.KICK, review_keys.BAN
            }:
                await self._record_punishment(
                    chat.chat_id,
                    sanction.user_id,
                    action,
                    duration=sanction.duration,
                    source="manual",
                    reason="review",
                    event_id=event_id,
                    moderator_id=moderator_id,
                )
        return ReviewResolution(
            event_id=event_id,
            action=action,
            actions=tuple(actions),
            applied=applied,
        )

    async def _record_punishment(
        self,
        chat_id: int,
        user_id: int,
        kind: str,
        *,
        duration: int,
        source: str,
        reason: str,
        event_id: int | None,
        moderator_id: int | None = None,
    ) -> None:
        """Записать санкцию в реестр ``punishments``.

        Без этой записи ``unmuteall``/``unbanall`` не видят наказания бота.
        Сбой записи не должен срывать модерацию: санкция всё равно применяется.
        """
        punishments = getattr(self.repos, "punishments", None)
        if punishments is None:
            return
        now = int(self.clock())
        # У варна TTL ограничивает /unwarn, но не делает его срочной санкцией для рейтинга.
        if kind == "warn":
            until = now + self.warn_ttl
        else:
            until = now + duration if duration > 0 and kind != "kick" else None
        try:
            await punishments.add(
                chat_id,
                user_id,
                kind,
                source=source,
                until=until,
                moderator_id=moderator_id,
                reason=reason or "",
                event_id=event_id,
                now=now,
            )
        except Exception:
            logger.exception("не удалось записать наказание %s в чате %s", kind, chat_id)

    @staticmethod
    def _manual_duration(chat: Chat, action: str) -> int:
        """Срок ручной санкции: мут и бан берут настройки чата."""
        if action == review_keys.MUTE:
            return normalize_punishment_duration(chat.mute_duration)
        if action == review_keys.BAN:
            return normalize_punishment_duration(chat.ban_duration)
        return 0

    # --- ветки ---------------------------------------------------------

    async def _handle_help(
        self,
        chat: Chat,
        request: ModerationRequest,
        verdict: Verdict,
        actions: list[ModerationAction],
    ) -> ModerationOutcome:
        """``review_no_punish``: уведомить админов и показать помощь."""
        # Самоповреждение не удаляем даже при edit_policy=delete.
        actions[:] = [action for action in actions if action.kind is not ActionKind.DELETE]
        notify = render_template(
            ru.SELF_HARM_NOTIFY,
            chat_id=chat.chat_id,
            author=escape(self._username(request)),
            message_id=request.message_id if request.message_id is not None else "—",
        )
        actions.append(
            ModerationAction(
                kind=ActionKind.NOTIFY_ADMINS,
                chat_id=chat.chat_id,
                user_id=request.user_id,
                message_id=request.message_id,
                text=notify,
                log_channel_id=chat.log_channel_id,
            )
        )
        actions.append(
            ModerationAction(
                kind=ActionKind.SEND_HELP,
                chat_id=chat.chat_id,
                user_id=request.user_id,
                message_id=request.message_id,
                text=ru.SELF_HARM_HELP,
            )
        )
        if verdict.forced and request.message_id is not None:
            # force_action: block (чёрный список) сильнее правила о помощи:
            # саму ссылку всё равно удаляем, но автора не наказываем.
            self._add_delete(actions, request)
        event_id = await self._safe_record(chat, request, verdict, actions)
        await self._apply(actions, auto_event_id=event_id)
        return ModerationOutcome(
            verdict=verdict,
            actions=tuple(actions),
            event_id=event_id,
        )

    def _apply_first_message_policy(
        self,
        chat: Chat,
        request: ModerationRequest,
        verdict: Verdict,
    ) -> Verdict:
        """Политика первого сообщения применяется только к чистым сообщениям."""
        if not request.is_first_message or verdict.action is not VerdictAction.ALLOW:
            return verdict
        if chat.first_message_action == "review":
            return replace(verdict, action=VerdictAction.REVIEW)
        if chat.first_message_action == "block":
            return replace(verdict, action=VerdictAction.BLOCK)
        return verdict

    # --- вспомогательные ветки -----------------------------------------

    def _is_duplicate(self, chat: Chat, request: ModerationRequest, normalized: str) -> bool:
        """Повтор ли это уже обработанного сообщения.

        Для новых сообщений ключ — (чат, автор, текст). Для правок —
        (чат, сообщение): иначе одна правка с нарушением давала серию
        страйков при каждом ``reanalyze`` и доводила автора до автобана.
        """
        if request.is_edit:
            if request.message_id is None:
                return False
            return self.dedup.is_duplicate(chat.chat_id, None, f"#edit:{request.message_id}")
        return self.dedup.is_duplicate(chat.chat_id, request.user_id, normalized)

    async def _add_warning(
        self,
        chat: Chat,
        request: ModerationRequest,
        verdict: Verdict,
        decision: StrikeDecision,
    ) -> bool:
        """Записать предупреждение; сбой БД не должен срывать наказание."""
        if request.user_id is None:
            return False
        try:
            await self.repos.warnings.add(
                chat.chat_id,
                request.user_id,
                rule_id=self._top_rule(verdict),
                reason=decision.reason,
                ttl_seconds=self.warn_ttl,
                now=int(self.clock()),
            )
            if decision.reset_warnings:
                # Мут/кик на лимите «закрывают» счёт: дальше с нуля.
                await self.repos.warnings.revoke_all_active(
                    chat.chat_id,
                    request.user_id,
                    now=int(self.clock()),
                )
            return True
        except Exception:
            logger.exception(
                "не удалось записать предупреждение в чате %s (автор %s)",
                chat.chat_id,
                request.user_id,
            )
            return False

    async def _review_outcome(
        self,
        chat: Chat,
        request: ModerationRequest,
        verdict: Verdict,
        actions: list[ModerationAction],
        text: str,
    ) -> ModerationOutcome:
        """Отдать сообщение админам: событие, очередь и кнопки решения."""
        notify = self._notify(request, chat, text)
        if notify is not None:
            actions.append(notify)
        event_id = await self._safe_record(chat, request, verdict, actions)
        if event_id is not None:
            self.review.add(
                event_id,
                chat_id=chat.chat_id,
                message_id=request.message_id,
                user_id=request.user_id,
                score=verdict.score,
            )
            if notify is not None:
                # Кнопки ссылаются на event_id, поэтому уведомление
                # дополняется уже после записи события. notify добавлен
                # последним — после возможного DELETE по edit_policy.
                actions[-1] = replace(notify, keyboard=review_keys.review_keyboard(event_id))
        await self._apply(actions, auto_event_id=event_id)
        return ModerationOutcome(
            verdict=verdict,
            actions=tuple(actions),
            event_id=event_id,
            review_event_id=event_id,
        )

    # --- действия ------------------------------------------------------

    @staticmethod
    def _delete(request: ModerationRequest) -> ModerationAction:
        assert request.message_id is not None
        return ModerationAction(
            kind=ActionKind.DELETE,
            chat_id=request.chat_id,
            message_id=request.message_id,
            user_id=request.user_id,
        )

    def _notify(
        self,
        request: ModerationRequest,
        chat: Chat,
        text: str,
    ) -> ModerationAction | None:
        """Уведомление админам; None, если сработал cooldown."""
        if self.notify_cooldown is not None and not self.notify_cooldown.allow(
            self._notify_key(request)
        ):
            return None
        return ModerationAction(
            kind=ActionKind.NOTIFY_ADMINS,
            chat_id=chat.chat_id,
            user_id=request.user_id,
            message_id=request.message_id,
            text=text,
            log_channel_id=chat.log_channel_id,
        )

    @staticmethod
    def _notify_key(request: ModerationRequest) -> tuple[object, ...]:
        """Ключ троттлинга уведомлений.

        Посты от имени канала и анонимные админы приходят без ``user_id``:
        ключ только по автору склеивал их всех в один и глушил уведомления
        о разных сообщениях. Поэтому для них ключ — конкретное сообщение.
        """
        if request.user_id is None:
            return (request.chat_id, "message", request.message_id)
        return (request.chat_id, request.user_id)

    @staticmethod
    def _strike_action(request: ModerationRequest, decision: StrikeDecision) -> ModerationAction:
        return ModerationAction(
            kind=ActionKind(decision.punishment.value),
            chat_id=request.chat_id,
            user_id=request.user_id,
            message_id=request.message_id,
            duration=decision.duration,
        )

    @staticmethod
    def _add_delete(
        actions: list[ModerationAction],
        request: ModerationRequest,
    ) -> None:
        """Добавить удаление, не дублируя его (edit_policy + block)."""
        if any(action.kind is ActionKind.DELETE for action in actions):
            return
        actions.append(ModerationService._delete(request))

    # --- тексты --------------------------------------------------------

    @staticmethod
    def _username(request: ModerationRequest) -> str:
        if request.username:
            return f"@{request.username}"
        return f"ID {request.user_id}" if request.user_id is not None else "«Автор неизвестен»"

    @staticmethod
    def _top_rule(verdict: Verdict) -> str | None:
        top = verdict.top_finding
        return top.rule_id if top else None

    @staticmethod
    def _rules(verdict: Verdict) -> str:
        reasons = dict.fromkeys(
            labels.reason_label(finding.rule_id, finding.title, finding.category.value)
            for finding in verdict.findings
        )
        return ", ".join(reasons) or "не указана"

    def _review_text(
        self, request: ModerationRequest, verdict: Verdict, *, template: str = ru.REVIEW_NOTIFY
    ) -> str:
        return render_template(
            template,
            chat_id=request.chat_id,
            message_id=request.message_id if request.message_id is not None else "—",
            author=escape(self._username(request)),
            score=verdict.score,
            rules=escape(labels.clip(self._rules(verdict), 1000)),
        )

    def _strike_text(
        self,
        request: ModerationRequest,
        verdict: Verdict,
        decision: StrikeDecision,
        policy: StrikePolicy,
    ) -> str:
        top = verdict.top_finding
        reason = (
            escape(labels.reason_label(top.rule_id, top.title, top.category.value))
            if top
            else "не указана"
        )
        templates = {
            Punishment.WARN: ru.WARN_TEXT,
            Punishment.MUTE: ru.MUTE_TEXT,
            Punishment.KICK: ru.KICK_TEXT,
            Punishment.BAN: ru.BAN_TEXT,
        }
        template = templates.get(decision.punishment, ru.WARN_TEXT)
        return render_template(
            template,
            username=escape(self._username(request)),
            reason=reason,
            count=decision.warnings_after,
            limit=policy.max_warnings,
            duration=format_duration(decision.duration),
        )

    # --- запись --------------------------------------------------------

    async def _safe_record(
        self,
        chat: Chat,
        request: ModerationRequest,
        verdict: Verdict,
        actions: list[ModerationAction],
    ) -> int | None:
        """Записать событие модерации; сбой БД не должен срывать наказание.

        Раньше исключение из ``events.add`` вылетало из ``handle`` до
        ``_apply``: сообщение не удалялось, нарушитель не наказывался,
        а апдейт терялся целиком.
        """
        try:
            return await self._record(chat, request, verdict, actions)
        except Exception:
            logger.exception(
                "не удалось записать событие модерации: чат %s, сообщение %s",
                chat.chat_id,
                request.message_id,
            )
            return None

    async def _record(
        self,
        chat: Chat,
        request: ModerationRequest,
        verdict: Verdict,
        actions: list[ModerationAction],
    ) -> int:
        event_id = await self._record_event(chat, request, verdict, actions)
        await self._store_incident_text(event_id, chat.chat_id, request.text, verdict)
        return event_id

    async def _store_incident_text(
        self,
        event_id: int,
        chat_id: int,
        text: str,
        verdict: Verdict,
    ) -> None:
        """Сохранить текст флагового инцидента, не срывая модерацию.

        При явном порте ``incident_texts`` работаем только через него: так
        PG-сборка не ищет SQLite-соединение в ``repos``. Без порта остаётся
        прежний путь через ``app.services.queue`` — для сервисов, которые
        по-старому конструируются на SQLite.

        Условия хранения (``should_store_text``) и срок хранения задаёт порт:
        чистые сообщения, ``review_no_punish`` и просроченные тексты не
        попадают в БД. Сбой записи логируется без текста сообщения — санкция
        и удаление всё равно применяются.
        """
        timestamp = int(self.clock())
        if self.incident_texts is not None:
            await store_incident_text(
                self.incident_texts, event_id, chat_id, text, verdict, now=timestamp
            )
            return
        # Совместимость со старыми SQLite-конструкциями без порта.
        from app.services.queue import record_incident_text

        await record_incident_text(self.repos, event_id, chat_id, text, verdict, now=timestamp)

    async def _record_event(
        self,
        chat: Chat,
        request: ModerationRequest,
        verdict: Verdict,
        actions: list[ModerationAction],
    ) -> int:
        return await record_event(
            self.repos.events,
            chat.chat_id,
            bot_id=positive_bot_id(request.bot_id),
            message_id=request.message_id,
            user_id=request.user_id,
            verdict=verdict.action.value,
            score=verdict.score,
            findings=[
                {
                    "rule_id": finding.rule_id,
                    "title": finding.title,
                    "category": finding.category.value,
                    "severity": finding.severity.value,
                    "score": finding.score,
                }
                for finding in verdict.findings
            ],
            action=action_label(tuple(actions)),
            rule_id=self._top_rule(verdict),
            now=int(self.clock()),
        )

    async def _apply(
        self, actions: list[ModerationAction], *, auto_event_id: int | None = None
    ) -> tuple[ModerationAction, ...]:
        applied = await apply_actions(
            self.executor, actions, require_delete_confirmation=auto_event_id is not None
        )
        events = self.repos.events
        if (
            auto_event_id is not None
            and isinstance(events, EventRepository)
            and any(action.kind is ActionKind.DELETE for action in applied)
        ):
            try:
                await events.confirm_auto_delete(auto_event_id, now=int(self.clock()))
            except Exception:
                logger.exception(
                    "не удалось сохранить подтверждение удаления события %s", auto_event_id
                )
        return applied
