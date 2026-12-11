"""scripts/round/watch.sh in a throwaway git project with the inline runner (no leaders, no mail)."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

WATCH = Path(__file__).parents[2] / "scripts" / "round" / "watch.sh"


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "lineage.toml").write_text('runner = "inline"\n')
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "start"], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HC_", "HERDR_", "DR_", "LINEAGE_"))}
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env['PATH']}"
    return root, env


def finish(root, id_, stamp):
    out = root / ".worktrees" / f"dr-{id_}" / "output"
    out.mkdir(parents=True, exist_ok=True)
    (out / "DONE").write_text(f"{stamp}\n")


def watch(root, env):
    """One watcher run; None when it found nothing new and kept waiting."""
    try:
        r = subprocess.run(["bash", str(WATCH), "1"], cwd=root, env=env, capture_output=True, text=True,
                           timeout=4)
    except subprocess.TimeoutExpired:
        return None
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_a_finished_round_is_reported_once(project):
    root, env = project
    finish(root, "I7", "2026-11-11T09:59+01:00")
    assert watch(root, env).startswith("I7 done")
    assert watch(root, env) is None


def test_a_new_finish_after_a_tell_is_reported_even_if_the_watcher_missed_the_repair(project):
    """`round tell` removes DONE; when the lead finishes again before the coordinator restarts the
    watcher, the watcher never saw the round without DONE."""
    root, env = project
    finish(root, "I7", "2026-11-11T09:40+01:00")
    assert watch(root, env).startswith("I7 done")
    finish(root, "I7", "2026-11-11T09:59+01:00")
    assert watch(root, env).startswith("I7 done")


def _lock_pid(root):
    common = subprocess.run(["git", "-C", str(root), "rev-parse", "--absolute-git-dir"], capture_output=True,
                            text=True, check=True).stdout.strip()
    lock = Path(common) / "dr-watch.lock"
    for _ in range(40):
        if lock.exists() and lock.read_text().strip():
            return int(lock.read_text().strip())
        time.sleep(0.1)
    raise AssertionError("no watch lock")


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().split(")")[-1].split()[0] == "Z")


def test_a_watcher_with_a_live_parent_keeps_the_lock(project):
    root, env = project
    first = subprocess.Popen(["bash", str(WATCH), "1"], cwd=root, env=env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    try:
        _lock_pid(root)
        r = subprocess.run(["bash", str(WATCH), "1"], cwd=root, env=env, capture_output=True, text=True, timeout=4)
        assert r.returncode == 75
        assert first.poll() is None
    finally:
        first.kill()
        first.wait()


def test_an_orphaned_watcher_started_with_an_ampersand_is_taken_over(project):
    root, env = project
    subprocess.run(["bash", "-c", f"bash {WATCH} 1 >/dev/null 2>&1 & disown; sleep 0.5"], cwd=root, env=env, check=True)
    orphan = _lock_pid(root)
    try:
        assert watch(root, env) is None
        assert not _alive(orphan)
    finally:
        try:
            os.kill(orphan, 9)
        except ProcessLookupError:
            pass
