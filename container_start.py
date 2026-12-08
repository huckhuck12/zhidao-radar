"""Start the local HTTP proxy and both web services inside the container."""

import signal
import subprocess
import sys
import time


def main():
    processes = []

    def shutdown(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        processes.append(subprocess.Popen(["nginx", "-c", "/app/nginx.conf", "-g", "daemon off;"]))
        processes.append(subprocess.Popen([sys.executable, "review_web.py"]))
        processes.append(subprocess.Popen([
            sys.executable, "-m", "streamlit", "run", "app.py", "--server.address=127.0.0.1",
            "--server.port=8502", "--server.headless=true", "--browser.gatherUsageStats=false",
            "--server.baseUrlPath=panel",
        ]))
        while all(process.poll() is None for process in processes):
            time.sleep(0.25)
        return next(process.returncode for process in processes if process.returncode is not None)
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    sys.exit(main())
