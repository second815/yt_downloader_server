"""실제 데몬 프로세스의 API/파일잠금/CLI/정상 종료를 외부 연결 없이 검증한다."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen


def test_daemon_process_and_cli(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    root = Path(__file__).resolve().parent.parent
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""),
           "WORKER_TOKEN": "integration-worker-token", "WORKER_PORT": str(port),
           "DATA_DIR": str(tmp_path), "YTDLP_AUTO_UPDATE": "0", "PYTHONUNBUFFERED": "1"}
    command = [sys.executable, "-m", "app.main", "--no-telegram"]
    with (tmp_path / "process.log").open("w+") as output:
        proc = subprocess.Popen(command, cwd=root, env=env, stdout=output, stderr=subprocess.STDOUT)
        def health():
            request = Request(f"http://127.0.0.1:{port}/api/health", headers={"X-Worker-Token": env["WORKER_TOKEN"]})
            with urlopen(request, timeout=1) as response:
                return json.load(response)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    assert health()["ok"]
                    break
                except URLError:
                    assert proc.poll() is None
                    assert time.monotonic() < deadline, "daemon did not start"
                    time.sleep(0.05)
            duplicate = subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=10, text=True)
            assert duplicate.returncode != 0 and "이미 실행 중" in duplicate.stderr
            for control, paused in (("pause", True), ("resume", False)):
                result = subprocess.run([sys.executable, "-m", "app.cli", control], cwd=root, env=env,
                                        capture_output=True, timeout=10, text=True)
                assert result.returncode == 0, result.stderr
                assert health()["paused"] == paused
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        output.seek(0)
        logs = output.read()
        assert proc.returncode == 0, logs
        assert "Traceback" not in logs and "Task was destroyed" not in logs
