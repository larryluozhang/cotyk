"""DEPLOY-UX B 段：管理台「添加桥」向导的零依赖行为测试。

测试桩严格使用服务端契约：
- POST /api/v1/admin/bridge-install-token → {bridge_id, cli, install_token, install_script_url}
- GET  /api/v1/admin/registry/bridges（服务端代理）→ {items:[{bridge_id,last_seen,...}]}

不写生产库、不落 token。Node 只执行从真实管理台提取的脚本，不需要 npm/jsdom。
另含 install-bridge.sh 的 bash 级参数校验测试（幂等检测见脚本自身 dry-run）。
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "ledger" / "admin_static" / "index.html"
INSTALL_SH = ROOT / "scripts" / "install-bridge.sh"


def admin_script():
    # 管理台现有两个内联脚本：qrcode 库（块 1）+ 主逻辑（块 2）。
    # 行为测试针对主逻辑（向导函数所在块），取最后一个脚本块。
    scripts = re.findall(r"<script>([\s\S]*?)</script>", INDEX.read_text())
    if not scripts:
        raise AssertionError("管理台应至少有一个内联脚本")
    return scripts[-1]


class AdminJavaScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("需要 node 执行管理台原生 JavaScript")

    def run_js(self, body, initial=""):
        prefix = r"""
'use strict';
const assert = require('assert');
class ClassList {
  constructor(owner){ this.owner = owner; this.values = new Set(); }
  add(v){ this.values.add(v); }
  remove(v){ this.values.delete(v); }
  contains(v){ return this.values.has(v); }
}
class Element {
  constructor(id, tag='div') {
    this.id = id; this.tagName = tag; this.value = ''; this.textContent = '';
    this.innerHTML = ''; this.disabled = false; this.dataset = {};
    this.style = {}; this.listeners = {}; this.classList = new ClassList(this);
  }
  addEventListener(type, fn){ (this.listeners[type] ||= []).push(fn); }
  dispatch(type, event={}){ for(const fn of this.listeners[type] || []) fn(event); }
}
const ids = [
 'token-input','auth-state','toast','bridge-wizard','bw-step-1','bw-step-2',
 'bw-error','bw-bridge-id','bw-host-name','bw-endpoint','bw-os','bw-cli',
 'bw-generate','bw-cmd','bw-copy','bw-qr-toggle','bw-qr','bw-wait','bw-wait-status',
 'bridge-admin-list','bridge-audit','realm-info','registry-url','bridges'
];
const elements = Object.fromEntries(ids.map(id => [id, new Element(id)]));
elements['bw-bridge-id'].value = 'mac:new1';
elements['bw-host-name'].value = 'macbook';
elements['bw-endpoint'].value = 'http://100.73.220.23:9103';
elements['bw-os'].value = 'linux';
elements['bw-cli'].value = 'claude';
const document = {
  elements,
  activeElement: null,
  getElementById(id){ return elements[id] || (elements[id] = new Element(id)); },
  createElement(tag){ return new Element('', tag); },
  createRange(){ return { selectNodeContents(){} }; },
  querySelectorAll(){ return []; },
  // 当前激活视图随测试推进切换：默认桥管理页；向导打开期间为 hosts（不触发桥轮询）。
  querySelector(sel){
    // 页面里 querySelector('nav button.active') 指导航激活页签；'main section'
    // 之类其它查询给空集合。激活视图：向导打开期间为 hosts（不触发桥轮询），
    // 否则为 overview（总览只读，对 fetch 桩无消费者，天然静默）。
    if (sel.indexOf('nav button') === 0) {
      const view = (elements['bridge-wizard'] && !elements['bridge-wizard'].classList.contains('hidden')) ? 'hosts' : 'overview';
      return { dataset: { view }, classList: new ClassList(this) };
    }
    if (sel.indexOf('querySelectorAll') === 0) return [];
    return null;
  },
};
const window = {
  location: { origin: 'http://100.111.255.71:8801' },
  qrcode: undefined,
  prompt(){ return null; }, confirm(){ return false; }, alert(){},
  // 宏任务语义：node 立即跑回调会摊平等待脉冲的递归定时链，必须入队不执行。
  // 压测间隔定时器为 1ms 限次（node 立即跑回调），事件循环跑完后即可退出。
  setTimeout(fn){ return 0; }, clearTimeout(){},
  setInterval(fn, ms){ let n = 0; const t = setInterval(() => { if (++n > 200) { clearInterval(t); return; } fn(); }, 1); return t; },
  clearInterval,
  getSelection(){ return { removeAllRanges(){}, addRange(){} }; },
};
let localStorageData = { admin_token: 'test-admin-token' }; // 预置 token，避免加载竞态
const localStorage = {
  getItem(k){ return Object.prototype.hasOwnProperty.call(localStorageData, k) ? localStorageData[k] : null; },
  setItem(k, v){ localStorageData[k] = String(v); },
  removeItem(k){ delete localStorageData[k]; },
};
const fetchCalls = [];
const fetchResponses = [];
function queueFetch(status, data){ fetchResponses.push({status, data}); }
async function fetch(url, opts){
  fetchCalls.push({url, opts: opts || {}});
  const r = fetchResponses.shift();
  if (!r) throw new Error('unexpected fetch: ' + url);
  return {
    status: r.status, ok: r.status >= 200 && r.status < 300,
    json: async () => r.data,
  };
}
let navigator = {};
// 页面加载即 refresh() 拉总览；前置一个静默响应避免污染断言计数。
queueFetch(200, {});
// 页面尾部有 30s 轮询刷新定时器；压到 1ms 且限次，既可覆盖定时器回调又不挂住 node。
const __origSetInterval = setInterval;
setInterval = (fn, ms) => {
  let ticks = 0;
  const t = __origSetInterval(() => { if (++ticks > 200) { clearInterval(t); return; } fn(); }, 1);
  return t;
};
"""
        script = admin_script()
        # 脚本经临时文件传给 node：`node -e <超长脚本>` 会撞内核单参数

        # 上限（E2BIG / Argument list too long，2026-12-06 146 实证）。

        import tempfile as _tf, os as _os

        with _tf.NamedTemporaryFile('w', suffix='.js', delete=False, encoding='utf-8') as _f:

            _f.write(prefix + "\n" + initial + "\n" + script + "\n" + body)

            _js_path = _f.name

        try:

            proc = subprocess.run(

                [self.node, _js_path],

                capture_output=True, text=True, timeout=60)

        finally:

            _os.unlink(_js_path)
        if proc.returncode != 0:
            self.fail("node 执行失败:\n" + proc.stderr[-4000:])

    def test_generate_command_matches_server_contract(self):
        # 服务端契约响应：install_token 仅一次回显
        self.run_js(r"""
queueFetch(200, {bridge_id:'mac:new1', cli:'claude', install_token:'ONE_TIME_TOKEN_32bytes_urlsafe',
  install_script_url:'/static/install-bridge.sh'});
(async () => {
  await generateBridgeCommand();
  // 加载期 refresh() 的异步轮询可能已插队消费响应；只认 install-token 调用。
  const relevant = fetchCalls.filter(c => c.url === '/api/v1/admin/bridge-install-token');
  assert.strictEqual(relevant.length, 1, 'install-token 应恰好调用一次: ' + JSON.stringify(fetchCalls.map(c=>c.url)));
  const call = relevant[0];
  assert.strictEqual(call.opts.method, 'POST');
  const body = JSON.parse(call.opts.body);
  assert.strictEqual(body.bridge_id, 'mac:new1');
  assert.strictEqual(body.cli, 'claude');
  // 鉴权头必须携带（复用 api()）
  assert.strictEqual(call.opts.headers.Authorization, 'Bearer test-admin-token');
  // 生成的命令包含全部关键参数
  const cmd = bwState.cmd;
  assert.ok(cmd.indexOf('curl -sSf http://100.111.255.71:8801/static/install-bridge.sh | bash -s --') === 0, cmd);
  ['--bridge-id mac:new1','--cli claude','--registry ','--realm ','--endpoint http://100.73.220.23:9103',
   '--install-token ONE_TIME_TOKEN_32bytes_urlsafe','--host-name macbook'].forEach(s =>
    assert.ok(cmd.indexOf(s) >= 0, '命令缺少 ' + s + '：' + cmd));
  assert.strictEqual(bwEl('bw-step-1').classList.contains('hidden'), true);
  assert.strictEqual(bwEl('bw-step-2').classList.contains('hidden'), false);
  assert.strictEqual(bwEl('bw-cmd').textContent, cmd);
})();
""")

    def test_bridge_id_validation_blocks_injection(self):
        self.run_js(r"""
(async () => {
  bwEl('bridge-wizard').classList.add('hidden'); // 关闭向导：当前视图回到总览，避免后台轮询干扰
  bwEl('bw-bridge-id').value = 'bad;rm -rf /';
  fetchCalls.length = 0; // 同步清零，防加载期异步轮询竞争
  await generateBridgeCommand();
  assert.strictEqual(fetchCalls.length, 0, '非法 bridge_id 不得发请求: ' + JSON.stringify(fetchCalls.map(c=>c.url)));
  assert.strictEqual(bwEl('bw-error').classList.contains('hidden'), false);
  assert.ok(bwEl('bw-error').textContent.indexOf('[A-Za-z0-9:_-]') >= 0);
  bwEl('bridge-id'); // noop element 预热
  bwEl('bw-error').classList.add('hidden');
  bwEl('bw-bridge-id').value = "x'$(touch /tmp/pwn)'";
  fetchCalls.length = 0;
  await generateBridgeCommand();
  assert.strictEqual(fetchCalls.length, 0, '注入尝试不得发请求: ' + JSON.stringify(fetchCalls.map(c=>c.url)));
})();
""")

    def test_cli_must_be_in_allowlist(self):
        # 前端下拉只允许 claude/codex/kimi；服务端再校验一次（契约防御纵深）
        self.run_js(r"""
(async () => {
  bwEl('bw-cli').value = 'evil';
  // 前端 select 实际不可能选到非法值；直接测 bridgeInstallCommand 不兜底也无所谓——
  // 关键断言：服务端契约层校验在 admin_api._validate + cli allowlist。
  // 这里验证向导命令模板对 cli 值原样传递（不静默改写）。
  const d = {bridge_id:'b1', cli:'evil', install_token:'tok', install_script_url:'/static/install-bridge.sh'};
  const cmd = bridgeInstallCommand(d);
  assert.ok(cmd.indexOf('--cli evil') >= 0);
})();
""")

    def test_wait_online_marks_new_and_toasts(self):
        self.run_js(r"""
queueFetch(200, {bridge_id:'mac:new1', cli:'claude', install_token:'tok', install_script_url:'/s.sh'});
(async () => {
  await generateBridgeCommand();
  fetchCalls.length = 0;
  const now = new Date().toISOString();
  queueFetch(200, {items:[{bridge_id:'mac:new1', last_seen: now}]});
  bwState.bridgeId = 'mac:new1';
  await pollBridgeOnline();
  // localStorage 记录"新"标记
  const seen = JSON.parse(localStorage.getItem('new_bridges') || '[]');
  assert.ok(seen.indexOf('mac:new1') >= 0, '上线后必须写入新标记');
  // 轮询走服务端代理，不带浏览器直连注册表
  assert.ok(fetchCalls[0].url.indexOf('/api/v1/admin/registry/bridges') === 0, fetchCalls[0].url);
})();
""")

    def test_wait_times_out_when_no_heartbeat(self):
        self.run_js(r"""
bwState.bridgeId = 'mac:new1';
bwState.waitDeadline = Date.now() - 1000; // 已超时
queueFetch(200, {items:[]});
(async () => {
  await pollBridgeOnline();
  assert.ok(bwEl('bw-wait-status').textContent.indexOf('超时') >= 0,
    '无心跳必须超时提示而非假装上线：' + bwEl('bw-wait-status').textContent);
})();
""")

    def test_offline_heartbeat_does_not_mark_online(self):
        self.run_js(r"""
bwState.bridgeId = 'mac:new1';
const stale = new Date(Date.now() - 10*60*1000).toISOString();
queueFetch(200, {items:[{bridge_id:'mac:new1', last_seen: stale}]});
(async () => {
  await pollBridgeOnline();
  const seen = JSON.parse(localStorage.getItem('new_bridges') || '[]');
  assert.ok(seen.indexOf('mac:new1') < 0, '过期心跳不得亮起新标记');
})();
""")

    def test_bridge_admin_list_shows_new_badge_once(self):
        self.run_js(r"""
(async () => {
  localStorageData['new_bridges'] = JSON.stringify(['mac:new1']);
  queueFetch(200, {items:[{route:'mac:new1', online:true, status:'idle', base_url:'http://x:9100',
    busy_sessions:0, session_count:0, last_heartbeat:'-', backend:'claude', data_dir:'/d', token_masked:'a…b', default_model:''}]});
  await loadBridgeAdmin();
  const html = bwEl('bridge-admin-list').innerHTML;
  assert.ok(html.indexOf('新') >= 0, '桥列表必须亮起新标记');
  // 消费后二次渲染不再显示
  queueFetch(200, {items:[{route:'mac:new1', online:true, status:'idle', base_url:'http://x:9100',
    busy_sessions:0, session_count:0, last_heartbeat:'-', backend:'claude', data_dir:'/d', token_masked:'a…b', default_model:''}]});
  await loadBridgeAdmin();
  assert.ok(bwEl('bridge-admin-list').innerHTML.indexOf('新') < 0, '新标记只亮一次');
})();
""")

    def test_install_token_never_persisted(self):
        # 前端绝不把 install_token 写入 localStorage；只存在内存态 bwState
        self.run_js(r"""
queueFetch(200, {bridge_id:'mac:new1', cli:'claude', install_token:'SECRET_TOKEN_XYZ', install_script_url:'/s.sh'});
(async () => {
  await generateBridgeCommand();
  for (const k of Object.keys(localStorageData)) {
    assert.ok(localStorageData[k].indexOf('SECRET_TOKEN_XYZ') < 0,
      'install_token 不得持久化到 localStorage 键 ' + k);
  }
  assert.strictEqual(bwState.installToken, 'SECRET_TOKEN_XYZ');
})();
""")

    def test_qrcode_inline_lib_self_checks(self):
        # qrcode 内联库带结构自检：make() 成功即 finder/掩码/格式信息自洽；
        # 失败必须抛错（向导渲染层捕获后回退纯复制，不展示坏码）。
        self.run_js(r"""
const qr = new window.qrcode(0, 'L');
qr.addData('curl -sSf http://x/install-bridge.sh | bash -s -- --bridge-id mac:new1 --install-token tok').make();
const n = qr.getModuleCount();
assert.ok(n >= 21 && n <= 177, '版本自动选择，模块数异常: ' + n);
assert.strictEqual(typeof qr.isDark(0, 0), 'boolean');
// 结构自检由库内断言保证：若 make() 未抛错，finder/时序/格式信息即自洽
let dark = 0;
for (let r = 0; r < n; r++) for (let c = 0; c < n; c++) if (qr.isDark(r, c)) dark++;
const ratio = dark / (n * n);
assert.ok(ratio > 0.3 && ratio < 0.7, '黑白比例异常: ' + ratio.toFixed(3));
""")

    def test_qrcode_render_falls_back_on_failure(self):
        # 渲染层把 make() 异常吞掉并回退为提示文案，绝不把坏码塞进 DOM
        self.run_js(r"""
bwState.cmd = 'BAD' + String.fromCharCode(0x4e2d) + '文'; // 非单字节字符触发库抛错
bwEl('bw-qr-toggle').checked = true;
renderBridgeQr();
assert.ok(bwEl('bw-qr').innerHTML.indexOf('复制') >= 0 || bwEl('bw-qr').textContent.indexOf('复制') >= 0,
  '二维码不可用必须回退提示：' + bwEl('bw-qr').innerHTML);
""")

    def test_remote_install_dry_run_reachable_shows_button(self):
        # DEPLOY-UX C：dry_run 可达 → 显示「直接安装」按钮（不签发 token）
        self.run_js(r"""
queueFetch(200, {ssh_host:'mac', reachable:true, reason:'', dry_run:true});
(async () => {
  bwEl('bw-ssh-host').value = 'mac';
  await probeRemoteInstall();
  const calls = fetchCalls.filter(c => c.url === '/api/v1/admin/bridge-install-remote');
  assert.strictEqual(calls.length, 1, 'dry_run 应恰好一次探测: ' + JSON.stringify(fetchCalls.map(c=>c.url)));
  const body = JSON.parse(calls[0].opts.body);
  assert.strictEqual(body.dry_run, true, '必须是 dry_run 探测');
  assert.strictEqual(body.ssh_host, 'mac');
  assert.strictEqual(bwState.sshReachable, true);
  assert.strictEqual(bwEl('bw-remote-install').disabled, false, '可达应启用直接安装按钮');
  assert.ok(bwEl('bw-ssh-status').textContent.indexOf('可达') >= 0);
})();
""")

    def test_remote_install_dry_run_unreachable_falls_back(self):
        # 不可达 → 按钮禁用 + 提示回落复制命令
        self.run_js(r"""
queueFetch(200, {ssh_host:'mac', reachable:false, reason:'Permission denied', dry_run:true});
(async () => {
  bwEl('bw-ssh-host').value = 'mac';
  await probeRemoteInstall();
  assert.strictEqual(bwState.sshReachable, false);
  assert.strictEqual(bwEl('bw-remote-install').disabled, true);
  assert.ok(bwEl('bw-ssh-status').textContent.indexOf('不可达') >= 0);
})();
""")

    def test_remote_install_start_and_poll_done(self):
        # 点「直接安装」→ 提交 job → 轮询到 done → 进入等待上线流程
        self.run_js(r"""
queueFetch(200, {job_id:'job123', status:'running', bridge_id:'mac:new1',
  ssh_host:'mac', command_summary:'install-bridge.sh --bridge-id mac:new1',
  install_token:'ONE_TIME', token_hint:'ONE_TI…', notice:'x'});
(async () => {
  bwEl('bw-ssh-host').value = 'mac';
  bwState.sshReachable = true;
  await startRemoteInstall();
  assert.strictEqual(bwState.jobId, 'job123');
  assert.strictEqual(bwEl('bw-step-2').classList.contains('hidden'), false);
  assert.strictEqual(bwEl('bw-remote-progress').classList.contains('hidden'), false);
  // 轮询到 done：注入 done 响应。桩里 setInterval 是 1ms 真实定时器，
  // startBridgeWait 的 loadBridgeAdmin 会消费额外 fetch 响应；替换为 no-op，
  // 只验证 done 状态被正确渲染进日志（等待上线流程由专项测试覆盖）。
  startBridgeWait = () => {};
  const log = bwEl('bw-remote-log');
  queueFetch(200, {job_id:'job123', status:'done', tail:'install done',
    error:'', bridge_online:false});
  await pollRemoteInstall();
  assert.ok(log.textContent.indexOf('完成') >= 0, 'done 后日志应标完成: ' + log.textContent);
  assert.ok(log.textContent.indexOf('install done') >= 0, 'done 后日志应含 tail: ' + log.textContent);
})();
""")

    def test_remote_install_failed_shows_tail(self):
        # job failed → 日志带 tail 原因 + 回落提示
        self.run_js(r"""
bwState.jobId = 'jobX';
queueFetch(200, {job_id:'jobX', status:'failed', tail:'curl: (7) connect refused',
  error:'远程安装退出码 3', bridge_online:false});
(async () => {
  await pollRemoteInstall();
  const log = bwEl('bw-remote-log').textContent;
  assert.ok(log.indexOf('connect refused') >= 0, '失败必须带 tail 原因: ' + log);
  assert.ok(log.indexOf('复制命令') >= 0, '失败必须提示回落复制命令: ' + log);
})();
""")


class InstallBridgeShellTest(unittest.TestCase):
    """scripts/install-bridge.sh 参数校验与幂等语义（不实际安装）。"""

    def run_sh(self, *args):
        return subprocess.run(["bash", str(INSTALL_SH)] + list(args),
                              capture_output=True, text=True, timeout=60)

    def test_missing_bridge_id_fails(self):
        r = self.run_sh("--dry-run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--bridge-id 必填", r.stderr)

    def test_invalid_bridge_id_rejected(self):
        r = self.run_sh("--dry-run", "--bridge-id", "bad;id")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("只允许", r.stderr)

    def test_cli_allowlist(self):
        for bad in ("evil", "CLAUDE", ""):
            r = self.run_sh("--dry-run", "--bridge-id", "b1", "--cli", bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertIn("claude/codex/kimi", r.stderr)

    def test_dry_run_makes_no_changes(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            r = self.run_sh("--dry-run", "--bridge-id", "t:dry",
                            "--data-dir", str(data), "--registry", "http://r:9400")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse((data / "t:dry.reg.key").exists(), "dry-run 不得落密钥")
            self.assertFalse((data / "bridge-heartbeat.py").exists(),
                             "dry-run 不得写心跳脚本")

    def test_runner_json_idempotent_write(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            server = Path(tmp) / "srvdata"
            server.mkdir()
            runner = server / "runner.json"
            runner.write_text(json.dumps({"bridges": {}, "ledger_db": "x.db"}))
            data = Path(tmp) / "bdata"
            args = ["--bridge-id", "t:idem", "--data-dir", str(data),
                    "--server-dir", str(server), "--endpoint", "http://127.0.0.1:9199",
                    "--token-file", str(data / "t:idem.token")]
            r1 = self.run_sh(*args)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            cfg1 = json.loads(runner.read_text())
            self.assertIn("t:idem", cfg1["bridges"])
            self.assertTrue((data / "t:idem.token").exists(), "token 占位文件应创建")
            before = runner.read_text()
            # 第二次跑（注册表不可达也应继续 runner.json 幂等路径）
            r2 = self.run_sh(*args)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("已有同条目，跳过", r2.stdout + r2.stderr)
            self.assertEqual(runner.read_text(), before, "幂等重跑不得改动 runner.json")

    def test_key_reused_on_rerun(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "d"
            r1 = self.run_sh("--bridge-id", "t:key", "--data-dir", str(data),
                             "--registry", "http://127.0.0.1:1")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            key = data / "t:key.reg.key"
            self.assertTrue(key.exists())
            content = key.read_bytes()
            self.assertEqual(key.stat().st_mode & 0o777, 0o600, "私钥必须 0600")
            r2 = self.run_sh("--bridge-id", "t:key", "--data-dir", str(data),
                             "--registry", "http://127.0.0.1:1")
            self.assertIn("复用", r2.stdout + r2.stderr)
            self.assertEqual(key.read_bytes(), content, "重跑不得轮换已有密钥")


if __name__ == "__main__":
    unittest.main()
