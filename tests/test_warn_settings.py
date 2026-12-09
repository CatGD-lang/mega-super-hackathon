"""Политика варнов: лимит, действие на лимите, разбор /warnlimit и /warnaction."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.analysis.base import (
    ActionHint,
    Category,
    Finding,
    Severity,
    Verdict,
    VerdictAction,
)
from app.services.strikes import Punishment, StrikePolicy
from app.services.warn_settings import (
    WarnAction,
    WarnActionError,
    describe_chat_limit,
    describe_limit_action,
    parse_warn_action,
    parse_warn_limit,
)
from app.texts import ru

HOUR = 3600
DAY = 86400


def block_verdict(*, forced: bool = False) -> Verdict:
    finding = Finding(
        rule_id="test_rule",
        title="Тестовое правило",
        category=Category.SPAM,
        severity=Severity.HIGH,
        score=80,
        action_hint=ActionHint.BLOCK,
        detector="test",
        force_action="block" if forced else None,
    )
    return Verdict(
        score=80,
        action=VerdictAction.BLOCK,
        findings=(finding,),
        categories=(Category.SPAM,),
        forced=forced,
    )


# --- StrikePolicy: поведение по умолчанию ------------------------------------


def test_default_policy_warns_then_mutes_then_bans_without_reset() -> None:
    policy = StrikePolicy(max_warnings=3, mute_duration=HOUR, ban_duration=DAY)

    first = policy.escalate(0)
    second = policy.escalate(1)
    limit = policy.escalate(2)
    beyond = policy.escalate(3)

    assert [d.punishment for d in (first, second)] == [Punishment.WARN] * 2
    assert (first.warnings_after, second.warnings_after) == (1, 2)
    assert limit.punishment is Punishment.MUTE
    assert limit.duration == HOUR
    assert limit.warnings_after == 3
    assert beyond.punishment is Punishment.BAN
    assert beyond.duration == DAY
    assert not any(d.reset_warnings for d in (first, second, limit, beyond))


def test_default_policy_ignores_limit_duration_only_when_action_unset() -> None:
    # limit_duration без limit_action не должен менять поведение по умолчанию.
    policy = StrikePolicy(mute_duration=HOUR, ban_duration=0, limit_duration=5 * HOUR)

    assert policy.escalate(2).punishment is Punishment.MUTE
    assert policy.escalate(3).punishment is Punishment.BAN
    assert not policy.escalate(2).reset_warnings


def test_limit_of_one_acts_on_first_warning() -> None:
    policy = StrikePolicy(max_warnings=1, mute_duration=HOUR)

    decision = policy.escalate(0)

    assert decision.punishment is Punishment.MUTE
    assert decision.warnings_after == 1


def test_escalate_rejects_negative_counter() -> None:
    with pytest.raises(ValueError):
        StrikePolicy().escalate(-1)


# --- StrikePolicy: warnaction ------------------------------------------------


def test_action_mute_uses_limit_duration_and_resets_counter() -> None:
    policy = StrikePolicy(
        max_warnings=2,
        mute_duration=HOUR,
        ban_duration=DAY,
        limit_action=Punishment.MUTE,
        limit_duration=2 * HOUR,
    )

    assert policy.escalate(0).punishment is Punishment.WARN
    decision = policy.escalate(1)

    assert decision.punishment is Punishment.MUTE
    assert decision.duration == 2 * HOUR
    assert decision.reset_warnings is True


def test_action_mute_falls_back_to_chat_mute_duration() -> None:
    policy = StrikePolicy(mute_duration=HOUR, limit_action=Punishment.MUTE)

    assert policy.escalate(2).duration == HOUR


def test_action_mute_repeats_instead_of_escalating_to_ban() -> None:
    # Счётчик обнуляется, но если он всё же выше лимита, мера остаётся выбранной.
    policy = StrikePolicy(max_warnings=3, limit_action=Punishment.MUTE)

    decision = policy.escalate(5)

    assert decision.punishment is Punishment.MUTE
    assert decision.warnings_after == 6


def test_action_kick_has_no_duration_and_resets_counter() -> None:
    policy = StrikePolicy(
        mute_duration=HOUR,
        ban_duration=DAY,
        limit_action=Punishment.KICK,
        limit_duration=7 * DAY,
    )

    decision = policy.escalate(2)

    assert decision.punishment is Punishment.KICK
    assert decision.duration == 0
    assert decision.reset_warnings is True


def test_action_ban_keeps_counter_and_uses_limit_duration() -> None:
    policy = StrikePolicy(
        mute_duration=HOUR,
        ban_duration=DAY,
        limit_action=Punishment.BAN,
        limit_duration=7 * DAY,
    )

    decision = policy.escalate(2)

    assert decision.punishment is Punishment.BAN
    assert decision.duration == 7 * DAY
    assert decision.reset_warnings is False
    assert decision.warnings_after == 3


def test_action_ban_falls_back_to_chat_ban_duration_and_may_be_permanent() -> None:
    assert StrikePolicy(ban_duration=DAY, limit_action=Punishment.BAN).escalate(2).duration == DAY
    assert StrikePolicy(ban_duration=0, limit_action=Punishment.BAN).escalate(2).duration == 0


def test_returning_banned_user_is_punished_again_at_once() -> None:
    policy = StrikePolicy(max_warnings=3, limit_action=Punishment.BAN)

    # После бана счётчик остался 3, следующий варн снова ведёт к бану.
    assert policy.escalate(3).punishment is Punishment.BAN


def test_decide_and_escalate_share_the_policy() -> None:
    for action in (None, Punishment.MUTE, Punishment.KICK, Punishment.BAN):
        policy = StrikePolicy(limit_action=action, limit_duration=HOUR)
        for active in range(5):
            assert policy.decide(block_verdict(), active) == policy.escalate(active)


def test_forced_verdict_bans_regardless_of_limit_action() -> None:
    policy = StrikePolicy(ban_duration=DAY, limit_action=Punishment.KICK, limit_duration=HOUR)

    decision = policy.decide(block_verdict(forced=True), 0)

    assert decision.punishment is Punishment.BAN
    assert decision.duration == DAY
    assert decision.reset_warnings is False


# --- StrikePolicy: сборка и валидация ---------------------------------------


def test_from_chat_reads_limit_fields() -> None:
    chat = SimpleNamespace(
        max_warnings=4,
        mute_duration=HOUR,
        ban_duration=DAY,
        limit_action="kick",
        limit_duration=0,
    )

    policy = StrikePolicy.from_chat(chat)

    assert policy.max_warnings == 4
    assert policy.limit_action is Punishment.KICK
    assert policy.limit_duration == 0


@pytest.mark.parametrize("raw", [None, "", "warn", "none", "garbage", "MUTE"])
def test_from_chat_ignores_unknown_limit_action(raw: object) -> None:
    chat = SimpleNamespace(limit_action=raw, limit_duration=None)

    policy = StrikePolicy.from_chat(chat)

    assert policy.limit_action is None
    assert policy.limit_duration == 0


def test_from_chat_works_on_old_rows_without_limit_columns() -> None:
    policy = StrikePolicy.from_chat(SimpleNamespace(max_warnings=3))

    assert policy.limit_action is None
    assert policy.escalate(2).punishment is Punishment.MUTE


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_warnings": 0},
        {"limit_duration": -1},
        {"mute_duration": -1},
        {"limit_action": Punishment.WARN},
        {"limit_action": Punishment.NONE},
        {"warn_ttl": 0},
    ],
)
def test_policy_rejects_invalid_values(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        StrikePolicy(**kwargs)  # type: ignore[arg-type]


# --- parse_warn_limit --------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [("1", 1), ("3", 3), ("20", 20), (" 7 ", 7)])
def test_warn_limit_accepts_one_to_twenty(raw: str, expected: int) -> None:
    assert parse_warn_limit(raw) == expected


@pytest.mark.parametrize("raw", ["0", "21", "-1", "abc", "3.5", "", "٣", "1 2", "+3"])
def test_warn_limit_rejects_everything_else(raw: str) -> None:
    assert parse_warn_limit(raw) is None


# --- parse_warn_action -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("mute", WarnAction(Punishment.MUTE, 0)),
        ("mute 2h", WarnAction(Punishment.MUTE, 2 * HOUR)),
        ("MUTE 2H", WarnAction(Punishment.MUTE, 2 * HOUR)),
        ("mute 2d 3h", WarnAction(Punishment.MUTE, 2 * DAY + 3 * HOUR)),
        ("mute 30м", WarnAction(Punishment.MUTE, 1800)),
        ("kick", WarnAction(Punishment.KICK, 0)),
        ("ban", WarnAction(Punishment.BAN, 0)),
        ("ban 7d", WarnAction(Punishment.BAN, 7 * DAY)),
        ("ban 1н", WarnAction(Punishment.BAN, 7 * DAY)),
        ("default", WarnAction(None)),
        ("reset", WarnAction(None)),
        ("сброс", WarnAction(None)),
        ("умолчание", WarnAction(None)),
    ],
)
def test_warn_action_valid(raw: str, expected: WarnAction) -> None:
    assert parse_warn_action(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "warn", "none", "banish", "default 1h", "reset now"])
def test_warn_action_usage_errors(raw: str) -> None:
    with pytest.raises(WarnActionError) as info:
        parse_warn_action(raw)
    assert info.value.text == ru.WARNACTION_USAGE


def test_warn_action_kick_with_duration_is_rejected() -> None:
    with pytest.raises(WarnActionError) as info:
        parse_warn_action("kick 1h")
    assert info.value.text == ru.WARNACTION_KICK_NO_DURATION


@pytest.mark.parametrize("raw", ["mute 5", "mute 0m", "mute 367d", "ban 30s", "ban xyz"])
def test_warn_action_bad_duration(raw: str) -> None:
    with pytest.raises(WarnActionError) as info:
        parse_warn_action(raw)
    assert info.value.text == ru.WARNACTION_BAD_DURATION


# --- описание действия -------------------------------------------------------


def test_describe_default_and_unknown_action() -> None:
    kwargs = {"mute_duration": HOUR, "ban_duration": 0}
    assert describe_limit_action(None, 0, **kwargs) == ru.LIMIT_ACTION_DEFAULT
    assert describe_limit_action("garbage", 0, **kwargs) == ru.LIMIT_ACTION_DEFAULT


def test_describe_mute_prefers_limit_duration() -> None:
    kwargs = {"mute_duration": HOUR, "ban_duration": 0}
    assert describe_limit_action("mute", 2 * HOUR, **kwargs) == ru.LIMIT_ACTION_MUTE.format(
        duration="2 ч"
    )
    assert describe_limit_action("mute", 0, **kwargs) == ru.LIMIT_ACTION_MUTE.format(duration="1 ч")


def test_describe_kick_and_ban() -> None:
    kwargs = {"mute_duration": HOUR, "ban_duration": 0}
    assert describe_limit_action("kick", 0, **kwargs) == ru.LIMIT_ACTION_KICK
    assert describe_limit_action("ban", DAY, **kwargs) == ru.LIMIT_ACTION_BAN.format(duration="1 д")
    assert describe_limit_action("ban", 0, **kwargs) == ru.LIMIT_ACTION_BAN.format(
        duration="навсегда"
    )


def test_describe_chat_limit_reads_row_fields() -> None:
    chat = SimpleNamespace(
        limit_action="mute", limit_duration=0, mute_duration=1800, ban_duration=0
    )
    assert describe_chat_limit(chat) == ru.LIMIT_ACTION_MUTE.format(duration="30 мин")
    assert describe_chat_limit(SimpleNamespace()) == ru.LIMIT_ACTION_DEFAULT
