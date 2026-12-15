"""Endpoint-level dedup: resend of a firing alert must not re-post or re-triage."""

import asyncio
import copy
import gc
from typing import Any, cast

import discord
import pytest

import alertagent.app as app_module
from alertagent.alertmanager import AlertmanagerMessage
from alertagent.cache import AlertCache
from alertagent.config import Settings
from alertagent.integrations import Discord, Model
from fixtures import (
    FIRING_ALERT,
    FIRING_MESSAGE,
    RESOLVED_MESSAGE,
    WATCHDOG_MESSAGE,
    clone_message,
)


class FakeTextChannel(discord.TextChannel):
    def __init__(self) -> None:  # skip discord's init; only isinstance matters
        self.sent_embeds: list[discord.Embed] = []

    # The app only calls `chan.send(embed=...)` and ignores the return value;
    # the remaining real-signature params are absorbed, never exercised.
    async def send(
        self,
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        **kwargs: Any,
    ) -> discord.Message:
        if embed is not None:
            self.sent_embeds.append(embed)
        return cast("discord.Message", None)


@pytest.fixture
def wired(monkeypatch) -> dict:
    cache = AlertCache()
    channel = FakeTextChannel()
    triaged: list = []

    async def fake_triage(channel, alert, model, timeout, scratch_dir, context_window_size):
        triaged.append(alert)

    class FakeBot:
        async def fetch_channel(self, _id):
            return channel

    monkeypatch.setattr(app_module, "cache", cache)
    monkeypatch.setattr(app_module, "triage_alert", fake_triage)
    # fresh per test: the real semaphore binds to whichever event loop first
    # touches it, and each test below runs its own loop
    monkeypatch.setattr(app_module, "_triage_semaphore", asyncio.Semaphore(3))
    # fresh per test, same as the semaphore: a done callback from a previous
    # test's loop must not leave tasks registered against this test's map
    monkeypatch.setattr(app_module, "_pending_triages", {})
    monkeypatch.setattr(Discord, "get_client", classmethod(lambda cls: FakeBot()))
    # fake settings passed straight through the endpoint, so tests never read
    # real credentials and no module-level get_settings patching is needed
    settings = Settings(discord_bot_token="t", discord_channel_id=1, openai_api_key="k")
    return {
        "cache": cache,
        "channel": channel,
        "triaged": triaged,
        "settings": settings,
    }


def ingest(wired: dict, payload: dict) -> None:
    settings = wired["settings"]
    asyncio.run(
        app_module.alertmanager_ingest(
            AlertmanagerMessage.model_validate(payload), settings
        )
    )


def with_severity(severity: str | None) -> dict:
    """A firing copy of FIRING_MESSAGE with the alert's severity label set (or dropped)."""
    labels = dict(FIRING_ALERT["labels"])
    if severity is None:
        labels.pop("severity")
    else:
        labels["severity"] = severity
    return clone_message(FIRING_MESSAGE, labels=labels)


def test_model_is_built_once_and_closed(wired, monkeypatch) -> None:
    # the OpenAI client is a process-wide singleton: one httpx session,
    # closed on shutdown, rebuilt after close
    monkeypatch.setattr(Model, "_client", None)
    monkeypatch.setattr(Model, "_model", None)
    m1 = Model.get(wired["settings"])
    assert Model.get(wired["settings"]) is m1
    asyncio.run(Model.on_shutdown())
    assert Model._client is None and Model._model is None
    m2 = Model.get(wired["settings"])
    assert m2 is not m1
    asyncio.run(Model.on_shutdown())  # leave clean


def test_firing_resend_is_ignored(wired) -> None:
    ingest(wired, FIRING_MESSAGE)
    ingest(wired, FIRING_MESSAGE)  # repeat-interval resend of the same alert
    assert len(wired["triaged"]) == 1  # second webhook starts no agent
    assert len(wired["channel"].sent_embeds) == 0  # triage posts, not the endpoint


def test_resolved_completion_is_sent_and_forgets(wired) -> None:
    ingest(wired, FIRING_MESSAGE)
    completion = clone_message(
        FIRING_MESSAGE, status="resolved", endsAt="2026-10-15T09:45:18.955Z"
    )
    ingest(wired, completion)
    assert len(wired["channel"].sent_embeds) == 1  # completion is always sent
    # refire after resolution triages again
    ingest(wired, clone_message(FIRING_MESSAGE, startsAt="2026-10-15T09:50:00.000Z"))
    assert len(wired["triaged"]) == 2


def test_resolved_group_sends_every_alert(wired) -> None:
    # a multi-alert resolved group posts one completion embed per alert
    ingest(wired, RESOLVED_MESSAGE)
    assert len(wired["channel"].sent_embeds) == len(RESOLVED_MESSAGE["alerts"]) == 2
    assert len(wired["triaged"]) == 0


def test_resolved_while_in_flight_cancels_triage(wired, monkeypatch) -> None:
    # a self-resolved alert must not keep burning tokens on an analysis nobody
    # needs: the resolved webhook cancels the in-flight triage task
    cancelled = asyncio.Event()
    marked = asyncio.Event()

    async def parked_triage(channel, alert, model, timeout, scratch_dir, context_window_size):
        try:
            await asyncio.Event().wait()  # park forever; only cancellation frees it
        except asyncio.CancelledError:
            # app.py must mark the task so triage_alert can post the note
            if getattr(asyncio.current_task(), "alertagent_self_resolved", False):
                marked.set()
            cancelled.set()
            raise

    monkeypatch.setattr(app_module, "triage_alert", parked_triage)

    async def scenario():
        settings = wired["settings"]
        await app_module.alertmanager_ingest(
            AlertmanagerMessage.model_validate(FIRING_MESSAGE), settings
        )
        await asyncio.sleep(0)  # let the triage task start and park
        assert len(app_module._pending_triages) == 1
        completion = clone_message(
            FIRING_MESSAGE, status="resolved", endsAt="2026-10-15T09:45:18.955Z"
        )
        await app_module.alertmanager_ingest(
            AlertmanagerMessage.model_validate(completion), settings
        )
        await asyncio.sleep(0)  # let the cancellation land
        await asyncio.sleep(
            0
        )  # let its done callback (scheduled via call_soon) drain the map
        assert cancelled.is_set()
        assert marked.is_set()
        assert len(app_module._pending_triages) == 0
        assert len(wired["triaged"]) == 0  # analysis never completed
        assert len(wired["channel"].sent_embeds) == 1  # resolved embed still posted

    asyncio.run(scenario())


def test_resolved_without_in_flight_triage_is_a_noop(wired) -> None:
    # resolving an alert that was never triaged (or already finished) must not
    # blow up looking for a task to cancel
    completion = clone_message(
        FIRING_MESSAGE, status="resolved", endsAt="2026-10-15T09:45:18.955Z"
    )
    ingest(wired, completion)
    assert len(wired["channel"].sent_embeds) == 1
    assert len(app_module._pending_triages) == 0


def test_watchdog_is_ignored_and_never_triaged(wired) -> None:
    ingest(wired, WATCHDOG_MESSAGE)
    ingest(wired, WATCHDOG_MESSAGE)
    assert len(wired["triaged"]) == 0
    assert len(wired["channel"].sent_embeds) == 0
    # a real firing alert is still triaged afterwards
    ingest(wired, FIRING_MESSAGE)
    assert len(wired["triaged"]) == 1


def test_triage_concurrency_is_capped(wired, monkeypatch) -> None:
    # a burst of distinct alerts must not all hit the LLM endpoint at once;
    # the extras queue on the semaphore and still run
    running = {"n": 0, "peak": 0}
    release = asyncio.Event()

    async def slow_triage(channel, alert, model, timeout, scratch_dir, context_window_size):
        running["n"] += 1
        running["peak"] = max(running["peak"], running["n"])
        await release.wait()
        running["n"] -= 1
        wired["triaged"].append(alert)

    monkeypatch.setattr(app_module, "triage_alert", slow_triage)

    burst = copy.deepcopy(FIRING_MESSAGE)
    burst["alerts"] = [
        {**FIRING_ALERT, "labels": {**FIRING_ALERT["labels"], "alertname": f"Burst{i}"}}
        for i in range(5)
    ]

    async def scenario():
        settings = wired["settings"]
        await app_module.alertmanager_ingest(
            AlertmanagerMessage.model_validate(burst), settings
        )
        await asyncio.sleep(0)  # let all 5 triage tasks start
        assert running["peak"] <= 3
        release.set()
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        await asyncio.gather(*pending)

    asyncio.run(scenario())
    assert running["peak"] == 3  # exactly 3 ran at once, 2 waited on the semaphore
    assert len(wired["triaged"]) == 5  # queued alerts still got triaged


def test_in_flight_triage_task_survives_gc(wired, monkeypatch) -> None:
    # the event loop keeps only weak references to tasks: under GC pressure
    # (LLM traffic during an outage burst) an unreferenced triage task can be
    # collected mid-execution, leaving the alert without analysis or retry.
    # The module-level map must hold the task until its done callback fires.
    release = asyncio.Event()

    async def parked_triage(channel, alert, model, timeout, scratch_dir, context_window_size):
        await release.wait()
        wired["triaged"].append(alert)

    monkeypatch.setattr(app_module, "triage_alert", parked_triage)

    async def scenario():
        settings = wired["settings"]
        await app_module.alertmanager_ingest(
            AlertmanagerMessage.model_validate(FIRING_MESSAGE), settings
        )
        await asyncio.sleep(0)  # let the triage task start and park on `release`
        assert len(app_module._pending_triages) == 1
        gc.collect()  # would reclaim the task without the strong reference
        assert len(app_module._pending_triages) == 1
        release.set()
        await asyncio.sleep(0)  # let the parked task finish
        await asyncio.sleep(
            0
        )  # let its done callback (scheduled via call_soon) drain the map
        assert len(app_module._pending_triages) == 0

    asyncio.run(scenario())
    assert len(wired["triaged"]) == 1


def test_refire_before_old_cancel_callback_keeps_new_entry(wired, monkeypatch) -> None:
    # resolve cancels the in-flight triage, but its done callback may only run
    # after a refire stored a new task under the same key; the callback must
    # drop only its own entry, or the refire's task loses its entry and a
    # later resolve can no longer cancel it
    cancelled = asyncio.Event()

    async def parked_triage(channel, alert, model, timeout, scratch_dir, context_window_size):
        try:
            await asyncio.Event().wait()  # park forever; only cancellation frees it
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(app_module, "triage_alert", parked_triage)

    async def scenario():
        settings = wired["settings"]
        await app_module.alertmanager_ingest(
            AlertmanagerMessage.model_validate(FIRING_MESSAGE), settings
        )
        await asyncio.sleep(0)  # let the triage task start and park
        first = next(iter(app_module._pending_triages.values()))

        completion = clone_message(
            FIRING_MESSAGE, status="resolved", endsAt="2026-10-15T09:45:18.955Z"
        )
        await app_module.alertmanager_ingest(
            AlertmanagerMessage.model_validate(completion), settings
        )
        # refire before the old task's done callback drains: no await between
        # resolve and refire, and the same startsAt, so the same map key
        await app_module.alertmanager_ingest(
            AlertmanagerMessage.model_validate(FIRING_MESSAGE), settings
        )
        second = next(iter(app_module._pending_triages.values()))
        assert second is not first

        await asyncio.sleep(0)  # let the cancellation land
        await asyncio.sleep(
            0
        )  # let the old task's done callback drain the map
        assert cancelled.is_set()  # the first task did finish, cancelled
        # without the "only drop our own entry" guard, the first task's
        # callback would have deleted the second task's entry here
        assert len(app_module._pending_triages) == 1
        assert next(iter(app_module._pending_triages.values())) is second

        second.cancel()  # leave no parked task for loop shutdown
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_failed_triage_retries_on_resend(wired, monkeypatch) -> None:
    # a transient triage failure must not mute the alert for its whole firing life
    calls = {"n": 0}

    async def failing_triage(channel, alert, model, timeout, scratch_dir, context_window_size):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("LLM endpoint down")
        wired["triaged"].append(alert)

    monkeypatch.setattr(app_module, "triage_alert", failing_triage)
    ingest(wired, FIRING_MESSAGE)  # first attempt fails; cache entry forgotten
    assert len(wired["triaged"]) == 0
    ingest(wired, FIRING_MESSAGE)  # resend must retry the triage
    assert len(wired["triaged"]) == 1


def test_below_min_severity_is_posted_not_triaged(wired) -> None:
    # default threshold is "warning", so an info alert is posted to the
    # channel but never sent to the agent
    info = with_severity("info")
    ingest(wired, info)
    assert len(wired["triaged"]) == 0
    assert len(wired["channel"].sent_embeds) == 1
    ingest(wired, info)  # repeat_interval resend must not re-post
    assert len(wired["triaged"]) == 0
    assert len(wired["channel"].sent_embeds) == 1


def test_min_severity_threshold_is_configurable(wired) -> None:
    wired["settings"].min_triage_severity = "critical"
    ingest(wired, with_severity("info"))
    ingest(wired, with_severity("warning"))
    assert len(wired["triaged"]) == 0
    assert len(wired["channel"].sent_embeds) == 2  # both still posted
    ingest(wired, FIRING_MESSAGE)  # critical is at the threshold: triaged
    assert len(wired["triaged"]) == 1


def test_alert_without_severity_label_is_still_triaged(wired) -> None:
    # an unrankable severity can't be "below the threshold", so it keeps the
    # legacy behavior: triaged, never silently dropped
    ingest(wired, with_severity(None))
    assert len(wired["triaged"]) == 1
    assert len(wired["channel"].sent_embeds) == 0  # triage posts, not the endpoint
