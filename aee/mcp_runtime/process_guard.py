"""Native process-group guardian; no task/config input beyond argv/stdin.

Runs inside the runner-created session. Parent death kills the entire session's
process group, rather than leaving an orphan CLI after a gateway crash.
"""
import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def _reap_descendants():
    # Linux reparents orphaned descendants here, even across setsid().
    # Only this single-threaded guard waits on its children, so their PIDs
    # cannot be reused between reading children and signaling them.
    # The bounded sweep can end before a D-state task services SIGKILL or
    # before a burst of forked descendants is fully reaped. A false result
    # leaves cleanup unverified and maps to guard exit 125.
    children = Path(f'/proc/self/task/{os.getpid()}/children')
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid:
            continue
        for value in children.read_text().split():
            try:
                os.kill(int(value), signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(.01)
    return False


def main():
    parent = int(sys.argv[1])
    args = sys.argv[2:]
    reap = args[:1] == ['--reap-descendants']
    if reap:
        if not sys.platform.startswith('linux'):
            # kqueue and process groups cannot prove that a setsid child exited.
            return 125
        args = args[1:]
    stopping = False

    def terminate(*_):
        nonlocal stopping
        if reap:
            stopping = True
        else:
            os.killpg(os.getpgrp(), signal.SIGKILL)
    signal.signal(signal.SIGTERM, terminate)
    if sys.platform == 'darwin':
        import select
        import threading
        watcher = select.kqueue()
        try:
            watcher.control([select.kevent(parent, filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT)], 0, 0)
        except OSError:
            watcher.close()
            return 125

        def watch_parent():
            try:
                watcher.control(None, 1)
            finally:
                # A failed watcher provides no lifecycle guarantee either.
                terminate()
        threading.Thread(target=watch_parent, daemon=True).start()
    elif sys.platform.startswith('linux'):
        libc = ctypes.CDLL(None, use_errno=True)
        if reap and libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            return 125
        if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            return 125
    else:
        return 125
    if os.getppid() != parent:
        terminate()
    try:
        if args[:1] == ['--cwd-fd']:
            if len(args) < 4 or args[2] != '--':
                return 125
            fd = int(args[1])
            os.fchdir(fd)
            os.close(fd)
            args = args[3:]
        if stopping:
            return 143
        child = subprocess.Popen(args, close_fds=True)
        if not reap:
            code = child.wait()
        else:
            while not stopping:
                try:
                    code = child.wait(timeout=.05)
                    break
                except subprocess.TimeoutExpired:
                    continue
            else:
                code = 143
            if not _reap_descendants():
                return 125
            child.poll()
    except OSError:
        return 125
    return code if code >= 0 else 128 - code


if __name__ == '__main__':
    sys.exit(main())
