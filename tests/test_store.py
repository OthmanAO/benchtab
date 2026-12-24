import errno
import json
import os
import subprocess
import sys
import time

import pytest

from benchtab import store as store_module
from benchtab.store import Metric, Run, Store, StoreError, find_store, new_run_id, run_time, short_id

DAY = 86400


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "store")


def no_warnings(message):
    raise AssertionError(message)


def git(cwd, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)


# --- Saving and reading ---


def test_round_trip(store):
    run = Run(
        program="pgbench",
        command=["pgbench", "-c", "4", "caf\udce9"],  # an argument that is not valid UTF-8
        params={"c": "4"},
        metrics={"tps": Metric(16212.4), "latency average": Metric(0.247, "ms", count=2)},
        status="failed",
        exit_code=3,
        capture_incomplete=["output_truncated"],
    )
    store.save(run, {"stdout": b"tps = 1\xff\n", "diff": b""}, {"PATH": "/bin"})
    assert list(store.iter_runs(no_warnings)) == [run]
    assert store.read_blob(run.id, "stdout") == b"tps = 1\xff\n"
    assert store.read_blob(run.id, "diff") == b""
    assert store.read_blob(run.id, "stderr") is None
    assert json.loads(store.read_blob(run.id, "env.json")) == {"PATH": "/bin"}


def test_nothing_secret_reaches_disk(store):
    store.add_redactions(["license"])
    run = Run(command=["sysbench", "--mysql-password=hunter2"], params={"license": "hunter2"})
    folder = store.save(run, env={"API_TOKEN": "hunter2"})
    assert b"hunter2" not in (folder / "run.json").read_bytes() + store.read_blob(run.id, "env.json")


def test_run_folder_is_private(store):
    assert store.save(Run()).stat().st_mode & 0o077 == 0


def test_failed_save_leaves_nothing(store, monkeypatch):
    def full(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store_module.os, "rename", full)
    with pytest.raises(StoreError, match="No space left"):
        store.save(Run(), {"stdout": b"x"})
    assert os.listdir(store.runs) == []


def test_same_id_never_overwrites(store):
    run = Run(note="first")
    store.save(run)
    with pytest.raises(StoreError):
        store.save(Run(id=run.id, note="second"))
    assert store.load(run.id).note == "first"


def test_only_stale_temp_folders_are_swept(store):
    store.save(Run())
    old, fresh = store.runs / ".tmp-old", store.runs / ".tmp-fresh"
    old.mkdir(), fresh.mkdir()
    os.utime(old, (time.time() - 7200,) * 2)
    store.save(Run())
    assert not old.exists() and fresh.exists()
    assert len(store.ids()) == 2


def test_unreadable_runs_are_skipped_with_a_warning(store):
    good = Run()
    store.save(good)
    for text in ("{", "[]", '{"schema_version": 99}', '{"schema_version": 1, "metrics": {"x": 1}}', "{}"):
        folder = store.runs / new_run_id()
        folder.mkdir()
        (folder / "run.json").write_text(text)
    (store.runs / new_run_id()).mkdir()
    warnings = []
    assert list(store.iter_runs(warnings.append)) == [good]
    assert len(warnings) == 6 and any("schema 99" in w for w in warnings)


def test_fields_from_a_newer_release_are_ignored(store):
    run = Run()
    path = store.save(run) / "run.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "added_later": 1}))
    assert store.load(run.id) == run


# --- Parallel writers ---


def run_in_parallel(code, args_list):
    procs = [subprocess.Popen([sys.executable, "-c", code, *map(str, args)]) for args in args_list]
    assert [p.wait(timeout=60) for p in procs] == [0] * len(procs)


def test_twenty_parallel_writers(store):
    code = (
        "import sys; from benchtab.store import *; s = Store(sys.argv[1])\n"
        "for i in range(5): s.save(Run(note=sys.argv[2]), {'stdout': b'x' * 100000})"
    )
    run_in_parallel(code, [(store.path, n) for n in range(20)])
    notes = [r.note for r in store.iter_runs(no_warnings)]
    assert sorted(notes) == sorted(str(n) for n in range(20) for _ in range(5))
    assert not list(store.runs.glob(".tmp-*"))


def test_parallel_alias_updates_lose_nothing(store):
    code = (
        "import sys; from benchtab.store import Store; s = Store(sys.argv[1])\n"
        "for i in range(10): s.update_aliases({f'{sys.argv[2]}-{i}': 'x'})"
    )
    run_in_parallel(code, [(store.path, n) for n in range(20)])
    assert len(store.load_aliases()) == 200


def test_damaged_shared_file_is_reported_and_kept(store):
    store.update_aliases({"a": "b"})
    (store.path / "aliases.json").write_text("{oops")
    with pytest.raises(StoreError, match="aliases.json"):
        store.update_aliases({"c": "d"})
    assert (store.path / "aliases.json").read_text() == "{oops"


# --- Ids ---


def test_ids_sort_by_time_and_keep_it():
    ids = [new_run_id(1_700_000_000 + n) for n in range(5)]
    assert ids == sorted(ids)
    assert run_time(ids[3]) == 1_700_000_003
    assert len({new_run_id(1_700_000_000) for _ in range(1000)}) == 1000


def test_resolve(store):
    ids = [new_run_id(1_700_000_000 + n) for n in range(3)]
    for run_id in ids:
        store.save(Run(id=run_id))
    assert store.resolve("last") == ids[2]
    assert store.resolve("last~2") == ids[0]
    assert store.resolve(short_id(ids[1])) == ids[1]
    assert store.resolve(ids[1].lower()) == ids[1]
    with pytest.raises(StoreError, match="matches 3 runs"):
        store.resolve(ids[0][:6])
    for ref in ("last~3", "", "../x", "zzzzzzz"):
        with pytest.raises(StoreError, match="no run matches"):
            store.resolve(ref)


# --- Removing and cleaning up ---


def test_remove_and_restore(store):
    run = Run(note="keep me")
    store.save(run, {"stdout": b"x"})
    store.remove(run.id)
    assert store.ids() == [] and store.resolve("last", trashed=True) == run.id
    store.restore(run.id)
    assert store.load(run.id) == run and store.read_blob(run.id, "stdout") == b"x"
    with pytest.raises(StoreError):
        store.restore(run.id)


def test_empty_trash_deletes_only_what_was_confirmed(store):
    kept, shown, later = Run(), Run(), Run()
    for run in (kept, shown, later):
        store.save(run)
    store.remove(shown.id)
    confirmed = store.trash_sizes()
    assert list(confirmed) == [shown.id] and confirmed[shown.id] > 0
    store.remove(later.id)
    store.empty_trash([*confirmed, kept.id])
    assert store.trashed_ids() == [later.id] and store.ids() == [kept.id]


def test_drop_output_keeps_everything_else(store):
    now = time.time()
    old, recent = Run(id=new_run_id(now - 100 * DAY)), Run(id=new_run_id(now - DAY))
    for run in (old, recent):
        store.save(run, {"stdout": b"out", "stderr": b"err", "diff": b"d"}, {"PATH": "/bin"})
    sizes = store.old_output_sizes(90 * DAY)
    assert list(sizes) == [old.id]
    store.drop_output(sizes)
    assert store.load(old.id) == old
    assert store.read_blob(old.id, "stdout") is None and store.read_blob(old.id, "diff") == b"d"
    assert store.read_blob(recent.id, "stdout") == b"out"
    assert store.old_output_sizes(90 * DAY) == {}


# --- Finding the store ---


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("BENCHTAB_DIR", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)


def test_one_store_per_repository(tmp_path):
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    git(repo, "init", "-q")
    expected = (repo / ".git" / "benchtab").resolve()
    assert find_store(cwd=repo) == (expected, None), "works before the first commit"
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    git(repo, "worktree", "add", "-q", str(tmp_path / "tree"))
    assert find_store(cwd=repo / "sub") == (expected, None)
    assert find_store(cwd=tmp_path / "tree") == (expected, None)
    Store(expected).save(Run())
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True)
    assert status.stdout == "", "saving a run never makes the repository dirty"


def test_outside_git(tmp_path):
    inner = tmp_path / "a" / "b"
    inner.mkdir(parents=True)
    assert find_store(cwd=inner) == ((inner / ".benchtab").resolve(), None)
    (tmp_path / ".benchtab").mkdir()
    assert find_store(cwd=inner) == ((tmp_path / ".benchtab").resolve(), None)


def test_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHTAB_DIR", str(tmp_path / "env"))
    assert find_store(cwd=tmp_path)[0] == (tmp_path / "env").resolve()
    assert find_store("flag", cwd=tmp_path)[0] == (tmp_path / "flag").resolve()


def test_git_problems_are_reported(tmp_path, monkeypatch):
    (tmp_path / ".git").write_text("gitdir: /nowhere")
    path, warning = find_store(cwd=tmp_path)
    assert path == (tmp_path / ".benchtab").resolve()
    assert "git could not read this repository" in warning
    monkeypatch.setenv("PATH", "")
    assert "git was not found" in find_store(cwd=tmp_path)[1]


def test_a_note_changes_nothing_else(tmp_path):
    store = Store(tmp_path)
    run = Run(params={"threads": "8"}, note="old")
    store.save(run, blobs={"stdout": b"x"})
    path = store.runs / run.id / "run.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "from_the_future": 1}))
    store.set_note(run.id, "new token=hunter2")
    data = json.loads(path.read_text())
    assert (data["note"], data["from_the_future"], data["params"]) == ("new token=<redacted>", 1, {"threads": "8"})
    assert sorted(f.name for f in path.parent.iterdir()) == ["run.json", "stdout.gz"]


def test_an_unusable_folder_is_noticed_early(tmp_path):
    (tmp_path / "file").write_text("")
    with pytest.raises(StoreError, match="can't store runs"):
        Store(tmp_path / "file" / "store").check_writable()
    store = Store(tmp_path / "new")
    store.check_writable()
    assert store.ids() == [] and list(store.runs.iterdir()) == []
