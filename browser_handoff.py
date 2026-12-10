"""Keep the current Chromium window available for a timed manual verification."""

import asyncio
import subprocess
from contextlib import ExitStack, closing
from pathlib import Path
from socket import create_connection


def _stop(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class BrowserHandoff:
    def __init__(self, directory: Path, log, timeout=300):
        self.pause_file = directory / "verification"
        self.resume_file = directory / "resume"
        self.log = log
        self.timeout = timeout

    async def wait(self, ready, *, clip=None, notice="采集已暂停，请在手机上接管浏览器并完成验证。",
                   success="原页面已恢复，继续采集。", retry="当前窗口尚未恢复原页面。请完成验证后再点继续。"):
        """Wait for an operator to continue once the original page is ready."""
        try:
            with ExitStack() as stack:
                # The HTTPS proxy is the only route from outside the container.
                for port, command in (
                    (5901, ["x11vnc", "-localhost", "-nopw", "-rfbport", "5901", "-forever",
                            "-shared", "-noremote", "-noxdamage", "-nosel", "-quiet",
                            "-cursor", "arrow", "-wait", "12", "-defer", "5"]
                            + (["-clip", clip] if clip else [])),
                    (6081, ["websockify", "127.0.0.1:6081", "127.0.0.1:5901"]),
                ):
                    process = subprocess.Popen(command, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL)
                    stack.callback(_stop, process)
                    for _ in range(30):
                        if process.poll() is not None:
                            return False
                        try:
                            with closing(create_connection(("127.0.0.1", port), timeout=0.1)):
                                break
                        except OSError:
                            await asyncio.sleep(0.1)
                    else:
                        return False

                self.resume_file.unlink(missing_ok=True)
                self.pause_file.touch()
                self.log(notice, "warn")
                async with asyncio.timeout(self.timeout):
                    while True:
                        await asyncio.sleep(0.25)
                        if not self.resume_file.exists():
                            continue
                        self.resume_file.unlink(missing_ok=True)
                        if await ready():
                            self.log(success, "info")
                            return True
                        self.log(retry, "warn")
        except TimeoutError:
            self.log("等待人工验证超时。", "warn")
            return False
        except OSError as exc:
            self.log(f"远程窗口无法启动（{type(exc).__name__}）。", "warn")
            return False
        finally:
            self.pause_file.unlink(missing_ok=True)
            self.resume_file.unlink(missing_ok=True)
