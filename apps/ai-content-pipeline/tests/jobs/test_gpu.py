from datetime import datetime, timedelta, timezone

import pytest

from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.jobs import gpu
from ai_content_pipeline.jobs.gpu import GpuConfig, GpuWindow, SessionState
from ai_content_pipeline.jobs.store import JobEventKind, JobStore, JobType

WEEK = "2026-10-12"
# Wednesday 2026-10-07, local time: inside the default window at 01:00 and
# 08:00, outside it at 03:00. Images are for the week after, so the default
# deadline (Sunday 12:00) is still ahead.
IN_WINDOW = datetime(2026, 10, 7, 8, 0).astimezone()
OUT_OF_WINDOW = datetime(2026, 10, 7, 3, 0).astimezone()


def _image_id(name: str = "a", week: str = WEEK) -> str:
    return f"generate_image:haru:meta:{week}/day_1/{name}_0.jpeg"


@pytest.fixture
def store(tmp_path):
    store = JobStore(tmp_path / "state.db")
    yield store
    store.close()


class _Wake:
    def __init__(self, error: Exception | None = None):
        self.calls = 0
        self.error = error

    def __call__(self):
        self.calls += 1
        if self.error is not None:
            raise self.error


def _config(wake=None, window="00:00-02:00 07:00-24:00") -> GpuConfig:
    return GpuConfig(
        window=GpuWindow.parse(window),
        deadline_margin=timedelta(hours=12),
        postpone=timedelta(minutes=120),
        host_seen_within=timedelta(minutes=5),
        wake_timeout=timedelta(minutes=20),
        failed_image_retry=timedelta(hours=6),
        wake=wake,
    )


def _waiting_image(store: JobStore, name: str = "a", week: str = WEEK) -> str:
    job_id = _image_id(name, week)
    store.create(job_id, JobType.GENERATE_IMAGE, "haru", Platform.META, "h")
    return job_id


def _event(store: JobStore, job_id: str, kind: JobEventKind) -> None:
    store.record_event(
        "run1", job_id, JobType.GENERATE_IMAGE, "haru", Platform.META, WEEK, kind
    )


def _session(store: JobStore) -> dict:
    session = store.open_gpu_session() or store.last_finished_gpu_session()
    assert session is not None
    return session


def _texts(store: JobStore) -> list[str]:
    return [notice["text"] for notice in store.unsent_notices()]


def _callbacks(store: JobStore) -> list[list[str]]:
    return [
        [
            button["callback_data"]
            for button in notice["reply_markup"]["inline_keyboard"][0]
        ]
        for notice in store.unsent_notices()
        if notice["reply_markup"]
    ]


# ---------------- window ----------------


def test_the_default_window_leaves_out_the_night_hours():
    window = GpuWindow.parse("00:00-02:00 07:00-24:00")

    assert window.contains(datetime(2026, 10, 7, 1, 59).astimezone())
    assert not window.contains(datetime(2026, 10, 7, 2, 0).astimezone())
    assert not window.contains(OUT_OF_WINDOW)
    assert window.contains(datetime(2026, 10, 7, 23, 59).astimezone())


def test_a_window_can_name_its_days():
    window = GpuWindow.parse("mon-fri 00:00-02:00; sat,sun 00:00-24:00")

    assert window.contains(datetime(2026, 10, 10, 15, 0).astimezone())  # Saturday
    assert not window.contains(datetime(2026, 10, 7, 15, 0).astimezone())  # Wednesday
    assert window.contains(datetime(2026, 10, 7, 1, 0).astimezone())


def test_an_empty_window_is_always_open():
    assert GpuWindow.parse("").contains(OUT_OF_WINDOW)


@pytest.mark.parametrize(
    "spec", ["25:00-26:00", "mon", "xyz 01:00-02:00", "02:00-01:00", "1:00-2:00", ";"]
)
def test_an_invalid_window_is_refused(spec):
    with pytest.raises(ValueError, match="GPU window"):
        GpuWindow.parse(spec)


# ---------------- Wake-on-LAN and deadline ----------------


def test_the_magic_packet_repeats_the_mac_sixteen_times(monkeypatch):
    sent = []

    class FakeSocket:
        def __init__(self, *args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def setsockopt(self, *args):
            pass

        def sendto(self, packet, address):
            sent.append((packet, address))

    monkeypatch.setattr(gpu.socket, "socket", FakeSocket)

    gpu.send_magic_packet("AA:BB:CC:DD:EE:FF", "192.168.1.255")

    ((packet, address),) = sent
    assert address == ("192.168.1.255", 9)
    assert packet == b"\xff" * 6 + bytes.fromhex("aabbccddeeff") * 16


def test_a_malformed_mac_is_refused():
    with pytest.raises(ValueError, match="not a MAC address"):
        gpu.send_magic_packet("aa:bb")


def test_the_deadline_is_the_earliest_week_minus_the_margin():
    deadline = gpu.deadline_for(
        [_image_id("a", "2026-10-19"), _image_id("b", WEEK)],
        timedelta(hours=12),
        IN_WINDOW,
    )

    assert deadline == datetime(2026, 10, 11, 12, 0).astimezone()


# ---------------- requesting a session ----------------


def test_no_session_is_opened_while_no_image_waits(store):
    gpu.reconcile(store, IN_WINDOW, _config(), comfy_up=False)

    assert store.open_gpu_session() is None


def test_a_pc_that_is_off_is_woken_without_asking(store):
    _waiting_image(store)
    wake = _Wake()

    gpu.reconcile(store, IN_WINDOW, _config(wake), comfy_up=False)

    session = _session(store)
    assert wake.calls == 1
    assert session["state"] == SessionState.APPROVED
    assert session["woken_at"] is not None
    assert _texts(store) == [
        f"GPU session #{session['id']}: woke the PC to generate 1 image(s); it "
        "powers off once they are done."
    ]


def test_a_pc_that_is_off_is_not_woken_outside_the_window(store):
    _waiting_image(store)
    wake = _Wake()

    gpu.reconcile(store, OUT_OF_WINDOW, _config(wake), comfy_up=False)

    assert wake.calls == 0
    assert _session(store)["state"] == SessionState.REQUESTED
    assert _texts(store) == []


def test_without_wake_on_lan_a_pc_that_is_off_is_notified_once(store):
    _waiting_image(store)

    for _ in range(2):
        gpu.reconcile(store, IN_WINDOW, _config(), comfy_up=False)

    (text,) = _texts(store)
    assert "the PC is off" in text and "GPU_WOL_MAC" in text


@pytest.mark.parametrize("how", ["heartbeat", "comfyui"])
def test_a_pc_that_is_on_is_asked_once_before_it_is_used(store, how):
    _waiting_image(store)
    if how == "heartbeat":
        store.record_heartbeat(gpu.HOST_HEARTBEAT, now=gpu._iso(IN_WINDOW))
    wake = _Wake()

    for _ in range(2):
        gpu.reconcile(store, IN_WINDOW, _config(wake), comfy_up=how == "comfyui")

    session = _session(store)
    assert wake.calls == 0
    assert session["state"] == SessionState.REQUESTED
    (text,) = _texts(store)
    assert "the PC is on. Use it now?" in text
    assert _callbacks(store) == [
        [f"gpu:{session['id']}:approve", f"gpu:{session['id']}:postpone"]
    ]


def test_an_old_heartbeat_does_not_count_as_on(store):
    _waiting_image(store)
    store.record_heartbeat(
        gpu.HOST_HEARTBEAT, now=gpu._iso(IN_WINDOW - timedelta(minutes=6))
    )
    wake = _Wake()

    gpu.reconcile(store, IN_WINDOW, _config(wake), comfy_up=False)

    assert wake.calls == 1


def test_a_postponed_session_is_asked_again_once_the_delay_passes(store):
    _waiting_image(store)
    store.record_heartbeat(gpu.HOST_HEARTBEAT, now=gpu._iso(IN_WINDOW))
    gpu.reconcile(store, IN_WINDOW, _config(), comfy_up=False)
    session_id = _session(store)["id"]
    gpu.decide(store, session_id, "postpone", "cli", timedelta(minutes=120), IN_WINDOW)

    later = IN_WINDOW + timedelta(minutes=60)
    store.record_heartbeat(gpu.HOST_HEARTBEAT, now=gpu._iso(later))
    gpu.reconcile(store, later, _config(), comfy_up=False)
    assert len(_texts(store)) == 1

    after = IN_WINDOW + timedelta(minutes=121)
    store.record_heartbeat(gpu.HOST_HEARTBEAT, now=gpu._iso(after))
    gpu.reconcile(store, after, _config(), comfy_up=False)
    assert len(_texts(store)) == 2
    assert _session(store)["state"] == SessionState.REQUESTED


def test_past_the_deadline_a_pc_that_is_on_is_asked_even_outside_the_window(store):
    _waiting_image(store, week="2026-10-05")  # deadline 2026-10-04 12:00
    store.record_heartbeat(gpu.HOST_HEARTBEAT, now=gpu._iso(OUT_OF_WINDOW))

    gpu.reconcile(store, OUT_OF_WINDOW, _config(), comfy_up=False)

    texts = _texts(store)
    assert any("Use it now?" in text for text in texts)
    assert any("its deadline" in text and "has passed" in text for text in texts)


def test_past_the_deadline_a_pc_that_is_off_is_still_not_woken_outside_the_window(
    store,
):
    _waiting_image(store, week="2026-10-05")
    wake = _Wake()

    for _ in range(2):
        gpu.reconcile(store, OUT_OF_WINDOW, _config(wake), comfy_up=False)

    assert wake.calls == 0
    (text,) = _texts(store)
    assert "1 image(s) still wait and its deadline" in text


def test_a_woken_pc_whose_comfyui_never_answers_is_notified_once(store):
    _waiting_image(store)
    gpu.reconcile(store, IN_WINDOW, _config(_Wake()), comfy_up=False)

    for minutes in (10, 21, 40):
        gpu.reconcile(
            store, IN_WINDOW + timedelta(minutes=minutes), _config(_Wake()), False
        )

    assert sum("ComfyUI does not answer yet" in text for text in _texts(store)) == 1


def test_a_lost_wake_packet_is_sent_again_while_the_pc_does_not_check_in(store):
    _waiting_image(store)
    wake = _Wake()
    gpu.reconcile(store, IN_WINDOW, _config(wake), comfy_up=False)
    woken_at = _session(store)["woken_at"]

    for minutes in (10, 21, 30, 42):
        gpu.reconcile(
            store, IN_WINDOW + timedelta(minutes=minutes), _config(wake), False
        )

    session = _session(store)
    assert wake.calls == 3  # at 0, 21 and 42 minutes
    assert session["woken_at"] == woken_at  # the agent compares the boot with it
    assert session["last_wake_at"] == gpu._iso(IN_WINDOW + timedelta(minutes=42))
    assert session["state"] == SessionState.APPROVED


def test_a_woken_pc_that_checked_in_is_not_woken_again(store):
    _waiting_image(store)
    wake = _Wake()
    gpu.reconcile(store, IN_WINDOW, _config(wake), comfy_up=False)
    later = IN_WINDOW + timedelta(minutes=21)
    store.record_heartbeat(gpu.HOST_HEARTBEAT, now=gpu._iso(later))

    gpu.reconcile(store, later, _config(wake), comfy_up=False)

    assert wake.calls == 1
    (text,) = [t for t in _texts(store) if "does not answer yet" in t]
    assert "Its agent checked in: check that it can start ComfyUI." in text


def test_a_woken_pc_is_not_woken_again_outside_the_window(store):
    _waiting_image(store)
    wake = _Wake()
    gpu.reconcile(
        store, datetime(2026, 10, 7, 1, 30).astimezone(), _config(wake), False
    )

    gpu.reconcile(store, OUT_OF_WINDOW, _config(wake), comfy_up=False)

    assert wake.calls == 1


def test_a_failing_wake_is_notified_once_and_the_session_stays_requested(store):
    _waiting_image(store)
    wake = _Wake(OSError("Network is unreachable"))

    for minutes in (0, 15):
        gpu.reconcile(
            store, IN_WINDOW + timedelta(minutes=minutes), _config(wake), False
        )

    session = _session(store)
    assert wake.calls == 2
    assert session["state"] == SessionState.REQUESTED
    assert session["woken_at"] is None
    assert _texts(store) == [
        f"GPU session #{session['id']}: could not send the Wake-on-LAN packet "
        "(OSError: Network is unreachable). Check GPU_WOL_MAC and GPU_WOL_ADDRESS."
    ]


# ---------------- running ----------------


def test_an_approved_session_starts_running_once_comfyui_answers(store):
    _waiting_image(store)
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW + timedelta(days=4)))
    gpu.decide(store, session_id, "approve", "cli", timedelta(minutes=1))

    assert not gpu.start_generating(store, IN_WINDOW, comfy_up=False)
    assert gpu.start_generating(store, IN_WINDOW, comfy_up=True)

    session = _session(store)
    assert session["state"] == SessionState.RUNNING
    assert session["started_at"] == gpu._iso(IN_WINDOW)
    assert _texts(store) == [
        f"GPU session #{session_id} started: 1 image(s) to generate."
    ]
    assert _callbacks(store) == [[f"gpu:{session_id}:pause"]]
    assert gpu.may_generate(store)


@pytest.mark.parametrize("state", ["requested", "postponed", "paused"])
def test_no_image_is_generated_in_a_session_that_is_not_running(store, state):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))
    store.update_gpu_session(session_id, state=state)

    assert not gpu.start_generating(store, IN_WINDOW, comfy_up=True)
    assert not gpu.may_generate(store)


def test_without_a_session_no_image_is_generated(store):
    assert not gpu.start_generating(store, IN_WINDOW, comfy_up=True)
    assert not gpu.may_generate(store)


def _pause_while_reading_images(store: JobStore, monkeypatch, images: list[str]):
    """A Pause tap that lands between the tick's read of the session and its
    write, as the Telegram bot thread can."""
    read = store.images_waiting_for_gpu

    def pausing(failed_since=None):
        session = store.open_gpu_session()
        assert session is not None
        gpu.decide(store, session["id"], "pause", "telegram", timedelta(minutes=1))
        read(failed_since)
        return images

    monkeypatch.setattr(store, "images_waiting_for_gpu", pausing)


def test_a_pause_that_lands_while_a_session_starts_is_kept(store, monkeypatch):
    _waiting_image(store)
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW + timedelta(days=4)))
    gpu.decide(store, session_id, "approve", "cli", timedelta(minutes=1))
    _pause_while_reading_images(store, monkeypatch, [_image_id()])

    assert not gpu.start_generating(store, IN_WINDOW, comfy_up=True)

    assert _session(store)["state"] == SessionState.PAUSED
    assert _texts(store) == []


def test_a_pause_that_lands_while_a_session_ends_is_kept(store, monkeypatch):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))
    store.update_gpu_session(
        session_id, state="running", started_at=gpu._iso(IN_WINDOW)
    )
    _pause_while_reading_images(store, monkeypatch, [])

    gpu.reconcile(store, IN_WINDOW, _config(), comfy_up=True)

    assert _session(store)["state"] == SessionState.PAUSED
    assert _texts(store) == []


def test_a_decision_retries_once_when_a_tick_moved_the_session(store, monkeypatch):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))
    store.update_gpu_session(session_id, state="approved")
    read = store.gpu_session
    calls = []

    def read_then_start(session_id):
        row = read(session_id)
        if not calls:  # the tick starts it right after this read
            store.update_gpu_session(
                session_id, state="running", started_at=gpu._iso(IN_WINDOW)
            )
        calls.append(row["state"])
        return row

    monkeypatch.setattr(store, "gpu_session", read_then_start)

    message = gpu.decide(store, session_id, "pause", "telegram", timedelta(minutes=1))

    assert calls == ["approved", "running"]
    assert "paused" in message
    assert read(session_id)["state"] == SessionState.PAUSED


# ---------------- done ----------------


@pytest.mark.parametrize(
    ("woken", "ending"),
    [
        (True, "The PC powers itself off."),
        (False, "Its agent stops ComfyUI; the PC stays on."),
    ],
)
def test_a_session_is_done_once_no_image_waits(store, woken, ending):
    job_id = _waiting_image(store)
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))
    store.update_gpu_session(
        session_id,
        state="running",
        started_at=gpu._iso(IN_WINDOW),
        woken_at=gpu._iso(IN_WINDOW) if woken else None,
    )
    store.mark_done(job_id)
    _event(store, job_id, JobEventKind.IMAGE_GENERATED)

    gpu.reconcile(store, IN_WINDOW, _config(), comfy_up=True)

    session = _session(store)
    assert session["state"] == SessionState.DONE
    assert _texts(store) == [
        f"GPU session #{session_id} done: 1 image(s) generated. {ending}"
    ]


def test_a_session_that_never_ran_ends_quietly_and_drops_its_question(store):
    job_id = _waiting_image(store)
    store.record_heartbeat(gpu.HOST_HEARTBEAT, now=gpu._iso(IN_WINDOW))
    gpu.reconcile(store, IN_WINDOW, _config(), comfy_up=False)
    store.mark_done(job_id)  # e.g. a manual `jobs run` generated it

    gpu.reconcile(store, IN_WINDOW, _config(), comfy_up=False)

    assert _session(store)["state"] == SessionState.DONE
    assert _texts(store) == []


def test_an_image_that_just_failed_does_not_keep_or_open_a_session(store):
    # Failure events are stamped with the real clock: reconcile around it.
    now = datetime.now(timezone.utc)
    failing = _waiting_image(store, "failing")
    session_id = store.create_gpu_session(gpu._iso(now))
    store.update_gpu_session(
        session_id, state="running", started_at=gpu._iso(now - timedelta(minutes=5))
    )
    _event(store, failing, JobEventKind.IMAGE_FAILED)
    store.mark_failed(failing, "boom")
    config = _config(window="")

    gpu.reconcile(store, now, config, comfy_up=True)
    (text,) = _texts(store)
    assert (
        "0 image(s) generated, 1 failed attempt(s); those images are tried again "
        "in a later session, at most every 6 h"
    ) in text

    # The next tick re-enqueues it as pending: on its own, no new session yet.
    store.create(failing, JobType.GENERATE_IMAGE, "haru", Platform.META, "h")
    gpu.reconcile(store, now + timedelta(hours=1), config, comfy_up=True)
    assert store.open_gpu_session() is None

    # ...but it does once the failure is older than the retry delay, so it is
    # not stranded until other images happen to need the GPU.
    gpu.reconcile(store, now + timedelta(hours=7), config, comfy_up=True)
    assert store.open_gpu_session() is not None


# ---------------- decisions ----------------


def test_postponing_sets_when_to_ask_again(store):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))

    message = gpu.decide(
        store, session_id, "postpone", "telegram", timedelta(minutes=120), IN_WINDOW
    )

    session = _session(store)
    assert session["state"] == SessionState.POSTPONED
    assert session["postponed_until"] == gpu._iso(IN_WINDOW + timedelta(minutes=120))
    assert message.startswith(f"GPU session #{session_id} postponed until")


@pytest.mark.parametrize(
    ("started", "resumed_to"), [(True, "running"), (False, "approved")]
)
def test_pausing_and_resuming(store, started, resumed_to):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))
    store.update_gpu_session(
        session_id,
        state="running" if started else "approved",
        started_at=gpu._iso(IN_WINDOW) if started else None,
    )

    paused = gpu.decide(store, session_id, "pause", "telegram", timedelta(minutes=1))
    assert _session(store)["state"] == SessionState.PAUSED
    assert "paused" in paused and "/reanudar" in paused

    gpu.decide(store, session_id, "resume", "telegram", timedelta(minutes=1))
    assert _session(store)["state"] == resumed_to


def test_an_action_the_state_does_not_allow_changes_nothing(store):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))

    message = gpu.decide(store, session_id, "pause", "telegram", timedelta(minutes=1))

    assert message == f"GPU session #{session_id} is requested: nothing to pause."
    assert _session(store)["state"] == SessionState.REQUESTED
    assert gpu.decide(store, 99, "approve", "telegram", timedelta(minutes=1)) == (
        "GPU session #99 does not exist."
    )


def test_a_gpu_button_is_answered_and_other_buttons_are_left_alone(store):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))

    answer = gpu.button(store, f"gpu:{session_id}:approve", timedelta(minutes=1))

    assert answer is not None and "approved" in answer
    assert gpu.button(store, "approval:1:approve", timedelta(minutes=1)) is None
    assert gpu.button(store, "gpu:x:approve", timedelta(minutes=1)) is None


def test_the_pause_command_acts_on_the_open_session(store):
    pause = gpu.command("pause", timedelta(minutes=1))
    assert pause(store) == "No GPU session is open."

    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))
    store.update_gpu_session(
        session_id, state="running", started_at=gpu._iso(IN_WINDOW)
    )

    assert "paused" in pause(store)
    assert _session(store)["state"] == SessionState.PAUSED


def test_the_status_line_shows_the_open_session(store):
    assert gpu.status_line(store) is None
    _waiting_image(store)
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))

    line = gpu.status_line(store)

    assert line is not None
    assert line.startswith(f"GPU session #{session_id}: requested, 1 image(s) waiting")


# ---------------- store ----------------


def test_only_one_session_is_open_at_a_time(store):
    store.create_gpu_session(gpu._iso(IN_WINDOW))

    with pytest.raises(RuntimeError, match="already open"):
        store.create_gpu_session(gpu._iso(IN_WINDOW))


def test_a_session_update_can_require_the_state_it_read(store):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))

    assert not store.update_gpu_session(
        session_id, expected_state="approved", state="running"
    )
    assert store.update_gpu_session(
        session_id, expected_state="requested", state="approved"
    )
    assert _session(store)["state"] == SessionState.APPROVED


def test_an_unknown_session_field_is_refused(store):
    session_id = store.create_gpu_session(gpu._iso(IN_WINDOW))

    with pytest.raises(ValueError, match="Unknown GPU session fields"):
        store.update_gpu_session(session_id, id=5)
