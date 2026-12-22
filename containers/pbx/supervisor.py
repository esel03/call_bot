"""Private Asterisk + unmodified project bridge in one isolated namespace."""
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import time

CONTROL = Path('/run/agrobot-handsets/control')
ROOT = Path('/tmp/agropbx')
ASTERISK = ['/usr/sbin/asterisk', '-C', '/etc/agrobot-sip/asterisk.conf']


def cli(cmd):
    proc = subprocess.run([*ASTERISK, '-rx', cmd], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=1.5, text=True)
    return proc.stdout if not proc.returncode else ''


def ready():
    if not (ROOT / 'run/asterisk.ctl').is_socket():
        return False
    try:
        modules = cli('module show')
        for module in ('app_audiosocket', 'res_audiosocket', 'res_clioriginate', 'pbx_config', 'func_timeout'):
            if not any(row.startswith(module + '.so') and 'Running' in row for row in modules.splitlines()):
                return False
        plan = cli('dialplan show')
        return all(s in plan for s in ('agrobot-web-subscriber', 'agrobot-web-robot',
                                       '127.0.0.1:19054', '127.0.0.1:19055'))
    except (OSError, subprocess.TimeoutExpired):
        return False


def healthy():
    if not ready() or not CONTROL.is_socket():
        return False
    info = CONTROL.stat()
    if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (os.getuid(), os.getgid(), 0o660):
        return False
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(1)
        sock.connect(str(CONTROL))
        # Close without supplying roles or identifiers. No call is created.
        return True


def main():
    sys.path.insert(0, '/opt/pbx')
    from isolated import check_network
    check_network()
    if sys.argv[1:] == ['check']:
        return 0 if healthy() else 1
    if len(sys.argv) != 1:
        raise SystemExit('Unexpected arguments')
    info = CONTROL.parent.stat()
    if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (os.getuid(), os.getgid(), 0o2750):
        raise SystemExit('Initialize a new dedicated handsets volume from the PBX image first (10002:10001, 2750)')
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    for name in ('run', 'log', 'spool', 'cache', 'keys', 'lib', 'agi'):
        (ROOT / name).mkdir(mode=0o700, exist_ok=True)
    children = []
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        ast = subprocess.Popen([*ASTERISK, '-fn'], stdin=subprocess.DEVNULL)
        children.append(ast)
        deadline = time.monotonic() + 18
        while not stopping and ast.poll() is None and not ready():
            if time.monotonic() >= deadline:
                print(cli('module show'), cli('dialplan show'), file=sys.stderr)
                raise SystemExit('Asterisk modules or isolated dialplan unavailable')
            time.sleep(.2)
        if stopping:
            return 0
        if ast.poll() is not None:
            return 1
        bridge = subprocess.Popen([sys.executable, '-IB', '-u', '/opt/pbx/bridge.py'],
                                  stdin=subprocess.DEVNULL)
        children.append(bridge)
        while not stopping:
            if any(child.poll() is not None for child in children):
                return 1
            time.sleep(.25)
        return 0
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


if __name__ == '__main__':
    sys.exit(main())
