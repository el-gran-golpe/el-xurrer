from datetime import timedelta
from pathlib import Path

from ai_content_pipeline.jobs.drive_cadence import DriveCadence


class FakeSync:
    def __init__(self, fail_push: int = 0, fail_pull: bool = False) -> None:
        self.calls: list[str] = []
        self.pushed_only: list[set[Path] | None] = []
        self.fail_push = fail_push
        self.fail_pull = fail_pull

    def pull(self, dest):
        self.calls.append("pull")
        if self.fail_pull:
            raise RuntimeError("drive down")

    def push(self, src, only=None):
        self.calls.append("push")
        self.pushed_only.append(None if only is None else set(only))
        if self.fail_push:
            self.fail_push -= 1
            raise RuntimeError("drive down")


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _cadence(tmp_path, sync, clock):
    (tmp_path / "haru").mkdir()
    (tmp_path / "haru" / "persona.md").write_text("v1", encoding="utf-8")
    return DriveCadence(sync, tmp_path, timedelta(minutes=60), clock=clock)


def test_it_pulls_only_once_the_interval_has_passed(tmp_path):
    sync, clock = FakeSync(), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    cadence.after_tick()
    sync.calls.clear()

    clock.now = 59 * 60
    cadence.before_tick()
    assert sync.calls == []

    clock.now = 60 * 60
    cadence.before_tick()
    assert sync.calls == ["pull"]

    clock.now = 61 * 60
    cadence.before_tick()
    assert sync.calls == ["pull"]


def test_a_failed_pull_does_not_stop_the_tick(tmp_path):
    sync, clock = FakeSync(fail_pull=True), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    cadence.after_tick()
    clock.now = 3600

    cadence.before_tick()  # must not raise

    assert sync.calls == ["push", "pull"]


def test_the_first_tick_after_a_start_pushes_once(tmp_path):
    """A process that ended between writing a file and pushing it (a crash,
    a stall restart) leaves it local: the startup pull never deletes local
    files, so one push after the first tick uploads it."""
    sync, clock = FakeSync(), Clock()
    cadence = _cadence(tmp_path, sync, clock)

    cadence.after_tick()
    cadence.after_tick()

    assert sync.calls == ["push"]


def test_it_pushes_only_after_a_tick_that_changed_a_synced_file(tmp_path):
    sync, clock = FakeSync(), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    cadence.after_tick()
    sync.calls.clear()

    cadence.after_tick()
    assert sync.calls == []

    (tmp_path / "haru" / "story").mkdir()
    (tmp_path / "haru" / "story" / "config.json").write_text("{}", encoding="utf-8")
    cadence.after_tick()
    assert sync.calls == ["push"]

    cadence.after_tick()
    assert sync.calls == ["push"]


def test_generated_outputs_never_trigger_a_push(tmp_path):
    sync, clock = FakeSync(), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    cadence.after_tick()
    sync.calls.clear()
    outputs = tmp_path / "haru" / "meta" / "outputs"
    outputs.mkdir(parents=True)
    (outputs / "pic.jpeg").write_bytes(b"jpeg")

    cadence.after_tick()

    assert sync.calls == []


def test_a_failed_push_is_tried_again_after_the_next_tick(tmp_path):
    sync, clock = FakeSync(fail_push=1), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    (tmp_path / "haru" / "persona.md").write_text("v2 longer", encoding="utf-8")

    cadence.after_tick()
    cadence.after_tick()
    cadence.after_tick()

    assert sync.calls == ["push", "push"]


def test_a_pull_never_drops_changes_whose_push_failed(tmp_path):
    """Pushing first keeps a pull from overwriting, or hiding from the next
    push, what an earlier tick wrote but could not upload."""
    sync, clock = FakeSync(fail_push=1), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    (tmp_path / "haru" / "persona.md").write_text("v2 longer", encoding="utf-8")
    cadence.after_tick()  # push fails

    clock.now = 3600
    cadence.before_tick()

    assert sync.calls == ["push", "push", "pull"]


def test_no_pull_while_unpushed_changes_cannot_be_pushed(tmp_path):
    sync, clock = FakeSync(fail_push=2), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    (tmp_path / "haru" / "persona.md").write_text("v2 longer", encoding="utf-8")
    cadence.after_tick()  # push fails

    clock.now = 3600
    cadence.before_tick()  # push fails again: no pull over local changes

    assert sync.calls == ["push", "push"]


def test_after_the_first_push_only_the_files_a_tick_changed_are_pushed(tmp_path):
    """A full push uploads every local file that differs from Drive, so it
    would overwrite what the user edited on Drive since the last pull (and
    delete what they added there). The first push after a start stays full:
    the CLI pulled right before, and it is what uploads a file left local by
    a crash."""
    sync, clock = FakeSync(), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    cadence.after_tick()

    (tmp_path / "haru" / "story").mkdir()
    (tmp_path / "haru" / "story" / "config.json").write_text("{}", encoding="utf-8")
    cadence.after_tick()

    assert sync.pushed_only == [None, {Path("haru/story/config.json")}]


def test_a_tick_that_only_deleted_a_local_file_pushes_nothing(tmp_path):
    sync, clock = FakeSync(), Clock()
    cadence = _cadence(tmp_path, sync, clock)
    (tmp_path / "haru" / "notes.md").write_text("x", encoding="utf-8")
    cadence.after_tick()

    (tmp_path / "haru" / "notes.md").unlink()
    cadence.after_tick()

    assert sync.calls == ["push"]
