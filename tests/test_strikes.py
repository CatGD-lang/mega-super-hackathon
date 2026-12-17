"""Матрица наказаний: эскалация, force_action, шаблоны."""

from __future__ import annotations

import pytest

from app.analysis.base import (
    ActionHint,
    Category,
    Finding,
    Severity,
    Verdict,
    VerdictAction,
)
from app.services.strikes import (
    Punishment,
    StrikePolicy,
    format_duration,
    render_template,
)


def make_finding(*, force: bool = False) -> Finding:
    return Finding(
        rule_id="test_rule",
        title="Тестовое правило",
        category=Category.SPAM,
        severity=Severity.HIGH,
        score=60,
        action_hint=ActionHint.REVIEW,
        detector="test",
        force_action="block" if force else None,
    )


def make_verdict(
    action: VerdictAction,
    *,
    forced: bool = False,
    no_punish: bool = False,
    score: int = 80,
) -> Verdict:
    if no_punish:
        findings: tuple[Finding, ...] = ()
    else:
        findings = (make_finding(force=forced),)
    return Verdict(
        score=score,
        action=action,
        findings=findings,
        categories=(Category.SPAM,) if findings else (),
        no_punish=no_punish,
        forced=forced,
    )


def test_allow_gives_no_punishment() -> None:
    policy = StrikePolicy()
    decision = policy.decide(make_verdict(VerdictAction.ALLOW), active_warnings=2)
    assert decision.punishment is Punishment.NONE
    assert decision.warnings_after == 2


def test_review_gives_no_strike() -> None:
    decision = StrikePolicy().decide(make_verdict(VerdictAction.REVIEW), active_warnings=0)
    assert decision.punishment is Punishment.NONE


def test_review_no_punish_is_never_punished() -> None:
    verdict = make_verdict(VerdictAction.REVIEW, no_punish=True)
    decision = StrikePolicy().decide(verdict, active_warnings=0)
    assert decision.punishment is Punishment.NONE


def test_block_escalates_warn_mute_ban() -> None:
    policy = StrikePolicy(max_warnings=3, mute_duration=3600, ban_duration=0)
    verdict = make_verdict(VerdictAction.BLOCK)

    first = policy.decide(verdict, active_warnings=0)
    assert (first.punishment, first.warnings_after) == (Punishment.WARN, 1)

    second = policy.decide(verdict, active_warnings=1)
    assert (second.punishment, second.warnings_after) == (Punishment.WARN, 2)

    third = policy.decide(verdict, active_warnings=2)
    assert (third.punishment, third.warnings_after) == (Punishment.MUTE, 3)
    assert third.duration == 3600

    fourth = policy.decide(verdict, active_warnings=3)
    assert (fourth.punishment, fourth.warnings_after) == (Punishment.BAN, 4)
    assert fourth.duration == 0


def test_force_action_bans_immediately() -> None:
    verdict = make_verdict(VerdictAction.BLOCK, forced=True)
    decision = StrikePolicy(max_warnings=10).decide(verdict, active_warnings=0)
    assert decision.punishment is Punishment.BAN
    assert decision.reason == "force_action"


@pytest.mark.parametrize(("saved", "effective"), [(0, 0), (1, 60), (29, 60), (30, 30)])
def test_short_punishments_remain_temporary(saved: int, effective: int) -> None:
    policy = StrikePolicy(mute_duration=saved, ban_duration=saved)
    assert policy.escalate(2).duration == effective
    assert policy.escalate(3).duration == effective
    assert policy.decide(make_verdict(VerdictAction.BLOCK, forced=True), 0).duration == effective


@pytest.mark.parametrize("action", [Punishment.MUTE, Punishment.BAN])
def test_short_limit_duration_overrides_chat_duration(action: Punishment) -> None:
    policy = StrikePolicy(limit_action=action, limit_duration=15)
    assert policy.escalate(2).duration == 60


def test_policy_from_chat_reads_chat_fields() -> None:
    class FakeChat:
        max_warnings = 5
        mute_duration = 600
        ban_duration = 86400

    policy = StrikePolicy.from_chat(FakeChat(), warn_ttl=100)
    assert (policy.max_warnings, policy.mute_duration, policy.ban_duration) == (5, 600, 86400)
    assert policy.warn_ttl == 100


def test_policy_validates_limits() -> None:
    with pytest.raises(ValueError):
        StrikePolicy(max_warnings=0)
    with pytest.raises(ValueError):
        StrikePolicy(mute_duration=-1)


def test_render_template_replaces_placeholders() -> None:
    text = render_template(
        "Привет, %username%! Бан до %bantime%.",
        username="@user",
        bantime="завтра",
    )
    assert text == "Привет, @user! Бан до завтра."


def test_format_duration() -> None:
    assert format_duration(0) == "навсегда"
    assert format_duration(90) == "1 мин"
    assert format_duration(3600) == "1 ч"
    assert format_duration(90000) == "1 д 1 ч"
