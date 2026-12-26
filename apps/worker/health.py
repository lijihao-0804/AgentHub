"""Queue-scoped, expiring evidence of a ready Celery consumer."""

from __future__ import annotations

from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

HEARTBEAT_TTL = 15


def heartbeat_key(queue: str) -> str:
    return f"agenthub:health:consumer:v1:{queue}"


class ConsumerHealth:
    """Observe the parent consumer, not each prefork child or the Beat process."""

    def __init__(self):
        self.consumer = None
        self.client = None

    def ready(self, sender, **kwargs):
        if sender.app.main != "agenthub" or sender.heart is None:
            return
        self.close()
        self.consumer = sender
        self._publish()

    def heartbeat(self, sender, **kwargs):
        # Celery also signals on worker-offline, after clearing the timer.
        if self.consumer is not None and self.consumer.heart is sender and sender.tref is not None:
            self._publish()

    def _publish(self):
        try:
            consumer = self.consumer
            if not consumer.connection.connected:
                return
            queue = consumer.app.conf.task_default_queue
            # Kombu keeps configured queues after cancel(). Check the active
            # subscription on every renewal, including after a reconnect.
            if not consumer.task_consumer.consuming_from(queue):
                return
            if self.client is None:
                self.client = Redis.from_url(
                    consumer.app.conf.broker_url,
                    socket_connect_timeout=0.1,
                    socket_timeout=0.1,
                    retry=Retry(NoBackoff(), 0),
                )
            self.client.set(heartbeat_key(queue), "1", ex=HEARTBEAT_TTL)
        except Exception:
            # Monitoring cannot break task consumption. A stale lease expires.
            return

    def close(self, **kwargs):
        self.consumer = None
        client, self.client = self.client, None
        # Never delete a shared lease: another worker may still consume this queue.
        if client is not None:
            client.close()
