"""Temporal worker process managed by launchd."""

from __future__ import annotations

import asyncio
import logging

from temporalio.worker import Worker

from .activities import (
    deliver_wake_activity,
    notify_wake_failure_activity,
    observe_monitor_activity,
)
from .backend import write_worker_heartbeat
from .observability import METRICS, configure_logging, serve_metrics
from .service import connect_temporal
from .settings import Settings
from .workflows import MonitorWorkflow, WakeDispatcherWorkflow

LOGGER = logging.getLogger(__name__)


async def _heartbeat(settings: Settings) -> None:
    while True:
        write_worker_heartbeat(settings)
        METRICS.gauge("rooster_worker_up", 1)
        await asyncio.sleep(5)


async def run_worker() -> None:
    settings = Settings.from_env()
    settings.ensure_runtime_dirs()
    configure_logging(settings.log_dir / "worker.jsonl")
    client = await connect_temporal(settings)
    metrics_server = await serve_metrics()
    heartbeat_task = asyncio.create_task(_heartbeat(settings))
    worker = Worker(
        client,
        task_queue=settings.task_queue,
        workflows=[MonitorWorkflow, WakeDispatcherWorkflow],
        activities=[
            observe_monitor_activity,
            deliver_wake_activity,
            notify_wake_failure_activity,
        ],
        max_concurrent_activities=100,
        max_concurrent_workflow_tasks=100,
    )
    LOGGER.info("worker started for task queue %s", settings.task_queue)
    try:
        await worker.run()
    finally:
        heartbeat_task.cancel()
        metrics_server.close()
        await metrics_server.wait_closed()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
