"""Run and stop a single collector independently of the Streamlit session."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory


class CollectionJob:
    def __init__(self, payload):
        self.messages = deque(maxlen=100)
        self.outcome = None
        self.error = None
        self.stop_requested = threading.Event()
        self.resume_requested = threading.Event()
        self.qr_requested = threading.Event()
        self.login_qr = None
        self.awaiting_verification = False
        self.interactive = "quark_account" in payload or bool(payload.get("baidu_login"))
        self.thread = threading.Thread(target=self._run, args=(payload,), daemon=True)

    def _read_logs(self, reader):
        for line in reader.readlines():
            level, separator, message = line.rstrip().partition("\t")
            if not separator or level not in {"debug", "info", "success", "warn", "error"}:
                level, message = "debug", line.rstrip()
            self.messages.append({"level": level, "msg": message, "ts": time.time()})

    def _run(self, payload):
        try:
            with TemporaryDirectory() as directory:
                request = Path(directory) / "request.json"
                result = request.with_name("result.json")
                stop_file = request.with_name("stop")
                pause_file = request.with_name("verification")
                resume_file = request.with_name("resume")
                qr_image = request.with_name("login-qr.png")
                output = request.with_name("worker.log")
                request.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                command = [sys.executable, str(Path(__file__).with_name("collect_cli.py")),
                           str(request), str(result), str(stop_file)]
                if payload.get("browser_handoff") or self.interactive:
                    command = ["flock", "-n", "-E", "75", "/tmp/zhidao-remote-browser.lock",
                               "xvfb-run", "-a", "-s", "-screen 0 1024x768x24 -nolisten tcp", *command]
                with output.open("w", encoding="utf-8") as writer, output.open(encoding="utf-8", errors="replace") as reader:
                    with subprocess.Popen(
                        command,
                        stdout=writer, stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
                        env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
                    ) as process:
                        deadline = None
                        while process.poll() is None:
                            self._read_logs(reader)
                            self.awaiting_verification = pause_file.exists()
                            if self.interactive and self.awaiting_verification:
                                if self.qr_requested.is_set():
                                    self.qr_requested.clear()
                                    self.login_qr = None
                                    qr_image.unlink(missing_ok=True)
                                    request.with_name("capture-login-qr").touch()
                                if qr_image.exists():
                                    self.login_qr = (time.monotonic(), qr_image.read_bytes())
                                    qr_image.unlink()
                            if self.resume_requested.is_set():
                                self.resume_requested.clear()
                                if self.awaiting_verification:
                                    resume_file.touch()
                            if self.stop_requested.is_set() and deadline is None:
                                stop_file.touch()
                                deadline = time.monotonic() + 5
                            if deadline is not None and time.monotonic() >= deadline:
                                if os.name == "nt":
                                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                                   capture_output=True, timeout=5, check=False)
                                    if process.poll() is None:
                                        process.kill()
                                else:
                                    with suppress(ProcessLookupError):
                                        os.killpg(process.pid, signal.SIGKILL)
                                break
                            time.sleep(0.15)
                        process.wait()
                        self._read_logs(reader)

                if result.exists():
                    self.outcome = json.loads(result.read_text(encoding="utf-8"))
                elif self.stop_requested.is_set():
                    self.outcome = {"status": "stopped", "rows": []}
                elif process.returncode == 75:
                    raise RuntimeError("远程浏览器正在被原面板的采集或登录任务使用。")
                else:
                    raise RuntimeError(f"后台进程退出（code={process.returncode}）")
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.awaiting_verification = False
            self.login_qr = None


class BrowserJobs:
    """Collection and login jobs share one remote display endpoint."""

    def __init__(self):
        self.lock = threading.Lock()
        self.collection = None
        self.quark = None
        self.baidu = None

    def busy(self):
        return any(job and job.thread.is_alive() for job in (self.collection, self.quark, self.baidu))


browser_jobs = BrowserJobs()
