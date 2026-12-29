#!/usr/bin/with-contenv python3
"""Runs Bambu Studio for the print queue.

On the server this file is a service inside the bambustudio container (mounted as /custom-services.d), and the print
queue sends it projects over HTTP. On a PC the print queue imports it and calls run() directly.
"""
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

STUDIO, PORT = os.environ.get('BAMBU_STUDIO', '/opt/bambustudio/AppRun'), 8770
TYPE = 'application/x-3mf'  # browsers do not let other websites send this type
STARTED = time.time()
SCREENS = Path('/tmp/.X11-unix')
COMMANDS = {'/arrange': ['--arrange', '1'], '/slice': ['--slice', '0']}


def run(studio, action, project, name=''):
    """Arrange or slice a project (the bytes of a 3MF file) and return the new project, or open it on the screen."""
    if action == '/open':
        return show(studio, project, name)
    with tempfile.TemporaryDirectory() as folder:
        source, done, result = (Path(folder, name) for name in ('in.3mf', 'out.3mf', 'result.json'))
        source.write_bytes(project)
        # Low priority, so that slicing in the background does not slow down other work.
        first = ['nice', '-n', '10'] if os.name == 'posix' else []
        subprocess.run([*first, studio, *COMMANDS[action], '--outputdir', folder, '--export-3mf', done.name, str(source)],
                       timeout=300, capture_output=True, creationflags=getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0))
        if done.is_file():
            return done.read_bytes()
        raise ValueError(json.loads(result.read_text('utf-8'))['error_string'] if result.is_file() else 'no answer')


def display():
    """Return the desktop's display, or '' if there is none yet.

    DISPLAY always says :0. But after a restart of the container an old lock file can make the desktop take :1.
    """
    for screen in sorted(SCREENS.glob('X*')):
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.connect(str(screen))
            return f':{screen.name[1:]}'
        except OSError:
            pass  # left over from before the restart
    return ''


def wait_for_desktop():
    """Right after the container starts, wait for its desktop. Then let its own empty window open first, so ours ends up on top."""
    while not display():
        if time.time() - STARTED > 60:
            raise ValueError('The desktop in the Bambu Studio container is not running. Stop and start Bambu Studio, then try again.')
        time.sleep(1)
    time.sleep(max(0, STARTED + 15 - time.time()))


def show(studio, project, name):
    env = dict(os.environ)
    if env.get('WAYLAND_DISPLAY'):
        wait_for_desktop()
        env['DISPLAY'] = display()
    folder = Path(tempfile.gettempdir(), 'print-queue')
    folder.mkdir(exist_ok=True)
    for old in folder.glob('*.3mf'):
        if time.time() - old.stat().st_mtime > 7 * 86400:
            try:
                old.unlink()
            except OSError:
                pass  # still open
    target, messages = folder / (re.sub(r'[^\w #(),.-]', '', name)[:120].strip() + '.3mf'), folder / 'messages.txt'
    target.write_bytes(project)
    with messages.open('wb') as log:
        window = subprocess.Popen([studio, str(target)], env=env, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True)
    try:
        code = window.wait(2)
    except subprocess.TimeoutExpired:
        return b''
    if code:
        last = messages.read_text('utf-8', 'replace').strip().splitlines()[-1:]
        raise ValueError(f"Bambu Studio closed again right away (code {code}). {''.join(last)[:300]}")
    return b''


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, data):
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200, f'The print queue helper is running. Display: {display()}'.encode())

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path not in (*COMMANDS, '/open') or self.headers['Content-Type'] != TYPE:
            return self.reply(404, b'Not found')
        project = self.rfile.read(int(self.headers['Content-Length']))
        try:
            self.reply(200, run(STUDIO, url.path, project, parse_qs(url.query).get('name', ['print'])[0]))
        except Exception as e:
            self.reply(422, (str(e) if isinstance(e, ValueError) else f'{type(e).__name__}: {e}').encode())


if __name__ == '__main__':
    if os.name == 'posix' and os.getuid() == 0:  # become the user that the container's desktop runs as
        import pwd
        user = pwd.getpwnam('abc')
        os.initgroups('abc', user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)
    print(f'Print queue helper: listening on port {PORT}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
