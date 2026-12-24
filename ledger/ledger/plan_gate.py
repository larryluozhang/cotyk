"""Deterministic plan gate: hard gates H0-H7 for Plan JSON.

Standalone module; not wired into dispatch/scheduler yet.
"""

import datetime
import json
import os
import subprocess


def _dependency_conditions():
    """惰性取 plan_layer.DEPENDENCY_CONDITIONS，避免模块顶层循环导入
    （plan_layer 亦 import ledger 包内其他模块，顶层互引会在裸跑
    python tests/test_plan_gate.py 时崩）。"""
    from ledger import plan_layer
    return plan_layer.DEPENDENCY_CONDITIONS


DEFAULT_REGISTRY_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "resource_registry.json",
)
DEFAULT_SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "schemas",
    "plan-v1.schema.json",
)

PLAN_TOP_FIELDS = ["plan_id", "stages"]
STAGE_FIELDS = ["stage_id", "backend", "host", "repo", "allowed_paths", "prompt"]
CONTRACT_FIELDS = ["backend", "host", "judge", "gates", "repo",
                   "g0_command", "allowed_paths", "prompt"]
# TARGET-BRANCH-HEAL-20261222：branch_base 不再是必填合同字段（也不再缺省
# 写死 main）。缺省留空 → 运行时按远端实际默认分支解析（ledger/target_branch.py），
# 探测不到则合并门禁显式转人工。宽容此字段是为让非 main 默认分支的仓库
# （unwalled-api=che、skill-library=master）能正常派单与合并。


def _check(id_, status, detail):
    return {"id": id_, "status": status, "detail": detail}


def _gate(gate, checks):
    if any(c["status"] == "reject" for c in checks):
        status = "reject"
    elif any(c["status"] == "warning" for c in checks):
        status = "warning"
    else:
        status = "pass"
    return {"gate": gate, "status": status, "checks": checks}


def load_registry(registry_path=None):
    path = registry_path or DEFAULT_REGISTRY_PATH
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_schema(schema_path=None):
    path = schema_path or DEFAULT_SCHEMA_PATH
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _stages(plan):
    stages = plan.get("stages")
    if isinstance(stages, dict):
        return list(stages.values())
    if isinstance(stages, list):
        return [s for s in stages if isinstance(s, dict)]
    return []


def _stage_id(stage):
    return stage.get("stage_id") or stage.get("id") or stage.get("name") or "<unnamed>"


def compile_task_contract(plan, stage):
    """Compile per-stage contract. allowed_paths and prompt MUST come from the
    stage itself (least privilege: never inherited from plan defaults)."""
    defaults = plan.get("defaults") or {}
    overrides = stage.get("contract_overrides") or {}

    def pick(field):
        if field in overrides:
            return overrides[field]
        if field in stage:
            return stage[field]
        return defaults.get(field)

    contract = {}
    for field in ("backend", "host"):
        contract[field] = stage.get(field)
    for field in ("judge", "gates", "repo", "branch_base", "g0_command"):
        # TARGET-BRANCH-HEAL-20261222：branch_base 缺失时保持空（不填 main），
        # 由运行时按远端默认分支解析。
        contract[field] = pick(field)
    contract["allowed_paths"] = stage.get("allowed_paths")
    contract["prompt"] = stage.get("prompt")
    return contract


def _check_dep_structure(stage, sid, stage_ids, checks, strict=False):
    """2026-11-24：提交期硬校验 depends_on 结构（两次实证缺陷——写成
    ["desktop"] 时全过 H0-H6，物化期 plan_compiler 才 AttributeError ->
    HTTP 500；正确位置是提交期门禁，缺陷计划不该活到批准阶段）。
    契约：depends_on 是 dict 列表（物化期消费格式，含 stage/condition）。
    strict 与否决定怎么处置字符串项：
    - strict=True：字符串一律 reject（plan_flow 提交期原始 plan 传入，任何
      字符串都是提交者手写的旧格式——2026-11-24 爆炸形态 ["desktop"]）；
    - strict=False：字符串视为 H0-H5 诞生时的旧契约引用，仅做引用检查不做
      结构 reject（向后兼容，外部直接调 evaluate_plan 的场合）。
    """
    conditions = _dependency_conditions()
    for dep in stage.get("depends_on") or []:
        if not isinstance(dep, dict):
            if strict:
                checks.append(_check(
                    "h0.dep_not_dict", "reject",
                    "stage %s: depends_on 每项必须是 dict，收到 %s: %r。"
                    "正确格式: depends_on=[{\"stage\": \"<stage key>\","
                    " \"condition\": \"%s\"}]"
                    % (sid, type(dep).__name__, dep, "/".join(conditions))))
            continue
        dep_stage = dep.get("stage")
        if dep_stage is None:
            checks.append(_check(
                "h0.dep_missing_stage", "reject",
                "stage %s: depends_on 项缺 \"stage\" 键，收到 %r。"
                "正确格式: depends_on=[{\"stage\": \"<stage key>\","
                " \"condition\": \"%s\"}]"
                % (sid, dep, "/".join(conditions))))
            continue
        if dep_stage not in stage_ids:
            checks.append(_check(
                "h0.unknown_dep", "reject",
                "stage %s depends_on unknown stage %s" % (sid, dep_stage)))
            continue
        if dep_stage == sid:
            checks.append(_check("h0.self_dep", "reject",
                                 "stage %s depends on itself" % sid))
        condition = dep.get("condition")
        if condition not in conditions:
            checks.append(_check(
                "h0.dep_bad_condition", "reject",
                "stage %s: 依赖 %s 的 condition 非法: %r（合法值: %s）。"
                "正确格式: depends_on=[{\"stage\": \"%s\","
                " \"condition\": \"%s\"}]"
                % (sid, dep_stage, condition,
                   "/".join(conditions), dep_stage, "/".join(conditions))))


def _string_dep_view(plan):
    """plan_flow._gate_view 的镜像：把 depends_on 的 dict 项剥成 stage 名
    （仅评估用），字符串项原样保留。H0 在 strict 模式下对原始 plan 做结构
    校验（dict 依赖逐一验 stage/condition，字符串一律 reject），再对视图
    做字符串引用检查（DAG 用）。"""
    view = json.loads(json.dumps(plan, ensure_ascii=False))
    for stage in view.get("stages") or []:
        if not isinstance(stage, dict):
            continue
        deps = stage.get("depends_on")
        if isinstance(deps, list):
            stage["depends_on"] = [
                d.get("stage") if isinstance(d, dict) else d for d in deps]
    return view


def gate_h0_schema(plan, strict_depends_on=False):
    checks = []
    schema = load_schema()
    for field in PLAN_TOP_FIELDS:
        if field not in plan:
            checks.append(_check("h0.missing_field", "reject",
                                 "plan missing top-level field: %s" % field))
    stages = _stages(plan)
    if not stages:
        checks.append(_check("h0.no_stages", "reject", "plan has no stages"))
        return _gate("H0", checks)

    seen = set()
    dup = False
    for stage in stages:
        sid = _stage_id(stage)
        if sid in seen:
            dup = True
        seen.add(sid)
    if dup:
        checks.append(_check("h0.dup_stage_id", "reject", "duplicate stage key/id"))

    stage_ids = set(seen)
    # 2026-11-24：strict 模式（plan_flow 提交期）对原始 plan 做结构校验
    # （dict 依赖逐一验 stage/condition，字符串一律 reject），再对剥掉
    # dict 的视图做字符串引用检查（DAG 用）；非 strict 直接对入参做引用
    # 检查。H4/H5 仍消费入参的 depends_on（已用 _dep_names 容忍 dict）。
    if strict_depends_on:
        for stage in stages:
            sid = _stage_id(stage)
            deps = stage.get("depends_on") or []
            if not isinstance(deps, list):
                checks.append(_check("h0.bad_depends_on", "reject",
                                     "stage %s: depends_on must be a list" % sid))
                continue
            _check_dep_structure(stage, sid, stage_ids, checks, strict=True)
        check_stages = _stages(_string_dep_view(plan))
    else:
        check_stages = stages
    for stage in check_stages:
        sid = _stage_id(stage)
        deps = stage.get("depends_on") or []
        if not isinstance(deps, list):
            # strict 分支已报过 h0.bad_depends_on，勿重复
            if not strict_depends_on:
                checks.append(_check("h0.bad_depends_on", "reject",
                                     "stage %s: depends_on must be a list" % sid))
            continue
        if not strict_depends_on:
            _check_dep_structure(stage, sid, stage_ids, checks, strict=False)
        for dep in deps:
            if isinstance(dep, dict):
                continue  # 结构/引用已由 _check_dep_structure 按 strict 处置
            if dep == sid:
                checks.append(_check("h0.self_dep", "reject",
                                     "stage %s depends on itself" % sid))
            elif dep not in stage_ids:
                checks.append(_check("h0.unknown_dep", "reject",
                                     "stage %s depends_on unknown stage %s" % (sid, dep)))

    for stage in stages:
        sid = _stage_id(stage)
        for field in STAGE_FIELDS:
            if stage.get(field) in (None, "", [], {}):
                checks.append(_check("h0.stage_field", "reject",
                                     "stage %s missing field: %s" % (sid, field)))

    if schema is not None:
        required = schema.get("required") or []
        for field in required:
            if field not in plan:
                checks.append(_check("h0.schema_required", "reject",
                                     "schema required field missing: %s" % field))
    else:
        checks.append(_check("h0.schema_absent", "pass",
                             "schemas/plan-v1.schema.json not present; builtin checks only"))
    return _gate("H0", checks)


def gate_h1_contract(plan):
    checks = []
    for stage in _stages(plan):
        sid = _stage_id(stage)
        contract = compile_task_contract(plan, stage)
        for field in CONTRACT_FIELDS:
            if contract.get(field) in (None, "", [], {}):
                checks.append(_check("h1.contract_field", "reject",
                                     "stage %s contract field empty: %s" % (sid, field)))
        overrides = stage.get("contract_overrides") or {}
        if "allowed_paths" in overrides:
            checks.append(_check("h1.allowed_paths_override", "reject",
                                 "stage %s: allowed_paths must come from stage, "
                                 "not contract_overrides" % sid))
        if stage.get("allowed_paths") in (None, "", []):
            checks.append(_check("h1.allowed_paths_inherited", "reject",
                                 "stage %s: allowed_paths inherited from defaults is forbidden" % sid))
        if stage.get("prompt") in (None, ""):
            checks.append(_check("h1.prompt_missing", "reject",
                                 "stage %s: prompt must come from stage" % sid))
    return _gate("H1", checks)


def gate_h2_repo(plan, registry, probed=None):
    checks = []
    repos = registry.get("repos") or {}
    hosts = registry.get("hosts") or {}
    # LOCK-SNAP-HEAL：调用方可传入 precompute_host_probes 的预算结果，
    # 事务内零 ssh；未传则维持原行为（函数内现探，离线/CLI 场合）。
    probed = probed if probed is not None else {}
    for stage in _stages(plan):
        sid = _stage_id(stage)
        host = stage.get("host")
        repo = stage.get("repo")
        if host not in hosts:
            checks.append(_check("h2.unknown_host", "reject",
                                 "stage %s: unknown host %r" % (sid, host)))
            continue
        host_repos = repos.get(host)
        if host_repos is None:
            checks.append(_check("h2.no_repo_list", "reject",
                                 "stage %s: host %r has no repo list in registry" % (sid, host)))
            continue
        if repo not in host_repos:
            checks.append(_check("h2.repo_unknown", "reject",
                                 "stage %s: repo %r not registered on host %r" % (sid, repo, host)))
            continue
        if host not in probed:
            probed[host] = _ssh_probe_repo(host, hosts.get(host, {}), repo)
        reachable, ok = probed[host]
        if not reachable:
            checks.append(_check("h2.probe_skipped", "warning",
                                 "stage %s: host %r unreachable via ssh, git probe skipped" % (sid, host)))
        elif not ok:
            checks.append(_check("h2.infra_unreachable", "reject",
                                 "stage %s: repo %r on host %r is not a git work tree" % (sid, repo, host)))
        else:
            checks.append(_check("h2.repo_ok", "pass",
                                 "stage %s: repo %r verified on host %r" % (sid, repo, host)))
    return _gate("H2", checks)


def _ssh_probe_repo(host, host_cfg, repo):
    ssh_target = host_cfg.get("ssh", host)
    cmd = ["ssh", "-o", "BatchMode", "-o", "ConnectTimeout", "5", ssh_target,
           "git -C %s rev-parse --is-inside-work-tree" % json.dumps(repo)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False, False
    if proc.returncode == 255:
        return False, False
    return True, b"true" in proc.stdout.lower()


def gate_h3_backend_host(plan, registry, reachability=None):
    checks = []
    valid_pairs = {tuple(p) for p in (registry.get("valid_pairs") or [])}
    hosts = registry.get("hosts") or {}
    for stage in _stages(plan):
        sid = _stage_id(stage)
        pair = (stage.get("host"), stage.get("backend"))
        if pair not in valid_pairs:
            checks.append(_check("h3.pair_invalid", "reject",
                                 "stage %s: (host,backend)=%r not in valid_pairs" % (sid, pair)))
            continue
        host = pair[0]
        if reachability is not None:
            reachable = reachability.get(host)
        elif host in hosts:
            reachable, _ = _ssh_probe_repo(host, hosts.get(host, {}), stage.get("repo") or ".")
        else:
            reachable = None
        if reachable is False:
            checks.append(_check("h3.pair_unreachable", "warning",
                                 "stage %s: pair %r configured but host temporarily unreachable" % (sid, pair)))
        else:
            checks.append(_check("h3.pair_ok", "pass",
                                 "stage %s: pair %r allowed" % (sid, pair)))
    return _gate("H3", checks)


def _norm_path(p):
    # FIX-26："./" 是 runtime 既定的仓库根语义（gates._g1 同一约定，
    # 匹配一切裸路径；dispatch 提交圈定也以 "./" 为"不限制"）。plan 层
    # 接纳它，否则派工 wrap 的"不限制"计划必然被 H4 误杀。
    if p == "./":
        return p
    if not isinstance(p, str) or not p.strip():
        return None
    if p.startswith("/") or (len(p) > 1 and p[1] == ":"):
        return None
    parts = p.replace("\\", "/").rstrip("/").split("/")
    if ".." in parts or "." in parts or "" in parts:
        return None
    return p


def _paths_overlap(a, b):
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _is_critical_path(p):
    name = os.path.basename(p.rstrip("/")).lower()
    return any(k in name for k in ("contract", "types", "schema"))


def _dep_names(depends_on):
    """取依赖里的 stage 名：dict 取 ["stage"]，字符串取自身，其余忽略。
    2026-11-24：H4/H5 直接消费 stage.depends_on，必须容忍物化期 dict 格式
    （plan_flow._gate_view 的转换只作用于它自己那份拷贝）。"""
    names = []
    for dep in depends_on or []:
        if isinstance(dep, dict):
            name = dep.get("stage")
            if isinstance(name, str):
                names.append(name)
        elif isinstance(dep, str):
            names.append(dep)
    return names


def _dep_reachable(from_id, to_id, deps_map):
    seen = set()
    stack = [from_id]
    while stack:
        cur = stack.pop()
        if cur == to_id:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(deps_map.get(cur, []))
    return False


def gate_h4_paths(plan):
    checks = []
    stages = _stages(plan)
    deps_map = {}
    for stage in stages:
        deps_map[_stage_id(stage)] = _dep_names(stage.get("depends_on"))

    for stage in stages:
        sid = _stage_id(stage)
        for p in stage.get("allowed_paths") or []:
            if _norm_path(p) is None:
                checks.append(_check("h4.bad_path", "reject",
                                     "stage %s: invalid allowed_path %r "
                                     "(must be relative, no '..', non-empty)" % (sid, p)))

    for i in range(len(stages)):
        for j in range(i + 1, len(stages)):
            a, b = stages[i], stages[j]
            aid, bid = _stage_id(a), _stage_id(b)
            if a.get("host") != b.get("host") or a.get("repo") != b.get("repo"):
                continue
            connected = (_dep_reachable(aid, bid, deps_map)
                         or _dep_reachable(bid, aid, deps_map))
            for pa in a.get("allowed_paths") or []:
                if _norm_path(pa) is None:
                    continue
                for pb in b.get("allowed_paths") or []:
                    if _norm_path(pb) is None or not _paths_overlap(pa, pb):
                        continue
                    if connected:
                        checks.append(_check("h4.overlap_ordered", "pass",
                                             "stages %s/%s overlap on %r but dependency-ordered" % (aid, bid, pa)))
                    elif _is_critical_path(pa) or _is_critical_path(pb):
                        checks.append(_check("h4.critical_overlap", "reject",
                                             "parallel stages %s/%s overlap critical shared file: %r vs %r"
                                             % (aid, bid, pa, pb)))
                    else:
                        checks.append(_check("h4.overlap_parallel", "warning",
                                             "parallel stages %s/%s overlap: %r vs %r" % (aid, bid, pa, pb)))
    return _gate("H4", checks)


def gate_h5_dag(plan):
    checks = []
    stages = _stages(plan)
    ids = [_stage_id(s) for s in stages]
    deps_map = {}
    for stage in stages:
        deps_map[_stage_id(stage)] = [d for d in _dep_names(stage.get("depends_on"))
                                      if d in ids]
    indegree = {sid: 0 for sid in ids}
    children = {sid: [] for sid in ids}
    for sid, deps in deps_map.items():
        indegree[sid] = len(deps)
        for dep in deps:
            children[dep].append(sid)
    queue = [sid for sid, deg in indegree.items() if deg == 0]
    visited = 0
    while queue:
        cur = queue.pop()
        visited += 1
        for child in children[cur]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if visited != len(ids):
        cyc = sorted(sid for sid, deg in indegree.items() if deg > 0)
        checks.append(_check("h5.cycle", "reject",
                             "dependency cycle detected among stages: %s" % ", ".join(cyc)))
    else:
        checks.append(_check("h5.dag_ok", "pass", "dependency graph is a DAG (%d stages)" % len(ids)))
    return _gate("H5", checks)


def _parse_hhmm(text):
    hour, minute = text.split(":")
    return datetime.time(int(hour), int(minute))


def _window_config(registry, backend):
    windows = registry.get("windows") or {}
    cfg = windows.get("codex_zcode")
    if backend != "codex" or cfg is None:
        return None
    return cfg


def _in_nightly(now_time, nightly):
    start = _parse_hhmm(nightly["start"])
    end = _parse_hhmm(nightly["end"])
    if start <= end:
        return start <= now_time <= end
    return now_time >= start or now_time <= end


def _next_window_start(now, nightly):
    start = _parse_hhmm(nightly["start"])
    candidate = now.replace(hour=start.hour, minute=start.minute,
                            second=0, microsecond=0)
    if candidate <= now:
        candidate += datetime.timedelta(days=1)
    return candidate.isoformat()


def gate_h6_window(plan, registry, now=None):
    checks = []
    shanghai = datetime.timezone(datetime.timedelta(hours=8))
    if now is None:
        now = datetime.datetime.now(shanghai)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=shanghai)
    else:
        now = now.astimezone(shanghai)

    for stage in _stages(plan):
        sid = _stage_id(stage)
        backend = stage.get("backend")
        cfg = _window_config(registry, backend)
        if cfg is None:
            checks.append(_check("h6.no_window", "pass",
                                 "stage %s: no window constraint for backend %r" % (sid, backend)))
            continue
        nightly = cfg.get("nightly") or {}
        weekend_extended = bool(cfg.get("weekend_extended"))
        is_weekend = now.weekday() >= 5
        in_window = _in_nightly(now.time(), nightly) or (weekend_extended and is_weekend)
        if in_window:
            checks.append(_check("h6.window_open", "pass",
                                 "stage %s: codex window open at %s" % (sid, now.isoformat())))
        else:
            checks.append(_check("h6.quota_window_closed", "warning",
                                 "stage %s: quota_window_closed, not_before=%s"
                                 % (sid, _next_window_start(now, nightly))))

    deadline = plan.get("deadline")
    if deadline and isinstance(deadline, str):
        try:
            dl = datetime.datetime.fromisoformat(deadline)
        except ValueError:
            checks.append(_check("h6.bad_deadline", "warning",
                                 "plan deadline %r not ISO-parseable" % deadline))
        else:
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=shanghai)
            else:
                dl = dl.astimezone(shanghai)
            dl_cfg = _window_config(registry, "codex")
            if dl_cfg is not None:
                nightly = dl_cfg.get("nightly") or {}
                if not _in_nightly(dl.time(), nightly) and not (dl_cfg.get("weekend_extended") and dl.weekday() >= 5):
                    checks.append(_check("h6.deadline_conflict", "warning",
                                         "plan deadline %s falls outside codex window" % dl.isoformat()))
    return _gate("H6", checks)


def gate_h7_duplicate(plan, conn=None, force_dup=False):
    """Reject new submissions duplicating an open plan; never migrate old rows."""
    if force_dup:
        return _gate("H7", [_check("h7.force_dup", "pass",
                                   "explicit force_dup; duplicate check bypass audited")])
    if conn is None:
        return _gate("H7", [_check("h7.skipped", "pass",
                                   "offline check: no ledger connection supplied")])
    from ledger.plan_dedup import find_duplicate_plan
    duplicate = find_duplicate_plan(conn, plan)
    if duplicate is None:
        return _gate("H7", [_check("h7.no_duplicate", "pass",
                                   "no open plan with objective similarity > 0.85")])
    detail = ("duplicate open plan_id=%s revision=%s status=%s similarity=%.4f; "
              "resubmit with --force-dup to explicitly override"
              % (duplicate["id"], duplicate["revision"], duplicate["status"],
                 duplicate["similarity"]))
    return _gate("H7", [_check("h7.duplicate_objective", "reject", detail)])


def precompute_host_probes(plan, registry_path=None):
    """LOCK-SNAP-HEAL（2026-11-30）：H2/H3 的 ssh 探测全部预算在事务外
    （submit_plan 的 BEGIN IMMEDIATE 之前），返回 (h2_probed, h3_reach)：
    - h2_probed: {host: (reachable, ok)}——与 gate_h2_repo 内建缓存同构，
      仅对 repo 已注册的 host 探测（与 H2 原逻辑逐条等价）；
    - h3_reach:  {host: reachable}——H3 的 reachability 入参；host 可达性
      与 repo 无关，已探过的 host 直接复用 H2 结果，未探的按 H3 原逻辑
      以 stage repo 或 "." 兜底探测。
    registry 不可读时返回 ({}, {})——evaluate_plan 会走 H0 registry_missing
    reject 分支，不会消费这两个 dict。"""
    try:
        registry = load_registry(registry_path)
    except (OSError, ValueError):
        return {}, {}
    hosts = registry.get("hosts") or {}
    repos = registry.get("repos") or {}
    valid_pairs = {tuple(p) for p in (registry.get("valid_pairs") or [])}
    h2_probed, h3_reach = {}, {}
    for stage in _stages(plan):
        host = stage.get("host")
        if host not in hosts:
            continue
        host_repos = repos.get(host)
        repo = stage.get("repo")
        if host not in h2_probed and host_repos is not None \
                and repo in host_repos:
            h2_probed[host] = _ssh_probe_repo(host, hosts.get(host, {}), repo)
        if host not in h3_reach \
                and (host, stage.get("backend")) in valid_pairs:
            if host in h2_probed:
                h3_reach[host] = h2_probed[host][0]
            else:
                h3_reach[host] = _ssh_probe_repo(
                    host, hosts.get(host, {}), repo or ".")[0]
    return h2_probed, h3_reach


def evaluate_plan(plan, registry_path=None, now=None, conn=None, force_dup=False,
                  strict_depends_on=False, probed_hosts=None, reachability=None):
    try:
        registry = load_registry(registry_path)
    except (OSError, ValueError) as exc:
        return {
            "overall": "reject",
            "gates": [_gate("H0", [_check("h0.registry_missing", "reject",
                                          "registry unreadable: %s" % exc)])],
        }
    gates = [
        gate_h0_schema(plan, strict_depends_on=strict_depends_on),
        gate_h1_contract(plan),
        gate_h2_repo(plan, registry, probed=probed_hosts),
        gate_h3_backend_host(plan, registry, reachability=reachability),
        gate_h4_paths(plan),
        gate_h5_dag(plan),
        gate_h6_window(plan, registry, now=now),
        gate_h7_duplicate(plan, conn=conn, force_dup=force_dup),
    ]
    if any(g["status"] == "reject" for g in gates):
        overall = "reject"
    elif any(g["status"] == "warning" for g in gates):
        overall = "warning"
    else:
        overall = "pass"
    return {"overall": overall, "gates": gates}
