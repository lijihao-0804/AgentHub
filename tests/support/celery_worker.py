from __future__ import annotations

import os
from pathlib import Path

from tests.support.worker_guard import node, validate, verify_app


def main() -> None:
    validate(os.environ)
    from apps.worker.celery_app import celery_app
    from apps.worker.tasks import knowledge as knowledge_tasks
    from packages.core.config.settings import get_settings
    from tests.support.knowledge import fake_indexing_components

    settings = get_settings()
    stamp = verify_app(celery_app, settings)
    # The producer checks both this per-launch receipt and a directed broker ping.
    with (Path(settings.blob_root) / ".worker-ready").open("x", encoding="ascii") as f:
        f.write(stamp)
    knowledge_tasks._production_indexing_components = fake_indexing_components
    celery_app.worker_main(
        [
            "worker",
            "--hostname=" + node(),
            "--queues=" + settings.test_queue,
            "--loglevel=WARNING",
            "--pool=solo",
            "--concurrency=1",
        ]
    )


if __name__ == "__main__":
    main()
