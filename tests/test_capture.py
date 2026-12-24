import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile

import pytest

from benchtab import capture
from benchtab.capture import CaptureError, gather
from benchtab.store import Run, Store


@pytest.fixture(autouse=True)
def plain_git(monkeypatch, tmp_path_factory):
    """No personal git settings, and none of the variables set inside a git hook."""
    for name in [n for n in os.environ if n.startswith(("GIT_", "BENCHTAB_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_repo(path, **files):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    for name, text in (files or {"a.c": "int a;\n"}).items():
        (path / name).write_text(text)
    git(path, "add", "-A")
    git(path, "commit", "-qm", "first")
    return path


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo", **{"a.c": "int a;\n", "b.c": "int b;\n"})


def untracked(facts):
    return {f["path"]: f for f in json.loads(facts.blobs["untracked.json"])["files"]}


def stored(facts):
    with tarfile.open(fileobj=io.BytesIO(facts.blobs["untracked.tar"])) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}


# --- Git ---------------------------------------------------------------------


def test_clean_repo(repo):
    facts = gather(repo, "")
    assert facts.code == {"sha": git(repo, "rev-parse", "HEAD"), "branch": "main", "dirty": False, "untracked": 0}
    assert (facts.blobs, facts.incomplete, facts.warnings) == ({}, [], [])


def test_a_stored_run_rebuilds_the_code(repo, tmp_path):
    """The point of recording code: commit + diff + untracked files give back the same tree."""
    (repo / "a.c").write_text("int a = 2;\n")
    (repo / "b.c").unlink()
    (repo / "staged.c").write_text("int s;\n")
    git(repo, "add", "staged.c")
    (repo / "src dir").mkdir()
    (repo / "src dir" / "né w.c").write_text("int n;\n")
    sub = repo / "src dir"
    facts = gather(sub, "")  # started from a subfolder, still the whole repository
    store = Store(tmp_path / "store")
    run = Run(code=facts.code, capture_incomplete=facts.incomplete)
    store.save(run, facts.blobs, facts.env)

    copy = tmp_path / "copy"
    git(tmp_path, "clone", "-q", str(repo), str(copy))
    git(copy, "checkout", "-q", store.load(run.id).code["sha"])
    subprocess.run(["git", "apply"], cwd=copy, input=store.read_blob(run.id, "diff"), check=True)
    with tarfile.open(fileobj=io.BytesIO(store.read_blob(run.id, "untracked.tar"))) as tar:
        for member in tar.getmembers():
            (copy / member.name).parent.mkdir(exist_ok=True)
            (copy / member.name).write_bytes(tar.extractfile(member).read())

    def tree(root):
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file() and ".git" not in p.parts}

    assert tree(copy) == tree(repo)
    assert facts.code["dirty"] is True and facts.code["untracked"] == 1


def test_untracked_files_alone_are_not_dirty(repo):
    (repo / "results.txt").write_text("x")
    code = gather(repo, "").code
    assert (code["dirty"], code["untracked"]) == (False, 1)


def test_personal_git_settings_do_not_change_the_diff(repo):
    (repo / "a.c").write_text("int a = 2;\n")
    before = gather(repo, "").blobs["diff"]
    for key, value in {"color.ui": "always", "diff.noprefix": "true", "diff.external": "false",
                       "status.showUntrackedFiles": "no", "diff.mnemonicPrefix": "true"}.items():  # fmt: skip
        git(repo, "config", key, value)
    (repo / "new.c").write_text("x")
    after = gather(repo, "")
    assert after.blobs["diff"] == before and after.code["untracked"] == 1


def test_looking_at_a_clean_repository_writes_nothing(repo):
    os.utime(repo / "b.c", (1, 1))  # git status would normally refresh the index here
    index = (repo / ".git" / "index").read_bytes()
    gather(repo, "")
    assert (repo / ".git" / "index").read_bytes() == index


def test_no_commits_yet(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "staged.c").write_text("1")
    git(tmp_path, "add", "staged.c")
    (tmp_path / "new.c").write_text("2")
    facts = gather(tmp_path, "")
    assert facts.code == {"sha": None, "branch": "main", "dirty": None, "untracked": 2}
    assert stored(facts) == {"staged.c": b"1", "new.c": b"2"}


def test_outside_git(tmp_path):
    (tmp_path / "private.txt").write_text("x")
    facts = gather(tmp_path, "")
    assert facts.code == {"sha": None, "dirty": None}
    assert (facts.blobs, facts.warnings) == ({}, [])


def test_broken_or_missing_git_never_stops_the_run(repo, tmp_path, monkeypatch):
    (repo / ".git" / "HEAD").write_text("garbage")
    facts = gather(repo, "")
    assert facts.code["sha"] is None and "does not recognize" in facts.warnings[0]

    good = make_repo(tmp_path / "good")
    monkeypatch.setattr(capture, "GIT_TIMEOUT", 0)
    facts = gather(good, "")
    assert facts.incomplete == ["git_failed"] and "took over 0 s" in facts.warnings[0]
    monkeypatch.setenv("PATH", "/nonexistent")
    assert "git was not found" in gather(good, "").warnings[0]


def test_worktree_and_detached_head(repo, tmp_path):
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "wt"))
    (tmp_path / "wt" / "a.c").write_text("changed")
    facts = gather(tmp_path / "wt", "")
    assert (facts.code["branch"], facts.code["dirty"]) == (None, True)
    assert gather(repo, "").code["dirty"] is False


def test_changes_inside_a_submodule_are_flagged(repo, tmp_path):
    lib = make_repo(tmp_path / "lib")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "lib")
    git(repo, "commit", "-qm", "lib")
    assert gather(repo, "").code["dirty"] is False
    (repo / "lib" / "a.c").write_text("changed")
    facts = gather(repo, "", repos=["lib"])
    assert facts.code["dirty"] is True and facts.incomplete == ["submodule_changes"]
    assert "--repo lib" in facts.warnings[0]
    assert b"+changed" in facts.blobs["diff.lib"]


def test_a_huge_diff_is_cut(repo, monkeypatch):
    monkeypatch.setattr(capture, "MAX_STORED", 2000)
    (repo / "a.c").write_text("line\n" * 5000)
    (repo / "new.c").write_text("x")
    facts = gather(repo, "")
    assert len(facts.blobs["diff"]) == 2000
    assert facts.incomplete == ["diff_truncated", "untracked_truncated"]  # no room left for new.c
    assert "sha256" in untracked(facts)["new.c"]


# --- Untracked files ---------------------------------------------------------


def test_secret_files_are_never_copied(repo):
    secret = [".env", ".env.local", "server.pem", "tls.KEY", "id_rsa", "id_ed25519.pub", "my_token.txt",
              "aws-credentials", "secrets/prod.yaml", "innocent.txt"]  # fmt: skip
    (repo / "secrets").mkdir()
    for name in secret:
        (repo / name).write_text("hunter2")
    (repo / "innocent.txt").write_text("-----BEGIN RSA PRIVATE KEY-----\nhunter2")
    (repo / "bench.c").write_text("int main;")
    facts = gather(repo, "")
    files = untracked(facts)
    assert all(files[name]["secret_like"] and files[name]["sha256"] for name in secret)
    assert stored(facts) == {"bench.c": b"int main;"}
    assert not any(b"hunter2" in blob for blob in facts.blobs.values())


def test_what_is_kept_of_each_kind_of_file(repo, tmp_path):
    (repo / "small.txt").write_text("text")
    (repo / "big.txt").write_bytes(b"x" * capture.MAX_TEXT_FILE)
    (repo / "data.bin").write_bytes(b"\0\1\2")
    (tmp_path / "outside.txt").write_text("outside")
    (repo / "link").symlink_to(tmp_path / "outside.txt")
    (repo / "unreadable").write_text("x")
    (repo / "unreadable").chmod(0)
    make_repo(repo / "nested")
    (repo / ".gitignore").write_text("ignored\n")
    (repo / "ignored").write_text("x")
    facts = gather(repo, "")
    files = untracked(facts)
    assert set(stored(facts)) == {"small.txt", ".gitignore"}
    assert files["big.txt"]["sha256"] == hashlib.sha256(b"x" * capture.MAX_TEXT_FILE).hexdigest()
    assert files["link"]["link"].endswith("outside.txt") and "sha256" not in files["link"]
    assert files["nested/"]["kind"] == "repository"
    assert "ignored" not in files
    if os.getuid() != 0:
        assert files["unreadable"]["error"] == "Permission denied"


def test_a_crowded_folder_does_not_hide_source_files(repo, monkeypatch):
    monkeypatch.setattr(capture, "MAX_HASHED_FILES", 20)
    (repo / "data").mkdir()
    for i in range(30):
        (repo / "data" / f"{i}.csv").write_text("x")
    (repo / "zz_new.c").write_text("int z;")
    facts = gather(repo, "")
    assert "zz_new.c" in stored(facts) and len(untracked(facts)) == 20
    assert json.loads(facts.blobs["untracked.json"])["not_read"] == 11
    assert facts.incomplete == ["untracked_truncated"]
    assert facts.warnings[0].startswith("11 of 31 untracked files were not recorded, mostly data/")


def test_a_huge_file_is_skipped_without_reading_it(repo, monkeypatch):
    monkeypatch.setattr(capture, "MAX_HASHED_BYTES", 1000)
    with open(repo / "dump.bin", "wb") as f:
        f.truncate(50 * 10**9)  # takes no disk space
    (repo / "new.c").write_text("x")
    facts = gather(repo, "")
    assert set(untracked(facts)) == {"new.c"} and "mostly dump.bin" in facts.warnings[0]


def test_benchtabs_own_folder_is_left_out(repo):
    (repo / "runs").mkdir()
    (repo / "runs" / "run.json").write_text("{}")
    (repo / "new.c").write_text("x")
    facts = gather(repo, "", store=repo / "runs")
    assert set(untracked(facts)) == {"new.c"} and facts.code["untracked"] == 1


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS file names are always valid text")
def test_file_names_that_are_not_text(repo, tmp_path):
    with open(os.fsencode(repo) + b"/bad\xff.c", "wb") as f:
        f.write(b"x")
    facts = gather(repo, "")
    Store(tmp_path / "store").save(Run(code=facts.code), facts.blobs)
    assert [os.fsencode(name) for name in stored(facts)] == [b"bad\xff.c"]


# --- Extra repositories and the program --------------------------------------


def test_extra_repositories(repo, tmp_path, monkeypatch):
    server = make_repo(tmp_path / "x" / "server")
    other = make_repo(tmp_path / "y" / "server")
    (server / "a.c").write_text("int a = 9;\n")
    monkeypatch.setenv("BENCHTAB_REPOS", f"{other}:{repo}")
    facts = gather(repo, "", repos=["../x/server", str(server)])
    assert set(facts.code["repos"]) == {"server", "server_2"}  # not the main one, not twice
    assert facts.code["repos"]["server"] == {
        "sha": git(server, "rev-parse", "HEAD"), "branch": "main", "dirty": True, "untracked": 0,
    }  # fmt: skip
    assert set(facts.blobs) == {"diff.server"}
    Store(tmp_path / "store").save(Run(code=facts.code), facts.blobs)


def test_extra_repositories_inside_a_git_hook(repo, tmp_path, monkeypatch):
    server = make_repo(tmp_path / "server")
    sha = git(server, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    assert gather(repo, "", repos=[str(server)]).code["repos"]["server"]["sha"] == sha


def test_a_mistyped_repository_stops_before_the_run(repo, tmp_path):
    with pytest.raises(CaptureError, match="--repo ../nope: no such folder"):
        gather(repo, "", repos=["../nope"])
    (tmp_path / "plain").mkdir()
    with pytest.raises(CaptureError, match="not a git repository"):
        gather(repo, "", repos=["../plain"])


def test_program_hash(repo, tmp_path, monkeypatch):
    (repo / "build").mkdir()
    (repo / "build" / "bench").write_bytes(b"\x7fELF")
    found = gather(repo, "./build/bench").code["program"]
    assert (found["path"], found["size"]) == ("build/bench", 4)
    assert found["sha256"] == hashlib.sha256(b"\x7fELF").hexdigest()
    assert gather(repo / "build", "bench").code["program"]["path"] == "bench"  # `python bench`
    for outside in ("ls", "/bin/ls", "missing", "./build", ""):
        assert "program" not in gather(repo, outside).code
    monkeypatch.setattr(capture, "MAX_PROGRAM", 3)
    assert "program" not in gather(repo, "./build/bench").code


# --- Dependencies, environment, machine --------------------------------------


def test_lockfiles_and_compiler(repo):
    assert gather(repo, "").deps == {}
    (repo / "py").mkdir()
    for name in ("uv.lock", "py/requirements-dev.txt", "Makefile"):
        (repo / name).write_text(name)
    facts = gather(repo / "py", "")
    deps = facts.deps
    assert facts.warnings == []
    assert deps["lockfiles"] == {
        n: hashlib.sha256(n.encode()).hexdigest() for n in ("uv.lock", "py/requirements-dev.txt")
    }  # fmt: skip
    assert deps["compilers"]["cc"]


def test_slow_or_missing_compiler(repo, tmp_path, monkeypatch):
    (repo / "Makefile").write_text("")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "cc").write_text("#!/bin/sh\nexec sleep 20\n")
    (tmp_path / "bin" / "cc").chmod(0o755)
    (tmp_path / "bin" / "c++").write_text("#!/bin/sh\necho fakecc 1.2\necho more\n")
    (tmp_path / "bin" / "c++").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setattr(capture, "VERSION_TIMEOUT", 3)  # a busy Mac can take over 1 s to start a new script
    facts = gather(repo, "")
    assert facts.deps["compilers"] == {"c++": "fakecc 1.2"}
    assert facts.warnings == ["cc --version took over 3 s, so its version was not recorded"]


def test_build_info(repo):
    assert gather(repo, "", build_info="echo flags: -O3; echo two").deps["build_info"] == "flags: -O3\ntwo"
    facts = gather(repo, "", build_info="echo partial; exit 3")
    assert facts.deps["build_info"] == "partial"
    assert facts.warnings == ["--build-info exited with 3"]


def test_only_allowed_environment_is_recorded(repo, tmp_path):
    environ = {
        "PATH": "/bin", "OMP_NUM_THREADS": "8", "BENCHTAB_PARAM_BRANCH": "x", "BENCHTAB_DIR": "/d",
        "AWS_SECRET_ACCESS_KEY": "hunter2", "DB_PASSWORD": "hunter2", "TUNE": "3", "HOME": "/h",
    }  # fmt: skip
    facts = gather(repo, "", env_names=["TUNE", "DB_PASSWORD", "UNSET"], environ=environ)
    assert set(facts.env) == {"PATH", "OMP_NUM_THREADS", "BENCHTAB_PARAM_BRANCH", "TUNE", "DB_PASSWORD"}
    store = Store(tmp_path / "store")
    run = Run()
    store.save(run, env=facts.env)
    assert b"hunter2" not in store.read_blob(run.id, "env.json")


def test_machine():
    facts = capture.read_machine()
    assert all(facts[k] for k in ("hostname", "os", "kernel", "arch", "cpu", "cpus", "memory_bytes"))
    assert facts["load_1m"] >= 0


def test_cpu_model():
    assert capture._cpu_model("processor\t: 0\nmodel\t\t: 85\nmodel name\t: Xeon(R) 8259CL @ 2.50GHz\n") == "Xeon(R) 8259CL @ 2.50GHz"
    arm = "processor\t: 0\nCPU implementer\t: 0x41\nCPU part\t: 0xd0c\n"
    assert capture._cpu_model(arm) == "ARM implementer 0x41 part 0xd0c"
    assert capture._cpu_model("") is None
