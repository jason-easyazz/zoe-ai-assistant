"""Only ``memory_service.py`` writes the memory rows (the palace collection), bar FOUR named bypass writes.

The rows are a collection, not SQL, so the scan is over calls, over the WHOLE service at once (``scan``): a write call
(``upsert``, ``update``, ``delete``, ``add``, ``modify``, also ``getattr(col, "delete")``; FETCHED is enough: ``erase = col.delete``) on anything that came from the
collection (``leased_drawers(...)``, ``._collection()``, ``get_drawers_collection(...)``, ``get_collection`` /
``get_or_create_collection`` / ``create_collection``, or any function that RETURNS one; through any chain of assignments, an
attribute it was stored in, a closure, a module-level or ``global`` handle, a parameter such a value is passed to in ANY module,
or directly on the call). No file is exempt by name; the four allowed writes are named by module and function WITH A COUNT, so a
fifth fails. Module- and class-level code is scanned too (as ``<module>``).

The four (all AUTOMATIC, all on ``main``): ``memory_digest.py`` writes rows back from its night passes in three write calls
(``_upsert_rows``: one; ``_update_existing``: an update, or an upsert for a store with no update), and ``zoe_agent.py`` has a
one-off migration (``migrate_mempalace_legacy_records``). They are faults on main to route through ``MemoryService`` later.

Functions are keyed by QUALIFIED name (enclosing classes and functions, dotted), so a later function of the same bare name
cannot replace an earlier one and hide its write.

Negative control runs: a ``col.update`` planted in ``memory_digest._live_ids`` fails
``test_only_the_memory_service_writes_the_collection`` (and a write planted in a module that has none fails it too); round 3,
each fails it too: a class in ``memory_digest`` holding ``self.col = svc._collection()`` and calling ``self.col.delete``; a
``memory_digest`` function handing ``svc._collection()`` to ``night_mind._finish`` (whose ``res.update`` becomes a write). And a
``svc.erase_rows`` handed to ``asyncio.to_thread`` in ``memory_digest`` fails the table test (a reference is a site).
"""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe
SVC = Path(__file__).resolve().parents[1]
WRITES = {"upsert", "update", "delete", "add", "modify"}
COLLECTION_PARAMS = {"col", "coll", "collection", "drawers"}
SOURCES = {"leased_drawers", "_collection", "_audit_collection", "get_drawers_collection", "get_collection", "get_or_create_collection",
           "create_collection"}
#: the bypass writes on main: (module, function) -> how many write calls
BYPASS = {("memory_digest.py", "_upsert_rows"): 1, ("memory_digest.py", "_update_existing"): 2,
          ("zoe_agent.py", "migrate_mempalace_legacy_records"): 1}
MODULE = "<module>"                                          #: the unit for code at module and class level


def _qualified(tree):
    """``(qualified name, node)`` for every function AND class: its enclosing classes and functions joined by dots."""
    def walk(node, path):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qual = f"{path}.{child.name}" if path else child.name
                yield qual, child
                yield from walk(child, qual)
            else:
                yield from walk(child, path)
    yield from walk(tree, "")


def _functions(tree):
    """``(qualified name, node)`` for every function, so a method ``A.save`` and a method ``B.save`` (or a nested
    ``outer.save``) are two entries, never one replacing the other."""
    return ((q, n) for q, n in _qualified(tree) if not isinstance(n, ast.ClassDef))


def _own_nodes(node):
    """Every node of a unit that runs IN it: a nested function's body is its own unit (the module's units are everything
    outside a function, class bodies included)."""
    todo = list(ast.iter_child_nodes(node))
    while todo:
        n = todo.pop()
        yield n
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            todo.extend(ast.iter_child_nodes(n))


def _params(fn) -> list:
    ps = [a.arg for a in fn.args.posonlyargs + fn.args.args]
    return ps[1:] if ps[:1] in (["self"], ["cls"]) else ps


def scan(modules: dict) -> Counter:
    """``{(module, qualified function or "<module>"): write calls on the collection}`` over a whole set of modules at once.

    A value is the collection when it is: a call of a SOURCE (or of any function, in any module, that RETURNS the collection);
    a name bound to it in the unit or an enclosing one (assignment, tuple unpacking, walrus, ``with ... as``, ``for``, a
    ``global``); a parameter a caller ANYWHERE in the set passes it to (callees found by bare name, so a helper in another
    module is followed through its import, a method on an object by its name anywhere); a parameter called the collection; an ATTRIBUTE some unit stored it in (``self.col = ...``, keyed by
    attribute name over the whole set); either branch of ``a if c else b`` / ``a or b``. A write is a WRITES method FETCHED off it
    (called there, stored, or handed on as a callable: the fetch is the site) or ``getattr(<it>, name)`` with a WRITES name or
    any name that is not a constant; the one ``getattr`` that is not a site is the argument of ``callable(...)`` (a probe that
    yields a bool, the method never leaves it)."""
    units, parent, globals_of = {}, {}, {}
    local, top, methods = {}, {}, {}        # (module, bare) -> units; (module, bare) -> top-level units; bare -> methods
    imported, modnames = {}, {}             # (module, local name) -> (module, bare); (module, local name) -> module
    for rel, src in modules.items():
        tree = ast.parse(src)
        units[(rel, MODULE)] = tree
        classes = {q for q, n in _qualified(tree) if isinstance(n, ast.ClassDef)}
        for qual, fn in _functions(tree):
            units[(rel, qual)] = fn
            up = qual.rsplit(".", 1)[0] if "." in qual else ""
            parent[(rel, qual)] = (rel, up) if (rel, up) in units and up else (rel, MODULE)
            local.setdefault((rel, fn.name), []).append((rel, qual))
            if "." not in qual:
                top.setdefault((rel, fn.name), []).append((rel, qual))
            if up in classes:
                methods.setdefault(fn.name, []).append((rel, qual))
        for node in ast.walk(tree):                         # imports anywhere in the module (lazy imports too)
            if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for al in node.names:
                    imported[(rel, al.asname or al.name)] = (node.module.replace(".", "/") + ".py", al.name)
                    modnames[(rel, al.asname or al.name)] = f"{node.module}.{al.name}".replace(".", "/") + ".py"
            elif isinstance(node, ast.Import):
                for al in node.names:
                    modnames[(rel, al.asname or al.name)] = al.name.replace(".", "/") + ".py"

    def callees(rel, func) -> list:
        """The functions a call may reach: same-module functions of the name; an imported function (``from m import f``,
        ``import m`` then ``m.f``); for a method call on an object, every method of that name in the set."""
        if isinstance(func, ast.Name):
            found = list(local.get((rel, func.id), ()))
            if (rel, func.id) in imported:
                found += top.get(imported[(rel, func.id)], [])
            return found
        if isinstance(func, ast.Attribute):
            found = list(local.get((rel, func.attr), ()))
            if isinstance(func.value, ast.Name) and (rel, func.value.id) in modnames:
                return found + top.get((modnames[(rel, func.value.id)], func.attr), [])
            return found + methods.get(func.attr, [])
        return []
    kinds = (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.withitem, ast.For, ast.AsyncFor, ast.Return, ast.Call, ast.Attribute,
             ast.Global)
    own = {u: [n for n in _own_nodes(node) if isinstance(n, kinds)] for u, node in units.items()}
    for u, nodes in own.items():
        globals_of[u] = {name for n in nodes if isinstance(n, ast.Global) for name in n.names}
    holds = {u: ({a.arg for a in node.args.args + node.args.kwonlyargs + node.args.posonlyargs if a.arg in COLLECTION_PARAMS}
                 if u[1] != MODULE else set()) for u, node in units.items()}
    attrs: set = set()
    sources = set(SOURCES)

    def names_of(u):
        seen = set(holds[u])
        while u[1] != MODULE:
            u = parent[u]
            seen |= holds[u]
        return seen

    def is_col(node, names) -> bool:
        while isinstance(node, (ast.Await, ast.NamedExpr)):
            node = node.value
        if isinstance(node, ast.Name):
            return node.id in names
        if isinstance(node, ast.Attribute):
            return node.attr in attrs
        if isinstance(node, ast.Call):
            fn = node.func
            return (fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")) in sources
        if isinstance(node, ast.IfExp):
            return is_col(node.body, names) or is_col(node.orelse, names)
        if isinstance(node, ast.BoolOp):
            return any(is_col(v, names) for v in node.values)
        return False

    def bind(u, target, value, names) -> bool:
        """Bind ``target`` (a name, attribute or tuple of them) when ``value`` is the collection; True when anything new."""
        if isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts):
                return any([bind(u, t, v, names) for t, v in zip(target.elts, value.elts)])
            return False
        if value is None or not is_col(value, names):
            return False
        if isinstance(target, ast.Starred):
            target = target.value
        if isinstance(target, ast.Name):
            home = (u[0], MODULE) if target.id in globals_of[u] else u
            if target.id not in holds[home]:
                holds[home].add(target.id)
                return True
        elif isinstance(target, ast.Attribute) and target.attr not in attrs:
            attrs.add(target.attr)
            return True
        return False

    changed = True
    while changed:
        changed = False
        for u, nodes in own.items():
            names = names_of(u)
            for node in nodes:
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                    for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                        changed |= bind(u, t, node.value, names)
                elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                    changed |= bind(u, node.optional_vars, node.context_expr, names)
                elif isinstance(node, (ast.For, ast.AsyncFor)):
                    items = node.iter.elts if isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)) else [node.iter]
                    for item in items:
                        changed |= bind(u, node.target, item, names)
                elif isinstance(node, ast.Return) and u[1] != MODULE and node.value is not None and is_col(node.value, names):
                    bare = units[u].name
                    if bare not in sources:
                        sources.add(bare)
                        changed = True
                elif isinstance(node, ast.Call):
                    for callee in callees(u[0], node.func):
                        params = _params(units[callee])
                        passed = [(params[i], a) for i, a in enumerate(node.args) if i < len(params)]
                        passed += [(k.arg, k.value) for k in node.keywords if k.arg]
                        for param, value in passed:
                            if param not in holds[callee] and is_col(value, names):
                                holds[callee].add(param)
                                changed = True
                if changed:
                    names = names_of(u)
    probes = {id(n.args[0]) for nodes in own.values() for n in nodes                # ``callable(getattr(col, "update", None))``
              if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "callable" and len(n.args) == 1}
    found: Counter = Counter()
    for u, nodes in own.items():
        names = names_of(u)
        for node in nodes:
            # the write method named on a collection: called here, or FETCHED (``erase = col.delete``, ``self.erase = col.delete``,
            # ``run(col.update, ...)``): the fetch is the write site, wherever the bound method is called later
            if isinstance(node, ast.Attribute) and node.attr in WRITES and is_col(node.value, names):
                found[u] += 1
            elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr" and len(node.args) >= 2 \
                    and is_col(node.args[0], names) and id(node) not in probes \
                    and (not isinstance(node.args[1], ast.Constant) or node.args[1].value in WRITES):
                found[u] += 1       # ``getattr(col, "delete")`` called at once or later, or ``getattr(col, name)``: any name may write
    return found


def collection_writes(source: str) -> Counter:
    """``{qualified function name (or "<module>"): write calls on the collection}`` for one module's source."""
    return Counter({qual: n for (_rel, qual), n in scan({"module.py": source}).items()})


def _modules():
    for path in sorted(SVC.rglob("*.py")):
        rel = path.relative_to(SVC).as_posix()
        if rel.startswith(("tests/", "scripts/")) or "/tests/" in rel or ".venv" in rel or "node_modules" in rel:
            continue
        yield rel, path


def test_only_the_memory_service_writes_the_collection():
    found = {key: n for key, n in scan({rel: path.read_text("utf-8") for rel, path in _modules()}).items()
             if key[0] != "memory_service.py"}
    assert found == BYPASS
    assert sum(BYPASS.values()) == 4


def test_the_scan_sees_each_way_a_write_can_be_spelled():
    """The reader finds a write through a lease, an alias, a helper's parameter and a direct chain, and ignores reads and
    dict updates. Control run: with ``is_col`` answering False for names, the alias and parameter forms are missed."""
    src = '''
def lease(svc):
    col = leased_drawers(svc)
    col.update(ids=[1], metadatas=[{}])
def alias(svc):
    a = svc._collection()
    b = a
    b.delete(ids=[1])
def helper(col, rows):
    col.upsert(ids=rows)
def caller(svc):
    helper(leased_drawers(svc), [])
def chain(svc):
    get_drawers_collection("x").add(ids=[1])
def handed_on(svc):
    col = leased_drawers(svc)
    run(col.update, ids=[1])
def by_name(col, ids):
    col.upsert(ids=ids)
def reads(svc):
    col = leased_drawers(svc)
    col.get(ids=[1])
    meta = {}
    meta.update(a=1)
'''
    assert collection_writes(src) == Counter({"lease": 1, "alias": 1, "helper": 1, "chain": 1, "handed_on": 1, "by_name": 1})


def test_the_scan_follows_attributes_helpers_elsewhere_wrappers_closures_and_module_level():
    """Round 3: the forms the call-and-name scan missed, each its own planted write. An attribute handle
    (``self.col = svc._collection()`` then ``self.col.delete``, also used from another method and another module); a helper
    in ANOTHER module handed the collection (``import b`` then ``b.erase(col)``; ``from b import wipe_out as wo``; a method
    ``obj.run(col)`` of any class; a same-named helper nobody hands the collection, ``unrelated``, stays clean); a wrapper that RETURNS
    it; a closure over it; a module-level handle and a module-level write; a ``global``; ``with ... as``; tuple unpacking;
    ``a or b``; ``getattr(col, "delete")``; ``create_collection``. Controls run (each fails this test): ``bind`` ignoring
    attribute targets (the attribute forms are missed); callees looked up in the CALLER's module only (the old per-module
    scan: ``b.erase`` is missed); ``Return`` not making a source (``wrapped`` is missed)."""
    a = '''
import b
from b import wipe_out as wo
class Keeper:
    def __init__(self, svc):
        self.col = svc._collection()
    def wipe(self):
        self.col.delete(ids=[1])
def hand_off(svc):
    b.erase(svc._collection())
    wo(leased_drawers(svc), why="x")
    svc.eraser.run(svc._collection())
def _drawers(svc):
    return leased_drawers(svc)
def wrapped(svc):
    _drawers(svc).upsert(ids=[1])
def closure(svc):
    col = leased_drawers(svc)
    def inner():
        col.update(ids=[1])
    inner()
_COL = get_collection("x")
def uses_module_handle():
    _COL.add(ids=[1])
get_collection("y").delete(ids=[1])
def sets_global(svc):
    global _LATER
    _LATER = svc._collection()
def uses_global():
    _LATER.upsert(ids=[1])
def with_as(svc):
    with leased_drawers(svc) as handle:
        handle.delete(ids=[1])
def unpacked(svc):
    one, two = leased_drawers(svc), 3
    one.update(ids=[1])
def either(svc, maybe):
    h = maybe or svc._collection()
    h.delete(ids=[1])
def by_getattr(svc):
    getattr(svc._collection(), "delete")(ids=[1])
def created(client):
    client.create_collection("z").add(ids=[1])
def reads(svc):
    col = leased_drawers(svc)
    col.get(ids=[1])
    getattr(col, "get")(ids=[1])
'''
    b = '''
def erase(handle):
    handle.delete(ids=[1])
def wipe_out(handle, why=None):
    handle.delete(ids=[1])
class Eraser:
    def run(self, h):
        h.update(ids=[1])
def unrelated(handle):
    handle.delete(ids=[1])
def elsewhere(keeper):
    keeper.col.modify(name="w")
'''
    assert scan({"a.py": a, "b.py": b}) == Counter({
        ("a.py", "Keeper.wipe"): 1, ("b.py", "erase"): 1, ("b.py", "wipe_out"): 1, ("b.py", "Eraser.run"): 1,
        ("b.py", "elsewhere"): 1, ("a.py", "wrapped"): 1,
        ("a.py", "closure.inner"): 1, ("a.py", "uses_module_handle"): 1, ("a.py", "<module>"): 1, ("a.py", "uses_global"): 1,
        ("a.py", "with_as"): 1, ("a.py", "unpacked"): 1, ("a.py", "either"): 1, ("a.py", "by_getattr"): 1,
        ("a.py", "created"): 1})


def test_a_write_method_fetched_first_and_called_later_is_a_write():
    """Round 4: the bound write method fetched off the collection and called later, in every form: by attribute into a name,
    into an attribute, handed to a helper; by ``getattr`` with a constant name into a name, with a NON-constant name (kept, and
    called at once), and the old immediate ``getattr(col, "delete")(...)``. Each is one write, at the FETCH. A
    ``callable(getattr(col, "update", None))`` probe and ``getattr(col, "get")`` are reads. Controls run (each fails this
    test): the ``getattr`` branch put back to the old rule (only a ``getattr`` whose result is called at once: ``by_getattr_later``
    and ``by_name_kept`` missed); the non-constant case dropped (``by_name_kept`` and ``by_name_called`` missed); the probe
    exemption dropped (``probe`` counted)."""
    src = '''
def by_attr_later(svc, ids):
    erase = svc._collection().delete
    erase(ids=ids)
class Holder:
    def __init__(self, svc):
        self.erase = svc._collection().delete
    def go(self, ids):
        self.erase(ids=ids)
def handed(svc, ids):
    run_later(leased_drawers(svc).update, ids)
def by_getattr_later(svc, ids):
    erase = getattr(svc._collection(), "delete")
    erase(ids=ids)
def by_name_kept(svc, ids, verb):
    fn = getattr(leased_drawers(svc), verb)
    fn(ids=ids)
def by_name_called(svc, ids, verb):
    getattr(svc._collection(), verb)(ids=ids)
def by_getattr_now(svc, ids):
    getattr(svc._collection(), "delete")(ids=ids)
def probe(svc):
    col = svc._collection()
    return callable(getattr(col, "update", None))
def reads(svc):
    return getattr(svc._collection(), "get")(ids=[1])
'''
    assert collection_writes(src) == Counter({"by_attr_later": 1, "Holder.__init__": 1, "handed": 1, "by_getattr_later": 1,
                                              "by_name_kept": 1, "by_name_called": 1, "by_getattr_now": 1})


def test_a_later_function_of_the_same_name_does_not_hide_an_earlier_write():
    """Two methods called ``save`` in two classes, and a nested ``save``: each is its own entry, so the earlier one's write
    is still counted. Control run: with ``collection_writes`` keying functions by bare name (the old ``{f.name: f}``), the
    first ``A.save`` write vanishes (the later write-free ``B.save`` replaces it) and this test fails."""
    src = '''
class A:
    def save(self):
        get_drawers_collection("x").delete(ids=[1])
class B:
    def save(self):
        return None
def outer():
    def save():
        get_drawers_collection("x").upsert(ids=[1])
    save()
def save():
    return None
'''
    assert collection_writes(src) == Counter({"A.save": 1, "outer.save": 1})


def test_the_memory_service_itself_is_seen_writing():
    """The scan is not blind to the one writer: it finds the service's own row writes."""
    found = collection_writes((SVC / "memory_service.py").read_text("utf-8"))
    assert found["MemoryService._write_row"] == 1 and found["MemoryService._update_row"] >= 1 and sum(found.values()) >= 15


# ---- which service methods change the rows: DERIVED from the service's code -------------------------------------------------------
SERVICE_CLASS = "MemoryService"
#: the access tick a read schedules for the rows it returned (``access_count``, ``last_accessed``): see ``changing_methods``
READ_TICK = "_schedule_tick"


def changing_methods(source: str, *, through_tick: bool = True) -> set:
    """The names of the ``MemoryService`` methods that CHANGE the memory rows, read from the service module's source.

    The rule: a method changes the rows when its own body (nested functions included), or any function of the module it NAMES,
    transitively, makes a write the collection scan (``scan``) finds: a write method on the rows collection or on the audit
    collection. A method is named as ``self.X`` / ``cls.X`` / ``MemoryService.X`` and a module-level function by its bare name;
    named means called OR handed on (``self._run_sync(self._tick_access_sync, ...)``,
    ``self._track_background_task(self._tick_access(...))``), so a write run through an executor or a background task counts.

    ``through_tick=False`` cuts the one edge into ``READ_TICK``: the methods that then stop changing anything are the reads whose
    ONLY write is the access tick of the rows they returned (``test_the_reads_that_tick_change_nothing_else`` names them)."""
    tree = ast.parse(source)
    module_fns = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == SERVICE_CLASS)
    methods = {n.name: n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    units = {("m", k): v for k, v in methods.items()} | {("f", k): v for k, v in module_fns.items()}

    def owner(qual: str):
        parts = qual.split(".")
        if parts[0] == SERVICE_CLASS:
            return ("m", parts[1]) if len(parts) > 1 else None
        return ("f", parts[0]) if parts[0] in module_fns else None

    writes = {owner(q) for (_r, q), n in scan({"memory_service.py": source}).items() if n} - {None}
    edges = {}
    for key, fn in units.items():
        out = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                    and node.value.id in ("self", "cls", SERVICE_CLASS) and node.attr in methods:
                out.add(("m", node.attr))
            elif isinstance(node, ast.Name) and node.id in module_fns:
                out.add(("f", node.id))
        if not through_tick:
            out.discard(("m", READ_TICK))
        edges[key] = out - {key}
    changing = set(writes)
    grew = True
    while grew:
        grew = False
        for key, out in edges.items():
            if key not in changing and out & changing:
                changing.add(key)
                grew = True
    return {name for kind, name in changing if kind == "m"}


def test_the_mutating_methods_are_derived_from_the_service():
    """``memory_writers`` lists every method the rule (``changing_methods``) finds, no more: the 13 that take who is acting
    (``MUTATING``) and the rest (``WITHOUT_ACTING``: counters on rows, a superseded row put back, compaction, the residue scrub); every
    private method that changes the rows is named by nobody outside the service (else it is a way round the table); the reads
    whose only write is their access tick are exactly ``READS_THAT_TICK``. Controls run (each fails this): ``tick_access``
    removed from ``WITHOUT_ACTING`` (the derivation still finds it); a new public method planted in the real service,
    ``womble_fix``, writing only through ``self._run_sync(self._tick_access_sync, ...)``."""
    import memory_writers

    found = changing_methods((SVC / "memory_service.py").read_text("utf-8"))
    no_tick = changing_methods((SVC / "memory_service.py").read_text("utf-8"), through_tick=False)
    public = {name for name in found if not name.startswith("_")}
    assert set(memory_writers.MUTATING).isdisjoint(memory_writers.WITHOUT_ACTING)
    assert public - set(memory_writers.READS_THAT_TICK) == set(memory_writers.MUTATING) | set(memory_writers.WITHOUT_ACTING)
    assert set(memory_writers.READS_THAT_TICK) == public - no_tick
    private = {name for name in found if name.startswith("_")}
    outside = Counter()
    for rel, path in _modules():
        if rel != "memory_service.py":
            outside.update((rel, n.attr) for n in ast.walk(ast.parse(path.read_text("utf-8")))
                           if isinstance(n, ast.Attribute) and n.attr in private)
    assert dict(outside) == {}


def test_the_derivation_finds_a_new_mutating_method():
    """A method planted in the service that writes through a private helper run in an executor (``self._run_sync(self._x)``),
    one that writes through a module function, one that writes the audit collection, and a read that only ticks: the first
    three are found, the read only with the tick edge, the plain read never. Controls run (each fails this): the edge to a
    module-level function dropped (``planted_module`` missed); ``through_tick`` ignored (``a_read`` still found without the
    tick)."""
    src = '''
def _module_writer(col):
    col.delete(ids=[1])
class MemoryService:
    def _collection(self):
        return get_drawers_collection("x")
    def _audit_collection(self):
        return None
    def _x_sync(self, ids):
        self._collection().update(ids=ids, metadatas=[{}])
    async def planted_executor(self, ids):
        await self._run_sync(self._x_sync, ids)
    def planted_module(self):
        _module_writer(self._collection())
    def planted_audit(self):
        self._audit_collection().add(ids=[1])
    def _schedule_tick(self, ids):
        self._track_background_task(self.planted_executor(ids))
    async def a_read(self, ids):
        rows = self._collection().get(ids=ids)
        self._schedule_tick(ids)
        return rows
    async def plain_read(self, ids):
        return self._collection().get(ids=ids)
'''
    assert changing_methods(src) == {"_x_sync", "planted_executor", "planted_module", "planted_audit", "_schedule_tick", "a_read"}
    assert changing_methods(src, through_tick=False) == {"_x_sync", "planted_executor", "planted_module", "planted_audit",
                                                         "_schedule_tick"}


# ---- every call of a mutating method, and who is acting there -------------------------------------------------------------------
def mutating_calls(source: str, rel: str) -> Counter:
    """``{(module, function, method): calls}`` of the mutating method names in one module (nested functions by dotted name).

    Every REFERENCE counts, not only a call: ``svc.ingest(...)``, but also the bound method handed on
    (``asyncio.to_thread(svc.erase_rows, ...)``, ``partial(svc.review, ...)``, ``f = svc.ingest``) and
    ``getattr(svc, "review")``, so a write run through an executor or an alias is still a site in the table."""
    import memory_writers

    found: Counter = Counter()
    changing = set(memory_writers.MUTATING) | set(memory_writers.WITHOUT_ACTING)

    def walk(node, fn):
        for child in ast.iter_child_nodes(node):
            inner = fn
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name if not fn else f"{fn}.{child.name}"
            if isinstance(child, ast.Attribute) and child.attr in changing:
                found[(rel, fn, child.attr)] += 1
            elif isinstance(child, ast.Call) and getattr(child.func, "id", "") == "getattr" and len(child.args) >= 2 \
                    and isinstance(child.args[1], ast.Constant) and child.args[1].value in changing:
                found[(rel, fn, child.args[1].value)] += 1
            walk(child, inner)

    walk(ast.parse(source), "")
    return found


def service_calls(found: Counter, not_the_service: dict) -> dict:
    """The calls left once each exempt site's EXACT count of other-store calls is taken off (never the whole site). An exempt
    site with fewer calls than its count fails: the table must say what is there."""
    for key, n in not_the_service.items():
        assert found.get(key, 0) >= n, f"{key}: {found.get(key, 0)} calls, the exemption names {n}"
    left = {k: n - not_the_service.get(k, 0) for k, n in found.items()}
    return {k: n for k, n in left.items() if n}


def test_an_exempt_site_does_not_hide_one_more_call():
    """A ``MemoryService.delete_user()`` planted inside ``memory_service.delete_user`` (which also calls the struggle
    detector's own ``delete_user``) is left over and must be in the table. Control run: with ``service_calls`` dropping the
    whole exempt key (the old ``k not in NOT_THE_SERVICE``), the planted call vanishes and this test fails."""
    src = '''
class MemoryService:
    async def delete_user(self, user_id, *, actor):
        await struggle_detector.delete_user(user_id)
        await get_memory_service().delete_user(user_id, actor=actor)
'''
    found = mutating_calls(src, "memory_service.py")
    assert service_calls(found, {("memory_service.py", "delete_user", "delete_user"): 1}) == {
        ("memory_service.py", "delete_user", "delete_user"): 1}
    assert service_calls(found, {("memory_service.py", "delete_user", "delete_user"): 2}) == {}
    with pytest.raises(AssertionError):                     # an exemption naming more calls than are there fails too
        service_calls(found, {("memory_service.py", "delete_user", "delete_user"): 3})


def test_a_handed_on_or_aliased_mutating_method_is_a_site():
    """Round 3: a bound method handed to an executor, aliased, or fetched by ``getattr`` is a site like a call. Control run:
    with ``mutating_calls`` counting only ``Call`` nodes (the old rule) this test fails (all three are missed)."""
    src = '''
async def by_thread(svc, ids):
    await asyncio.to_thread(svc.erase_rows, ids)
def aliased(svc, row):
    keep = svc.ingest
    keep(row)
def fetched(svc):
    getattr(svc, "review")(1)
def a_read(svc):
    return svc.recall(1)
'''
    assert mutating_calls(src, "m.py") == Counter({("m.py", "by_thread", "erase_rows"): 1, ("m.py", "aliased", "ingest"): 1,
                                                   ("m.py", "fetched", "review"): 1})


def test_every_call_of_a_mutating_method_is_in_the_table_with_who_is_acting():
    """``tests/memory_writers.py`` is the whole list: a new call site, or one more call in a listed function, fails until it is
    added WITH who is acting there. The methods are the DERIVED set (``test_the_mutating_methods_are_derived_from_the_service``):
    the calls of those that take ``acting`` are ``SITES``, of the rest ``WITHOUT_ACTING_SITES``. Control runs: a second
    ``svc.ingest`` planted in ``routers/notes._store_note_memory`` fails; round 4, a second ``svc.tick_access`` planted in
    ``memory_digest._rem_reinforce_pass._write`` fails (``tick_access`` was in no list before)."""
    import memory_writers

    found: Counter = Counter()
    for rel, path in _modules():
        found.update(mutating_calls(path.read_text("utf-8"), rel))
    calls = service_calls(found, memory_writers.NOT_THE_SERVICE)
    assert {k: n for k, n in calls.items() if k[2] in memory_writers.MUTATING} == {
        k: n for k, (_who, n) in memory_writers.SITES.items()}
    assert {k: n for k, n in calls.items() if k[2] in memory_writers.WITHOUT_ACTING} == {
        k: n for k, (_who, n) in memory_writers.WITHOUT_ACTING_SITES.items()}
    assert {who for who, _n in memory_writers.WITHOUT_ACTING_SITES.values()} <= {"member", "automatic"}
    assert {who for who, _n in memory_writers.SITES.values()} == {"member", "automatic", "passes_on"}
    assert len(memory_writers.MUTATING) == 13


# ---- every call site says WHO IS ACTING (memory_actor) --------------------------------------------------------------------------
PASS_ON_HELPERS = {"_ingest_or_supersede", "retire_twins", "apply_row_correction"}       # told who is acting by their own callers


#: where a coroutine can wait (and a forget can land meanwhile): an ``await``, an ``async with`` (its lock), an ``async for``
SUSPENDS = (ast.Await, ast.AsyncWith, ast.AsyncFor)


def _first_await(fn) -> int:
    return min((n.lineno for n in ast.walk(fn) if isinstance(n, SUSPENDS)), default=10 ** 9)


def _always_leaves(stmts) -> bool:
    """Does this block always leave the function (its last statement a ``return`` / ``raise``, or an ``if`` whose every branch
    does)?"""
    if not stmts:
        return False
    last = stmts[-1]
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    return isinstance(last, ast.If) and _always_leaves(last.body) and _always_leaves(last.orelse)


def _blocks(fn):
    """Every statement block in ``fn`` (bodies, ``else`` / ``elif`` branches, ``except`` handlers, ``match`` cases)."""
    for n in ast.walk(fn):
        for field in ("body", "orelse"):
            block = getattr(n, field, None)
            if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                yield block
        for h in getattr(n, "handlers", None) or ():
            yield h.body
        for case in getattr(n, "cases", None) or ():
            yield case.body


def _inside(block, node) -> bool:
    return (block[0].lineno, block[0].col_offset) <= (node.lineno, node.col_offset) \
        and (node.end_lineno, node.end_col_offset) <= (block[-1].end_lineno, block[-1].end_col_offset)


def _waits_before(fn, call) -> bool:
    """Can ``fn`` have waited before it reaches ``call``? An ``await`` that ends before the call starts, or an ``async with`` /
    ``async for`` whose header ends before it (the call in the body runs after the lock or the iterator was awaited) - unless
    that wait is in a block the call is not in and that block always leaves the function (``if x: await a(); return ...``
    before the call: the call is never reached after that wait). Any other branching counts as a wait on the way (a wait in a
    loop's earlier turn, in an ``if`` that falls through, ...): over-reporting, never under. A call inside a ``finally`` is
    reached after anything, so nothing is excused for it."""
    at = (call.lineno, call.col_offset)
    finals = [n.finalbody for n in ast.walk(fn) if getattr(n, "finalbody", None)]
    in_finally = any(_inside(b, call) for b in finals)
    leaving = [b for b in _blocks(fn) if _always_leaves(b) and not _inside(b, call)
               and not any(isinstance(m, (ast.Break, ast.Continue)) for s in b for m in ast.walk(s))] if not in_finally else []
    # an exception in the wait can be caught (``try`` / ``except``) or swallowed (a ``with``) and fall through to the call: a
    # wait inside either is never excused - unless every handler of that ``try`` leaves the function, or the ``try`` / ``with``
    # also holds the call (the exception then skips the call too) and no loop around it can come back to the call
    loops = [n for n in ast.walk(fn) if isinstance(n, (ast.For, ast.AsyncFor, ast.While))]

    def holds_the_call_once(n) -> bool:
        return _inside(n.body, call) and not any(_inside(lp.body, n) for lp in loops)

    catching = [n for n in ast.walk(fn)
                if (isinstance(n, (ast.Try, getattr(ast, "TryStar", ast.Try))) and not all(_always_leaves(h.body) for h in n.handlers) and not holds_the_call_once(n))
                or (isinstance(n, (ast.With, ast.AsyncWith)) and not holds_the_call_once(n))]

    def excused(wait) -> bool:
        return any(_inside(b, wait) for b in leaving) and not any(_inside(c.body, wait) for c in catching)

    for n in ast.walk(fn):
        if isinstance(n, ast.Await):
            end = (n.end_lineno, n.end_col_offset)
        elif isinstance(n, ast.AsyncWith):
            end = (n.items[-1].context_expr.end_lineno, n.items[-1].context_expr.end_col_offset)
        elif isinstance(n, ast.AsyncFor):
            end = (n.iter.end_lineno, n.iter.end_col_offset)
        else:
            continue
        if end <= at and not excused(n):
            return True
    return False


def _callers(tree, name: str) -> list:
    """``(function, call)`` for every call of ``name`` (``name(...)`` or ``self.name(...)``) inside a function of the module."""
    out = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for call in ast.walk(fn):
                if isinstance(call, ast.Call) and (getattr(call.func, "id", None) == name or (
                        isinstance(call.func, ast.Attribute) and call.func.attr == name
                        and getattr(call.func.value, "id", "") in ("self", "cls"))):
                    out.append((fn, call))
    return out


def _member_built_first(fn) -> bool:
    """Does this entry point build the acting member before anything is awaited? ``acting = memory_actor.member(...)``, or
    ``memory_actor.Member(id, stamps)`` over stamps ``kernel_door.stamps_now(..., "memory")`` took before the first await."""
    first = _first_await(fn)
    assigns = [n for n in ast.walk(fn) if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)]
    # every snapshot first (``ast.walk`` is breadth-first: one taken inside ``if stamps_at is None:`` is met after the member built from it)
    stamped = {n.targets[0].id for n in assigns if ast.unparse(n.value).startswith("kernel_door.stamps_now(")
               and "'memory'" in ast.unparse(n.value) and n.lineno < first}
    for node in assigns:
        text = ast.unparse(node.value)
        if node.targets[0].id != "acting":
            continue
        if text.startswith("memory_actor.member(") and node.lineno < first:
            return True
        if text.startswith("memory_actor.Member(") and isinstance(node.value, ast.Call) and len(node.value.args) == 2 \
                and isinstance(node.value.args[1], ast.Name) and node.value.args[1].id in stamped:
            return True
    return False


def _waiting_callers(tree, fn, seen=frozenset()) -> list:
    """Why ``fn`` can be reached after a wait: every function of the module that calls it after it could have waited (``X waits
    before calling fn``), up the caller chain (a caller that did not wait is followed to ITS callers). Round 8 (#2708): a function
    that takes an optional ``acting`` and builds one only when none was handed in is not late for a caller that DID hand its own
    in (``acting=acting``): that member is judged where the caller takes it (``_member_late`` of the caller)."""
    out = []
    for c, call in _callers(tree, fn.name):
        if c is fn or c.name in seen:
            continue
        params = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
        if "acting" in params and any(k.arg == "acting" and ast.unparse(k.value) == "acting" for k in call.keywords):
            out += _member_late(tree, c, seen | {fn.name})
        elif "stamps_at" in params and any(k.arg == "stamps_at" and ast.unparse(k.value) == "stamps_at" for k in call.keywords):
            # round 8 (#2708): the member is built from the snapshot the caller HANDS IN (``Member(id, stamps_at)``): in time when
            # the caller took that snapshot before it first waited
            out += _stamps_late(tree, c, seen | {fn.name})
        elif _waits_before(c, call):
            out.append(f"{c.name} waits before calling {fn.name}")
        else:
            out += _waiting_callers(tree, c, seen | {fn.name})
    return out


def _stamps_taken_first(fn) -> bool:
    """Does ``fn`` take the memory snapshot (``stamps_at = kernel_door.stamps_now(..., 'memory', ...)``, possibly only when none was
    handed in) before anything is awaited?"""
    first = _first_await(fn)
    return any(isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "stamps_at"
               and ast.unparse(n.value).startswith("kernel_door.stamps_now(") and "'memory'" in ast.unparse(n.value) and n.lineno < first
               for n in ast.walk(fn))


def _stamps_late(tree, fn, seen=frozenset()) -> list:
    """Why the ``stamps_at`` ``fn`` hands on may be late: it does not take it before its first wait; ``[]`` when in time. The function
    that takes it first IS the entry point of the request (a tool handler, whose request is the call it was handed): what calls
    it from another function is judged by ``late_snapshot_faults`` (the call graph over every module), not here."""
    if not _stamps_taken_first(fn):
        return [f"{fn.name} does not take the snapshot before it first waits"]
    return []


def _member_late(tree, fn, seen=frozenset()) -> list:
    """Why the member ``fn`` passes on may be taken after something on the way to it WAITED, along the caller chain in the
    module; ``[]`` when it is in time. In time: ``fn`` builds it first (``_member_built_first``) and nothing that calls it in
    the module waited before the call; or ``fn`` is a PRIVATE helper handed it (a keyword-only ``acting``, so a call that does
    not hand it fails) and every call of ``fn`` in the module passes ``acting=acting`` from a function for which the same holds.
    Callers in OTHER modules are not followed: a private helper has none, and a public entry point builds it itself (that its
    own caller in another module did not wait first is not checked here)."""
    if fn.name in seen:
        return [f"{fn.name} calls itself"]
    if _member_built_first(fn):
        return _waiting_callers(tree, fn)
    callers = [c for c in _callers(tree, fn.name) if c[0] is not fn]
    if not (callers and fn.name.startswith("_") and "acting" in {a.arg for a in fn.args.kwonlyargs}):
        return [f"{fn.name} does not build the member before it first waits"]
    out = []
    for c, call in callers:
        if any(k.arg == "acting" and ast.unparse(k.value) == "acting" for k in call.keywords):
            out += _member_late(tree, c, seen | {fn.name})
        else:
            out.append(f"{c.name} does not hand acting= to {fn.name}")
    return out


def acting_faults(source: str, rel: str) -> list:
    """Every mutating call (and every call of a pass-on helper) that does not say who is acting the way its row of
    ``tests/memory_writers.py`` says it must. A member site's member must be taken before anything waited, along the caller
    chain in the module (``_member_late``): a lock awaited by the caller before the helper builds it is a fault."""
    import memory_writers

    faults: list = []
    tree = ast.parse(source)

    def walk(node, fn, outer):
        for child in ast.iter_child_nodes(node):
            inner, top = fn, outer
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name if not fn else f"{fn}.{child.name}"
                top = outer or child
            if isinstance(child, ast.Call):
                name = child.func.attr if isinstance(child.func, ast.Attribute) else getattr(child.func, "id", "")
                site = (rel, fn, name)
                given = next((ast.unparse(k.value) for k in child.keywords if k.arg == "acting"), None)
                if name in PASS_ON_HELPERS and given is None:
                    faults.append((rel, fn, name, "a pass-on helper called without acting="))
                if site in memory_writers.SITES:
                    who = memory_writers.SITES[site][0]
                    params = {a.arg for f in ast.walk(outer) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                              for a in f.args.args + f.args.kwonlyargs} if outer is not None else set()
                    if given is None:
                        faults.append((*site, "no acting="))
                    elif who == "automatic" and given != "memory_actor.AUTOMATIC":
                        faults.append((*site, "an automatic writer must pass memory_actor.AUTOMATIC"))
                    elif who == "passes_on" and not (given == "acting" and "acting" in params):
                        faults.append((*site, "must hand on its own acting parameter"))
                    elif who == "member" and given != "acting":
                        faults.append((*site, "a member site must pass the member built before the first await"))
                    elif who == "member":
                        late = sorted(set(_member_late(tree, outer))) if outer is not None else ["no function"]
                        if late:
                            faults.append((*site, "the member is taken after a wait: " + "; ".join(late)))
            walk(child, inner, top)

    walk(tree, "", None)
    return faults


#: round 4: member sites whose member is taken after a CALLER in the module waited (the caller-chain rule, ``_member_late``).
#: EXACT fault, reason included: a new late site, or a new waiting caller, is a different fault and fails; a listed one that is
#: fixed fails too until it is taken off.
#: Round 8 (#2708): EMPTY. Each former entry now takes its member / snapshot at its entry point and hands it down:
#: ``correction_apply.maybe_apply`` (-> ``apply_date_correction`` / ``apply_pet_correction``), ``hold_the_fact.plan`` (-> ``_apply_update``),
#: ``mcp_server.handle_tool`` (-> ``_execute_tool``), ``memory_curation.by_voice`` (-> ``add`` -> ``_add_locked``) and
#: ``zoe_agent._dispatch_tool`` (-> ``_mempalace_add``). A new late member site fails here again.
LATE_MEMBER_KNOWN: list = []


def test_every_call_site_says_who_is_acting_and_a_member_is_built_before_anything_is_awaited():
    """Control runs: ``acting=acting`` dropped from ``memory_disputes.resolve``'s review; a digest ingest passing a member;
    ``memory_space.forget_row`` building ``memory_actor.Member(user_id)`` itself (no stamps of the moment); ``retire_twins``
    called without ``acting=``: each fails this. Round 4 (#2706): the curator's member built back inside the ``async with``
    of the member lock in ``memory_curation.add`` fails this (a new late fault)."""
    faults = []
    for rel, path in _modules():
        faults += acting_faults(path.read_text("utf-8"), rel)
    assert Counter(faults) == Counter(LATE_MEMBER_KNOWN)


def test_the_scan_sees_each_way_a_site_can_fail_to_say_who_is_acting(monkeypatch):
    import memory_writers

    monkeypatch.setattr(memory_writers, "SITES", {("m.py", "ask", "ingest"): ("member", 1), ("m.py", "late", "ingest"): ("member", 1),
                                                  ("m.py", "night", "ingest"): ("automatic", 1), ("m.py", "helper", "review"): ("passes_on", 1),
                                                  ("m.py", "silent", "ingest"): ("member", 1), ("m.py", "tool", "ingest"): ("member", 1)})
    src = '''
async def ask(svc, user_id):
    acting = memory_actor.member(user_id)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def late(svc, user_id):
    await other()
    acting = memory_actor.member(user_id)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def night(svc, user_id):
    await svc.ingest("x", user_id=user_id, source="s", acting=memory_actor.member(user_id))
async def helper(svc, row, *, acting):
    await svc.review(row, decision="edit", actor="a", acting=acting)
async def silent(svc, user_id):
    await svc.ingest("x", user_id=user_id, source="s")
async def tool(svc, db):
    stamps_at = kernel_door.stamps_now("lists", "memory")
    user_id = await who(db)
    acting = memory_actor.Member(user_id, stamps_at)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def caller(svc, tw):
    await retire_twins("u", tw, svc)
'''
    assert sorted(f[1:3] for f in acting_faults(src, "m.py")) == [("caller", "retire_twins"), ("late", "ingest"), ("night", "ingest"),
                                                                 ("silent", "ingest")]


def test_a_mutating_method_refuses_a_call_that_does_not_say_who_is_acting():
    """No default in production: the real method (``unwrapped``: tests get AUTOMATIC from ``conftest``) raises ``TypeError``
    with no ``acting``, and with anything that is neither a member nor AUTOMATIC. Control runs: a default on a mutating method fails; ``memory_actor.check``
    accepting anything fails."""
    import asyncio
    import inspect

    import memory_actor
    import memory_service
    import memory_writers

    svc = memory_service.MemoryService(data_dir="/nonexistent/zoe-memory-acting")
    for name in memory_writers.MUTATING:
        real = getattr(memory_service.MemoryService, name).unwrapped
        param = inspect.signature(real).parameters["acting"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is inspect.Parameter.empty, name
    with pytest.raises(TypeError):
        asyncio.run(memory_service.MemoryService.review.unwrapped(svc, "row0001", decision="edit", actor="a"))
    with pytest.raises(TypeError):
        asyncio.run(memory_service.MemoryService.review.unwrapped(svc, "row0001", decision="edit", actor="a", acting="member-ann"))
    assert memory_actor.check(memory_actor.AUTOMATIC) is memory_actor.AUTOMATIC
    assert memory_actor.check(memory_actor.Member("member-ann")).user_id == "member-ann"


# ---- the tracked Python OUTSIDE the service that calls it (maintenance / performance scripts, labs) --------------------------------
REPO = SVC.parents[1]
#: how a caller outside the service names the automatic actor (a script imports from the zoe-data path at run time)
AUTOMATIC_SPELLINGS = {"memory_actor.AUTOMATIC", "__import__('memory_actor').AUTOMATIC"}
#: the same method names on something that is NOT the memory service, by exact site WITH A COUNT: (file, function, method) -> calls
SCRIPTS_NOT_THE_SERVICE = {
    ("scripts/perf/zmb/arms/zma.py", "ingest", "ingest"): 2,          # the Z0 arm's own ingest (self.z0.ingest)
    ("scripts/perf/zmb/bakeoff_measure.py", "start", "ingest"): 1,    # a benchmark arm's ingest (self.arm.ingest)
    ("scripts/perf/zmb/bakeoff_measure.py", "finish", "ingest"): 1,
    ("scripts/perf/zmb/bakeoff_measure.py", "phase_latency", "ingest"): 1,
}
#: the files outside the service whose calls are checked (the scan must not go quiet: a file that stops being found fails)
SERVICE_CALLERS_OUTSIDE = {
    "labs/memory-claims-lab/run_baseline.py", "scripts/maintenance/forget_command_rows_audit.py",
    "scripts/maintenance/guest_memory_report.py", "scripts/maintenance/identity_memory_audit.py",
    "scripts/maintenance/memory_prompt_packet_measure.py", "scripts/maintenance/mempalace_baseline.py",
    "scripts/maintenance/restore_memories_from_export.py", "scripts/perf/recall_gate_replay.py", "scripts/perf/zmb/arms/z0.py",
}


def _tracked_python_outside_the_service():
    """``(repo-relative path, source)`` of every tracked Python file outside ``services/zoe-data`` that names the memory service
    (tests aside: their calls default to automatic in the test configuration). ``git ls-files`` when there is a checkout, else
    every ``.py`` under ``scripts/``, ``labs/`` and ``tools/``."""
    import re
    import subprocess

    try:
        out = subprocess.run(["git", "ls-files", "-z", "--", "*.py"], cwd=REPO, capture_output=True, check=True, timeout=30)
        files = [f for f in out.stdout.decode("utf-8").split("\0") if f]
    except Exception:  # noqa: BLE001 - no git (a sold box): the same directories, read from disk
        files = [p.relative_to(REPO).as_posix() for top in ("scripts", "labs", "tools") for p in sorted((REPO / top).rglob("*.py"))]
    for rel in sorted(files):
        parts = rel.split("/")
        if rel.startswith("services/zoe-data/") or "tests" in parts or parts[-1].startswith("test_") or parts[-1] == "conftest.py" \
                or ".venv" in parts or "node_modules" in parts:
            continue
        path = REPO / rel
        if not path.is_file():
            continue
        text = path.read_text("utf-8", errors="replace")
        if re.search(r"\bmemory_service\b|get_memory_service|MemoryService", text):
            yield rel, text


def script_acting_faults(source: str, rel: str) -> Counter:
    """``{(file, function, method): calls}`` of the mutating calls in a caller outside the service that do not say they are
    AUTOMATIC (no ``acting=``, or anything else passed: nothing a script does is a member asking)."""
    import memory_writers

    faults: Counter = Counter()

    def walk(node, fn):
        for child in ast.iter_child_nodes(node):
            inner = fn
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name if not fn else f"{fn}.{child.name}"
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr in memory_writers.MUTATING:
                given = next((ast.unparse(k.value) for k in child.keywords if k.arg == "acting"), None)
                if given not in AUTOMATIC_SPELLINGS:
                    faults[(rel, fn, child.func.attr)] += 1
            walk(child, inner)

    walk(ast.parse(source), "")
    return faults


def test_every_call_outside_the_service_says_it_is_automatic():
    """The maintenance and performance scripts and the labs that call the memory service pass ``memory_actor.AUTOMATIC`` on
    every mutating call (the service refuses a call that does not say; a script passing a member would be a script acting as
    a person). Other-store calls of the same names are exempt by exact site and count. Control runs: ``acting=`` dropped from
    ``scripts/maintenance/guest_memory_report.py``'s ``erase_rows`` fails this; the same call passing
    ``memory_actor.member(owner)`` fails it; ``acting=`` dropped from the lab's ``ingest`` (``labs/memory-claims-lab``) fails it;
    ``SERVICE_CALLERS_OUTSIDE`` losing a file (the scan gone quiet) fails it."""
    faults: Counter = Counter()
    callers = set()
    for rel, text in _tracked_python_outside_the_service():
        import memory_writers

        if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in memory_writers.MUTATING
               for n in ast.walk(ast.parse(text))):
            callers.add(rel)
        faults.update(script_acting_faults(text, rel))
    for key, n in SCRIPTS_NOT_THE_SERVICE.items():
        assert faults.get(key, 0) >= n, f"{key}: {faults.get(key, 0)} calls, the exemption names {n}"
        faults[key] -= n
    assert {k: n for k, n in faults.items() if n} == {}
    assert callers - {k[0] for k in SCRIPTS_NOT_THE_SERVICE} == SERVICE_CALLERS_OUTSIDE


def test_a_member_taken_after_a_wait_in_the_caller_chain_is_a_fault(monkeypatch):
    """Round 4 (#2706): the member must be taken before anything on the way to the write WAITED, along the caller chain, not
    only in the function that makes the call. Planted: the old curation shape (the entry point awaits the member lock, then the
    locked helper builds the member: each function alone looks right); a helper handed the member by a caller that awaited a
    read before building it; a member built inside the ``async with`` of its own function; a caller in the chain that awaits
    before calling an entry point that builds it. The fixed curation shape (built, then the lock, then handed on) and a helper
    called before anything waited are clean. A wait in a branch that always returns is not on the way (``_b1`` clean), unless
    an exception in it can be caught and fall through (``_b2``) or a ``continue`` can come back round (``_b3``). Controls run
    (each fails this test): ``SUSPENDS`` back to ``ast.Await`` only (``in_the_lock`` and the old curation shape pass);
    ``_member_late`` replaced by ``_member_built_first`` of the calling function alone (``_old_locked`` passes, ``_new_locked``
    fails); no wait excused (``_b1`` faults); no ``try`` counted as catching (``_b2`` passes); ``break`` / ``continue`` not
    checked (``_b3`` passes)."""
    import memory_writers

    sites = {("m.py", f, "ingest"): ("member", 1) for f in ("_old_locked", "_new_locked", "_late_locked", "in_the_lock",
                                                            "deep", "_early", "_b1", "_b2", "_b3")}
    monkeypatch.setattr(memory_writers, "SITES", sites)
    src = '''
async def old(svc, user_id):
    async with lock(user_id):
        return await _old_locked(svc, user_id)
async def _old_locked(svc, user_id):
    acting = memory_actor.member(user_id)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def new(svc, user_id):
    acting = memory_actor.member(user_id)
    async with lock(user_id):
        return await _new_locked(svc, user_id, acting=acting)
async def _new_locked(svc, user_id, *, acting):
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def late(svc, user_id):
    await read(user_id)
    acting = memory_actor.member(user_id)
    return await _late_locked(svc, user_id, acting=acting)
async def _late_locked(svc, user_id, *, acting):
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def in_the_lock(svc, user_id):
    async with lock(user_id):
        acting = memory_actor.member(user_id)
        await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def outer(svc, user_id):
    await read(user_id)
    return await deep(svc, user_id)
async def deep(svc, user_id):
    acting = memory_actor.member(user_id)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def first(svc, user_id):
    out = await _early(svc, user_id)
    await read(user_id)
    return out
async def _early(svc, user_id):
    acting = memory_actor.member(user_id)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def branch_returns(svc, user_id, x):
    if x:
        await read(user_id)
        return None
    return await _b1(svc, user_id)
async def caught(svc, user_id, x):
    try:
        if x:
            await read(user_id)
            return None
    except Exception:
        pass
    return await _b2(svc, user_id)
async def looped(svc, user_id, xs):
    for x in xs:
        if x:
            await read(user_id)
            if x > 1:
                continue
            return None
        await _b3(svc, user_id)
async def _b1(svc, user_id):
    acting = memory_actor.member(user_id)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def _b2(svc, user_id):
    acting = memory_actor.member(user_id)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
async def _b3(svc, user_id):
    acting = memory_actor.member(user_id)
    await svc.ingest("x", user_id=user_id, source="s", acting=acting)
'''
    assert sorted(f[1] for f in acting_faults(src, "m.py")) == ["_b2", "_b3", "_late_locked", "_old_locked", "deep", "in_the_lock"]


def test_the_outside_scan_sees_a_missing_or_wrong_actor():
    src = '''
async def ok(svc):
    await svc.erase_rows("u", ["a"], actor="x", acting=__import__("memory_actor").AUTOMATIC)
    await svc.ingest("t", user_id="u", acting=memory_actor.AUTOMATIC)
async def missing(svc):
    await svc.erase_rows("u", ["a"], actor="x")
async def member(svc):
    await svc.review("r", decision="archive", actor="x", acting=memory_actor.member("u"))
'''
    assert script_acting_faults(src, "s.py") == Counter({("s.py", "missing", "erase_rows"): 1, ("s.py", "member", "review"): 1})


# ---- one snapshot per request, across modules ------------------------------------------------------------------------------------
# The erase stamp (``memory_actor.member`` / ``stamps_now``) must be taken ONCE, first, by the entry point of a request, and handed
# down: a helper that takes its own after the entry point awaited carries a post-forget stamp, so the kernel records a change for a
# member it had just forgotten (round 8, #2708: ``correction_apply.apply_row_correction`` under ``memory_space.correct_row`` and
# ``provenance_answers.fix``). ``test_every_call_site_says_who_is_acting_...`` follows the caller chain only inside one module.
HOLDER_PARAMS = ("acting", "stamps_at")                #: a parameter by which a function is TOLD the request's snapshot

#: ``(caller, callee)`` pairs where a function that holds the request's snapshot reaches one that takes its own, each with why
#: that is a NEW request. Empty is the goal; an entry needs a real reason, and one that stops being true must be taken off.
NESTED_STAMP_ALLOWED: dict = {
    (("intent_router.py", "execute_intent"), ("provenance_answers.py", "fix")):
        "execute_intent calls provenance_answers.handle only with allow_writes=False (the portrait reveal): handle then never reaches fix",
    (("intent_router.py", "execute_intent"), ("provenance_answers.py", "forget_it")):
        "execute_intent calls provenance_answers.handle only with allow_writes=False (the portrait reveal): handle then never reaches forget_it",
    (("intent_router.py", "execute_intent"), ("mcp_server.py", "handle_tool")):
        "the in-process tool intents (journal prompts / streak, transaction create / summary) reach no door and no member memory write: "
        "the snapshot handle_tool takes for them (and hands to _execute_tool) is never asked with",
}


def _is_primitive(key) -> bool:
    """The functions that ARE the snapshot (``memory_actor.member``, every area's ``stamps_now`` wrapper): not a place one is taken."""
    return key[1].rsplit(".", 1)[-1] == "stamps_now" or key == ("memory_actor.py", "member") \
        or key in (("kernel_door.py", "note_actor"), ("kernel_door.py", "rebind_actor"))      # the music / home doors' own recorder of who acts


def _is_snapshot_call(n) -> bool:
    """``memory_actor.member(...)`` or any ``stamps_now(...)`` / ``x.stamps_now(...)``, except a ``stamps_now`` asked of something built
    from the handed-in member (``_memory_door.contacts_stamper(acting, ...).stamps_now()`` gives back ``acting.stamps``: no new snapshot)."""
    if not isinstance(n, ast.Call):
        return False
    f = n.func
    if isinstance(f, ast.Attribute) and f.attr == "stamps_now" and "acting" in ast.unparse(f.value):
        return False
    return (isinstance(f, ast.Attribute) and f.attr == "member" and isinstance(f.value, ast.Name) and f.value.id == "memory_actor") \
        or getattr(f, "attr", getattr(f, "id", None)) == "stamps_now"


def _takes_a_snapshot(fn) -> bool:
    return any(_is_snapshot_call(n) for n in ast.walk(fn))


def _takes_only_when_none_was_handed(fn, params) -> bool:
    """Is every snapshot ``fn`` takes inside an ``if`` that tests one of its handed-in ``params`` against ``None`` / ``...`` (so it
    takes one ONLY when the caller gave none)? A function that takes one unconditionally, whatever it was handed, is not."""
    parents = {id(c): p for p in ast.walk(fn) for c in ast.iter_child_nodes(p)}
    for n in ast.walk(fn):
        if not _is_snapshot_call(n):
            continue
        p, guarded = parents.get(id(n)), False
        while p is not None and p is not fn:
            if isinstance(p, ast.If):
                test = ast.unparse(p.test)
                guarded = guarded or (any(name in test for name in params) and ("None" in test or "..." in test))
            p = parents.get(id(p))
        if not guarded:
            return False
    return True


def _param_names(fn) -> set:
    a = fn.args
    return {p.arg for p in a.posonlyargs + a.args + a.kwonlyargs}


def _refs_of(code, caller, callee) -> tuple:
    """``(calls, uncalled)``: the calls in ``caller``'s body that resolve to ``callee``, and the nodes that name it without calling
    it (handed on as a callback)."""
    m = code._module(caller)
    cls = caller[1].split(".")[0] if "." in caller[1] else None
    calls, called = [], set()
    for n in ast.walk(code.fn(caller)):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("self", "cls") and cls:
                key = (m.rel, f"{cls}.{f.attr}")
            else:
                key = code.resolve(m, f)
            if key == callee:
                calls.append(n)
            called.add(id(f))
    uncalled = [n for n in ast.walk(code.fn(caller)) if isinstance(n, (ast.Name, ast.Attribute)) and id(n) not in called
                and code.resolve(m, n) == callee]
    return calls, uncalled


def _calls_of(code, caller, callee) -> list:
    """The calls in ``caller``'s body that resolve to ``callee`` (``None`` entries: it is named but not called, e.g. handed on)."""
    calls, uncalled = _refs_of(code, caller, callee)
    return calls + [None] * len(uncalled)


def nested_stamp_faults(code) -> dict:
    """``{(caller, callee): why}``: a function that already holds the request's snapshot (it takes one, or has an ``acting`` /
    ``stamps_at`` parameter) reaches, directly or through helpers that hold none, a function that takes ITS OWN. Fine only when the
    callee has such a parameter and the caller hands it in every call (the callee then takes one only when none was given)."""
    fns = {k: code.fn(k) for k in code.edges}
    # a ``Depends(...)`` in a decorator or a parameter default runs BEFORE the function: only the BODY is on the way to a callee
    edges = {k: code._named(code._module(k), k[1], ast.Module(body=fn.body, type_ignores=[])) for k, fn in fns.items()}
    takes = {k for k, fn in fns.items() if not _is_primitive(k) and _takes_a_snapshot(fn)}
    holders = {k for k, fn in fns.items() if not _is_primitive(k) and (k in takes or _param_names(fn) & set(HOLDER_PARAMS))}
    faults: dict = {}
    for caller in sorted(holders):
        seen, todo = {caller}, [(caller, ())]
        while todo:
            at, via = todo.pop()
            for nxt in sorted(edges.get(at, ())):
                if nxt in seen or _is_primitive(nxt):
                    continue
                seen.add(nxt)
                if nxt in takes:
                    params = _param_names(fns[nxt]) & set(HOLDER_PARAMS)
                    handed = not via and params and _takes_only_when_none_was_handed(fns[nxt], params) and all(
                        c is not None and {k.arg for k in c.keywords} & params for c in _calls_of(code, caller, nxt))
                    if not handed:
                        faults[(caller, nxt)] = "directly" if not via else "through " + " -> ".join(f"{m}:{f}" for m, f in via)
                elif nxt not in holders:
                    todo.append((nxt, (*via, nxt)))
    return faults


def late_snapshot_faults(code) -> dict:
    """``{(where, taker): why}``: a snapshot taken AFTER the request could have waited (round 8, #2708: a forget confirmed during
    that wait is then stamped before the ask, so the kernel records a change for a member it had just forgotten). Two shapes, both
    read with ``_waits_before`` (an ``await`` / ``async with`` / ``async for`` before it, an awaited barrier, lock or lookup alike):

    * ``(taker, taker)``: a function that takes a snapshot has waited before taking it, on some path;
    * ``(caller, taker)``: a function that takes a snapshot is reached from a caller (directly, or through relays that hold none)
      that waited before the call and handed none down (``acting=`` / ``stamps_at=`` for a parameter of the callee). A caller that
      HANDS one down is judged where it takes its own.
    A caller that takes its own, or holds one by parameter, ends the chain: the nested-snapshot rule covers what it calls."""
    fns = {k: code.fn(k) for k in code.edges}
    takes = {k for k, fn in fns.items() if not _is_primitive(k) and _takes_a_snapshot(fn)}
    back: dict = {}
    for src, dsts in code.edges.items():
        for d in dsts:
            back.setdefault(d, set()).add(src)
    faults: dict = {}
    for taker in sorted(takes):
        if any(_is_snapshot_call(n) and _waits_before(fns[taker], n) for n in ast.walk(fns[taker])):
            faults[(taker, taker)] = "waits before it takes its snapshot"
        seen, todo = {taker}, [(taker, ())]
        while todo:
            at, via = todo.pop()
            handed_names = _param_names(fns[at]) & set(HOLDER_PARAMS)
            for caller in sorted(back.get(at, ())):
                if caller in seen or _is_primitive(caller):
                    continue
                seen.add(caller)
                calls, uncalled = _refs_of(code, caller, at)
                waited = False
                for node in (*calls, *uncalled):
                    if isinstance(node, ast.Call) and {k.arg for k in node.keywords} & handed_names:
                        continue
                    if _waits_before(fns[caller], node):
                        faults[(caller, taker)] = "waits before calling it" if at == taker else \
                            f"waits before calling {at[1]}, which reaches it"
                        waited = True
                if not waited and caller not in takes and not _param_names(fns[caller]) & set(HOLDER_PARAMS):
                    todo.append((caller, (*via, caller)))
    return faults


def test_a_function_that_takes_its_own_snapshot_is_never_reached_from_one_that_already_holds_the_requests():
    """Round 8 (#2708): the snapshot is taken once, at the entry point of a request, and handed down; a helper reached from a
    function that holds one (``memory_actor.member(...)``, ``stamps_now()``, or an ``acting`` / ``stamps_at`` parameter) never builds
    its own, whichever module it is in and however many helpers lie between. The call graph is the repo's ``tests/actor_reach.py``
    (import resolution over every module of the service). Controls run: the old in-function ``memory_actor.member(user_id)`` back in
    ``correction_apply.apply_row_correction`` (its callers ``memory_space.correct_row`` and ``provenance_answers.fix`` hold one)
    fails this, and so does the behaviour test ``test_a_forget_confirmed_during_the_lookups_...`` in ``test_memory_kernel_door.py``."""
    import actor_reach

    found = nested_stamp_faults(actor_reach.Code(SVC))
    allowed = NESTED_STAMP_ALLOWED
    assert all(isinstance(why, str) and len(why) > 20 for why in allowed.values())
    assert {k: v for k, v in found.items() if k not in allowed} == {}
    assert set(allowed) <= set(found), {"allowed but no longer a pair": sorted(set(allowed) - set(found))}


def test_the_cross_module_scan_sees_a_nested_snapshot(tmp_path):
    """The planted shapes: a callee in another module taking its own (directly, and through a helper that holds none), a callee that
    takes one only when none was handed in (clean when the caller hands it in, a fault when it does not), and a caller with no
    snapshot of its own (clean)."""
    import actor_reach

    (tmp_path / "entry.py").write_text(
        "import memory_actor\nimport helper_mod\nfrom helper_mod import builds_own, optional\n"
        "async def route(uid):\n    acting = memory_actor.member(uid)\n    await builds_own(uid)\n"
        "async def through(uid, *, acting):\n    await relay(uid)\n"
        "async def relay(uid):\n    await helper_mod.builds_own(uid)\n"
        "async def hands(uid):\n    acting = memory_actor.member(uid)\n    await optional(uid, acting=acting)\n"
        "async def forgets(uid):\n    acting = memory_actor.member(uid)\n    await optional(uid)\n"
        "async def alone(uid):\n    await builds_own(uid)\n"
        "async def passes(uid, *, acting):\n    await helper_mod.overrides(uid, acting=acting)\n", "utf-8")
    (tmp_path / "helper_mod.py").write_text(
        "import memory_actor\nasync def builds_own(uid):\n    return memory_actor.member(uid)\n"
        "async def optional(uid, *, acting=None):\n    if acting is None:\n        acting = memory_actor.member(uid)\n"
        "async def overrides(uid, *, acting):\n    acting = memory_actor.member(uid)\n", "utf-8")
    found = nested_stamp_faults(actor_reach.Code(tmp_path))
    assert {(c[1], t[1]) for c, t in found} == {("route", "builds_own"), ("through", "builds_own"), ("forgets", "optional"),
                                                ("passes", "overrides")}
    assert found[(("entry.py", "through"), ("helper_mod.py", "builds_own"))].startswith("through ")


# ---- the request scope (``kernel_door.request_scope``): the class above ended at the root --------------------------------------------
# Every snapshot a request takes is the request scope's, taken as the request BEGAN (``middleware/request_scope.py`` for HTTP, a
# ``with kernel_door.request_scope()`` / ``fresh_scope()`` per unit of work elsewhere, or a ``@kernel_door.scoped`` / ``fresh``
# decorator), so a snapshot "taken late" inside a scope is the early one. The rule is therefore: every function that takes a
# snapshot is reached ONLY from something that opens a scope. Walking back from each taker over the call graph, a path ends well at
# an HTTP route (or a ``Depends`` of one: the middleware wraps both), at a function decorated ``kernel_door.scoped`` / ``fresh``, or at
# a call made inside a scope's ``with`` block. A path that ends at a function nothing calls is an entry that opens no scope (a fault),
# and so is a websocket handler (never scoped per connection). A SPAWN (``create_task`` / ``ensure_future`` /
# ``run_coroutine_threadsafe`` / ``add_task`` / ``add_job`` / ``run_in_executor``) copies the context or none: the spawned function
# opens its own scope (``fresh``), or it is listed in ``SPAWN_INHERITS`` (it finishes the request's own work, so the request's
# snapshot is right) and the walk goes on through its spawner; a function decorated ``kernel_door.detached`` (a long-lived loop)
# opens none, so a path reaching it is a fault. ``asyncio.to_thread`` copies the context: a plain call.
SCOPE_OPENERS = {"request_scope", "fresh_scope"}
SCOPE_DECORATORS = {"kernel_door.scoped", "kernel_door.fresh"}
SPAWNERS = {"create_task", "ensure_future", "run_coroutine_threadsafe", "add_task", "add_job", "run_in_executor"}

#: spawned functions that INHERIT the request's snapshot, each with why (they finish that request's own work, shortly)
SPAWN_INHERITS: dict = {
    ("routers/chat.py", "_persist_memory_candidates"): "the chat turn's own post-reply memory step, for that same turn",
    ("brain_dispatch.py", "brain_oneshot"): "the chat turn's own brain call run beside the reply, for that same turn",
    ("zoe_agent.py", "_background_memory_save"): "the agent turn's own post-reply memory save, for that same turn",
    ("routers/voice_tts.py", "voice_command"): "the voice turn run as a task by the same request's speculation path",
    ("pi_intent_lab.py", "_execute_safe_fulfillment_intent"): "the lab turn's own fulfilment, awaited within that same turn",
}


def _decorated_with(fn, names) -> bool:
    return any(ast.unparse(d) in names for d in fn.decorator_list)


def _http_entries(code) -> set:
    """Every HTTP route (not a websocket) and every ``Depends`` it runs: the middleware's scope wraps them all."""
    out = set()
    for key, deps in code.routes().items():
        fn = code.fn(key)
        if any(isinstance(d, ast.Call) and getattr(d.func, "attr", "") in ("websocket", "api_websocket_route") for d in fn.decorator_list):
            continue
        out.add(key)
        for d in deps:
            out |= {d, *code.dependencies(d)}
    return out


def _in_a_scope(fn, node, parents) -> bool:
    p = parents.get(id(node))
    while p is not None:
        if isinstance(p, (ast.With, ast.AsyncWith)) and any(
                isinstance(i.context_expr, ast.Call) and getattr(i.context_expr.func, "attr", getattr(i.context_expr.func, "id", ""))
                in SCOPE_OPENERS for i in p.items):
            return True
        p = parents.get(id(p))
    return False


def _spawned_here(node, parents) -> bool:
    p = parents.get(id(node))
    while p is not None:
        if isinstance(p, ast.Call) and getattr(p.func, "attr", None) in SPAWNERS:
            return True
        if isinstance(p, ast.stmt):
            return False
        p = parents.get(id(p))
    return False


def unscoped_paths(code, start=None, reached=None) -> dict:
    """``{(where, taker): why}``: every way a snapshot taker (or, with ``start``, that one function) can run with NO request scope
    open. Empty = every snapshot is the request scope's. ``reached`` (a set) collects every function the walk went through: the
    ones that call on towards the taker OUTSIDE any scope."""
    ctx = getattr(code, "_scope_ctx", None)
    if ctx is None:
        fns = {k: code.fn(k) for k in code.edges}
        back: dict = {}
        for src, dsts in code.edges.items():
            for d in dsts:
                back.setdefault(d, set()).add(src)
        ctx = code._scope_ctx = (fns, {k for k, fn in fns.items() if not _is_primitive(k) and _takes_a_snapshot(fn)},
                                 _http_entries(code), back, set(code.routes()), {})
    fns, takes, http, back, routes, parent_maps = ctx

    def _parents(key):
        if key not in parent_maps:
            parent_maps[key] = {id(c): p for p in ast.walk(fns[key]) for c in ast.iter_child_nodes(p)}
        return parent_maps[key]

    faults: dict = {}
    for taker in ([start] if start is not None else sorted(takes)):
        seen, todo = {taker}, [taker]
        while todo:
            at = todo.pop()
            fn = fns[at]
            if at in http or _decorated_with(fn, SCOPE_DECORATORS):
                continue
            if at == taker and at in takes and all(_in_a_scope(fn, n, _parents(at)) for n in ast.walk(fn) if _is_snapshot_call(n)):
                continue                    # it opens a scope around the snapshot it takes itself (``home_level.set_level``)
            if _decorated_with(fn, {"kernel_door.detached"}):
                faults[(at, taker)] = "a long-lived loop (detached) reaches it with no scope of its own"
                continue
            callers = sorted(c for c in back.get(at, ()) if not _is_primitive(c))
            if not callers:
                faults[(at, taker)] = ("a websocket handler: scope each inbound message, never the connection"
                                       if at in routes else "an entry that opens no request scope")
                continue
            for c in callers:
                cfn = fns[c]
                parents = _parents(c)
                calls, uncalled = _refs_of(code, c, at)
                nodes = [*calls, *uncalled] or [None]
                follow = False
                for node in nodes:
                    if node is not None and _in_a_scope(cfn, node, parents):
                        continue
                    if node is not None and _spawned_here(node, parents) and at not in SPAWN_INHERITS:
                        faults[(c, at)] = "spawns it with no scope of its own (kernel_door.fresh) and it is not in SPAWN_INHERITS"
                        continue
                    follow = True
                if follow and c not in seen:
                    seen.add(c)
                    todo.append(c)
        if reached is not None:
            reached |= seen
    return faults


#: ``(waiting caller, taker)`` -> why: a snapshot taken after the request waited (``late_snapshot_faults``) whose waiting caller can
#: run OUTSIDE a request scope (``unscoped_paths``). Inside a scope a "late" snapshot is the request's own, so a pair is excused
#: once its caller is always scoped. Round 8 (#2708) listed 47 here; the request scope ended them all. EXACT: a new one fails.
AWAITED_BEFORE_HANDING_OWED: dict = {}


def test_a_snapshot_is_never_taken_after_the_request_waited():
    """Round 8 (#2708): the snapshot of a request is the one taken as it BEGAN. Two shapes (``late_snapshot_faults``): a function that
    takes a snapshot has awaited before taking it, or is reached from a caller that awaited before the call and handed none down.
    Round 9: such a pair is a fault only when that caller can run outside a request scope (``unscoped_paths`` from it); inside one,
    every snapshot is the scope's. Controls run: the snapshot moved back below the barrier in ``resolve_skybridge_request`` -> the
    taker's own wait is found (and the people test in ``test_people_kernel_door.py`` fails); see ``test_request_scope.py`` for the
    scope's own controls."""
    import actor_reach

    code = actor_reach.Code(SVC)

    def unscoped(caller, taker) -> bool:          # the caller calls on towards the taker outside a scope, and can itself run unscoped
        reached: set = set()
        unscoped_paths(code, start=taker, reached=reached)
        return caller in reached and bool(unscoped_paths(code, start=caller))

    found = {k: v for k, v in late_snapshot_faults(code).items() if unscoped(*k)}
    owed = AWAITED_BEFORE_HANDING_OWED
    assert all(isinstance(why, str) and len(why) > 40 for why in owed.values())
    assert {k: v for k, v in found.items() if k not in owed} == {}
    assert set(owed) <= set(found), {"owed but no longer a pair": sorted(set(owed) - set(found))}


#: ``(where, taker)`` -> why: a snapshot taker reachable from somewhere that opens no request scope. EXACT; the goal is empty.
UNSCOPED_KNOWN: dict = {}


def test_every_snapshot_is_taken_inside_a_request_scope():
    """Every function that takes a snapshot is reached only from something that opens a request scope (the HTTP middleware for a
    route; ``request_scope`` / ``fresh_scope`` / ``@kernel_door.scoped`` / ``@kernel_door.fresh`` elsewhere), and every spawned task
    on the way either opens its own or is listed as inheriting the request's (``SPAWN_INHERITS``)."""
    import actor_reach

    code = actor_reach.Code(SVC)
    found = unscoped_paths(code)
    assert {k: v for k, v in found.items() if k not in UNSCOPED_KNOWN} == {}
    assert set(UNSCOPED_KNOWN) <= set(found)
    assert all(code.fn(k) is not None for k in SPAWN_INHERITS)


def test_the_scope_scan_sees_each_way_a_taker_can_run_unscoped(tmp_path):
    """Planted shapes. Fault: an entry nothing calls that opens no scope; a websocket handler; a spawn with no scope of its own; a
    detached loop calling a taker directly. Clean: an HTTP route; a call inside ``with kernel_door.request_scope()``; a ``fresh``
    unit spawned by a detached loop; a ``scoped`` job."""
    import actor_reach

    (tmp_path / "mod.py").write_text(
        "import asyncio\nimport kernel_door\nimport memory_actor\n"
        "def takes(uid):\n    return memory_actor.member(uid)\n"
        "def takes_too(uid):\n    return memory_actor.member(uid)\n"
        "async def bare(uid):\n    takes(uid)\n"
        "@router.post('/x')\nasync def route(uid):\n    await asyncio.sleep(0)\n    takes(uid)\n"
        "@router.websocket('/ws')\nasync def sock(ws):\n    takes(ws)\n"
        "async def per_message(ws):\n    while True:\n        m = await ws.receive_text()\n        with kernel_door.request_scope():\n            takes(m)\n"
        "async def spawner(uid):\n    asyncio.create_task(job(uid))\n"
        "async def job(uid):\n    takes_too(uid)\n"
        "@kernel_door.fresh\nasync def turn(uid):\n    takes(uid)\n"
        "@kernel_door.detached\nasync def loop(uid):\n    asyncio.ensure_future(turn(uid))\n    takes_too(uid)\n"
        "@kernel_door.scoped\nasync def scheduled(uid):\n    takes(uid)\n"
        "def self_scoped(uid):\n    with kernel_door.request_scope():\n        return memory_actor.member(uid)\n", "utf-8")
    found = unscoped_paths(actor_reach.Code(tmp_path))
    assert {(w[1], t[1]) for w, t in found} == {("bare", "takes"), ("sock", "takes"), ("spawner", "job"), ("loop", "takes_too")}


def test_the_late_snapshot_scan_sees_each_shape_and_passes_the_entry_that_takes_first(tmp_path):
    """The planted shapes. Caught: a function that awaits and THEN takes its snapshot (an awaited call, an ``async with`` lock, an
    awaited barrier in an ``if``); a caller that awaited and then calls a taker without handing one down, directly or through a
    relay that holds none. Clean: an entry point that takes first and then awaits; a caller that calls the taker before it awaits;
    a caller that takes its own first and hands it down; a taker that takes only when none was handed in."""
    import actor_reach

    (tmp_path / "entry.py").write_text(
        "import memory_actor\nimport helper_mod\nfrom helper_mod import builds_own, optional\n"
        "async def first_then_waits(uid):\n    acting = memory_actor.member(uid)\n    await other()\n"
        "async def waits_then_takes(uid):\n    await other()\n    acting = memory_actor.member(uid)\n"
        "async def lock_then_takes(uid):\n    async with lock():\n        acting = memory_actor.member(uid)\n"
        "async def barrier_then_takes(uid, gate):\n    if gate:\n        await gate.commit()\n    stamps_at = kernel_door.stamps_now('memory')\n"
        "async def route(uid):\n    await auth()\n    await builds_own(uid)\n"
        "async def route_first(uid):\n    await builds_own(uid)\n    await auth()\n"
        "async def relay(uid):\n    await helper_mod.builds_own(uid)\n"
        "async def outer(uid):\n    await auth()\n    await relay(uid)\n"
        "async def hands(uid):\n    acting = memory_actor.member(uid)\n    await auth()\n    await optional(uid, acting=acting)\n", "utf-8")
    (tmp_path / "helper_mod.py").write_text(
        "import memory_actor\nasync def builds_own(uid):\n    return memory_actor.member(uid)\n"
        "async def optional(uid, *, acting=None):\n    if acting is None:\n        acting = memory_actor.member(uid)\n", "utf-8")
    found = late_snapshot_faults(actor_reach.Code(tmp_path))
    assert {(c[1], t[1]) for c, t in found} == {("waits_then_takes", "waits_then_takes"), ("lock_then_takes", "lock_then_takes"),
                                                ("barrier_then_takes", "barrier_then_takes"), ("route", "builds_own"),
                                                ("outer", "builds_own")}
    assert found[(("entry.py", "outer"), ("helper_mod.py", "builds_own"))] == "waits before calling relay, which reaches it"
