import asyncio

import pytest

from app.vk.transport import limiter as limiter_module
from app.vk.transport.limiter import VkLimiter, VkPriority, limiter_for_token


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(limiter_module, "monotonic", lambda: now[0])
    return now


async def test_one_token_one_budget():
    assert limiter_for_token("fake-same-token") is limiter_for_token("fake-same-token")
    assert limiter_for_token("fake-other-token") is not limiter_for_token("fake-same-token")


async def test_background_budget_keeps_normal_slots_free(clock):
    limiter = VkLimiter()
    for _ in range(5):
        await limiter.acquire(VkPriority.BACKGROUND)
    background = asyncio.create_task(limiter.acquire(VkPriority.BACKGROUND))
    await asyncio.sleep(0)
    assert not background.done()
    for _ in range(10):
        await limiter.acquire()
    normal = asyncio.create_task(limiter.acquire())
    await asyncio.sleep(0)
    assert not normal.done()
    clock[0] += 1
    limiter.pause(0)
    await asyncio.gather(background, normal)


async def test_fifo_within_priority_and_cancelled_head_does_not_block(clock):
    limiter = VkLimiter(5, 2)
    limiter.pause(5)
    order = []

    async def dispatch(label, priority):
        await limiter.acquire(priority)
        order.append(label)

    tasks = [
        asyncio.create_task(dispatch(label, priority))
        for label, priority in [
            ("background", VkPriority.BACKGROUND), ("normal", VkPriority.NORMAL),
            ("cancelled", VkPriority.ACK), ("sanction", VkPriority.SANCTION),
            ("ack-a", VkPriority.ACK), ("ack-b", VkPriority.ACK),
        ]
    ]
    await asyncio.sleep(0)
    assert not order
    tasks[2].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[2]
    clock[0] += 5
    limiter.pause(0)
    await asyncio.gather(*(task for i, task in enumerate(tasks) if i != 2))
    assert order == ["ack-a", "ack-b", "sanction", "normal", "background"]


def test_method_deferral_does_not_block_other_methods(clock):
    limiter = VkLimiter()
    limiter.defer_method("users.get", 60)
    assert limiter.method_deferred("users.get")
    assert not limiter.method_deferred("messages.delete")
    clock[0] += 60
    assert not limiter.method_deferred("users.get")
