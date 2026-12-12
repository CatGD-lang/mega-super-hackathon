"""Раскладка апдейтов по N шардам (свой процесс/очередь на шард).

Каждый шард — независимая очередь и пул воркеров, поэтому шарды обрабатываются
параллельно. Апдейты одного чата всегда попадают в один и тот же шард
(``chat_id % N``), значит внутри чата сохраняется порядок поступления. Для
апдейтов без чата шард выбирается по ``update_id % N``.

``submit`` не блокирует вызывающего: при переполнении очереди он сразу
возвращает ``False`` (backpressure), а не подвешивает webhook-запрос.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.transport.webhook import UpdateEnvelope

    Handler = Callable[[UpdateEnvelope], Awaitable[None]]

logger = logging.getLogger(__name__)

# Сентинел остановки воркера; ``UpdateEnvelope`` им быть не может.
_STOP: Any = object()


class ShardRouter:
    """N очередей с воркерами и детерминированной маршрутизацией по шардам."""

    def __init__(self, shard_count: int, *, queue_size: int = 1000) -> None:
        if shard_count < 1:
            raise ValueError("shard_count должен быть >= 1")
        if queue_size < 1:
            raise ValueError("queue_size должен быть >= 1")
        self.shard_count = shard_count
        self.queue_size = queue_size
        self._queues: list[asyncio.Queue[Any]] = [
            asyncio.Queue(maxsize=queue_size) for _ in range(shard_count)
        ]
        self._workers: list[asyncio.Task[None]] = []
        self._workers_per_shard = 0
        self._processed = [0] * shard_count
        self._errors = [0] * shard_count
        self._started = False

    def shard_index(self, envelope: UpdateEnvelope) -> int:
        """Стабильный номер шарда: по чату, для апдейтов без чата — по ``update_id``."""
        key = envelope.chat_id if envelope.chat_id is not None else envelope.update_id
        return key % self.shard_count

    async def submit(self, envelope: UpdateEnvelope) -> bool:
        """Поставить апдейт в очередь шарда без блокировки.

        ``False`` — очередь полна (backpressure), апдейт не принят.
        """
        queue = self._queues[self.shard_index(envelope)]
        try:
            queue.put_nowait(envelope)
        except asyncio.QueueFull:
            return False
        return True

    async def start(self, handler: Handler, *, workers_per_shard: int = 1) -> None:
        """Запустить ``workers_per_shard`` воркеров на каждый шард."""
        if self._started:
            raise RuntimeError("ShardRouter уже запущен")
        if workers_per_shard < 1:
            raise ValueError("workers_per_shard должен быть >= 1")
        self._started = True
        self._workers_per_shard = workers_per_shard
        for index in range(self.shard_count):
            for _ in range(workers_per_shard):
                task = asyncio.create_task(
                    self._worker(index, handler), name=f"shard-{index}-worker"
                )
                self._workers.append(task)

    async def _worker(self, index: int, handler: Handler) -> None:
        queue = self._queues[index]
        while True:
            envelope = await queue.get()
            try:
                if envelope is _STOP:
                    return
                try:
                    await handler(envelope)
                except Exception:
                    self._errors[index] += 1
                    logger.exception("ошибка обработчика шарда %s", index)
                else:
                    self._processed[index] += 1
            finally:
                queue.task_done()

    async def stop(self, *, timeout: float = 5.0) -> None:
        """Мягко остановить воркеры: добирают очередь, но не дольше ``timeout``.

        Очередь может быть полна, а обработчик — зависнуть (сеть, БД). Раньше
        ``stop`` блокировался на ``queue.put(_STOP)`` и на ``gather`` воркеров,
        то есть выключение сервиса висело бесконечно. Теперь:
        сентинелы кладём с ограничением по времени, затем ждём воркеров не
        дольше ``timeout`` и отменяем оставшиеся (их апдейты Telegram повторит).
        """
        if not self._started:
            return
        self._started = False
        deadline = asyncio.get_running_loop().time() + timeout
        for index in range(self.shard_count):
            for _ in range(self._workers_per_shard):
                await self._put_stop(self._queues[index], deadline)
        if not self._workers:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*self._workers, return_exceptions=True), timeout=timeout
            )
        except TimeoutError:
            stuck = sum(1 for task in self._workers if not task.done())
            logger.warning(
                "воркеры шардов не остановились за %.1f c, отменяю %d (апдейты будут повторены)",
                timeout,
                stuck,
            )
            for task in self._workers:
                task.cancel()
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    @staticmethod
    async def _put_stop(queue: asyncio.Queue[Any], deadline: float) -> None:
        """Положить сентинел в очередь, не зависая на переполненной очереди."""
        loop = asyncio.get_running_loop()
        while True:
            try:
                queue.put_nowait(_STOP)
                return
            except asyncio.QueueFull:
                if loop.time() >= deadline:
                    logger.warning("очередь шарда полна, сентинел остановки не поставлен")
                    return
                await asyncio.sleep(0.01)

    def stats(self) -> dict[str, Any]:
        """Размеры очередей и счётчики обработки/ошибок по шардам."""
        per_shard = [
            {
                "size": self._queues[i].qsize(),
                "processed": self._processed[i],
                "errors": self._errors[i],
            }
            for i in range(self.shard_count)
        ]
        return {
            "shard_count": self.shard_count,
            "queue_sizes": [item["size"] for item in per_shard],
            "processed": sum(self._processed),
            "errors": sum(self._errors),
            "per_shard": per_shard,
        }
