import asyncio
import logging

import discord
from fastapi import FastAPI, Depends, HTTPException
from typing import Annotated

from .alertmanager import AlertmanagerAlert, AlertmanagerMessage
from .cache import alert_key, cache
from .config import Settings, get_settings
from .integrations import on_startup, Discord, on_shutdown, Model
from .triage import triage_alert, build_alert_embed

from . import ALERT_STATUS_FIRING, ALERT_STATUS_RESOLVED, SEVERITY_RANK

logger = logging.getLogger(__name__)

# Cap on concurrent LLM triage sessions so that many alerts coming at once
# don't overload the inference endpoint. Extra triages queue on the semaphore instead.
_triage_semaphore = asyncio.Semaphore(3)

# The event loop only keeps weak references to tasks; hold in-flight triage tasks
# (keyed by alert, so a resolved alert can cancel its own in-flight triage)
# so a burst of GC (e.g. during LLM traffic) cannot destroy one mid-execution.
_pending_triages: dict[str, asyncio.Task] = {}

app = FastAPI(on_startup=[on_startup], on_shutdown=[on_shutdown])


@app.get("/")
def root() -> dict[str, str]:
    return {"message": "Hello from alertagent!"}


async def _run_triage(
    chan, alert, model, timeout, scratch_dir, context_window_size
) -> None:
    async with _triage_semaphore:
        await triage_alert(
            chan, alert, model, timeout, scratch_dir, context_window_size
        )


def _wants_triage(alert: AlertmanagerAlert, settings: Settings) -> bool:
    """True if the alert meets the minimum triage severity. Alerts without a
    recognizable severity label are always triaged."""
    rank = SEVERITY_RANK.get(alert.labels.get("severity", ""))
    return rank is None or rank >= SEVERITY_RANK[settings.min_triage_severity]


def _log_triage_failure(task: asyncio.Task, alert: AlertmanagerAlert) -> None:
    # Likely we're shutting down, no need to log anything here
    if task.cancelled():
        return

    exc = task.exception()
    if exc is None:
        return

    # forget the alert so that repeats will re-run triage.
    cache.forget(alert)
    logger.exception(
        "triage failed for alert %s",
        alert.labels.get("alertname", "unknown alert"),
        exc_info=exc,
    )


def _forget_triage(task: asyncio.Task, alert: AlertmanagerAlert) -> None:
    key = alert_key(alert)
    # a refired alert may already have replaced this task's entry: only drop our own
    if _pending_triages.get(key) is task:
        del _pending_triages[key]
    _log_triage_failure(task, alert)


@app.post("/", status_code=204)
async def alertmanager_ingest(
    message: AlertmanagerMessage, settings: Annotated[Settings, Depends(get_settings)]
) -> None:
    bot = Discord.get_client()
    chan = await bot.fetch_channel(settings.discord_channel_id)
    if not isinstance(chan, (discord.TextChannel, discord.Thread)):
        raise HTTPException(
            status_code=500, detail="configured Discord channel is not a text channel"
        )

    model = Model.get(settings)

    firing = [
        a
        for a in message.alerts
        if a.status == ALERT_STATUS_FIRING
        and a.labels.get("alertname", "") != "Watchdog"
    ]

    resolved = [a for a in message.alerts if a.status == ALERT_STATUS_RESOLVED]

    for alert in firing:
        if cache.seen(alert):
            logger.info(
                f"skipping duplicate alert {alert.labels.get("alertname", "unknown alert")} (startedAt {alert.starts_at})",
            )
            continue
        if not _wants_triage(alert, settings):
            # Below the min triage severity: still post the alert, just don't run the agent.
            try:
                await chan.send(embed=build_alert_embed(alert))
            except Exception:
                cache.forget(alert)  # a resend can retry the post
                raise
            continue
        task = asyncio.create_task(
            _run_triage(
                chan,
                alert,
                model,
                settings.response_timeout,
                settings.scratch_dir,
                settings.context_size,
            )
        )
        _pending_triages[alert_key(alert)] = task
        task.add_done_callback(lambda t, a=alert: _forget_triage(t, a))

    for alert in resolved:
        cache.forget(alert)
        # an in-flight triage for a self-resolved alert is pointless: stop it and
        # let triage_alert's cancel handler note the resolution in its thread
        task = _pending_triages.pop(alert_key(alert), None)
        if task is not None:
            # mark the task so triage_alert's cancel handler can tell a
            # self-resolution apart from a shutdown cancel, which stays silent
            task.alertagent_self_resolved = True
            task.cancel()
        await chan.send(embed=build_alert_embed(alert))
