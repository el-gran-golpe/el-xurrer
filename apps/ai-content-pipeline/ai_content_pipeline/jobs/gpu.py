"""
GPU sessions of `jobs serve` (`GPU_SESSION_ENABLED`).

The GPU machine (the PC that runs ComfyUI) is borrowed, not owned: images are
generated in a session the service opens when images wait for it, and the
human can approve, postpone or pause it from Telegram.

    requested -> approved | postponed(until) -> running <-> paused -> done

- requested: images wait. Inside the GPU window, or once the session's
  deadline has passed, a machine that is off is woken with Wake-on-LAN
  without asking (-> approved), and one that is on is asked first, because
  someone may be using it. The machine counts as on while ComfyUI answers or
  its agent script checked in recently (`HOST_HEARTBEAT`).
- postponed: asked again once `postponed_until` passes.
- approved: images start as soon as ComfyUI answers (-> running).
- paused: no new image starts; the one in progress finishes.
- done: no image waits any more. The agent on the GPU machine stops
  ComfyUI, and powers the machine off only when it booted after the wake-up
  packet, so a machine someone had on is never switched off.

The deadline is Monday 00:00 (local time) of the earliest week still missing
images, minus `GPU_DEADLINE_MARGIN_HOURS`: postponing can delay the images
but never past it without a notice.
"""

from __future__ import annotations

import re
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Any

from loguru import logger

from ai_content_pipeline.jobs.store import JobStore
from ai_content_pipeline.jobs.tasks import parse_job_id


class SessionState(StrEnum):
    REQUESTED = "requested"
    APPROVED = "approved"
    POSTPONED = "postponed"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"


# The `heartbeats` row the agent script on the GPU machine refreshes.
HOST_HEARTBEAT = "gpu_host"
CALLBACK_PREFIX = "gpu"
_BUTTON_LABELS = {
    "approve": "Use the GPU",
    "postpone": "Postpone",
    "pause": "Pause",
}
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_RANGE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


@dataclass(frozen=True)
class GpuWindow:
    """When the GPU machine may be borrowed before a deadline forces it:
    `(weekday, start minute, end minute)` ranges in local time."""

    ranges: tuple[tuple[int, int, int], ...]

    @classmethod
    def parse(cls, spec: str) -> GpuWindow:
        """
        `[days] HH:MM-HH:MM [HH:MM-HH:MM ...]`, several parts separated by
        `;`. Days are `mon`..`sun`, a range such as `mon-fri` or a list such
        as `sat,sun`; a part without them covers every day. `24:00` ends a
        range at midnight. An empty spec is always open.
        """
        spec = spec.strip()
        if not spec:
            return cls(ranges=tuple((day, 0, 24 * 60) for day in range(7)))
        ranges: list[tuple[int, int, int]] = []
        for part in spec.split(";"):
            tokens = part.split()
            if not tokens:
                raise ValueError(f"Empty part in GPU window {spec!r}")
            days = list(range(7))
            if not tokens[0][0].isdigit():
                days = _parse_days(tokens[0], spec)
                tokens = tokens[1:]
            if not tokens:
                raise ValueError(
                    f"No hours for {part.strip()!r} in GPU window {spec!r}"
                )
            for token in tokens:
                start, end = _parse_range(token, spec)
                ranges.extend((day, start, end) for day in days)
        return cls(ranges=tuple(ranges))

    def contains(self, moment: datetime) -> bool:
        local = moment.astimezone()
        minute = local.hour * 60 + local.minute
        return any(
            day == local.weekday() and start <= minute < end
            for day, start, end in self.ranges
        )


def _parse_days(token: str, spec: str) -> list[int]:
    days: list[int] = []
    for item in token.lower().split(","):
        first, _, last = item.partition("-")
        if first not in _DAYS or (last and last not in _DAYS):
            raise ValueError(f"Unknown day {item!r} in GPU window {spec!r}")
        start = _DAYS.index(first)
        end = _DAYS.index(last) if last else start
        days.extend((start + offset) % 7 for offset in range((end - start) % 7 + 1))
    return days


def _parse_range(token: str, spec: str) -> tuple[int, int]:
    match = _RANGE.match(token)
    if match is None:
        raise ValueError(f"Expected HH:MM-HH:MM, got {token!r} in GPU window {spec!r}")
    h1, m1, h2, m2 = (int(group) for group in match.groups())
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if m1 > 59 or m2 > 59 or not 0 <= start < end <= 24 * 60:
        raise ValueError(f"Invalid hours {token!r} in GPU window {spec!r}")
    return start, end


@dataclass(frozen=True)
class GpuConfig:
    window: GpuWindow
    deadline_margin: timedelta
    postpone: timedelta
    # The GPU machine counts as on while its agent checked in this recently.
    host_seen_within: timedelta
    # A woken machine whose ComfyUI is still down after this is notified,
    # and woken again while it has not checked in.
    wake_timeout: timedelta
    # An image that failed this recently does not keep a session open or
    # open a new one on its own.
    failed_image_retry: timedelta
    # Sends the Wake-on-LAN packet; None when no MAC address is configured.
    wake: Callable[[], None] | None


def mac_bytes(mac: str) -> bytes:
    """The 6 bytes of a MAC address written with any separators."""
    digits = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(digits) != 12:
        raise ValueError("GPU_WOL_MAC is not a MAC address")
    return bytes.fromhex(digits)


def send_magic_packet(
    mac: str, address: str = "255.255.255.255", port: int = 9
) -> None:
    """Broadcasts a Wake-on-LAN packet for `mac`."""
    packet = b"\xff" * 6 + mac_bytes(mac) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (address, port))


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _local(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%a %d %b %H:%M")


def deadline_for(
    image_job_ids: list[str], margin: timedelta, now: datetime
) -> datetime:
    """Monday 00:00 local time of the earliest week in `image_job_ids`, minus
    `margin`; `now` when no id names a week."""
    weeks: list[date] = []
    for job_id in image_job_ids:
        try:
            weeks.append(date.fromisoformat(parse_job_id(job_id).week))
        except ValueError:
            continue
    if not weeks:
        return now
    return datetime.combine(min(weeks), time.min).astimezone() - margin


def _buttons(session_id: int, *actions: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": _BUTTON_LABELS[action],
                    "callback_data": f"{CALLBACK_PREFIX}:{session_id}:{action}",
                }
                for action in actions
            ]
        ]
    }


def start_generating(store: JobStore, now: datetime, comfy_up: bool) -> bool:
    """
    At the start of a tick: whether its images may be generated. An approved
    session whose ComfyUI answers starts running here, with a notice that
    can pause it.
    """
    session = store.open_gpu_session()
    if session is None or not comfy_up:
        return False
    state = SessionState(session["state"])
    if state is SessionState.APPROVED:
        waiting = store.images_waiting_for_gpu()
        if not store.update_gpu_session(
            session["id"],
            now=_iso(now),
            expected_state=state,
            state=SessionState.RUNNING,
            started_at=_iso(now),
        ):
            # Paused (or postponed) from Telegram since it was read.
            return may_generate(store)
        store.add_notice(
            f"GPU session #{session['id']} started: {len(waiting)} image(s) to "
            "generate.",
            dedup_key=f"gpu_started:{session['id']}",
            reply_markup=_buttons(session["id"], "pause"),
        )
        logger.info("GPU session #{} running", session["id"])
        return True
    return state is SessionState.RUNNING


def may_generate(store: JobStore) -> bool:
    """Checked before each image, so a pause from Telegram stops the next
    one while the tick goes on."""
    session = store.open_gpu_session()
    return session is not None and session["state"] == SessionState.RUNNING


def reconcile(
    store: JobStore, now: datetime, config: GpuConfig, comfy_up: bool
) -> None:
    """
    At the end of a tick: opens a session when images wait for the GPU and
    none is open, then moves the open one forward (see the module
    docstring). An image that failed within `failed_image_retry` does not
    keep a session open or open a new one on its own, so one image that
    keeps failing cannot wake the machine every tick; after that it does.
    """
    failed_since = _iso(now - config.failed_image_retry)
    session = store.open_gpu_session()
    if session is None:
        waiting = store.images_waiting_for_gpu(failed_since=failed_since)
        if not waiting:
            return
        deadline = deadline_for(waiting, config.deadline_margin, now)
        session_id = store.create_gpu_session(_iso(deadline), now=_iso(now))
        logger.info(
            "GPU session #{} requested for {} image(s), deadline {}",
            session_id,
            len(waiting),
            _iso(deadline),
        )
        session = store.gpu_session(session_id)
        assert session is not None

    session_id = int(session["id"])
    state = SessionState(session["state"])
    waiting = store.images_waiting_for_gpu(failed_since=failed_since)
    if not waiting:
        _finish(store, session, now, config)
        return

    overdue = now >= datetime.fromisoformat(session["deadline"])
    awake = comfy_up or _seen_within(
        store.heartbeat(HOST_HEARTBEAT), now, config.host_seen_within
    )
    if state is SessionState.POSTPONED and now >= datetime.fromisoformat(
        session["postponed_until"]
    ):
        if not store.update_gpu_session(
            session_id,
            now=_iso(now),
            expected_state=state,
            state=SessionState.REQUESTED,
            postponed_until=None,
            asked_at=None,
        ):
            return  # answered from Telegram meanwhile; the next tick goes on
        session = {**session, "asked_at": None}
        state = SessionState.REQUESTED
    if state is SessionState.REQUESTED:
        _request(store, session, now, config, len(waiting), awake, overdue)
    if state is SessionState.APPROVED and session["woken_at"] and not comfy_up:
        _check_wake(store, session, now, config, awake)
    if overdue and (state is not SessionState.RUNNING or not comfy_up):
        store.add_notice(
            f"GPU session #{session_id} is {state}: {len(waiting)} image(s) still "
            f"wait and its deadline ({_local(session['deadline'])}) has passed. "
            "Posts without their images are not published.",
            dedup_key=f"gpu_deadline:{session_id}",
        )


def _check_wake(
    store: JobStore,
    session: dict[str, Any],
    now: datetime,
    config: GpuConfig,
    awake: bool,
) -> None:
    """A woken machine whose ComfyUI is still down after `wake_timeout`: it
    is notified once, and while it has not checked in (the packet may have
    been lost) the packet is sent again, inside the window. `woken_at`
    keeps the first packet's time, which the agent compares with the boot
    time before powering off."""
    session_id = int(session["id"])
    last_wake = datetime.fromisoformat(session["last_wake_at"] or session["woken_at"])
    if now - last_wake < config.wake_timeout:
        return
    store.add_notice(
        f"GPU session #{session_id}: the PC was woken at "
        f"{_local(session['woken_at'])} but ComfyUI does not answer yet. "
        + (
            "Its agent checked in: check that it can start ComfyUI."
            if awake
            else "Waking it again while it does not check in; check that it boots."
        ),
        dedup_key=f"gpu_wake_timeout:{session_id}",
    )
    if awake or config.wake is None or not config.window.contains(now):
        return
    if _send_wake(store, session_id, config.wake):
        store.update_gpu_session(
            session_id,
            now=_iso(now),
            expected_state=SessionState.APPROVED,
            last_wake_at=_iso(now),
        )


def _send_wake(store: JobStore, session_id: int, wake: Callable[[], None]) -> bool:
    """Sends the packet; a failure (a wrong address, a network that cannot
    broadcast) is notified once instead of failing the tick."""
    try:
        wake()
    except (OSError, ValueError) as e:
        logger.warning("GPU session #{}: Wake-on-LAN failed: {}", session_id, e)
        store.add_notice(
            f"GPU session #{session_id}: could not send the Wake-on-LAN packet "
            f"({type(e).__name__}: {e}). Check GPU_WOL_MAC and GPU_WOL_ADDRESS.",
            dedup_key=f"gpu_wake_failed:{session_id}",
        )
        return False
    logger.info("GPU session #{}: Wake-on-LAN sent", session_id)
    return True


def _seen_within(seen_at: str | None, now: datetime, within: timedelta) -> bool:
    return seen_at is not None and now - datetime.fromisoformat(seen_at) <= within


def _request(
    store: JobStore,
    session: dict[str, Any],
    now: datetime,
    config: GpuConfig,
    waiting: int,
    awake: bool,
    overdue: bool,
) -> None:
    session_id = int(session["id"])
    in_window = config.window.contains(now)
    if not (in_window or overdue):
        return
    if awake:
        if session["asked_at"] is None:
            store.add_notice(
                f"GPU session #{session_id}: {waiting} image(s) wait for the GPU "
                f"(deadline {_local(session['deadline'])}) and the PC is on. "
                "Use it now?",
                dedup_key=f"gpu_ask:{session_id}:{_iso(now)}",
                reply_markup=_buttons(session_id, "approve", "postpone"),
            )
            store.update_gpu_session(
                session_id,
                now=_iso(now),
                expected_state=SessionState.REQUESTED,
                asked_at=_iso(now),
            )
        return
    if config.wake is None:
        store.add_notice(
            f"GPU session #{session_id}: {waiting} image(s) wait for the GPU but "
            "the PC is off. Turn it on, or set GPU_WOL_MAC so the pipeline "
            "wakes it.",
            dedup_key=f"gpu_off:{session_id}",
        )
        return
    if not in_window:
        # Outside the window the PC may not even boot unattended, so a
        # deadline only notifies (see `reconcile`).
        return
    if not _send_wake(store, session_id, config.wake):
        return
    if not store.update_gpu_session(
        session_id,
        now=_iso(now),
        expected_state=SessionState.REQUESTED,
        state=SessionState.APPROVED,
        woken_at=_iso(now),
    ):
        return
    store.add_notice(
        f"GPU session #{session_id}: woke the PC to generate {waiting} image(s); "
        "it powers off once they are done.",
        dedup_key=f"gpu_woken:{session_id}",
    )


def _finish(
    store: JobStore, session: dict[str, Any], now: datetime, config: GpuConfig
) -> None:
    session_id = int(session["id"])
    if not store.update_gpu_session(
        session_id,
        now=_iso(now),
        expected_state=session["state"],
        state=SessionState.DONE,
        finished_at=_iso(now),
    ):
        return  # answered from Telegram meanwhile; the next tick finishes it
    if session["asked_at"] is not None:
        store.drop_unsent_notice(f"gpu_ask:{session_id}:{session['asked_at']}")
    logger.info("GPU session #{} done", session_id)
    if session["started_at"] is None:
        return
    generated = store.count_events_since("image_generated", session["started_at"])
    failed = store.count_events_since("image_failed", session["started_at"])
    text = f"GPU session #{session_id} done: {generated} image(s) generated"
    if failed:
        hours = config.failed_image_retry.total_seconds() / 3600
        text += (
            f", {failed} failed attempt(s); those images are tried again in "
            f"a later session, at most every {hours:g} h"
        )
    text += (
        ". The PC powers itself off."
        if session["woken_at"]
        else ". Its agent stops ComfyUI; the PC stays on."
    )
    store.add_notice(text, dedup_key=f"gpu_done:{session_id}")


# ---------------- decisions (Telegram buttons and commands) ----------------

_TRANSITIONS: dict[str, tuple[frozenset[SessionState], SessionState]] = {
    "approve": (
        frozenset({SessionState.REQUESTED, SessionState.POSTPONED}),
        SessionState.APPROVED,
    ),
    "postpone": (
        frozenset({SessionState.REQUESTED, SessionState.POSTPONED}),
        SessionState.POSTPONED,
    ),
    "pause": (
        frozenset({SessionState.APPROVED, SessionState.RUNNING}),
        SessionState.PAUSED,
    ),
    "resume": (frozenset({SessionState.PAUSED}), SessionState.RUNNING),
}


def decide(
    store: JobStore,
    session_id: int,
    action: str,
    by: str,
    postpone: timedelta,
    now: datetime | None = None,
) -> str:
    """Applies `action` (approve, postpone, pause, resume) to a session and
    returns the answer to show. An action its state does not allow (a
    second tap, an old button) changes nothing and says why."""
    now = now or datetime.now(timezone.utc)
    if action not in _TRANSITIONS:
        return f"GPU session #{session_id} does not exist."
    allowed, target = _TRANSITIONS[action]
    # A tick may move the session (approved -> running) between the read
    # and the write: read again and retry once.
    for _ in range(2):
        session = store.gpu_session(session_id)
        if session is None:
            return f"GPU session #{session_id} does not exist."
        state = SessionState(session["state"])
        if state not in allowed:
            return f"GPU session #{session_id} is {state}: nothing to {action}."
        fields: dict[str, Any] = {"state": target}
        if action == "postpone":
            fields["postponed_until"] = _iso(now + postpone)
        if action == "resume" and session["started_at"] is None:
            fields["state"] = SessionState.APPROVED
        if store.update_gpu_session(
            session_id, now=_iso(now), expected_state=state, **fields
        ):
            break
    else:
        return f"GPU session #{session_id} changed meanwhile; try again."
    logger.info("GPU session #{}: {} by {}", session_id, action, by)
    return {
        "approve": f"GPU session #{session_id} approved: images start as soon as "
        "ComfyUI answers.",
        "postpone": f"GPU session #{session_id} postponed until "
        f"{_local(fields.get('postponed_until', _iso(now)))}; asked again then.",
        "pause": f"GPU session #{session_id} paused: the image in progress "
        "finishes, the rest wait. /reanudar resumes it.",
        "resume": f"GPU session #{session_id} resumed.",
    }[action]


def button(store: JobStore, data: str, postpone: timedelta) -> str | None:
    """The answer to a `gpu:{id}:{action}` button, or None for any other."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != CALLBACK_PREFIX or not parts[1].isdigit():
        return None
    return decide(store, int(parts[1]), parts[2], "telegram", postpone)


def command(action: str, postpone: timedelta) -> Callable[[JobStore], str]:
    """`/pausa` and `/reanudar`: `action` on the open session."""

    def handler(store: JobStore) -> str:
        session = store.open_gpu_session()
        if session is None:
            return "No GPU session is open."
        return decide(store, int(session["id"]), action, "telegram", postpone)

    return handler


def status_line(store: JobStore) -> str | None:
    """`/estado`'s line about the open GPU session, if any."""
    session = store.open_gpu_session()
    if session is None:
        return None
    waiting = len(store.images_waiting_for_gpu())
    line = (
        f"GPU session #{session['id']}: {session['state']}, {waiting} image(s) waiting"
    )
    if session["state"] == SessionState.POSTPONED:
        line += f", until {_local(session['postponed_until'])}"
    return line + f", deadline {_local(session['deadline'])}"
