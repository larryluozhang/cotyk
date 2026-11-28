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
 'realm-info','task-stats','inbox-counts','scheduler-health','settings-info'
];
const elements = Object.fromEntries(ids.map(id => [id, new Element(id)]));
elements['v-scope'].value = 'global';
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
        proc = subprocess.run(
            [self.node, "-e", prefix + admin_script() + suffix],
            cwd=ROOT, text=True, capture_output=True, timeout=20)
        if proc.returncode:
            self.fail(f"Node 行为测试失败：\n{proc.stdout}\n{proc.stderr}")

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
