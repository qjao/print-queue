"""Starts and stops the Bambu Studio container for the print queue, and tells whether it runs.

Access to Docker is as good as full access to the server. So only this small service has it: it works on one fixed
container, knows two actions, and only the print queue can reach it (see compose.yaml).
"""
import json
import os
import socket
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONTAINER, SOCKET, PORT = os.environ.get('CONTAINER', 'bambustudio'), '/var/run/docker.sock', 8771


class Docker(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(60)
        self.sock.connect(SOCKET)


def ask(method, action):
    docker = Docker('docker')
    try:
        docker.request(method, f'/containers/{CONTAINER}/{action}')
        reply = docker.getresponse()
        data = reply.read()
    finally:
        docker.close()
    if reply.status >= 400:
        raise ValueError(f"Docker: {json.loads(data).get('message', reply.status)}")
    return data


def state():
    return 'running' if json.loads(ask('GET', 'json'))['State']['Running'] else 'stopped'


class Handler(BaseHTTPRequestHandler):
    def answer(self, action=None):
        try:
            if action:
                ask('POST', action)
            status, text = 200, state()
        except Exception as e:
            status, text = 502, str(e)
        self.send_response(status)
        self.send_header('Content-Length', str(len(text.encode())))
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        self.answer()

    def do_POST(self):
        if self.path in ('/start', '/stop'):
            self.answer(self.path[1:])
        else:
            self.send_error(404)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
