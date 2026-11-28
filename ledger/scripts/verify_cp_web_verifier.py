#!/usr/bin/env python3
"""Temporary RC-13 C visual harness: stdlib HTTP + Chromium DevTools protocol."""
import base64
import json
import os
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = Path('/tmp/rc13-c-verifier-evidence')
OUT.mkdir(exist_ok=True)
HTML = (ROOT / 'ledger/admin_static/index.html').read_bytes()
STATE = {'version': 1, 'posts': [], 'requests': []}
GATES = ('g15_recovery_judge', 'recovery_triage', 'g2_judge')
FIELDS = ('model_id', 'gateway_url', 'concurrency_limit', 'timeout_s',
          'per_call_budget_usd', 'daily_budget_usd')


def config_data():
    layers = {'global': {'scope': 'global', 'model_id': 'glm-5.3-flash',
                         'concurrency_limit': 2, 'timeout_s': 30,
                         'per_call_budget_usd': 0.01, 'daily_budget_usd': 0.5,
                         'version': 1},
              'gate': {}, 'tier': {}}
    for post in STATE['posts']:
        cfg = {k: post.get(k) for k in FIELDS}
        cfg.update(scope=post['scope'], version=STATE['version'])
        if post['scope'] == 'global':
            layers['global'] = cfg
        elif post['scope'] == 'gate':
            layers['gate'][post['gate']] = cfg
        else:
            layers['tier'].setdefault(post['gate'], {})[post['risk_tier']] = cfg
    resolved = {}
    for gate in GATES:
        resolved[gate] = {'global': merge(layers, gate, None), 'tier': {}}
        for tier in ('low', 'high'):
            resolved[gate]['tier'][tier] = merge(layers, gate, tier)
    return {'realm_id': 'visual-test', 'version': STATE['version'],
            'layers': layers, 'resolved': resolved,
            'models': [{'id': 'glm-5.3-flash'}, {'id': 'zcode'}]}


def merge(layers, gate, tier):
    cfg = {'model_id': None, 'gateway_url': None, 'concurrency_limit': 2,
           'timeout_s': 170, 'per_call_budget_usd': 0.5, 'daily_budget_usd': 5,
           'source': 'builtin'}
    candidates = [('global', layers['global']),
                  ('gate', layers['gate'].get(gate)),
                  ('tier', layers['tier'].get(gate, {}).get(tier) if tier else None)]
    for source, layer in candidates:
        if not layer:
            continue
        for field in FIELDS:
            if layer.get(field) is not None:
                cfg[field] = layer[field]
        cfg.update(source=source, version=layer['version'])
    return cfg


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ('/admin', '/admin/index.html'):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(HTML)))
            self.end_headers()
            self.wfile.write(HTML)
            return
        if self.path == '/api/v1/admin/verifier-llm':
            auth = self.headers.get('Authorization', '')
            STATE['requests'].append({'method': 'GET', 'auth': bool(auth)})
            if auth != 'Bearer visual-test-token':
                self.send_json(401, {'detail': 'admin.ops token required'})
            else:
                self.send_json(200, config_data())
            return
        self.send_json(404, {'detail': 'not found'})

    def do_POST(self):
        if self.path != '/api/v1/admin/verifier-llm':
            self.send_json(404, {'detail': 'not found'})
            return
        if self.headers.get('Authorization') != 'Bearer visual-test-token':
            self.send_json(401, {'detail': 'admin.ops token required'})
            return
        length = int(self.headers.get('Content-Length', 0))
        body = json.loads(self.rfile.read(length))
        STATE['posts'].append(body)
        STATE['version'] += 1
        self.send_json(200, {'ok': True, 'version': STATE['version'], 'new': body})


class CDP:
    def __init__(self, ws_url):
        from urllib.parse import urlparse
        u = urlparse(ws_url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (f'GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n'
                   f'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                   f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n')
        self.sock.sendall(request.encode())
        response = b''
        while b'\r\n\r\n' not in response:
            response += self.sock.recv(4096)
        if b' 101 ' not in response.split(b'\r\n', 1)[0]:
            raise RuntimeError(response.decode(errors='replace'))
        self.next_id = 0

    def send_frame(self, payload):
        data = payload.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        if len(data) < 126:
            header.append(0x80 | len(data))
        elif len(data) < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack('!H', len(data)))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack('!Q', len(data)))
        header.extend(mask)
        header.extend(bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        self.sock.sendall(header)

    def recv_exact(self, n):
        chunks = []
        while n:
            data = self.sock.recv(n)
            if not data:
                raise EOFError('CDP closed')
            chunks.append(data)
            n -= len(data)
        return b''.join(chunks)

    def recv_frame(self):
        while True:
            head = self.recv_exact(2)
            opcode = head[0] & 0x0f
            length = head[1] & 0x7f
            if length == 126:
                length = struct.unpack('!H', self.recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack('!Q', self.recv_exact(8))[0]
            mask = self.recv_exact(4) if head[1] & 0x80 else None
            data = self.recv_exact(length)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 1:
                return json.loads(data)
            if opcode == 8:
                raise EOFError('CDP closed')

    def call(self, method, params=None):
        self.next_id += 1
        ident = self.next_id
        self.send_frame(json.dumps({'id': ident, 'method': method,
                                    'params': params or {}}))
        while True:
            response = self.recv_frame()
            if response.get('id') == ident:
                if 'error' in response:
                    raise RuntimeError(response['error'])
                return response.get('result', {})

    def eval(self, expression):
        result = self.call('Runtime.evaluate', {'expression': expression,
                                                'awaitPromise': True,
                                                'returnByValue': True})
        if 'exceptionDetails' in result:
            raise RuntimeError(result['exceptionDetails'])
        return result['result'].get('value')


def wait_until(fn, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(.1)
    raise TimeoutError('browser condition not met')


def screenshot(cdp, name):
    cdp.eval('window.scrollTo(0,0)')
    data = cdp.call('Page.captureScreenshot', {'format': 'png',
                                               'captureBeyondViewport': False})
    (OUT / name).write_bytes(base64.b64decode(data['data']))


def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(prefix='rc13-c-chromium-', dir='/tmp') as profile:
        font_dir = Path(profile) / 'fonts'
        font_dir.mkdir()
        (font_dir / 'fonts.conf').write_text('''<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <dir>/usr/share/fonts</dir>
  <cachedir>''' + str(font_dir) + '''</cachedir>
  <match target="pattern"><test qual="any" name="family"><string>sans-serif</string></test>
    <edit name="family" mode="prepend" binding="strong"><string>Noto Sans CJK SC</string></edit></match>
</fontconfig>''')
        env = dict(os.environ, FONTCONFIG_FILE=str(font_dir / 'fonts.conf'))
        font_source = Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc')
        font_css = ''
        if font_source.exists():
            encoded = base64.b64encode(font_source.read_bytes()).decode()
            font_css = ("const fontStyle=document.createElement('style');"
                        "fontStyle.textContent=`@font-face{font-family:RC13Evidence;"
                        f"src:url(data:font/ttf;base64,{encoded}) format('truetype');}}"
                        "body,button,input,select{font-family:RC13Evidence,sans-serif!important}`;"
                        "document.head.appendChild(fontStyle);")
        proc = subprocess.Popen([
            '/snap/bin/chromium', '--headless', '--no-sandbox',
            '--disable-gpu', '--disable-dev-shm-usage',
            '--font-render-hinting=none', '--remote-debugging-port=0',
            '--remote-allow-origins=*', '--user-data-dir=' + profile,
            '--window-size=1440,1050', 'about:blank'],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)
        try:
            # Snap 隔离时 profile 内 DevToolsActivePort 可能不可见；调试端口
            # 由 Chromium 自己打印，从 stderr 读取并立即消费，不猜测固定端口。
            import re
            deadline = time.time() + 20
            debug_line = ''
            while time.time() < deadline:
                line = proc.stderr.readline()
                if 'DevTools listening on ' in line:
                    debug_line = line
                    break
                if proc.poll() is not None:
                    raise RuntimeError('Chromium exited: ' + line)
            match = re.search(r'DevTools listening on ws://127\.0\.0\.1:(\d+)/', debug_line)
            if not match:
                raise RuntimeError('Chromium DevTools endpoint not found')
            debug_port = int(match.group(1))
            threading.Thread(target=lambda: [None for _ in proc.stderr], daemon=True).start()
            tabs = json.load(urllib.request.urlopen(
                f'http://127.0.0.1:{debug_port}/json/list'))
            page = next(t for t in tabs if t['type'] == 'page')
            cdp = CDP(page['webSocketDebuggerUrl'])
            cdp.call('Page.enable')
            cdp.call('Runtime.enable')
            cdp.call('Emulation.setDeviceMetricsOverride',
                     {'width': 1440, 'height': 1050, 'deviceScaleFactor': 1,
                      'mobile': False})
            cdp.call('Page.navigate', {'url':
                     f'http://127.0.0.1:{server.server_address[1]}/admin'})
            wait_until(lambda: cdp.eval("document.readyState === 'complete'"))
            if font_css:
                cdp.eval(font_css)
                wait_until(lambda: cdp.eval("document.fonts.load('14px RC13Evidence', '验收器').then(v => v.length > 0)"))
            cdp.eval("document.querySelector('[data-view=verifier]').click()")
            wait_until(lambda: cdp.eval("!document.getElementById('verifier-auth-guide').classList.contains('hidden')"))
            screenshot(cdp, '01-unauthenticated-401.png')
            cdp.eval("document.getElementById('token-input').value='visual-test-token'; saveToken();")
            wait_until(lambda: cdp.eval("document.getElementById('v-model-id').value === 'glm-5.3-flash'"))
            screenshot(cdp, '02-loaded-desktop.png')
            # 真实提交 gate 覆盖；改变模型名便于观察保存后的 GET 重读。
            cdp.eval("document.getElementById('v-scope').value='gate'; updateVerifierScope(true);")
            cdp.eval("document.getElementById('v-model-id').value='glm-5.3-flash-gate'; markVerifierDirty();")
            cdp.eval("document.getElementById('verifier-save').click()")
            wait_until(lambda: len(STATE['posts']) == 1)
            wait_until(lambda: cdp.eval("document.getElementById('verifier-status').textContent.includes('保存成功')"))
            screenshot(cdp, '03-saved-gate-desktop.png')
            cdp.eval("document.getElementById('verifier-resolution').scrollIntoView({block:'start'})")
            screenshot(cdp, '04-resolution-chain.png')
            cdp.eval('window.scrollTo(0,0)')
            cdp.call('Emulation.setDeviceMetricsOverride',
                     {'width': 390, 'height': 844, 'deviceScaleFactor': 1,
                      'mobile': True})
            screenshot(cdp, '05-mobile.png')
            report = {'get_count': sum(r['method'] == 'GET' for r in STATE['requests']),
                      'authenticated_get_count': sum(r['auth'] for r in STATE['requests']),
                      'post_bodies': STATE['posts'],
                      'browser': cdp.eval('navigator.userAgent'),
                      'final_status': cdp.eval("document.getElementById('verifier-status').textContent"),
                      'horizontal_overflow_mobile': cdp.eval('document.documentElement.scrollWidth > window.innerWidth')}
            (OUT / 'browser-result.json').write_text(json.dumps(report, indent=2))
            print(json.dumps(report, indent=2))
            print('screenshots:', OUT)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    main()
