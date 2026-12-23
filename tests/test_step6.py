"""Приёмка выпуска на временных файлах, без стенда и запросов к моделям."""
import asyncio
import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from evals import battery, smoke_battery
from inference import providers
from scripts import release, check_version, rollback
from tests.test_step3 import example, miss


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for module in (release, check_version, rollback):
        monkeypatch.setattr(module, "ROOT", tmp_path)
        monkeypatch.setattr(module, "VERSIONS_FILE", tmp_path / "versions.json")
    monkeypatch.setattr(release, "RUNS_LAST", tmp_path / "runs" / "last")
    monkeypatch.setattr(providers, "ROOT", tmp_path)
    monkeypatch.setattr(providers, "PROVIDERS", [])
    import inference
    monkeypatch.setattr(inference, "PROVIDERS", providers.PROVIDERS)
    monkeypatch.setattr("evals.profile.PROVIDERS", providers.PROVIDERS)
    monkeypatch.setattr(providers, "TRACE_PROVIDERS", {})
    monkeypatch.setattr(providers, "_client", lambda url, *_: SimpleNamespace(base_url=url))
    for k in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR",
              "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        monkeypatch.delenv(k, raising=False)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    monkeypatch.setenv("LLM_LOCAL_BASE_URL", "http://127.0.0.1:1234/v1")
    monkeypatch.setenv("LLM_LOCAL_MODEL", "test")
    monkeypatch.setenv("LLM_CLOUD_MODEL", "test-cloud")
    monkeypatch.setenv("LLM_CLOUD_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("LLM_CLOUD_API_KEY", "dummy")
    monkeypatch.setenv("LLM_LOCAL_STACK", "lmstudio")
    monkeypatch.setenv("LLM_LOCAL_CTX", "8192")
    monkeypatch.setenv("ROUTING_MODE", "off")
    (tmp_path / "runs").mkdir()
    weights = tmp_path / "runs" / "test.gguf"
    weights.write_bytes(b"GGUF" * 300000)
    monkeypatch.setenv("LLM_LOCAL_MODEL_PATH", str(weights))
    release.VERSIONS_FILE.write_text(json.dumps(dict(current="", releases={}, models={})))
    release.git("init", "-q")
    release.git("add", "versions.json")
    release.git("commit", "-m", "Initialize test repository")

    from evals.pii_check import verified, notes
    monkeypatch.setattr("services.store.clients_all_names", lambda: ["Анна", "Борис"])
    monkeypatch.setenv("ANONYMIZE_CLOUD", "1")
    pii = verified()

    def build(local=True, red=False):
        from evals.profile import profile
        monkeypatch.setenv("LLM_PROVIDER_ORDER", "local,cloud" if local else "cloud,local")
        pool = providers.setup_pool()
        prov = pool[0].describe()
        current = profile()
        path = tmp_path / "runs" / prov["name"]
        path.mkdir()
        if local:
            current.update(num_ctx=8192, quantization="Q4_K_M", gguf_sha256=release.sha256_of(weights))
        cases = battery.load_scenarios()
        rows = [example(s) for s in cases]
        for r in rows:
            r["models"] = [prov["model"]]
            r["usage_by_provider"] = {prov["name"]: {"incomplete": 0}}
        if red:
            miss(next(r for r in rows if r["tool_calls"]), "schema_validity")
        uid = ("a" if local else "b") * 32
        raw = json.dumps(dict(pii=pii, run_id=uid, results=rows, metrics=battery.aggregate(rows, cases))).encode()
        meta = dict(git_rev=release.git_rev(), run_id=uid, run=path.name, profile=current,
                    status="completed", provider=prov, battery_version=battery.battery_version(),
                    source_version=battery.source_version(), metrics_sha256=hashlib.sha256(raw).hexdigest(),
                    inference=dict(pii=pii, anonymize_cloud=True, provider_order=[p.name for p in pool], guided=current["guided"],
                                   routing_mode="off", temperature=current["temperature"], seed=None))
        (path / "manifest.json").write_text(json.dumps(meta))
        (path / "metrics.json").write_bytes(raw)
        (path / "report.md").write_text("test")
        release.RUNS_LAST.unlink(missing_ok=True)
        release.RUNS_LAST.symlink_to(path.name)
        return SimpleNamespace(local=local, version="v0.2" if local else "v0.1",
                               status="candidate" if local else "baseline", launch_args="", notes="ANONYMIZE_CLOUD=1 " + notes(pii))
    return build


def test_sha256(tmp_path):
    p = tmp_path / "m.gguf"
    p.write_bytes(b"abc")
    assert release.sha256_of(p) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    p.write_bytes(bytes(range(256)) * 10001)
    assert release.sha256_of(p) == hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.mark.parametrize("reason", ["missing", "corrupt", "old", "partial", "red", "other",
                                     "different_file", "changed", "staged", "dirty", "switched"])
def test_block_release(repo, reason, monkeypatch):
    args = repo(red=reason == "red")
    path = release.RUNS_LAST
    manifest = path / "manifest.json"
    metrics = path / "metrics.json"
    if reason == "red":
        assert "FAIL schema_validity" in release.run_is_green_and_current()[1]
    elif reason == "missing":
        metrics.unlink()
    elif reason == "corrupt":
        manifest.write_text("{")
    elif reason in ("old", "partial"):
        data = json.loads(manifest.read_bytes())
        data.update({"git_rev": "old"} if reason == "old" else {"status": "running"})
        manifest.write_text(json.dumps(data))
    elif reason == "other":
        monkeypatch.setenv("LLM_LOCAL_MODEL", "wrong")
    elif reason == "different_file":
        (path.parent / "test.gguf").write_bytes(b"another")
    elif reason == "changed":
        metrics.write_bytes(metrics.read_bytes() + b" ")
    elif reason == "staged":
        release.git("add", "runs/test.gguf")
    elif reason == "dirty":
        (release.ROOT / "untracked").touch()
    elif reason == "switched":
        original = release.release_record
        def switch(*params):
            result = original(*params)
            path.unlink()
            return result
        monkeypatch.setattr(release, "release_record", switch)
    def state():
        return (release.git_rev(), release.git("write-tree"), release.git("tag"),
                release.VERSIONS_FILE.read_bytes())
    before = state()
    with pytest.raises((ValueError, FileNotFoundError)):
        release.publish(args)
    assert state() == before


def test_releases_and_rollback(repo, monkeypatch):
    cloud = repo(local=False)
    release.publish(cloud)
    assert release.run_is_green_and_current()[0] is False
    local = repo()
    release.publish(local)
    assert release.git("tag").splitlines() == ["v0.1", "v0.2"]
    for tag in ("v0.1", "v0.2"):
        data = json.loads(release.git("show", tag + ":versions.json"))
        assert data["current"] == tag
        rec = data["releases"][tag]
        assert release.git("rev-parse", "--short", tag + "^") == rec["git_rev"]
        assert json.loads(release.git("show", tag + ":" + rec["run"] + "/manifest.json"))["run_id"] == rec["run_id"]
    assert providers.version_of(providers.PROVIDERS[0]) == "v0.2"
    assert not providers.version_of(SimpleNamespace(name="local", model="other"))
    with pytest.raises(ValueError, match="уже существует"):
        release.publish(local)
    monkeypatch.setattr(smoke_battery, "main_async", AsyncMock(return_value=0))
    monkeypatch.setattr(sys, "argv", ["rollback", "v0.1"])
    with pytest.raises(SystemExit) as exc:
        rollback.main()
    assert exc.value.code == 0
    data = json.loads(release.VERSIONS_FILE.read_bytes())
    assert data["current"] == "v0.1" and data["_rollbacks"][-1]["from"] == "v0.2"
    assert providers.version_of(providers.PROVIDERS[1]) == "v0.1"
    assert not providers.version_of(providers.PROVIDERS[0])


@pytest.mark.parametrize("action", ["add", "commit", "tag"])
def test_git_errors(repo, action, monkeypatch):
    args = repo()
    original = release.git
    def fail(*params, **kwargs):
        if params[0] == action and "--list" not in params:
            raise subprocess.CalledProcessError(1, ["git", action])
        return original(*params, **kwargs)
    monkeypatch.setattr(release, "git", fail)
    with pytest.raises(subprocess.CalledProcessError):
        release.publish(args)
    assert not original("tag")
    assert not providers.version_of(providers.PROVIDERS[0])
    assert not json.loads(release.VERSIONS_FILE.read_bytes())["current"]


@pytest.mark.parametrize("wrong", ["file", "missing", "alias", "stack", "none", "moved", "moved_bad"])
def test_verify(repo, monkeypatch, wrong):
    release.publish(repo())
    if wrong.startswith("moved"):
        weights = release.RUNS_LAST.parent / "test.gguf"
        moved = weights.rename(weights.parent.parent / "other.gguf")
        if wrong == "moved_bad":
            moved.write_bytes(b"wrong file")
        monkeypatch.setenv("LLM_LOCAL_MODEL_PATH", str(moved))
    if wrong == "file":
        (release.RUNS_LAST.parent / "test.gguf").write_bytes(b"replacement")
    if wrong == "missing":
        (release.RUNS_LAST.parent / "test.gguf").unlink()
    if wrong == "stack":
        data = json.loads(release.VERSIONS_FILE.read_bytes())
        data["releases"]["v0.2"]["launch"]["stack"] = "other"
        release.VERSIONS_FILE.write_text(json.dumps(data))
    async_battery = AsyncMock(return_value=0)
    monkeypatch.setattr(smoke_battery, "main_async", async_battery)
    ids = ["test-other" if wrong == "alias" else "test"]
    monkeypatch.setattr(check_version.httpx.Client, "get", lambda *a: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"data": [
            dict(id=i, state="loaded", compatibility_type="gguf", quantization="Q4_K_M",
                 loaded_context_length=8192) for i in ids]}))
    monkeypatch.setattr(sys, "argv", ["check_version"])
    if wrong in ("none", "moved"):
        check_version.main()
        profile = json.loads((release.RUNS_LAST / "manifest.json").read_bytes())["profile"]
        async_battery.assert_awaited_once_with(
            expected=({"name": "local", "model": "test"}, "v0.2"), expected_profile=profile)
    else:
        failure = {"file": "sha256_matches", "moved_bad": "sha256_matches", "alias": "server_serves_model",
                   "missing": "model_file_exists", "stack": "release_identity"}
        with pytest.raises(SystemExit, match=failure[wrong]):
            check_version.main()
        async_battery.assert_not_awaited()


def test_version_bound_to_smoke_calls():
    row = dict(llm_calls=2, usage_by_provider={"local": {}}, models=["m"], model_versions=["v0.2"])
    args = (dict(name="local", model="m"), "v0.2")
    assert smoke_battery.version_matches(row, *args)
    for change in (dict(models=["other"]), dict(model_versions=["", "v0.2"]),
                   dict(usage_by_provider={"cloud": {}}), dict(llm_calls=0, outcome="answer")):
        assert not smoke_battery.version_matches(dict(row, **change), *args)


def test_missing_smoke_id(monkeypatch):
    monkeypatch.setattr(smoke_battery, "load_scenarios", lambda: [])
    monkeypatch.setattr("inference.setup_pool", lambda: None)
    with pytest.raises(smoke_battery.rl.InvalidRun):
        asyncio.run(smoke_battery.main_async())


def test_mixed_editor_preserves_precision_without_extra_account_data(monkeypatch):
    from app.editor import editor_task
    monkeypatch.setattr("inference.PROVIDERS", [SimpleNamespace(name=n) for n in ("local", "cloud")])
    call = dict(tool="get_my_overview", result=dict(accounts=[
        dict(title="Счёт", currency="RUB", balance=123.45)]))
    text = editor_task("Баланс", [dict(agent="data", report="доклад", tools=[call])])
    assert "до копеек" in text and "123.45" not in text


@pytest.mark.parametrize("when", ["before", "after"])
def test_swapped_snapshot(repo, monkeypatch, when):
    args = repo()
    original = release.git
    touched = False

    def swap(*params, **kwargs):
        nonlocal touched
        if params != ("write-tree",) or touched:
            return original(*params, **kwargs)
        touched = True
        if when == "after":
            tree = original(*params, **kwargs)
        (release.RUNS_LAST / "metrics.json").write_text("{}")
        original("add", "runs/local/metrics.json", **kwargs)
        return tree if when == "after" else original(*params, **kwargs)

    monkeypatch.setattr(release, "git", swap)
    head = original("rev-parse", "HEAD")
    with pytest.raises(ValueError):
        release.publish(args)
    assert touched and not original("tag")
    assert original("rev-parse", "HEAD") == head
    assert not original("diff", "--cached", "--name-only")
    assert not json.loads(release.VERSIONS_FILE.read_bytes())["current"]


def test_local_cannot_skip_hash(repo, monkeypatch):
    release.publish(repo())
    data = json.loads(release.VERSIONS_FILE.read_bytes())
    data["releases"]["v0.2"]["model"] = "cloud-baseline"
    release.VERSIONS_FILE.write_text(json.dumps(data))
    (release.RUNS_LAST.parent / "test.gguf").write_bytes(b"replacement")
    battery_mock = AsyncMock(return_value=0)
    monkeypatch.setattr(smoke_battery, "main_async", battery_mock)
    monkeypatch.setattr(sys, "argv", ["check_version"])
    with pytest.raises(SystemExit, match="release_identity"):
        check_version.main()
    battery_mock.assert_not_awaited()


@pytest.mark.parametrize("mismatch, calls", [(1, 0), (2, 3), (0, 3)])
def test_running_api_profile(repo, monkeypatch, mismatch, calls):
    from contextlib import asynccontextmanager
    from evals.profile import profile

    release.publish(repo(local=False))
    seen = []

    async def get(url, **kwargs):
        seen.append(url)
        active = profile()
        if mismatch == len(seen):
            active["temperature"] += 0.3
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: dict(eval_ready=True, profile=active))

    @asynccontextmanager
    async def client():
        yield SimpleNamespace(get=get)

    async def answer(c, scenario):
        return dict(id=scenario["id"], trace_id=scenario["id"], ok=True,
                    outcome="answer", failures=[], llm_calls=1, usage_by_provider={"cloud": {}},
                    models=["test-cloud"], model_versions=["v0.1"])

    run = AsyncMock(side_effect=answer)
    monkeypatch.setattr(smoke_battery.rl, "exclusive_client", client)
    monkeypatch.setattr(smoke_battery, "run_scenario", run)
    monkeypatch.setattr(sys, "argv", ["check_version"])
    if mismatch:
        with pytest.raises(SystemExit, match="profile"):
            check_version.main()
    else:
        check_version.main()
    assert len(seen) == (mismatch or 2)
    assert run.await_count == calls


def test_retry_rollback(repo, monkeypatch):
    release.publish(repo(local=False))
    release.publish(repo())
    previous = release.VERSIONS_FILE.read_bytes()
    battery_mock = AsyncMock(side_effect=[1, 0])
    monkeypatch.setattr(smoke_battery, "main_async", battery_mock)
    monkeypatch.setattr(sys, "argv", ["rollback", "v0.1"])
    run = subprocess.run

    def fail_commit(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "commit"]:
            raise subprocess.CalledProcessError(1, cmd)
        return run(cmd, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "run", fail_commit)
        with pytest.raises(SystemExit) as exc:
            rollback.main()
        assert exc.value.code != 0
    assert release.VERSIONS_FILE.read_bytes() == previous
    assert not release.git("status", "--porcelain", "--", "versions.json")
    battery_mock.assert_not_awaited()
    with pytest.raises(SystemExit) as exc:
        rollback.main()
    assert exc.value.code != 0
    head = release.git_rev()
    with pytest.raises(SystemExit) as exc:
        rollback.main()
    assert exc.value.code == 0 and release.git_rev() == head
    assert battery_mock.await_count == 2
    assert len(json.loads(release.VERSIONS_FILE.read_bytes())["_rollbacks"]) == 1


def test_dirty_rollback_cannot_report_success(repo, monkeypatch):
    release.publish(repo(local=False))
    release.publish(repo())
    data = json.loads(release.VERSIONS_FILE.read_bytes())
    data["current"] = "v0.1"
    release.VERSIONS_FILE.write_text(json.dumps(data))
    monkeypatch.setattr(sys, "argv", ["rollback", "v0.1"])
    with pytest.raises(SystemExit) as exc:
        rollback.main()
    assert exc.value.code != 0


def test_rollback_preserves_other_staged_changes(repo):
    release.publish(repo(local=False))
    release.publish(repo())
    other = release.ROOT / "work.txt"
    other.write_text("staged")
    release.git("add", "work.txt")
    other.write_text("work in progress")
    rollback.switch("v0.1")
    assert release.git("diff", "--cached", "--name-only") == "work.txt"
    assert release.git("show", ":work.txt") == "staged"
    assert other.read_text() == "work in progress"
    assert release.git("diff", "--name-only", "HEAD^", "HEAD") == "versions.json"


def test_hook_changes_commit_tree(repo, monkeypatch):
    args = repo()
    original = release.git

    def change(*params, **kwargs):
        if params[0] == "commit":
            (release.RUNS_LAST / "report.md").write_text("replaced")
            original("add", "runs/local/report.md", **kwargs)
        return original(*params, **kwargs)

    monkeypatch.setattr(release, "git", change)
    with pytest.raises(ValueError, match="состав коммита"):
        release.publish(args)
    assert not original("tag")
    assert not providers.version_of(providers.PROVIDERS[0])


def test_failure_after_tag_leaves_previous_active(repo, monkeypatch):
    release.publish(repo(local=False))
    args = repo()
    original = release.git
    previous = release.VERSIONS_FILE.read_bytes()

    def fail(*params, **kwargs):
        result = original(*params, **kwargs)
        if params[:2] == ("tag", "v0.2"):
            assert release.VERSIONS_FILE.read_bytes() == previous
            raise subprocess.TimeoutExpired(["git", "tag"], 60)
        return result

    monkeypatch.setattr(release, "git", fail)
    with pytest.raises(subprocess.TimeoutExpired):
        release.publish(args)
    state = (original("rev-parse", "HEAD"), original("rev-parse", "refs/tags/v0.2"))
    assert state[0] == state[1]
    with pytest.raises(ValueError):
        release.publish(args)
    assert state == (original("rev-parse", "HEAD"), original("rev-parse", "refs/tags/v0.2"))
    assert release.VERSIONS_FILE.read_bytes() == previous
    assert not providers.version_of(providers.PROVIDERS[0])
    assert providers.version_of(providers.PROVIDERS[1]) == "v0.1"


def test_missing_tag_blocks_rollback(repo, monkeypatch):
    release.publish(repo(local=False))
    release.publish(repo())
    before = release.git_rev()
    original = release.git

    def missing(*params, **kwargs):
        if params == ("show", "refs/tags/v0.1:versions.json"):
            raise subprocess.CalledProcessError(128, ["git", "show"])
        return original(*params, **kwargs)

    monkeypatch.setattr(release, "git", missing)
    with pytest.raises(subprocess.CalledProcessError):
        rollback.switch("v0.1")
    assert release.git_rev() == before
    assert json.loads(release.VERSIONS_FILE.read_bytes())["current"] == "v0.2"
