"""Killable spawn-process boundary for potentially blocking vendor/model calls."""
import multiprocessing as mp
import time


def invoke(pipe, function, args):
    try:
        pipe.send(('ok', function(*args)))
    except BaseException as error:
        pipe.send(('error', type(error).__name__))
    finally:
        pipe.close()


class WorkerBoundary:
    def __init__(self, timeout=10, max_failures=3, cooldown=30):
        self.timeout, self.max_failures, self.cooldown = timeout, max_failures, cooldown
        self.failures = self.restarts = 0
        self.blocked_until = 0
        self.last_progress = None
        self.last_error = None

    def call(self, function, *args):
        if time.monotonic() < self.blocked_until:
            raise RuntimeError('Worker circuit open')
        context = mp.get_context('spawn')
        parent, child = context.Pipe(duplex=False)
        process = context.Process(target=invoke, args=(child, function, args), daemon=True)
        process.start()
        child.close()
        try:
            if not parent.poll(self.timeout):
                raise TimeoutError('Worker made no progress before deadline')
            result, value = parent.recv()
            if result != 'ok':
                raise RuntimeError(value)
            self.failures = 0
            self.last_progress = time.time()
            self.last_error = None
            return value
        except (TimeoutError, RuntimeError, EOFError) as error:
            self.failures += 1
            self.restarts += 1
            self.last_error = type(error).__name__
            self.blocked_until = time.monotonic() + (self.cooldown if self.failures >= self.max_failures else min(2 ** self.failures, 10))
            raise
        finally:
            if process.is_alive():
                process.terminate()
            process.join(timeout=2)
            if process.is_alive():
                process.kill()
                process.join(timeout=2)
            parent.close()
