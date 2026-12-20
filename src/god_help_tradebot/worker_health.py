"""Manage only the child processes opened by the two background research workers."""
import logging


class WorkerWatchdog:
    def __init__(self, name: str, limit_seconds: int) -> None:
        self.name = name
        self.limit_seconds = limit_seconds
        self.deadline: float | None = None
        self.stopping = False

    def started(self, now: float) -> None:
        self.deadline = now + self.limit_seconds
        self.stopping = False

    def busy(self, process, now: float) -> bool:
        """Never wait in a trading cycle or replace an unreaped child."""
        if process is None or process.poll() is not None:
            return False
        if self.deadline is not None and now >= self.deadline:
            self.deadline = now + 15
            logging.getLogger("god_help_tradebot").warning(
                "[research_timeout] %s exceeded %ds, requesting %s", self.name,
                self.limit_seconds, "kill" if self.stopping else "termination")
            try:
                if self.stopping:
                    process.kill()
                else:
                    process.terminate()
            except ProcessLookupError:
                pass  # Child exited between poll and signal. Reap on the next poll.
            self.stopping = True
        return True
