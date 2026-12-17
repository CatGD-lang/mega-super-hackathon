"""VK policy over the shared analyzer, with scoped persistence and gated intents."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from app.analysis.base import AnalysisInput, Verdict, VerdictAction, aggregate
from app.analysis.manager import AnalysisContext, create_manager
from app.analysis.normalize import normalize_text
from app.analysis.rules import load_ruleset
from app.analysis.stopwords import DETECTOR_NAME
from app.db.contract.models import Chat
from app.db.vk_storage.ingress import InboxClaim
from app.db.vk_storage.moderation import ModerationRecords, active_mute, active_warning_count
from app.db.vk_storage.scoped import ChatRef, MessageRef, ScopedStore, ScopeError, UserRef
from app.services.dedup import DedupCache
from app.services.stopwords import StopwordService
from app.services.strikes import DEFAULT_WARN_TTL, Punishment, StrikeDecision, StrikePolicy
from app.vk.domain.delivery import REPLY_TTL
from app.vk.transport.events import CHAT_BASE, Event, IncomingMessage

from .effects import EffectResult, EffectStatus, SanctionExecutor, SanctionIntent, active_mode
from .local_modes import LocalModes
from .membership import Directory, Guard, is_human, matches_event
from .strike_effects import ESCALATIONS, apply_limit

_DELIVERY_CACHE_LIMIT = 4096
_Exemption = Literal["whitelisted", "immune"]


def _valid_cmid(cmid: object) -> bool:
    return type(cmid) is int and 0 < cmid < 2**63


class Analyzer(Protocol):
    async def analyze(self, context: AnalysisContext) -> Verdict: ...


@dataclass(frozen=True, slots=True)
class ModerationPlan:
    verdict: Verdict
    review: bool = False
    help_notice: bool = False
    delete: bool = False
    strike: StrikeDecision = StrikeDecision()
    skipped: str | None = None


@dataclass(frozen=True, slots=True)
class ModerationOutcome:
    plan: ModerationPlan | None = None
    event_id: int | None = None
    review_event_id: int | None = None
    warning_recorded: bool = False
    delete: EffectResult | None = None
    escalation: EffectStatus | None = None
    skipped: str | None = None

    @property
    def verdict(self) -> Verdict | None:
        return self.plan.verdict if self.plan else None


def plan_moderation(
    settings: Chat, verdict: Verdict, *, active_warnings: int = 0, duplicate: bool = False,
    first_observed: bool = False, exemption: _Exemption | None = None,
    target_verified: bool = True, warn_ttl: int = DEFAULT_WARN_TTL,
) -> ModerationPlan:
    """Pure decision only: a planned effect does not mean it was applied."""
    if not settings.enabled or settings.mode not in {"review", "auto"}:
        return ModerationPlan(verdict, skipped="mode_off")
    if exemption is not None and not verdict.forced:
        return ModerationPlan(verdict, skipped=exemption)
    if verdict.no_punish or verdict.degraded:
        # No force/duplicate/edit branch can inherit a mutating action for this case.
        return ModerationPlan(
            replace(verdict, action=VerdictAction.REVIEW), review=True,
            help_notice=verdict.no_punish and not verdict.degraded,
        )
    if first_observed and verdict.action is VerdictAction.ALLOW:
        if settings.first_message_action in {"review", "block"}:
            verdict = replace(verdict, action=VerdictAction(settings.first_message_action))
    if verdict.action is VerdictAction.ALLOW:
        return ModerationPlan(verdict, skipped="duplicate" if duplicate else None)
    if exemption == "immune":
        return ModerationPlan(replace(verdict, action=VerdictAction.REVIEW), review=True)
    if not target_verified or settings.mode == "review" and not verdict.forced:
        return ModerationPlan(replace(verdict, action=VerdictAction.REVIEW), review=True)
    if duplicate:
        return ModerationPlan(verdict, delete=True, skipped="duplicate")
    strike = StrikePolicy.from_chat(settings, warn_ttl=warn_ttl).decide(verdict, active_warnings)
    return ModerationPlan(verdict, review=verdict.action is VerdictAction.REVIEW,
                          delete=True, strike=strike)


class _ScopedFilters:
    def __init__(self, store: ScopedStore, chat: ChatRef) -> None:
        self.store = store
        self.chat = chat

    async def get(self, chat_id: int, detector: str):
        if chat_id != self.chat.chat_id or detector != DETECTOR_NAME:
            raise ScopeError("Unexpected VK filter scope")
        return next((f for f in await self.store.list_filters(self.chat)
                     if f.detector == detector), None)


class Moderator:
    """Call for ordinary delivered messages, only after recognition/routing of commands.

    The runner supplies the fenced inbox claim and a scoped record writer.
    The TTL cache is advisory and never replaces durable fencing.
    """

    def __init__(
        self, store: ScopedStore, manager: Analyzer | None = None, *,
        directory: Directory | None = None, executor: SanctionExecutor | None = None,
        dedup: DedupCache | None = None, warn_ttl: int = DEFAULT_WARN_TTL,
        clock: Callable[[], float] = time.time,
        records: ModerationRecords | None = None,
        local_modes: LocalModes | None = None,
    ) -> None:
        if type(warn_ttl) is not int or warn_ttl <= 0:
            raise ValueError("Invalid VK warning TTL")
        self._store = store
        self._manager = manager if manager is not None else create_manager(load_ruleset())
        self._directory = directory
        self._executor = executor
        self._dedup = dedup if dedup is not None else DedupCache()
        self._clock = clock
        self._warn_ttl = warn_ttl
        self._records = records
        self._local_modes = local_modes
        self._recent: OrderedDict[tuple[int, str], None] = OrderedDict()
        self._inflight: set[tuple[int, str]] = set()

    async def _analyze(self, chat: ChatRef, settings: Chat, context: AnalysisContext) -> Verdict:
        result = await self._manager.analyze(context)
        stopwords = await StopwordService(_ScopedFilters(self._store, chat)).detector_for(
            chat.chat_id,
        )
        findings = tuple(stopwords.detect(AnalysisInput(
            text=context.text, normalized=context.normalized,
        ))) if stopwords else ()
        verdict = aggregate(
            (*result.findings, *findings), review_threshold=settings.review_threshold,
            block_threshold=settings.block_threshold,
        )
        return replace(verdict, degraded=result.degraded)

    async def preview(self, text: str, *, chat: ChatRef) -> Verdict:
        settings = await self._store.get_chat(chat)
        if settings is None:
            raise ScopeError("Unknown VK chat")
        verdict = await self._analyze(chat, settings, AnalysisContext(
            text=text, normalized=normalize_text(text), chat_id=chat.chat_id,
        ))
        return replace(verdict, action=VerdictAction.REVIEW) if verdict.degraded else verdict

    async def handle(
        self, event: Event, chat: ChatRef, *, delivery_key: str, first_observed: bool = False,
        claim: InboxClaim | None = None,
    ) -> ModerationOutcome:
        if not isinstance(event, IncomingMessage):
            return ModerationOutcome(skipped="unsupported_event")
        if (
            not matches_event(event, chat, self._store.bot_id) or chat.peer_kind != "conversation"
            or chat.native_peer_id <= CHAT_BASE or event.native_author_id == -event.bot_id
            or type(event.native_author_id) is not int or event.native_author_id == 0
            or event.native_author_id >= CHAT_BASE or event.native_author_id < -(2**63)
        ):
            return ModerationOutcome(skipped="scope")
        if (
            not isinstance(delivery_key, str) or not 1 <= len(delivery_key) <= 256
            or not delivery_key.isprintable()
            or self._records is not None and (
                claim is None or claim.event is not event or claim.delivery_key != delivery_key
            )
        ):
            raise ValueError("Invalid VK delivery key")
        try:
            settings = await self._store.get_chat(chat)
        except ScopeError:
            return ModerationOutcome(skipped="scope")
        if settings is None or not settings.enabled:
            return ModerationOutcome(skipped="chat_disabled")
        if self._records is not None:
            assert claim is not None
            first_observed = await self._records.first_observed(claim, chat)
        mute = False
        if (self._records is not None and settings.org_id is not None and self._executor is not None
                and is_human(event.native_author_id)):
            executor, org = self._executor, settings.org_id
            explicit = executor.supports_mute(chat, org)
            if explicit or (executor.panel_punishments and type(event.occurred_at) is int
                            and event.occurred_at > 0):
                mute = await self._records.has_emulated_mute(
                    chat, org, event.native_author_id, eligible=None if explicit else
                    lambda conn, now: executor.supports_panel_punishment(conn, now, chat, org, "mute"),
                    occurred_at=None if explicit else event.occurred_at,
                )
        ro = None
        if self._local_modes is not None and claim is not None and settings.org_id is not None:
            ro = await self._local_modes.read_only_activation(claim, chat, settings.org_id)
        if settings.mode not in {"review", "auto"} and not mute and ro is None:
            return ModerationOutcome(skipped="mode_off")
        key = (chat.chat_id, delivery_key)
        if key in self._recent or key in self._inflight:
            return ModerationOutcome(skipped="delivery_replay")
        self._inflight.add(key)
        try:
            outcome = await self._handle_message(
                event, chat, settings, delivery_key, first_observed, claim, mute=mute, ro=ro,
            )
        finally:
            self._inflight.remove(key)
        self._recent[key] = None
        if len(self._recent) > _DELIVERY_CACHE_LIMIT:
            self._recent.popitem(last=False)
        return outcome

    async def _handle_message(
        self, event: IncomingMessage, chat: ChatRef, settings: Chat, delivery_key: str,
        first_observed: bool, claim: InboxClaim | None, *, mute: bool, ro: int | None,
    ) -> ModerationOutcome:
        user = UserRef("vk", event.native_author_id)
        human = is_human(user.user_id)
        member = None
        if self._directory and human:
            if mute and self._executor is not None and not self._executor.supports_mute(chat, settings.org_id):
                member = await self._directory.panel_member(chat, user)
            else:
                member = await self._directory.member(chat, user)
        if member is not None and member.admin is True:
            return ModerationOutcome(skipped="chat_admin")
        now = int(self._clock())
        exemption: _Exemption | None = None
        if await self._store.is_whitelisted(chat, user):
            exemption = "whitelisted"
        # A force listing may override the whitelist, not a current target protection.
        if human and await self._store.immunity_until(chat, user, now=now) is not None:
            exemption = "immune"
        verified = (
            human and member is not None and member.admin is False and _valid_cmid(event.cmid)
        )
        warnings = await self._store.count_warnings(chat, user, now=now) if verified else 0
        normalized = normalize_text(event.text)
        urls = tuple(dict.fromkeys(item.url for item in event.media_refs if item.kind == "link"
                                   and item.url))
        # Only numeric attribution is available; never synthesize a TG username/title
        # from a forwarded VK author or mix quoted text into the sender's own text.
        forwarded = {"vk_author_ids": [q.native_author_id for q in event.forwards]}
        verdict = await self._analyze(chat, settings, AnalysisContext(
            text=event.text, normalized=normalized, urls=urls, chat_id=chat.chat_id,
            forwarded=forwarded if event.forwards else None,
        ))
        fingerprint = " ".join((normalized, *urls)).strip()
        duplicate = bool(fingerprint) and self._dedup.is_duplicate(
            chat.chat_id, user.user_id, f"vk:{chat.bot_id}:{settings.org_id}:{fingerprint}",
        )
        plan = plan_moderation(
            settings, verdict, active_warnings=warnings, duplicate=duplicate,
            first_observed=first_observed is True and verified, exemption=exemption,
            target_verified=verified and bool(settings.org_id), warn_ttl=self._warn_ttl,
        )
        mute = (mute and verified and exemption is None and not verdict.no_punish
                and not verdict.degraded and not plan.review)
        if (mute or plan.delete or not verified or exemption is not None or verdict.no_punish
                or verdict.degraded or plan.review):
            ro = None
        if mute or ro is not None:
            plan = replace(plan, delete=True)
        if not plan.review and not plan.delete:
            return ModerationOutcome(plan, skipped=plan.skipped)
        if await self._store.get_chat(chat) != settings:
            return ModerationOutcome(skipped="settings_changed")
        return await self._record(
            event, chat, settings, user, plan, delivery_key, now, claim, first_observed,
            mute=mute, ro=ro,
        )

    async def _record(
        self, event: IncomingMessage, chat: ChatRef, settings: Chat, user: UserRef,
        plan: ModerationPlan, delivery_key: str, now: int, claim: InboxClaim | None,
        first_observed: bool, *, mute: bool, ro: int | None,
    ) -> ModerationOutcome:
        verdict = plan.verdict
        cmid = event.cmid
        message = MessageRef(chat, cmid) if cmid is not None and _valid_cmid(cmid) else None
        rule = verdict.top_finding
        findings = [{"rule_id": f.rule_id, "title": f.title, "category": f.category.value,
                     "severity": f.severity.value, "score": f.score,
                     "action_hint": f.action_hint.value, "sensitive": f.sensitive}
                    for f in verdict.findings]
        action = "review_no_punish" if verdict.no_punish else "review" if plan.review else "none"
        warning_recorded = plan.strike.punishment is not Punishment.NONE
        deletion = EffectResult(EffectStatus.UNSUPPORTED) if plan.delete else None
        escalation = EffectStatus.UNSUPPORTED if plan.strike.punishment in ESCALATIONS else None
        if self._records is not None and claim is not None:
            intent = None
            # A review owns the disposition of its original; do not race a reviewer
            # with a second journal entry that can delete the same message.
            if (plan.delete and not plan.review and message is not None
                    and settings.org_id and self._executor is not None
                    and (mute or self._executor.supports_action(
                        chat, deletes=True, automatic=True, org_id=settings.org_id,
                    ))):
                intent = "mute_delete" if mute else "ro_delete" if ro is not None else "auto_delete"

            queued = None
            mute_authorized = bool(
                warning_recorded and self._executor is not None
                and self._executor.supports_mute(chat, settings.org_id)
                and self._directory is not None
                and await self._directory.guard_target(chat, user) is Guard.ALLOWED
            )

            def escalate(conn, stamp, _, warning_id):
                nonlocal escalation
                count = active_warning_count(conn, stamp, chat, settings.org_id, user.user_id)
                decision = StrikePolicy.from_chat(settings, warn_ttl=self._warn_ttl).decide(
                    verdict, count - 1,
                )
                escalation = apply_limit(
                    conn, stamp, chat, settings.org_id, decision=decision, warning_id=warning_id,
                    target=user, actor=None, mode=settings.mode, source_id=delivery_key,
                    deadline=claim.received_at + REPLY_TTL, executor=self._executor,
                    mute_authorized=mute_authorized,
                )

            def write_intent(conn, stamp, event_id):
                nonlocal queued
                if intent is not None and stamp < claim.received_at + REPLY_TTL:
                    if mute and not active_mute(conn, stamp, chat, settings.org_id, user.user_id):
                        return
                    deadline = claim.received_at + REPLY_TTL
                    if ro is not None:
                        mode = active_mode(conn, stamp, chat, settings.org_id, "ro")
                        deadline = min(deadline, event.occurred_at + REPLY_TTL)
                        if stamp >= deadline or mode is None or mode["id"] != ro:
                            return
                    linked = SanctionIntent(
                        delivery_key, chat, settings.org_id, user, message=message,
                        automatic_mode=settings.mode if ro is None else None,
                        audit=(event_id, intent), mode_event_id=ro,
                    )
                    linked.persist(conn, stamp, deadline=deadline)
                    policy = intent.removesuffix("_delete")
                    conn.execute(
                        "UPDATE events SET action = ? "
                        "WHERE platform = 'vk' AND bot_id = ? AND chat_id = ? "
                        "AND org_id = ? AND id = ?",
                        (f"{policy}:delete_pending", chat.bot_id, chat.chat_id, settings.org_id,
                         event_id),
                    )
                    queued = linked

            event_id = await self._records.record(
                claim, chat, settings, verdict, findings=findings, action=action,
                first_observed=first_observed,
                warning=(plan.strike.reason, self._warn_ttl) if warning_recorded else None,
                after_record=write_intent if intent is not None else None,
                after_warning=escalate if warning_recorded else None,
            )
            if event_id is None:
                return ModerationOutcome(skipped="fenced")
            if queued is not None:
                deletion = EffectResult(EffectStatus.QUEUED, queued)
        else:
            event_id = await self._store.add_event(
                chat, message=message, user=user, verdict=verdict.action.value, score=verdict.score,
                findings=findings, action=action, rule_id=rule.rule_id if rule else None, now=now,
            )
            await self._store.save_incident_text(chat, event_id, event.text, verdict, now=now)
            if warning_recorded:
                await self._store.add_warning(
                    chat, user, rule_id=rule.rule_id if rule else None, reason=plan.strike.reason,
                    ttl_seconds=self._warn_ttl, now=now,
                )
            if plan.delete and message is not None and self._executor is not None:
                deletion = await self._executor.enqueue_delete(
                    message, user, source_id=delivery_key, expected_org_id=settings.org_id,
                    expected_mode=settings.mode,
                )
        review_event_id = event_id if plan.review and not verdict.no_punish else None
        return ModerationOutcome(plan, event_id, review_event_id,
                                 warning_recorded, deletion, escalation, plan.skipped)
