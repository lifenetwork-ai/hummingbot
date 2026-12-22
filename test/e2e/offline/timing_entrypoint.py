"""Capture every ladder dispatch and OPEN on the offline watchdog thread."""
import os
import sys
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))


def main():
    from hummingbot.cli import service, service_processes

    class LadderDiagnostics(service.EngineDiagnostics):
        def __init__(self):
            super().__init__()
            self.quotes = deque(maxlen=256)
            self.overflow = 0

        def _retain_submission(self, row):
            super()._retain_submission(row)
            if row['operation'] in ('quote.buy_send', 'quote.sell_send', 'quote.buy_open', 'quote.sell_open', 'order.submit'):
                if len(self.quotes) == self.quotes.maxlen:
                    self.overflow += 1
                self.quotes.append(row)

        def _publish_submissions(self, now):
            super()._publish_submissions(now)
            with self.lock:
                batch = list(self.quotes)
                self.quotes.clear()
                dropped, self.overflow = self.overflow, 0
            # Keep the normal sampled stream unchanged and distinguish the
            # offline copy so the harness never fills holes from another run.
            for index, row in enumerate(batch):
                self._deliver(dict(event='order_submission_stages', offline_ladder=True,
                                   at_ns=now, process_id=os.getpid(), completed=[row],
                                   dropped_since_previous=dropped if index == 0 else 0))

    if '--role' not in sys.argv:
        service_processes.child_command = lambda role: [sys.executable, __file__, '--role', role]
    else:
        service.EngineDiagnostics = LadderDiagnostics
    service.main()


if __name__ == '__main__':
    main()
