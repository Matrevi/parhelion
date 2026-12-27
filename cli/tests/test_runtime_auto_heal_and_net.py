"""Tests for remote runtime self-healing, multi-die/multi-host telemetry, and SSH/HTTP resilience."""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

from opsb_core.commands import status_cmd
from opsb_core.daemon import npu_stream
from opsb_core.services import npu_service, ssh_service


REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_npu_test_module():
    spec = importlib.util.spec_from_file_location("npu_test_mod", REPO_ROOT / "runtime" / "npu-test.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_runtime_bundle_digest_matches_across_npu_test_and_npu_service():
    mod = _load_npu_test_module()
    h1, files1 = mod._load_runtime_bundle()
    h2, files2 = npu_service.runtime_bundle_files()
    assert h1 and h1 == h2
    assert set(files1) == set(files2)
    for required in ("arena_cache.py", "arena_accel.py", "sitecustomize.py", "fast_profiler.py", "fast_msprof.py"):
        assert required in files1
        assert files1[required]


def test_npu_test_ssh_command_has_keepalive_and_retries_prestart_255(monkeypatch, tmp_path):
    mod = _load_npu_test_module()
    cmd = mod._ssh_command("hw-npu", "pass")
    joined = " ".join(cmd)
    assert "ServerAliveInterval=15" in joined
    assert "ServerAliveCountMax=3" in joined
    assert "TCPKeepAlive=yes" in joined
    assert "ConnectionAttempts=2" in joined

    evictions: list[str] = []
    monkeypatch.setattr(mod, "_evict_ssh_control_master", lambda h: evictions.append(h))
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    monkeypatch.setenv("OPSB_SSH_RETRY_ATTEMPTS", "3")

    attempts = {"n": 0}

    class _FakeProc:
        def __init__(self, rc: int, lines: list[str]):
            self.stdin = io.StringIO()
            self.stdout = iter(lines)
            self._rc = rc

        def wait(self):
            return self._rc

    def fake_popen(argv, **_kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return _FakeProc(255, ["ssh: Could not resolve hostname\n"])
        return _FakeProc(
            0,
            [
                "OPSB_REMOTE_STARTED\n",
                "OK\n",
                'OPSB_PHASE_METRICS {"arena_cases_inproc": 42}\n',
            ],
        )

    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
    code, metrics = mod._stream_remote("pass", {"npu_host": "hw-npu"}, tmp_path, "validation", False, host="hw-npu")
    assert code == 0
    assert attempts["n"] == 2
    assert evictions == ["hw-npu"]
    assert metrics == {"arena_cases_inproc": 42}
    log_text = (tmp_path / "validation.log").read_text(encoding="utf-8")
    assert "OPSB_REMOTE_STARTED" not in log_text
    assert "OK" in log_text


def test_npu_test_does_not_retry_255_after_remote_started(monkeypatch, tmp_path):
    mod = _load_npu_test_module()
    evictions: list[str] = []
    monkeypatch.setattr(mod, "_evict_ssh_control_master", lambda h: evictions.append(h))
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    monkeypatch.setenv("OPSB_SSH_RETRY_ATTEMPTS", "3")

    attempts = {"n": 0}

    class _FakeProc:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = iter(["OPSB_REMOTE_STARTED\n", "halfway...\n"])

        def wait(self):
            return 255

    def fake_popen(argv, **_kw):
        attempts["n"] += 1
        return _FakeProc()

    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
    code, _ = mod._stream_remote("pass", {"npu_host": "hw-npu"}, tmp_path, "validation", False, host="hw-npu")
    assert code == 255
    assert attempts["n"] == 1
    assert evictions == ["hw-npu"]


def test_npu_service_deploy_probe_syncs_runtime_and_retries_255(monkeypatch, tmp_path):
    evictions: list[str] = []
    monkeypatch.setattr(npu_service, "evict_control_master", lambda h: evictions.append(h))
    real_run = subprocess.run
    calls = {"n": 0}
    seen_script: dict[str, str] = {}

    def fake_run(argv, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(argv, 255, "", "mux failed")
        seen_script["py"] = kw.get("input", "")
        # Execute the remote python payload locally in tmp_path to verify runtime creation!
        fake_env = dict(**{"HOME": str(tmp_path)})
        real = real_run([sys.executable, "-"], input=seen_script["py"], env=fake_env, capture_output=True, text=True)
        assert real.returncode == 0, real.stderr
        return subprocess.CompletedProcess(argv, 0, '{"online": true, "primary_npu": {"soc_name": "Ascend910B4"}}\n', "")

    monkeypatch.setattr(npu_service.subprocess, "run", fake_run)
    res = npu_service.deploy_probe("hw-npu")
    assert res["ok"] is True
    assert res["runtime_synced"] is True
    assert calls["n"] == 2
    assert evictions == ["hw-npu"]
    assert (tmp_path / ".opsb" / "npu_probe.py").is_file()
    assert (tmp_path / ".opsb" / "npu_stream_probe.py").is_file()
    assert (tmp_path / ".opsb" / "runtime" / "arena_cache.py").is_file()
    assert (tmp_path / ".opsb" / "runtime" / "sitecustomize.py").is_file()
    assert (tmp_path / ".opsb" / "runtime" / ".version").read_text(encoding="utf-8").strip() == res["runtime_hash"]


def test_npu_stream_marker_matches_probe_file():
    head = (REPO_ROOT / "cli" / "opsb_core" / "probe" / "npu_stream_probe.py").read_text(encoding="utf-8")[:200]
    assert npu_stream.PROBE_VERSION_MARKER in head


def test_ssh_config_block_disables_known_hosts_when_strict_no(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ssh_service.upsert_ssh_config_block({
        "alias": "hw-npu",
        "hostname": "dev.example.invalid",
        "port": 31676,
        "user": "ma-user",
        "identity_file": "~/.ssh/key.pem",
        "identities_only": True,
        "strict_host_key_checking": "no",
        "server_alive_interval": 30,
    })
    cfg_text = (tmp_path / ".ssh" / "config").read_text(encoding="utf-8")
    assert "StrictHostKeyChecking no" in cfg_text
    assert "UserKnownHostsFile /dev/null" in cfg_text
    assert "LogLevel ERROR" in cfg_text
    assert "TCPKeepAlive yes" in cfg_text


def test_status_cmd_polls_and_prints_all_pool_hosts(monkeypatch, capsys, tmp_path):
    cfg = {
        "npu_ssh_host": "hw-npu",
        "npu_ssh_hosts": ["hw-npu", "npu10"],
        "workspaces": [str(tmp_path)],
        "language": "zh",
    }
    monkeypatch.setattr(status_cmd.ConfigRepository, "load", staticmethod(lambda: cfg))
    monkeypatch.setattr(status_cmd.ConfigRepository, "resolve_workspace", staticmethod(lambda _w, _c: tmp_path))
    monkeypatch.setattr(status_cmd, "reconcile_sync_errors", lambda *_a, **_k: None)
    monkeypatch.setattr(status_cmd, "invoke_bridge", lambda *_a, **_k: None)
    monkeypatch.setattr(status_cmd, "probe_backfill_compact", lambda *_a, **_k: None)
    monkeypatch.setattr(status_cmd, "refresh_if_stale_async", lambda *_a, **_k: None)
    monkeypatch.setattr(status_cmd, "get_auth_status", lambda **_k: {})
    monkeypatch.setattr(status_cmd, "get_skills_status", lambda: {})
    monkeypatch.setattr(status_cmd, "assignment", lambda _c, _w: {"OpA": "hw-npu", "OpB": "npu10"})
    monkeypatch.setattr(
        status_cmd,
        "compute_workspace_snapshot",
        lambda _ws, _c: {
            "contest": {
                "title": "Demo",
                "workspace": str(tmp_path),
                "weighted_score": 100.0,
                "max_weighted_score": 200,
                "raw_score": 100.0,
                "max_raw_score": 200,
                "passing_count": 2,
                "problem_count": 2,
                "npu_ssh_host": "hw-npu",
            },
            "scheduler": {
                "cooldown_remaining_sec": 0,
                "rate_limit_gap_sec": 190,
                "used_today_24h": 1,
                "daily_quota_limit": 100,
                "available_normal_shots": 99,
                "closing_reserve": 5,
                "noise_floor_delta": 0.5,
            },
            "problems": [
                {"title": "OpA", "status": "Pass", "current_score": 50.0, "best_score": 50.0, "rank": 1, "public_mean_us": 4.0, "difficulty": 2, "wspt_tag": "STEADY"},
                {"title": "OpB", "status": "Pass", "current_score": 50.0, "best_score": 50.0, "rank": 2, "public_mean_us": 5.0, "difficulty": 2, "wspt_tag": "STEADY"},
            ],
        },
    )

    def fake_poll(host, _probs):
        soc = "Ascend910B4" if host == "hw-npu" else "Ascend910B3"
        return {
            "online": True,
            "ssh_host": host,
            "sdk_version": "9.1.0",
            "primary_npu": {"soc_name": soc, "aicore_pct": 0, "hbm_used_mib": 100, "hbm_total_mib": 32768, "power_w": 80, "temp_c": 35},
            "cpu": {"cores": 32, "load_1m": 1.0},
            "memory": {"used_gib": 5.0, "total_gib": 64.0},
            "die_locks": [{"die": 0, "state": "FREE"}],
            "tasks": [],
        }

    monkeypatch.setattr(status_cmd, "poll_npu_telemetry", fake_poll)
    ns = argparse.Namespace(workspace=str(tmp_path), offline_npu=False, no_backfill=True, json=False, compact=False, lang="zh")
    rc = status_cmd.run_status(ns)
    assert rc == 0
    out = capsys.readouterr().out
    assert "NPU [hw-npu (1p)]: Ascend910B4" in out
    assert "NPU [npu10 (1p)]: Ascend910B3" in out


def test_judge_client_retries_only_idempotent_methods():
    judge_dir = str(REPO_ROOT / "runtime" / "judge")
    if judge_dir not in sys.path:
        sys.path.insert(0, judge_dir)
    import judge_cli

    client = judge_cli.JudgeClient()
    adapter = client.session.get_adapter("https://example.invalid")
    retry = adapter.max_retries
    assert retry.total == 3
    assert "GET" in retry.allowed_methods
    assert "POST" not in retry.allowed_methods
    assert 502 in retry.status_forcelist and 503 in retry.status_forcelist and 504 in retry.status_forcelist


def test_cannlab_prune_recycles_dead_managed_aliases_and_preserves_active(monkeypatch, tmp_path):
    from opsb_core.services import cannlab_tunnels

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # Create a mix of dead managed tunnel hosts, one live pool host, one custom external host, and a manual entry.
    (tmp_path / ".ssh").mkdir(mode=0o700)
    (tmp_path / ".ssh" / "config").write_text("Host npu-legacy\n    HostName 10.0.0.1\n    User developer\n", encoding="utf-8")
    for alias, port in (("npu", 22032), ("npu2", 22033), ("npu3", 22023), ("npu10", 22046), ("cpu2", 22022)):
        ssh_service.upsert_ssh_config_block({
            "alias": alias, "hostname": "127.0.0.1", "port": port, "user": "developer",
            "strict_host_key_checking": "accept-new",
        })
    ssh_service.upsert_ssh_config_block({
        "alias": "hw-npu", "hostname": "dev.example.invalid", "port": 31676, "user": "ma-user",
        "strict_host_key_checking": "no",
    })

    cfg = {
        "npu_ssh_host": "hw-npu",
        "npu_ssh_hosts": ["hw-npu", "npu10"],
        "cpu_ssh_hosts": [],
        "custom_ssh_hosts": [{"alias": "hw-npu", "hostname": "dev.example.invalid", "port": 31676, "user": "ma-user"}],
    }
    monkeypatch.setattr(cannlab_tunnels, "flush_ssh_control_master", lambda _h: False)
    # Only 22046 (npu10) is listening; 22032/22033/22023/22022 are dead/popped.
    pruned = cannlab_tunnels.prune_stale_tunnel_hosts(
        cfg,
        active_ports={22046},
        port_free_fn=lambda p: p != 22046,
    )
    assert set(pruned) == {"npu", "npu2", "npu3", "cpu2"}
    cfg_text = (tmp_path / ".ssh" / "config").read_text(encoding="utf-8")
    assert "Host npu-legacy" in cfg_text
    assert "Host hw-npu" in cfg_text
    assert "Host npu10" in cfg_text
    for dead in ("Host npu\n", "Host npu2\n", "Host npu3\n", "Host cpu2\n"):
        assert dead not in cfg_text

    # Next default alias for a new NPU tunnel cleanly recycles `npu` instead of jumping to `npu11`!
    remaining = {h["alias"].lower() for h in ssh_service.parse_ssh_hosts(cfg)["hosts"]}
    assert cannlab_tunnels.default_alias({"id": "a1"}, {"compute_type": "NPU"}, used=remaining) == "npu"

