"""Process isolation for the paper-only replay companion and data downloads."""
from datetime import timedelta
import logging
import os
import subprocess
import sys
from time import monotonic

from .worker_health import WorkerWatchdog
from .schedule import EASTERN, get_trading_session


class ShadowWorker:
    def __init__(self, root, data):
        self.root, self.data = root, data
        self.process = None
        self.next_check = self.next_download = 0
        self.stamp = None
        self.watchdog = WorkerWatchdog("shadow companion", 600)

    def tick(self, when):
        clock = monotonic()
        if clock < self.next_check:
            return
        self.next_check = clock + 15
        if self.process is not None:
            if self.watchdog.busy(self.process, clock):
                return
            if self.process.returncode:
                logging.getLogger("god_help_tradebot").warning("[shadow_gap] research companion exited %d",
                                                             self.process.returncode)
            self.process = None
        if (self.root / "shadow" / "pause").exists():
            return
        local = when.astimezone(EASTERN)
        session = get_trading_session(local.date())
        keys = {"PATH", "PYTHONPATH", "SYSTEMROOT", "WINDIR", "HOME", "LANG", "LC_ALL", "TMP", "TEMP"}
        if session and session.market_open <= local < session.market_close + timedelta(minutes=21):
            file = self.data / "shadow" / f"{local.date()}.jsonl"
            if not file.is_file():
                return
            mode = "live"
            stamp = (file.name, file.stat().st_size, int(local.timestamp() // 60))
            if stamp == self.stamp:
                return
            self.next_check = clock + 30
        else:
            if (clock < self.next_download or session and
                    session.market_open - timedelta(hours=1) <= local < session.market_close + timedelta(minutes=30)):
                return
            mode = "download"
            self.next_download = clock + 60
            keys.update(("WEBULL_API_KEY", "WEBULL_API_SECRET", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY"))
        # Never forward any account identifier. The live replay has no network credentials.
        from .repair_evidence import worker_environment
        environment = {k: v for k, v in os.environ.items() if k.upper() in keys}
        if mode == "live":
            environment.update(worker_environment(self, clock))
        self.process = subprocess.Popen(
            [sys.executable, "-B", "-m", "god_help_tradebot.shadow_study", "--root", str(self.root),
             "--data", str(self.data), "--mode", mode], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=environment)
        self.watchdog.started(clock)
        if mode == "live":
            self.stamp = stamp
        else:
            self.next_download = clock + 3600

    def close(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
