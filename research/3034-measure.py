#!/usr/bin/env python3
"""Ratchet catalogue measurements for issue #3034 (read-only; pure AST over services/zoe-data, no imports of product code).

Usage: python3 research/3034-measure.py [--list]    (run from anywhere; --list prints every site)
Scope for every rule: services/zoe-data/**/*.py, skipping any path with a part in {tests, alembic, __pycache__, node_modules}
(same skip as tests/unit/test_architecture_layers.py plus node_modules). Counts are per AST node, line numbers are not pinned.
"""
from __future__ import annotations
import ast, re, sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "services" / "zoe-data"
SKIP = {"tests", "alembic", "__pycache__", "node_modules"}
LIST = "--list" in sys.argv

def files():
    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT)
        if SKIP & set(rel.parts):
            continue
        yield rel.as_posix(), ast.parse(p.read_text("utf-8"))

TREES = list(files())
OUT: dict[str, tuple[int, int, list]] = {}

def put(key, sites):
    OUT[key] = (len(sites), len({s[0] for s in sites}), sites)

def funcs(t):
    return (n for n in ast.walk(t) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))

def docstring_ids(t):
    ids = set()
    for n in ast.walk(t):
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body \
           and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant):
            ids.add(id(n.body[0].value))
    return ids

def strs(node):
    return [x.value for x in ast.walk(node) if isinstance(x, ast.Constant) and isinstance(x.value, str)]

def base(n): return n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else ""

# ---- 1. forget entry points -------------------------------------------------------------------------------------
HTTP = {"get", "post", "put", "delete", "patch", "api_route"}
s = []
for rel, t in TREES:
    if not rel.startswith("routers/"):
        continue
    for f in funcs(t):
        for d in f.decorator_list:
            if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in HTTP and d.args \
               and isinstance(d.args[0], ast.Constant) and re.search("forget", str(d.args[0].value) + f.name, re.I):
                s.append((rel, f.name, f.lineno))
put("forget.1_http_routes (routers/, route path or fn name has 'forget')", s)
s = []
for rel, t in TREES:
    for n in ast.walk(t):
        if rel == "mcp_server.py" and isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                if isinstance(k, ast.Constant) and k.value == "name" and isinstance(v, ast.Constant) and str(v.value).startswith("memory_forget"):
                    s.append((rel, v.value, n.lineno))
put("forget.2_mcp_tools (tool dict name startswith memory_forget)", s)
s = []
for rel, t in TREES:
    for n in ast.walk(t):
        if isinstance(n, ast.Call) and base(n.func) == "Intent" and n.args \
           and isinstance(n.args[0], ast.Constant) and str(n.args[0].value).startswith("memory_forget"):
            s.append((rel, n.args[0].value, n.lineno))
put("forget.3_spoken_intents (Intent('memory_forget*') constructions)", s)
ORCH = {"cascade_forget", "forget_confirmed", "forget_it", "forget_fact", "forget_person", "forget_derived", "_execute_forget_last",
        "on_forget", "forget_transcript", "forget_recording", "forget_people"}
s = []
for rel, t in TREES:
    for n in ast.walk(t):
        if isinstance(n, ast.Call):
            nm = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else None
            if nm in ORCH or (nm == "erase_rows" and rel != "memory_service.py") or (nm == "delete_user" and rel in ("routers/memories.py", "memory_forget_cascade.py")):
                s.append((rel, nm, n.lineno))
put("forget.4_eraser_call_sites (ORCH names + erase_rows outside memory_service + delete_user from the 2 door modules)", s)

# ---- 2. serve-time 'is it forgotten' checks ---------------------------------------------------------------------
CHK = {"matches", "spans", "keep_unforgotten", "active_hashes", "active_hashes_on", "spans_in", "ledger_pattern"}
sites, wrappers = [], []
for rel, t in TREES:
    if rel == "memory_forgotten.py":
        continue
    mods, direct = set(), set()
    for n in ast.walk(t):
        if isinstance(n, ast.Import):
            mods |= {a.asname or a.name for a in n.names if a.name == "memory_forgotten"}
        elif isinstance(n, ast.ImportFrom):
            if n.module == "memory_forgotten":
                direct |= {a.asname or a.name for a in n.names}
            mods |= {a.asname or a.name for a in n.names if a.name == "memory_forgotten"}
    if not (mods or direct):
        continue
    class V(ast.NodeVisitor):
        def __init__(s): s.st = []
        def visit_FunctionDef(s, n): s.st.append(n.name); s.generic_visit(n); s.st.pop()
        visit_AsyncFunctionDef = visit_FunctionDef
        def visit_Call(s, n):
            f = n.func; nm = None
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in mods and f.attr in CHK: nm = f.attr
            elif isinstance(f, ast.Name) and f.id in direct and f.id in CHK: nm = f.id
            if nm:
                sites.append((rel, s.st[-1] if s.st else "<module>", nm, n.lineno))
            s.generic_visit(n)
    V().visit(t)
put("served.1_call_sites (memory_forgotten.{matches,spans,keep_unforgotten,active_hashes[_on],spans_in,ledger_pattern} outside memory_forgotten.py)", sites)
put("served.2_wrapper_fns (innermost fn name contains 'forgotten' AND it calls one of the above)",
    sorted({(r, f) for r, f, _, _ in sites if "forgotten" in f}))

# ---- 3. forget-phrase detectors ---------------------------------------------------------------------------------
s, s2 = [], []
for rel, t in TREES:
    consts = {}
    for n in t.body:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            consts[n.targets[0].id] = " ".join(strs(n.value))
    for n in t.body:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name): nm, v = n.targets[0].id, n.value
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value: nm, v = n.target.id, n.value
        else: continue
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and v.func.attr == "compile" and isinstance(v.func.value, ast.Name) and v.func.value.id in ("re", "_re"):
            pat = " ".join(x.value for x in ast.walk(v.args[0]) if isinstance(x, ast.Constant) and isinstance(x.value, str)) if v.args else ""
            pat += " " + " ".join(consts.get(x.id, "") for x in ast.walk(v.args[0]) if isinstance(x, ast.Name)) if v.args else ""
            if re.search("forget", nm, re.I): s.append((rel, nm, n.lineno))
            if re.search("forget", pat, re.I): s2.append((rel, nm, n.lineno))
put("phrases.1_module_re.compile named *FORGET*", s)
put("phrases.2_module_re.compile whose pattern text (constants resolved) contains 'forget'", s2)

# ---- 4. guest / adult -------------------------------------------------------------------------------------------
RX = re.compile(r"(?:^|_)is_(?:guest|adult|guestish)")
s, g = [], []
for rel, t in TREES:
    for f in funcs(t):
        if RX.search(f.name): s.append((rel, f.name, f.lineno))
    for n in ast.walk(t):
        if isinstance(n, (ast.Set, ast.Tuple, ast.List)):
            v = {e.value for e in n.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
            if "voice-guest" in v and len(v & {"guest", "anonymous", "voice-daemon", ""}) >= 2: g.append((rel, n.lineno, tuple(sorted(v))))
put("guest.1_is_guest_is_adult_defs (name matches (^|_)is_(guest|adult|guestish))", s)
put("guest.2_guest_id_literal_sets (set/tuple/list literal with 'voice-guest' + >=2 of guest/anonymous/voice-daemon/'')", g)

# ---- 5. admin-role spellings ------------------------------------------------------------------------------------
ADM = {"admin", "family-admin", "family_admin", "super_admin", "owner", "administrator"}
ROLES = ADM | {"user", "member", "family_member", "housemate", "adult", "guest", "child", "kid", "viewer", "kiosk"}
NAMERX = re.compile(r"ADMIN_ROLES|OWNER_ROLES|ADMIN_ACCOUNT_ROLES|ADULT_ROLES|ADULT_ACCOUNT_ROLES|_admin_roles", re.I)
RXD = re.compile(r"(?:^|_)is_(?:admin|owner)|(?:^|_)admin_(?:role|account|actor)|require_admin")
d, sets, fa = [], [], []
for rel, t in TREES:
    doc = docstring_ids(t)
    for f in funcs(t):
        if RXD.search(f.name): d.append((rel, f.name, f.lineno))
    for n in ast.walk(t):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in doc and n.value in ("family-admin", "family_admin"):
            fa.append((rel, n.lineno, n.value))
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
            tg = n.targets[0] if isinstance(n, ast.Assign) else n.target
            nm = tg.id if isinstance(tg, ast.Name) else tg.attr if isinstance(tg, ast.Attribute) else ""
            vals = {e.value for x in ast.walk(n.value) if isinstance(x, (ast.Set, ast.Tuple, ast.List)) for e in x.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
            if NAMERX.search(nm) and vals & ROLES: sets.append((rel, nm, n.lineno))
put("admin.1_admin_check_defs (name matches is_admin|is_owner|admin_role|admin_account|admin_actor|require_admin)", d)
put("admin.2_named_role_sets (assigned name matches ADMIN_ROLES|OWNER_ROLES|ADMIN_ACCOUNT_ROLES|ADULT_ROLES|ADULT_ACCOUNT_ROLES|_admin_roles, value holds a role string)", sets)
put("admin.3_family-admin_spelling_constants (string const 'family-admin'/'family_admin', not a docstring)", fa)

# ---- 6. delete_user / per-store erasers -------------------------------------------------------------------------
MEM = {"forget_user", "delete_user", "erase_user", "forget_member"}
ENT = {"erase_entity", "forget_entity"}
m, e = [], []
for rel, t in TREES:
    for f in funcs(t):
        stub = len(f.body) == 1 and isinstance(f.body[0], ast.Expr) and isinstance(f.body[0].value, ast.Constant) and f.body[0].value.value is Ellipsis
        if stub: continue
        if f.name in MEM: m.append((rel, f.name, f.lineno))
        if f.name in ENT: e.append((rel, f.name, f.lineno))
put("erase.1_member_eraser_defs (forget_user|delete_user|erase_user|forget_member; Protocol '...' stubs excluded)", m)
put("erase.2_entity_eraser_defs (erase_entity|forget_entity; stubs excluded)", e)

# ---- 7. clock ---------------------------------------------------------------------------------------------------
RXH = re.compile(r"^_?(?:(?:local|household|zoe|member|user|host)_)?(?:tz|timezone)(?:_name)?$|^_?(?:household|local)_now$|^_?now_local$|_clock_timezone$|_timezone_from_name$|^validate_timezone$|^_?tz_name$")
IANA = re.compile(r"^(?:Australia|America|Europe|Asia|Africa|Pacific|Atlantic|Indian|Antarctica)/[A-Za-z_]+(?:/[A-Za-z_]+)?$")
def base(n): return n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else ""
h, z, nv, ut = [], [], [], []
for rel, t in TREES:
    doc = docstring_ids(t)
    for f in funcs(t):
        if RXH.search(f.name) and rel != "time_utils.py": h.append((rel, f.name, f.lineno))
    for n in ast.walk(t):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in doc and IANA.match(n.value) and rel != "time_utils.py":
            z.append((rel, n.lineno, n.value))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and base(n.func.value) in ("datetime", "date", "dt", "_dt", "_datetime", "datetime_mod", "_date", "_datetime_mod"):
            a = n.func.attr
            if (a == "now" and not n.args and not n.keywords) or (a == "today" and not n.args) or (a == "fromtimestamp" and len(n.args) == 1 and not n.keywords):
                nv.append((rel, n.lineno, a))
            elif a == "utcnow":
                ut.append((rel, n.lineno, a))
put("clock.1_private_tz_helper_defs (outside time_utils.py)", h)
put("clock.2_hardcoded_IANA_zone_literals (non-docstring, outside time_utils.py)", z)
put("clock.2b_of_which_Australia/Perth", [x for x in z if x[2] == "Australia/Perth"])
put("clock.2c_other_zones_in_data_tables (date_locale.py, identity_facts.py: legitimate lookup tables)", [x for x in z if x[0] in ("date_locale.py", "identity_facts.py")])
put("clock.3_naive_local_clock (datetime.now() / date.today() / datetime.fromtimestamp(x) with no tz)", nv)
put("clock.3b_utcnow", ut)

# ---- 8. quiet hours ---------------------------------------------------------------------------------------------
QD = {"in_quiet_hours", "_is_in_quiet_hours", "_in_quiet_hours", "_quiet_hours", "_quiet_now", "_timer_quiet_now"}
q, qc = [], []
for rel, t in TREES:
    for f in funcs(t):
        if f.name in QD: q.append((rel, f.name, f.lineno))
    for n in ast.walk(t):
        if isinstance(n, ast.Call):
            nm = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else None
            if nm in QD | {"quiet_window", "household_quiet_hours"}: qc.append((rel, nm, n.lineno))
put("quiet.1_decider_defs (names: in_quiet_hours,_is_in_quiet_hours,_in_quiet_hours,_quiet_hours,_quiet_now,_timer_quiet_now)", q)
put("quiet.2_call_sites (those + quiet_window + household_quiet_hours)", qc)
put("quiet.3_own_window_implementations (curated, hour-vs-start/end compare)",
    [x for x in q if x[:2] in (("comm_prefs.py", "in_quiet_hours"), ("proactive/engine.py", "_is_in_quiet_hours"), ("voice_delivery.py", "_quiet_hours"))])

# ---- 9. memory write / recall -----------------------------------------------------------------------------------
w = []
for rel, t in TREES:
    for n in ast.walk(t):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("ingest", "record_candidate"): w.append((rel, n.func.attr, n.lineno))
put("write.1_ingest_and_record_candidate_call_sites (any receiver)", w)
put("write.1b_of_which_ingest", [x for x in w if x[1] == "ingest"])
put("write.1c_of_which_record_candidate", [x for x in w if x[1] == "record_candidate"])
RM = {"load_for_prompt", "load_durable_for_hop", "load_recent_for_prompt", "search"}
RR = {"svc", "_svc", "memory_service", "get_memory_service", "service", "ms", "mem", "memory", "_service", "memory_svc", "mem_svc"}
def recv(n): return n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else recv(n.func) if isinstance(n, ast.Call) else ""
r = []
for rel, t in TREES:
    if rel == "memory_service.py": continue
    class V2(ast.NodeVisitor):
        def __init__(s): s.st = []
        def visit_FunctionDef(s, n): s.st.append(n.name); s.generic_visit(n); s.st.pop()
        visit_AsyncFunctionDef = visit_FunctionDef
        def visit_Call(s, n):
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr in RM and recv(f.value) in RR: r.append((rel, s.st[-1] if s.st else "<module>", f.attr, n.lineno))
            s.generic_visit(n)
    V2().visit(t)
put("recall.1_memory_read_call_sites (MemoryService .search/.load_for_prompt/.load_durable_for_hop/.load_recent_for_prompt, outside memory_service.py)", r)
put("recall.1b_of_which_load_* (prompt loaders)", [x for x in r if x[2] != "search"])
put("recall.2_distinct_calling_functions", sorted({(a, b) for a, b, _, _ in r}))
cb = []
for rel, t in TREES:
    for f in funcs(t):
        if f.name.endswith("_context_block") or f.name == "_context_block": cb.append((rel, f.name, f.lineno))
put("recall.3_context_block_defs (*_context_block)", cb)

# ---- 10. re.compile per file ------------------------------------------------------------------------------------
for name in ("intent_router.py", "skybridge_service.py", "command_shapes.py", "fast_tiers.py"):
    t = dict(TREES)[name]
    al = {"re"} | {a.asname for n in ast.walk(t) if isinstance(n, ast.Import) for a in n.names if a.name == "re" and a.asname}
    c = [n for n in ast.walk(t) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id in al and n.func.attr == "compile"]
    put(f"recompile.{name}", [(name, n.lineno) for n in c])

if __name__ == "__main__":
    for k, (n, nf, sites) in OUT.items():
        print(f"{n:5d} {nf:4d}  {k}")
        if LIST:
            for x in sites: print("         ", x)
