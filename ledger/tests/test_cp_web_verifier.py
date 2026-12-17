"""RC-13 C：CP-WEB「验收器」第三区的零依赖行为测试。

测试桩严格使用 B 段 GET/POST /api/v1/admin/verifier-llm 契约，不写生产库、
不调用模型。Node 只执行从真实管理台提取的脚本，不需要 npm/jsdom 依赖。
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "ledger" / "admin_static" / "index.html"


def admin_script():
    scripts = re.findall(r"<script>([\s\S]*?)</script>", INDEX.read_text())
    if len(scripts) != 1:
        raise AssertionError("管理台应有且只有一个内联脚本")
    return scripts[0]


class AdminJavaScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("需要 node 执行管理台原生 JavaScript")

    def run_js(self, body, initial=""):
        # 最小 DOM/fetch 测试桩。所有 HTML 均由页面自身的 esc() 生成，测试不
        # 重写被测渲染函数。setInterval 被禁用，避免测试进程被刷新定时器挂住。
        prefix = r"""
'use strict';
const assert = require('assert');
class ClassList {
  constructor(owner){ this.owner = owner; this.values = new Set(); }
  add(v){ this.values.add(v); }
  remove(v){ this.values.delete(v); }
  contains(v){ return this.values.has(v); }
  toggle(v, force){
    const on = force === undefined ? !this.values.has(v) : !!force;
    if (on) this.values.add(v); else this.values.delete(v);
    return on;
  }
}
class Element {
  constructor(id, tag='div') {
    this.id = id; this.tagName = tag; this.value = ''; this.textContent = '';
    this.innerHTML = ''; this.disabled = false; this.dataset = {};
    this.style = {}; this.listeners = {}; this.classList = new ClassList(this);
    this.validity = '';
    this.className = '';
  }
  addEventListener(type, fn){ (this.listeners[type] ||= []).push(fn); }
  dispatch(type, event={}){ for(const fn of this.listeners[type] || []) fn(event); }
  setCustomValidity(v){ this.validity = v; }
  reportValidity(){ return !this.validity; }
  focus(){ document.activeElement = this; }
  scrollIntoView(){ this.scrolled = true; }
}
const ids = [
 'token-input','auth-state','toast','verifier-status','verifier-form',
 'verifier-save','verifier-reload','verifier-save-result','verifier-resolution',
 'verifier-realm','verifier-config-version','verifier-auth-guide',
 'verifier-auth-message','verifier-auth-link','verifier-model-options',
 'v-scope','v-gate','v-risk-tier','v-model-id','v-gateway-url',
 'v-concurrency','v-timeout','v-per-call-budget','v-daily-budget',
 'realm-info','task-stats','inbox-counts','scheduler-health','settings-info',
 'cred-list','cred-form','cred-form-title','cred-form-error','cred-form-card',
 'cred-name','cred-backend','cred-base-url','cred-token','cred-token-hint',
 'cred-models','cred-models-hint','cred-provider-key','cred-save','cred-cancel',
 'cred-grants-card','cred-grants-list','cred-grants-count','cred-grants-hint'
];
const elements = Object.fromEntries(ids.map(id => [id, new Element(id)]));
elements['v-scope'].value = 'global';
elements['cred-backend'].value = 'kimi';
elements['v-gate'].value = 'recovery_triage';
elements['v-risk-tier'].value = 'low';
elements['verifier-form'].reportValidity = () => true;
const navButtons = ['overview','hosts','grants','verifier','bridges','federation','settings'].map(view => {
  const b = new Element('nav-' + view, 'button'); b.dataset.view = view;
  if(view === 'overview') b.classList.add('active');
  return b;
});
const sections = ['overview','hosts','grants','verifier','bridges','federation','settings'].map(view => {
  const s = new Element('view-' + view, 'section');
  if(view !== 'overview') s.classList.add('hidden');
  return s;
});
const document = {
  activeElement: null,
  getElementById(id){
    if(elements[id]) return elements[id];
    const found = sections.find(v => v.id === id);
    if(found) return found;
    elements[id] = new Element(id); return elements[id];
  },
  querySelectorAll(selector){
    if(selector === 'nav button') return navButtons;
    if(selector === 'main section') return sections;
    return [];
  },
  querySelector(selector){
    if(selector === 'nav button.active') return navButtons.find(b => b.classList.contains('active')) || null;
    return this.querySelectorAll(selector)[0] || null;
  },
  createElement(){ return new Element('escape'); }
};
// 与真实浏览器一致：textContent 后再读 innerHTML 获得转义文本。
const nativeCreate = document.createElement;
document.createElement = () => {
  const el = nativeCreate();
  Object.defineProperty(el, 'innerHTML', {get(){
    return String(el.textContent).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
  }});
  return el;
};
const localStorage = {getItem(){ return ''; }, setItem(){}};
const window = {confirm(){ return true; }, alert(){}, prompt(){ return ''; }};
const setInterval = () => 0;
const requests = [];
let responses = [];
let nextResponse;
const fetch = async (path, opts={}) => {
  requests.push({path, opts});
  const value = nextResponse !== undefined ? nextResponse : (responses.shift() || {status: 200, data: {}});
  nextResponse = undefined;
  return {status: value.status || 200, ok: (value.status || 200) < 400,
    statusText: value.statusText || '', json: async () => value.data || {}};
};
const sleep = () => new Promise(resolve => setImmediate(resolve));
"""
        suffix = "\n(async()=>{\nawait sleep(); requests.length=0; responses=[];\n" + initial + "\n" + body + "\n})().catch(e=>{console.error(e);process.exitCode=1;});\n"
        # 脚本经临时文件传给 node：`node -e <超长脚本>` 会撞内核单参数上限
        # （E2BIG / Argument list too long，2026-12-06 146 实证）。
        import tempfile as _tf, os as _os
        with _tf.NamedTemporaryFile("w", suffix=".js", delete=False,
                                    encoding="utf-8") as _f:
            _f.write(prefix + admin_script() + suffix)
            _js_path = _f.name
        try:
            proc = subprocess.run(
                [self.node, _js_path],
                cwd=ROOT, text=True, capture_output=True, timeout=20)
        finally:
            _os.unlink(_js_path)
        if proc.returncode:
            self.fail(f"Node 行为测试失败：\n{proc.stdout}\n{proc.stderr}")

    # ---------- 模型提供方（凭证控制面 B 期 · 管理台 UI） ----------

    def test_cred_form_rejects_bad_input_without_losing_draft(self):
        """填错立刻拦下且不清空输入——不懂配置的客户也不会白填一遍。"""
        self.run_js(r"""
credEl('cred-name').value = '公司 Kimi';
credEl('cred-base-url').value = 'not-a-url';
credEl('cred-token').value = 'short';
credEl('cred-models').value = 'kimi code/k3';
credEl('cred-provider-key').value = 'Bad Key';
(async () => {
  requests.length = 0;
  await saveCredForm({preventDefault(){}});
  const err = credEl('cred-form-error');
  assert.ok(!err.classList.contains('hidden'), '校验失败必须显示错误条');
  const text = err.textContent;
  assert.ok(text.indexOf('Base URL') >= 0, '缺 Base URL 提示：' + text);
  assert.ok(text.indexOf('8') >= 0, '缺 Token 长度提示：' + text);
  assert.ok(text.indexOf('空格') >= 0, '缺模型含空格提示：' + text);
  assert.ok(text.indexOf('provider_key') >= 0, '缺 provider_key 提示：' + text);
  assert.strictEqual(requests.length, 0, '校验未过不得发请求');
  assert.strictEqual(credEl('cred-name').value, '公司 Kimi', '校验失败不得清空输入');
  assert.strictEqual(credEl('cred-models').value, 'kimi code/k3');
})();
""")

    def test_cred_token_never_echoed_and_empty_keeps_server_value(self):
        """token 永不回显；编辑时留空 = 不提交 auth_token（服务端保持原值）。"""
        self.run_js(r"""
(async () => {
  openCredForm({cred_id:'cred-1', name:'公司 Kimi', backend:'kimi',
                base_url:'https://api.example.com/v1',
                models:['kimi-code/k3'], provider_key:'kimi-1',
                auth_token_configured:true, auth_token_tail:'0001'});
  assert.strictEqual(credEl('cred-token').value, '', '编辑态 token 框必须为空');
  const hint = credEl('cred-token-hint').textContent;
  assert.ok(hint.indexOf('0001') >= 0, '只允许回显末四位：' + hint);
  assert.ok(hint.indexOf('留空则不修改') >= 0, '必须说明留空不改：' + hint);
  assert.ok(credEl('cred-form').innerHTML.indexOf('sk-real-secret') < 0);

  credEl('cred-name').value = '公司 Kimi';
  credEl('cred-base-url').value = 'https://api.example.com/v1';
  credEl('cred-models').value = 'kimi-code/k3';
  requests.length = 0; responses = [];
  responses.push({status:200, data:{cred_id:'cred-1'}});
  await saveCredForm({preventDefault(){}});
  const sent = JSON.parse(requests[0].opts.body);
  assert.strictEqual(requests[0].opts.method, 'PUT');
  assert.ok(!('auth_token' in sent), 'token 留空时不得提交 auth_token：' + JSON.stringify(sent));
  assert.deepStrictEqual(sent.models, ['kimi-code/k3']);

  // 未配置过 token 的行：placeholder 必须要求填写而非「留空不改」
  openCredForm({cred_id:'cred-2', name:'待补', backend:'codex',
                base_url:'https://api.example.com/v1', models:['auto:codex'],
                provider_key:'', auth_token_configured:false, auth_token_tail:''});
  assert.ok(credEl('cred-token-hint').textContent.indexOf('请填写') >= 0,
    '未配置必须提示填写：' + credEl('cred-token-hint').textContent);
})();
""")

    def test_cred_list_shows_tail_only_and_grant_counts(self):
        """列表 token 列只出末四位；已授权桥按台数显示，悬停给全名。"""
        self.run_js(r"""
(async () => {
  responses = [{status:200, data:{items:[{cred_id:'cred-1', name:'公司 Kimi',
    backend:'kimi', base_url:'https://api.example.com/v1',
    models:['kimi-code/k3','kimi-code/k2'], provider_key:'kimi-1',
    enabled:true, auth_token_configured:true, auth_token_tail:'0001'}]}},
   {status:200, data:{grants:[{bridge_id:'mac:kimi', decision:'allow'},
                              {bridge_id:'mac:codex', decision:'deny'}]}}];
  await loadCreds();
  const html = credEl('cred-list').innerHTML;
  assert.ok(html.indexOf('已配置 ····0001') >= 0, 'token 列必须只出末四位：' + html);
  assert.ok(html.indexOf('sk-real-secret') < 0, '列表不得出现明文 token');
  assert.ok(html.indexOf('1 台') >= 0, '已授权桥按台数显示（deny 不计）：' + html);
  assert.ok(html.indexOf('mac:codex') < 0, 'deny 的主机不得算作已授权：' + html);
  assert.ok(html.indexOf('title="mac:kimi"') >= 0, '悬停需给授权全名：' + html);
  assert.ok(html.indexOf('data-act="probe"') >= 0, '必须有测试连接按钮');
  assert.ok(html.indexOf('data-act="grants"') >= 0, '必须有授权主机按钮');
})();
""")

    def test_cred_reload_button_refetches_bridge_catalog(self):
        """「刷新」按钮连桥清单一起重取——新接入主机不必刷浏览器。"""
        self.run_js(r"""
(async () => {
  credBridges = [];
  credGrantsOpen = null;
  responses = [{status:200, data:{items:[{cred_id:'cred-1', name:'公司 Kimi',
    backend:'kimi', base_url:'https://api.example.com/v1', models:['kimi-code/k3'],
    enabled:true, auth_token_configured:true, auth_token_tail:'0001'}]}},
   {status:200, data:{grants:[]}},
   {status:200, data:{items:[{bridge_id:'mac:kimi', host:'mac', backend:'kimi', status:'active'},
                             {bridge_id:'mac:codex', host:'mac', backend:'codex', status:'active'}]}}];
  requests.length = 0;
  await loadCreds(true);
  const urls = requests.map(r => r.path);
  assert.ok(urls.some(u => u === '/api/v1/admin/bridges-lifecycle?include_retired=false'),
    '刷新必须重取桥清单：' + JSON.stringify(urls));
  assert.strictEqual(credBridges.length, 2, '桥清单必须已缓存：' + credBridges.length);

  // 非刷新路径复用缓存，不重复打注册表
  requests.length = 0;
  responses = [{status:200, data:{items:[]}}, {status:200, data:{grants:[]}}];
  await loadCreds();
  assert.ok(!requests.map(r => r.path).includes('/api/v1/admin/bridges-lifecycle?include_retired=false'),
    '常规加载不得重复打桥清单');
})();
""")

    def test_cred_probe_shows_failure_reason(self):
        """填错 url 立刻在行内看到失败原因（产品化关键）。"""
        self.run_js(r"""
(async () => {
  responses = [{status:200, data:{ok:false, status:401,
                                 detail:'HTTP 401 未授权'}}];
  await probeCred({cred_id:'cred-1', name:'公司 Kimi'});
  const box = credEl('cred-probe-cred-1');
  assert.ok(box.className.indexOf('err') >= 0, '失败必须标红：' + box.className);
  assert.ok(box.textContent.indexOf('HTTP 401') >= 0, '必须展示原因：' + box.textContent);
  assert.ok(box.textContent.indexOf('HTTP HTTP') < 0, '状态词不得重复拼接：' + box.textContent);

  responses = [{status:200, data:{ok:true, status:200, detail:'models ok'}}];
  await probeCred({cred_id:'cred-1', name:'公司 Kimi'});
  assert.ok(box.className.indexOf('ok') >= 0, '成功必须标绿：' + box.className);
})();
""")

    def test_cred_model_hint_warns_kimi_without_slash(self):
        """kimi 模型缺「/」给黄色提示；含空格给红色错误。"""
        self.run_js(r"""
credEl('cred-backend').value = 'kimi';
credEl('cred-models').value = 'k3';
credHintForModels();
let hint = credEl('cred-models-hint');
assert.ok(hint.textContent.indexOf('kimi-code/k3') >= 0, '缺 kimi 示例提示：' + hint.textContent);
assert.ok(hint.style.color.indexOf('#d4a72c') >= 0, '缺斜杠应为黄色警告：' + hint.style.color);
assert.ok(!hint.classList.contains('hidden'), '提示必须可见');

credEl('cred-models').value = 'kimi code/k3';
credHintForModels();
hint = credEl('cred-models-hint');
assert.ok(hint.style.color.indexOf('var(--red)') >= 0, '含空格应为红色错误：' + hint.style.color);

// codex 无斜杠不算异常
credEl('cred-backend').value = 'codex';
credEl('cred-models').value = 'auto:codex';
credHintForModels();
assert.ok(credEl('cred-models-hint').classList.contains('hidden'),
  'codex 合法输入不应有提示：' + credEl('cred-models-hint').textContent);
""")

    def test_cred_grant_checkbox_saves_immediately(self):
        """勾选即保存；失败回滚勾选态。"""
        self.run_js(r"""
credGrantsOpen = {cred_id:'cred-1', name:'公司 Kimi'};
credBridges = [{bridge_id:'mac:kimi', host:'mac', backend:'kimi', status:'active'}];
credState.grants = {'cred-1':[]};
(async () => {
  renderCredGrants();
  const box = credEl('cred-grants-list');
  assert.ok(box.innerHTML.indexOf('data-cred-grant="mac:kimi"') >= 0,
    '授权键必须取规范 bridge_id：' + box.innerHTML);
  assert.ok(box.innerHTML.indexOf('mac · kimi') >= 0,
    '标签必须含 主机 · CLI：' + box.innerHTML);
  assert.ok(box.innerHTML.indexOf('（mac:kimi）') >= 0, '标签须附规范桥全名：' + box.innerHTML);
  assert.ok(credEl('cred-grants-count').textContent.indexOf('0 / 1') >= 0,
    '计数必须反映已授权数：' + credEl('cred-grants-count').textContent);

  requests.length = 0;
  responses = [{status:200, data:{ok:true}},
               {status:200, data:{grants:[{bridge_id:'mac:kimi', decision:'allow'}]}}];
  const input = {checked:true, disabled:false, dataset:{credGrant:'mac:kimi'}};
  await box.listeners['change'][0]({target:{closest:()=>input}});
  const sent = JSON.parse(requests[0].opts.body);
  assert.deepStrictEqual(sent, {bridge_id:'mac:kimi', decision:'allow'});
  assert.strictEqual(credState.grants['cred-1'][0].bridge_id, 'mac:kimi');
  assert.ok(credEl('cred-grants-hint').textContent.indexOf('≤5 分钟') >= 0,
    '保存后须提示桥轮询生效：' + credEl('cred-grants-hint').textContent);
  assert.strictEqual(credEl('cred-grants-hint').style.display, 'block', '生效提示须可见');

  // 服务端报错：勾选态必须回滚，不能假装已授权
  responses = [{status:403, detail:{detail:'需要 admin.ops'}}];
  const off = {checked:false, disabled:false, dataset:{credGrant:'mac:kimi'}};
  await box.listeners['change'][0]({target:{closest:()=>off}});
  assert.strictEqual(off.checked, true, '保存失败必须回滚勾选态');
})();
""")


    def test_cred_grants_use_canonical_bridges_only(self):
        """授权面板只列账本规范桥：loadCredBridges 过滤 retired，render 不再裸排；标签含 主机·CLI。"""
        self.run_js(r"""
(async () => {
  credBridges = [];
  // 数据源（bridges-lifecycle）本就不返回裸名/t:idem；前端仅需过滤 retired。
  // 这里喂一个含 retired 的规范清单，验证 loadCredBridges 只留非 retired。
  responses = [{status:200, data:{items:[
    {bridge_id:'mac:kimi', host:'mac', backend:'kimi', status:'active'},
    {bridge_id:'146:claude', host:'146', backend:'claude', status:'active'},
    {bridge_id:'mac:codex', host:'mac', backend:'codex', status:'retired'}
  ]}}];
  await loadCredBridges(true);
  assert.strictEqual(credBridges.length, 2,
    'loadCredBridges 必须过滤 retired：' + JSON.stringify(credBridges));

  credGrantsOpen = {cred_id:'cred-1', name:'公司 Kimi'};
  credState.grants = {'cred-1':[{bridge_id:'mac:kimi', decision:'allow'}]};
  renderCredGrants();
  const html = credEl('cred-grants-list').innerHTML;
  assert.ok(html.indexOf('data-cred-grant="mac:codex"') < 0,
    'retired 桥不得进入授权清单：' + html);
  assert.ok(html.indexOf('146 · claude') >= 0, '标签须含 主机·CLI：' + html);
  assert.ok(html.indexOf('（146:claude）') >= 0, '标签须附规范桥全名：' + html);
  assert.ok(html.indexOf('mac · kimi') >= 0, '已授权项也要清晰标签：' + html);
  assert.ok(credEl('cred-grants-count').textContent.indexOf('1 / 2') >= 0,
    '计数须=非 retired 规范桥数：' + credEl('cred-grants-count').textContent);
})();
""")

    def test_modelpool_realm_selector_loads_realms_and_defaults(self):
        """模型池页 Realm 选择器：选项取自 /api/v1/admin/realms，默认选中 default。"""
        self.run_js(r"""
(async () => {
  mpState.realmId = '';
  responses = [{status:200, data:{realms:[
    {name:'default', realm_id:'default', realm_display:''},
    {name:'family', realm_id:'family', realm_display:'家人（X1）'},
    {name:'test', realm_id:'test', realm_display:'测试'}
  ]}}];
  await loadMpRealms();
  const sel = document.getElementById('mp-realm');
  assert.ok(sel.innerHTML.indexOf('value="family"') >= 0, '下拉必须含 family：' + sel.innerHTML);
  assert.ok(sel.innerHTML.indexOf('家人（X1）') >= 0, '下拉须带展示名：' + sel.innerHTML);
  assert.strictEqual(mpState.realmId, 'default', '默认选中 default：' + mpState.realmId);
  assert.strictEqual(sel.value, 'default', 'select 值须为 default：' + sel.value);
  // 已有选择（family）时不得被默认值覆盖
  mpState.realmId = 'family';
  responses = [{status:200, data:{realms:[
    {name:'default', realm_id:'default'},
    {name:'family', realm_id:'family', realm_display:'家人'}
  ]}}];
  await loadMpRealms();
  assert.strictEqual(mpState.realmId, 'family', '已有选择不得被覆盖：' + mpState.realmId);
  assert.strictEqual(sel.value, 'family', 'select 须回显 family：' + sel.value);
})();
""")

    def test_modelpool_switch_realm_reloads_all_views_with_realm_param(self):
        """切换 Realm：Policy/Catalog/Capabilities/Grants 四请求全部带 ?realm_id=所选。"""
        self.run_js(r"""
(async () => {
  mpState.realmId = 'default';
  const sel = document.getElementById('mp-realm');
  sel.value = 'family';
  requests.length = 0;
  responses = [
    // loadMpRealms
    {status:200, data:{realms:[
      {name:'default', realm_id:'default'},
      {name:'family', realm_id:'family', realm_display:'家人'}
    ]}},
    // model-policy?realm_id=family
    {status:200, data:{policy:{realm_id:'family', mode:'allowlist', version:2}}},
    // model-catalog?realm_id=family
    {status:200, data:{realm_id:'family', models:[
      {model_key:'kimi:unwalled/k3.1-pro', backend:'kimi', model_id:'unwalled/k3.1-pro',
       display_name:'', source:'manual'}]}},
    // model-capabilities?realm_id=family
    {status:200, data:{realm_id:'family', capabilities:[]}},
    // model-grants/matrix?realm_id=family
    {status:200, data:{realm_id:'family', policy:{mode:'allowlist', version:2},
      rows:[{model_key:'kimi:unwalled/k3.1-pro', backend:'kimi',
             decision:'allow', enabled:true, granted_by:'x', source:'manual'}]}}
  ];
  await sel.listeners['change'][0]({target:{value:'family'}});
  assert.strictEqual(mpState.realmId, 'family', '切换后 realmId 必须是 family：' + mpState.realmId);
  const urls = requests.map(r => r.path);
  assert.ok(urls.includes('/api/v1/admin/model-policy?realm_id=family'), 'policy 必须带 realm：' + JSON.stringify(urls));
  assert.ok(urls.includes('/api/v1/admin/model-catalog?realm_id=family'), 'catalog 必须带 realm：' + JSON.stringify(urls));
  assert.ok(urls.includes('/api/v1/admin/model-capabilities?realm_id=family'), 'capabilities 必须带 realm：' + JSON.stringify(urls));
  assert.ok(urls.includes('/api/v1/admin/model-grants/matrix?realm_id=family'), 'matrix 必须带 realm：' + JSON.stringify(urls));
  // 响应里的 d.realm_id 不得覆盖所选 realm（family 库 realm_state 真源即 'family'，此处主要防回归）
  assert.strictEqual(sel.value, 'family');
  assert.ok(document.getElementById('mp-grants').innerHTML.indexOf('unwalled/k3.1-pro') >= 0,
    '矩阵须展示所选 realm 的行：' + document.getElementById('mp-grants').innerHTML);
})();
""")

    def test_modelpool_writes_carry_selected_realm(self):
        """所选 realm 下的写操作全部落到该 realm：授权/策略/目录增删都带 realm。"""
        self.run_js(r"""
(async () => {
  mpState.realmId = 'family';
  requests.length = 0;
  responses = [{status:200, data:{ok:true}},
               {status:200, data:{grants:[{bridge_id:'x', decision:'allow', enabled:true}]}}];
  await setMpDecision('kimi:unwalled/k3.1-pro', 'allow');
  const grant = requests.find(r => r.path === '/api/v1/admin/model-grants');
  assert.ok(grant, '必须 POST /admin/model-grants：' + JSON.stringify(requests.map(r=>r.path)));
  const gbody = JSON.parse(grant.opts.body);
  assert.strictEqual(gbody.realm_id, 'family', '授权写入必须带 realm_id=family：' + grant.opts.body);

  requests.length = 0;
  responses = [{status:200, data:{policy:{realm_id:'family', mode:'open', version:3,
                                          updated_at:'2026-12-17T00:00:00Z', updated_by:'x'}}}];
  // setPoolMode 会弹 confirm；window.confirm 测试桩恒 true
  mpState.policy = {mode:'allowlist', version:2};
  await setPoolMode('open');
  const pol = requests.find(r => r.path === '/api/v1/admin/model-policy');
  assert.ok(pol, '必须 POST /admin/model-policy');
  assert.strictEqual(JSON.parse(pol.opts.body).realm_id, 'family', '策略写入必须带 realm：' + pol.opts.body);

  requests.length = 0;
  responses = [{status:200, data:{ok:true}}];
  document.getElementById('mp-backend').value = 'kimi';
  document.getElementById('mp-model-id').value = 'unwalled/k3.1-pro';
  document.getElementById('mp-display-name').value = '';
  await document.getElementById('mp-catalog-form').listeners['submit'][0]({preventDefault(){}});
  const cat = requests.find(r => r.path === '/api/v1/admin/model-catalog' && r.opts.method === 'POST');
  assert.ok(cat, '必须 POST /admin/model-catalog');
  assert.strictEqual(JSON.parse(cat.opts.body).realm_id, 'family', '目录写入必须带 realm：' + cat.opts.body);

  requests.length = 0;
  responses = [{status:200, data:{ok:true}}];
  await removeMpCatalog('kimi:unwalled/k3.1-pro');
  const del = requests.find(r => (r.opts.method || '') === 'DELETE');
  assert.ok(del && del.path.indexOf('/api/v1/admin/model-catalog/') === 0, '必须 DELETE catalog：' + JSON.stringify(requests.map(r=>r.path)));
  assert.ok(del.path.indexOf('?realm_id=family') >= 0, '目录删除必须带 realm 参数：' + del.path);
})();
""")

    def test_script_has_valid_syntax(self):
        proc = subprocess.run(
            [self.node, "--check"], input=admin_script(), text=True,
            capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_only_new_verifier_contract_is_used(self):
        script = admin_script()
        self.assertIn("const VERIFIER_API = '/api/v1/admin/verifier-llm'", script)
        self.assertNotIn("/verifier/config/", script)
        self.assertNotRegex(script, r"fetch\([^\n]*verifier/config")

    def test_global_post_has_no_gate_or_tier_and_reloads(self):
        self.run_js(r"""
responses = [
 {data:{realm_id:'test',layers:{global:{model_id:'glm-5.3-flash',version:1}},resolved:{}}},
 {data:{ok:true,version:2}},
 {data:{realm_id:'test',layers:{global:{model_id:'glm-5.3-flash',version:2}},resolved:{}}}
];
await loadVerifierConfig({force:true});
assert.equal(elements['v-model-id'].value, 'glm-5.3-flash');
assert.equal(requests[0].path, '/api/v1/admin/verifier-llm');
elements['v-gateway-url'].value = 'http://127.0.0.1:3001';
elements['v-concurrency'].value = '2';
elements['v-timeout'].value = '30';
elements['v-per-call-budget'].value = '0.01';
elements['v-daily-budget'].value = '0.5';
markVerifierDirty();
await saveVerifierConfig({preventDefault(){}});
assert.equal(requests.length, 3);
const post = requests[1];
assert.equal(post.opts.method, 'POST');
const payload = JSON.parse(post.opts.body);
assert.deepEqual(payload, {scope:'global',model_id:'glm-5.3-flash',
 gateway_url:'http://127.0.0.1:3001',concurrency_limit:2,timeout_s:30,
 per_call_budget_usd:0.01,daily_budget_usd:0.5});
assert.equal(post.opts.headers.Authorization, undefined);
assert.equal(requests[2].path, '/api/v1/admin/verifier-llm');
assert.deepEqual(JSON.parse(elements['verifier-save-result'].textContent), {ok:true,version:2});
assert(!elements['verifier-save'].disabled);
""")

    def test_gate_and_tier_payloads_are_precise(self):
        self.run_js(r"""
elements['v-scope'].value = 'gate'; updateVerifierScope(false);
elements['v-gate'].value = 'g2_judge';
assert.equal(verifierPayload().gate, 'g2_judge');
assert(!('risk_tier' in verifierPayload()));
elements['v-scope'].value = 'tier'; updateVerifierScope(false);
elements['v-risk-tier'].value = 'high';
assert.equal(verifierPayload().risk_tier, 'high');
assert(!elements['v-risk-tier'].disabled);
elements['v-scope'].value = 'global'; updateVerifierScope(false);
assert(!('gate' in verifierPayload()));
assert(!('risk_tier' in verifierPayload()));
""", "elements['v-model-id'].value='glm-5.3-flash';")

    def test_numeric_validation_rejects_fractional_integer_and_bad_budget(self):
        self.run_js(r"""
elements['v-concurrency'].value = '1.5';
assert.throws(() => verifierPayload(), /invalid_number/);
elements['v-concurrency'].value = '2';
elements['v-per-call-budget'].value = '2';
elements['v-daily-budget'].value = '1';
assert.throws(() => verifierPayload(), /invalid_budget/);
""", "elements['v-model-id'].value='glm-5.3-flash';")

    def test_get_401_shows_guide_and_focuses_token(self):
        self.run_js(r"""
nextResponse = {status:401,data:{detail:'unauthorized'}};
await loadVerifierConfig({force:true});
assert(!elements['verifier-auth-guide'].classList.contains('hidden'));
assert(elements['verifier-status'].textContent.includes('表单内容会保留'));
elements['verifier-auth-link'].dispatch('click',{preventDefault(){}});
assert.equal(document.activeElement, elements['token-input']);
assert(elements['token-input'].scrolled);
""")

    def test_post_401_preserves_draft(self):
        self.run_js(r"""
elements['v-model-id'].value = 'draft-model';
elements['v-gateway-url'].value = 'http://draft.invalid:3001';
markVerifierDirty();
nextResponse = {status:401,data:{detail:'unauthorized'}};
await saveVerifierConfig({preventDefault(){}});
assert.equal(elements['v-model-id'].value, 'draft-model');
assert.equal(elements['v-gateway-url'].value, 'http://draft.invalid:3001');
assert(verifierFormDirty);
assert(!elements['verifier-auth-guide'].classList.contains('hidden'));
assert(!elements['verifier-save'].disabled);
""")

    def test_scope_change_replaces_stale_form_values(self):
        self.run_js(r"""
verifierData = {layers:{global:{model_id:'global-model',version:1},gate:{
 recovery_triage:{model_id:'triage-model',timeout_s:30,version:4}}},
 resolved:{recovery_triage:{global:{model_id:'triage-model',source:'gate'},tier:{}}}};
elements['v-scope'].value='gate';
updateVerifierScope(true);
assert.equal(elements['v-model-id'].value,'triage-model');
assert.equal(elements['v-timeout'].value,'30');
assert.equal(elements['verifier-config-version'].textContent,'version 4');
""")

    def test_resolution_layers_do_not_claim_final_values_as_builtin(self):
        self.run_js(r"""
renderVerifierResolution({layers:{global:{model_id:'m-global',version:1},
 gate:{recovery_triage:{model_id:'m-gate',gateway_url:'http://gw',version:2}},
 tier:{recovery_triage:{high:{model_id:'m-high',version:3}}}},
 resolved:{recovery_triage:{global:{model_id:'m-gate',source:'gate'},
 tier:{low:{model_id:'m-gate',source:'gate'},high:{model_id:'m-high',source:'tier'}}}}});
const html = elements['verifier-resolution'].innerHTML;
assert(html.includes('m-global'));
assert(html.includes('m-gate'));
assert(html.includes('m-high'));
assert(html.includes('继承'));
assert.equal((html.match(/version 3/g) || []).length, 1);
assert(html.includes('未指定 risk_tier'));
""")

    def test_explicit_resolution_chain_and_xss_are_escaped(self):
        self.run_js(r"""
renderVerifierResolution({layers:{},resolved:{g2_judge:{global:{chain:[
 {scope:'tier',gate:'g2_judge',risk_tier:'low',model_id:'<img src=x onerror=alert(1)>',
  gateway_url:'http://safe',version:7,matched:true}
]}}}});
const html = elements['verifier-resolution'].innerHTML;
assert(!html.includes('<img src=x'));
assert(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
assert(html.includes('version 7'));
assert(html.includes('生效'));
""")

    def test_switching_tab_refreshes_verifier_not_other_views(self):
        self.run_js(r"""
responses = [{data:{layers:{},resolved:{}}}];
navButtons.find(b => b.dataset.view === 'verifier').onclick();
await sleep();
assert.equal(requests.length,1);
assert.equal(requests[0].path,'/api/v1/admin/verifier-llm');
assert(!document.getElementById('view-verifier').classList.contains('hidden'));
assert(document.getElementById('view-overview').classList.contains('hidden'));
""")

    def test_post_success_refresh_failure_is_not_reported_as_reloaded(self):
        self.run_js(r"""
responses = [{data:{ok:true,version:8}}, {status:500,data:{detail:'temporary'}}];
elements['v-model-id'].value = 'saved-model';
markVerifierDirty();
await saveVerifierConfig({preventDefault(){}});
assert.equal(requests.length,2);
assert.deepEqual(JSON.parse(elements['verifier-save-result'].textContent),{ok:true,version:8});
assert(elements['verifier-status'].textContent.includes('保存成功'));
assert(elements['verifier-status'].textContent.includes('重读失败'));
assert(!elements['verifier-status'].textContent.includes('已重新读取'));
assert(!elements['verifier-save'].disabled);
""")

    def test_json_post_merges_authorization_and_content_type(self):
        self.run_js(r"""
token = 'test-admin-token';
responses = [{data:{ok:true}}];
await api('/api/v1/admin/verifier-llm', {method:'POST',
 headers:{'Content-Type':'application/json'},body:'{}'});
assert.equal(requests[0].opts.headers.Authorization, 'Bearer test-admin-token');
assert.equal(requests[0].opts.headers['Content-Type'], 'application/json');
""")

    def test_number_null_and_optional_url_inheritance(self):
        self.run_js(r"""
assert.equal(verifierPayload().gateway_url, undefined);
assert.equal(verifierPayload().concurrency_limit, null);
assert.equal(verifierPayload().daily_budget_usd, null);
""", "elements['v-model-id'].value='glm-5.3-flash';")


if __name__ == "__main__":
    unittest.main()
