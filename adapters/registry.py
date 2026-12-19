"""The adapter registry: adapters are installed at run time, never committed."""

from __future__ import annotations

import ast
import builtins
import hashlib
import importlib.util
import re
import sys
import threading
import warnings
from pathlib import Path
from types import ModuleType
from typing import Any

from adapters.base import Adapter

ALLOWED_MODULES: frozenset[str] = frozenset(
    {
        "__future__",
        "adapters.base",
        "app.text.encoding",
        "app.text.html_extract",
        "app.text.normalize",
        "app.text.numerals",
        "app.text.split",
        "collections",
        "dataclasses",
        "datetime",
        "enum",
        "functools",
        "hashlib",
        "itertools",
        "json",
        "math",
        "re",
        "string",
        "typing",
        "unicodedata",
        "urllib.parse",
    }
)

FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "eval",
        "exec",
        "getattr",
        "globals",
        "input",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)

FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "__builtin__",
        "__builtins__",
        "__import__",
        "__loader__",
        "__package__",
        "__spec__",
        "breakpoint",
        "eval",
        "exec",
        "getattr",
        "globals",
        "open",
        "setattr",
    }
)

FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {
        "__bases__",
        "__class__",
        "__class_getitem__",
        "__closure__",
        "__code__",
        "__dict__",
        "__func__",
        "__getattr__",
        "__getattribute__",
        "__globals__",
        "__init_subclass__",
        "__loader__",
        "__mro__",
        "__objclass__",
        "__reduce__",
        "__reduce_ex__",
        "__self__",
        "__setstate__",
        "__spec__",
        "__subclasses__",
        "__subclasshook__",
        "__wrapped__",
    }
)

REQUIRED_ATTRS: tuple[str, ...] = (
    "site_id",
    "adapter_version",
    "hosts",
    "transforms",
    "body_tag",
    "body_attrs",
)
REQUIRED_METHODS: tuple[str, ...] = ("matches", "probe", "chapter", "bulk_links", "bulk", "bulk_chapters")

# One sentence for both doors — the app's static lint and the guest's loader — so a drafter is told the
# same thing whichever of them meets the draft first.
_ADAPTER_NOT_A_CLASS = (
    "the module binds its adapter to something other than the class, and the caller builds the adapter: "
    "bind the class itself (`adapter = Site`, not `adapter = Site()`)"
)

# `catch_warnings` swaps a process-global filter list. The lock keeps two threads reading adapters from
# parsing under each other's filters; it cannot stop anything else in the process doing the same.
_WARNINGS = threading.Lock()

_MISSING = object()

# A site id names a file on the shelf (`{site_id}.py`), and NAME_MAX is 255 bytes: 252 is what is left
# for the name, and no shorter cap is a limit any URL asked for.
SITE_ID_MAX = 252
_NAME_RE = re.compile(rf"^[a-z][a-z0-9_]{{0,{SITE_ID_MAX - 1}}}$")


def valid_site_id(site_id: object) -> bool:
    """The shape of name a site may carry: the lowercase identifier a guest file is named after."""
    return isinstance(site_id, str) and bool(_NAME_RE.match(site_id))


# The names missing from the builtins an adapter's own module runs with: `code = compile` loads a name
# instead of calling it, which check_source cannot see. `__import__` stays, or nothing imports.
_SCRUBBED = (FORBIDDEN_NAMES | FORBIDDEN_CALLS) - {"__import__"}
_ADAPTER_BUILTINS: dict[str, object] = {name: value for name, value in vars(builtins).items() if name not in _SCRUBBED}


class AdapterRejected(RuntimeError):
    """A source text that will not be loaded, with every reason attached."""

    def __init__(self, site_id: str, problems: list[str]) -> None:
        self.site_id = site_id
        self.problems = problems
        super().__init__(f"adapter {site_id} refused: " + "; ".join(problems))


class ExecDenied(RuntimeError):
    """An adapter was asked to run somewhere that does not execute adapters.

    Only the guest does that, and only its own registry (`Registry(executes=True)`) says so. The app
    stores, pushes and reads adapters and never loads one: a draft is model-written from bytes an
    unknown site chose, and `check_source` is a lint, not a sandbox — an AST denylist cannot see
    `__traceback__.tb_frame.f_globals`, which is a way back to `os.environ` in the process that holds
    the edge key. So the app's registry refuses to load, and the guest's does not.
    """


def _exec_denied(site_id: str) -> ExecDenied:
    return ExecDenied(
        f"this registry does not run adapters, so {site_id or 'that draft'} was not loaded. "
        "Adapters are model-written from bytes an unknown site chose; only the guest executes them."
    )


def _allowed() -> str:  # pragma: no cover - trivial
    return ", ".join(sorted(ALLOWED_MODULES))


def _literal(value: ast.expr, consts: dict[str, Any]) -> Any:
    """The value of one assignment, following a bare name to its module constant."""
    try:
        return ast.literal_eval(value)
    except ValueError, TypeError:
        if isinstance(value, ast.Name) and value.id in consts:
            return consts[value.id]
        return _MISSING


def _module_consts(tree: ast.Module) -> dict[str, Any]:
    """Every module-level name assigned a literal, wherever in the file it stands."""
    consts: dict[str, Any] = {}
    for node in tree.body:
        # Both `X = …` and the annotated `X: tuple[str, …] = …` the reference adapters use for HOSTS.
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if len(targets) == 1 and isinstance(targets[0], ast.Name):
            got = _literal(value, consts)
            if got is not _MISSING:
                consts[targets[0].id] = got
    return consts


def _bound_names(stmt: ast.stmt) -> list[str]:
    if isinstance(stmt, ast.Assign):
        return [t.id for t in stmt.targets if isinstance(t, ast.Name)]
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        return [stmt.target.id]
    return []


def _class_surface(tree: ast.Module, node: ast.ClassDef) -> tuple[set[str], bool]:
    """Every name the class binds at its own level or one of its same-module bases binds, and whether
    every base was one this tree defines.

    Attributes and methods are one set on purpose. `hasattr` cannot tell them apart and neither can an
    AST: `matches = lambda …` is a method the loader accepts and a name this reading must not report
    missing, because a lint that refuses source the guest loads is worse than one that says nothing.

    The second half of the tuple is False when a base, a decorator or a metaclass came from somewhere
    this tree cannot see — an import, a factory, anything that could add names the AST never reads.
    """
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    names: set[str] = set()
    opaque = False

    def walk(cls: ast.ClassDef, seen: set[str]) -> None:
        nonlocal opaque
        if cls.name in seen:
            return
        seen.add(cls.name)
        if cls.decorator_list or any(kw.arg == "metaclass" for kw in cls.keywords):
            opaque = True
        for base in cls.bases:
            if isinstance(base, ast.Name) and base.id in classes:
                walk(classes[base.id], seen)
            else:
                opaque = True
        for stmt in cls.body:
            names.update(_bound_names(stmt))
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(stmt.name)

    walk(node, set())
    return names, not opaque


def _missing_contract(names: set[str]) -> list[str]:
    """The REQUIRED names bound nowhere at all. Whether a bound name is *usable* — callable, a sequence
    of hosts — is the guest's to judge at load; this only reports absence.
    """
    return [f"adapter has no {name}" for name in REQUIRED_ATTRS if name not in names] + [
        f"adapter has no {name}()" for name in REQUIRED_METHODS if name not in names
    ]


def _class_bindings(tree: ast.Module) -> dict[str, ast.ClassDef | None]:
    """Every public module-level name, to the class of this tree it is bound to, aliases followed.

    The loader's fallback counts the names in the module namespace, so an alias of the one adapter
    class is a second candidate to it; a lint that counted only ClassDefs would read a class the
    loader refuses. `None` is a name bound to something no AST can resolve (a rebind, an import).
    """
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    bound: dict[str, str | None] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            bound[stmt.name] = stmt.name
            continue
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if len(targets) == 1 and isinstance(targets[0], ast.Name):
            bound[targets[0].id] = value.id if isinstance(value, ast.Name) else None
    resolved: dict[str, ast.ClassDef | None] = {}
    for name in bound:
        cur = bound[name]
        seen = {name}
        while cur is not None and cur not in classes and cur in bound and cur not in seen:
            seen.add(cur)
            cur = bound[cur]
        resolved[name] = classes.get(cur) if cur is not None else None
    return {name: cls for name, cls in resolved.items() if not name.startswith("_")}


def _preferred_class(tree: ast.Module) -> ast.ClassDef | None:
    """The class `_adapter_class` would pick, as far as an AST can tell: the `adapter`/`ADAPTER` name
    if the module binds one — whatever it is bound to, a rebind included — else the one public name
    bound to a class that satisfies the contract. The loader reads the *class's* name, not the
    variable's, so a private class behind a public name is not a candidate to it either.
    """
    bindings = _class_bindings(tree)
    for name in ("adapter", "ADAPTER"):
        if name in bindings:
            return bindings[name]
    complete = []
    for cls in bindings.values():
        if cls is None or cls.name.startswith("_"):
            continue
        names, resolved = _class_surface(tree, cls)
        if resolved and not _missing_contract(names):
            complete.append(cls)
    return complete[0] if len(complete) == 1 else None


def declared(source: str) -> dict[str, Any]:
    """What the adapter *says about itself*, read out of the syntax tree without running a line.

    The app needs `site_id`, `version` and `hosts` to route a job and to show the operator, and those
    are class-level assignments — often to a module constant, which is what the reference adapters do.
    Reading them here rather than by loading means the app can answer "which adapter owns this host"
    while never executing a byte an unknown site chose.

    Returns {} for anything it cannot read statically. An adapter that computes its own attributes is
    the guest's problem to load; the app routes those by `site_id` alone.
    """
    tree, problems = _parse(source)
    if tree is None or problems:
        return {}
    consts = _module_consts(tree)
    node = _preferred_class(tree)
    if node is None:
        return {}
    found: dict[str, Any] = {}
    for stmt in node.body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        if targets[0].id not in REQUIRED_ATTRS:
            continue
        got = _literal(value, consts)
        if got is not _MISSING:
            found[targets[0].id] = got
    return found if "site_id" in found or "hosts" in found else {}


def _adapter_binding_not_a_class(tree: ast.Module) -> bool:
    """Does the module bind `adapter`/`ADAPTER` at the top level by calling or by a non-None literal,
    rather than to a class? `None` is not a binding: the loader reads it as unbound and falls back to
    the classes. A binding inside a block is left to the loader — whether it runs is not an AST's to
    know, and the loader gives the same refusal for one that does."""
    for stmt in tree.body:
        if isinstance(stmt, ast.AnnAssign):
            targets, value = [stmt.target], stmt.value
        elif isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        else:
            continue
        if not isinstance(value, (ast.Call, ast.Constant)):
            continue
        if isinstance(value, ast.Constant) and value.value is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in ("adapter", "ADAPTER"):
                return True
    return False


def _parse(source: str) -> tuple[ast.Module | None, list[str]]:
    """The tree, and every reason the parse itself is a problem. The tree is None only when the source
    does not parse at all; a tree that compiles only with a warning comes back carrying the warning.

    `ast.parse` answers a lenient construct with a SyntaxWarning and a tree, so a module that will not
    import on the next Python looks fine to a caller that only catches `SyntaxError`. Reading the
    warning is the whole of telling the two apart.

    A module this refuses imported and ran on the Python that graded it, so the refusal does cost
    something: the novel that adapter feeds stops being scraped until the draft is answered. It is
    deliberate. `load_dir` reports the refusal and names the file, which is the operator's door to it,
    and the fix is the drafter's — the warning CPython writes is the fix, restated.
    """
    try:
        with _WARNINGS, warnings.catch_warnings(record=True) as warned:
            warnings.simplefilter("always", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError as e:
        return None, [f"does not parse: {e.msg} at line {e.lineno}"]
    seen = dict.fromkeys((str(w.message), w.lineno) for w in warned)
    return tree, [
        f"compiles only with a warning, and will not import on the Python that turns it into an error: {m} (line {n})" for (m, n) in seen
    ]


def contract_from_source(source: str) -> list[str]:
    """The contract problems an AST can see, [] when it cannot tell: the class the loader would pick,
    and the REQUIRED names bound nowhere in it or in a same-module base.

    Sound in the one direction that matters, because `install` refuses on it: it never reports a name
    the guest would accept. A method bound to a lambda is a method; an imported base's members, a
    decorator's and a metaclass's are the guest's to resolve, not an AST's.
    """
    tree, parse_problems = _parse(source)
    if tree is None or parse_problems:
        return []
    if _adapter_binding_not_a_class(tree):
        return [_ADAPTER_NOT_A_CLASS]
    node = _preferred_class(tree)
    if node is None:
        return []
    names, resolved = _class_surface(tree, node)
    if not resolved:
        return []
    return _missing_contract(names)


def check_source(source: str) -> list[str]:
    """Every reason this source must not be executed, [] when there is none.

    A lint that catches a draft reaching for the wrong thing, and a courtesy to the model that wrote it.
    It is **not** a sandbox and never was: an AST denylist cannot enumerate every route back to a
    builtin (`e.__traceback__.tb_frame.f_globals` is one), so nothing here is what keeps an adapter off
    the app. Only the guest executes adapters — see `ExecDenied`.
    """
    tree, problems = _parse(source)
    if tree is None:
        return problems

    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_MODULES:
                    problems.append(f"imports {alias.name!r}, which is not on the allowed list ({_allowed()})")
        elif isinstance(node, ast.ImportFrom):
            root = node.module or ""
            if root not in ALLOWED_MODULES and not any(root.startswith(a + ".") for a in ALLOWED_MODULES):
                problems.append(f"imports from {root!r}, which is not on the allowed list ({_allowed()})")
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in FORBIDDEN_CALLS:
                problems.append(f"calls {fn.id}(), which an adapter may not use")
            if isinstance(fn, ast.Attribute) and fn.attr in FORBIDDEN_ATTRS:
                problems.append(f"reads {fn.attr}, which reaches around the allowed interface")
        elif isinstance(node, ast.Name) and id(node) not in called and node.id in FORBIDDEN_NAMES:
            problems.append(
                f"names {node.id} outside a call: an adapter may not bind a handle to it (if this is a variable name, rename the variable)"
            )
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS:
            problems.append(f"names {node.attr}, which reaches around the allowed interface")
    return sorted(set(problems))


def sha256(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


class Registry:
    """Adapters loaded from a directory of `.py` files, keyed by `site_id`.

    `executes` is False by default: a registry built without it refuses to load, so only the guest's
    (`Registry(executes=True)`) ever runs a draft. See `ExecDenied`.
    """

    def __init__(self, *, executes: bool = False) -> None:
        self.executes = bool(executes)
        self._adapters: dict[str, Adapter] = {}
        self._digests: dict[str, str] = {}
        self._lock = threading.Lock()

    # --- reading -----------------------------------------------------------

    def __getitem__(self, site_id: str) -> Adapter:
        return self._adapters[site_id]

    def get(self, site_id: str) -> Adapter | None:
        return self._adapters.get(site_id or "")

    def __contains__(self, site_id: object) -> bool:
        return str(site_id) in self._adapters

    def __iter__(self):
        return iter(sorted(self._adapters))

    def keys(self) -> list[str]:
        return sorted(self._adapters)

    def values(self) -> list[Adapter]:
        return [self._adapters[k] for k in self.keys()]

    def items(self) -> list[tuple[str, Adapter]]:
        return [(k, self._adapters[k]) for k in self.keys()]

    def __len__(self) -> int:
        return len(self._adapters)

    def digests(self) -> dict[str, str]:
        return dict(sorted(self._digests.items()))

    # --- writing -----------------------------------------------------------

    def drop(self, site_id: str) -> bool:
        """Forget one adapter (a quarantine should not stay loaded until the process restarts)."""
        with self._lock:
            existed = self._adapters.pop(site_id, None) is not None
            self._digests.pop(site_id, None)
            return existed

    def clear(self) -> None:
        with self._lock:
            self._adapters.clear()
            self._digests.clear()

    def register(self, module: ModuleType, site_id: str | None = None, digest: str = "") -> Adapter:
        if not self.executes:
            raise _exec_denied(site_id or getattr(module, "site_id", ""))
        cls = _adapter_class(module)
        problems = _contract_problems(cls)
        if problems:
            raise AdapterRejected(site_id or getattr(module, "site_id", "?"), problems)
        adapter: Adapter = cls()
        if site_id and adapter.site_id != site_id:
            raise AdapterRejected(site_id, [f"module says it is {adapter.site_id!r}, the caller said {site_id!r}"])
        with self._lock:
            self._adapters[adapter.site_id] = adapter
            self._digests[adapter.site_id] = digest or sha256(_source_of(module))
        return adapter

    def load_text(self, site_id: str, source: str) -> Adapter:
        if not self.executes:
            raise _exec_denied(site_id)
        problems = check_source(source)
        if problems:
            raise AdapterRejected(site_id, problems)
        if not valid_site_id(site_id):
            raise AdapterRejected(site_id, [f"site_id {site_id!r} is not a lowercase identifier"])
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(f"armarium_adapter_{site_id}", loader=None))
        module.__dict__["__name__"] = f"armarium_adapter_{site_id}"
        module.__dict__["__builtins__"] = dict(_ADAPTER_BUILTINS)
        try:
            exec(compile(source, f"<adapter:{site_id}>", "exec"), module.__dict__)
        except Exception as e:
            if isinstance(e, NameError) and e.name in _SCRUBBED:
                raise AdapterRejected(
                    site_id, [f"name {e.name!r}, which an adapter may not use (if this is a variable name, rename it)"]
                ) from e
            raise AdapterRejected(site_id, [f"executing the module raised {type(e).__name__}: {e}"]) from e
        adapter = self.register(module, site_id, sha256(source))
        sys.modules[module.__name__] = module
        return adapter

    def load_dir(self, directory: Path) -> dict[str, Any]:
        """`{"loaded": [stem], "refused": {stem: [problems]}}`; a refusal is reported, not skipped."""
        out: dict[str, Any] = {"loaded": [], "refused": {}}
        if not directory.is_dir():
            return out
        for path in sorted(directory.glob("*.py")):
            if path.name.startswith("_"):
                continue
            try:
                source = path.read_text(encoding="utf-8")
            except (OSError, ValueError) as e:
                out["refused"][path.stem] = [f"unreadable: {type(e).__name__}: {e}"]
                continue
            try:
                self.load_text(path.stem, source)
            except AdapterRejected as e:
                out["refused"][path.stem] = list(e.problems)
            except Exception as e:  # one bad file must not take the boot with it
                out["refused"][path.stem] = [f"loading raised {type(e).__name__}: {e}"]
            else:
                out["loaded"].append(path.stem)
        return out


def _source_of(module: ModuleType) -> str:
    file = getattr(module, "__file__", None)
    return Path(file).read_text(encoding="utf-8") if file else ""


def _adapter_class(module: ModuleType):
    for name in ("adapter", "ADAPTER"):
        found = getattr(module, name, None)
        if found is not None:
            return found
    candidates = [
        value
        for value in vars(module).values()
        if isinstance(value, type) and not value.__name__.startswith("_") and _contract_problems(value) == []
    ]
    return candidates[0] if len(candidates) == 1 else None


def is_hosts(value: object) -> bool:
    """Whether `hosts` is what the contract names: a sequence of non-empty names, and not one string
    read a character at a time.
    """
    return isinstance(value, (tuple, list)) and all(isinstance(h, str) and h.strip() for h in value)


def _contract_problems(target) -> list[str]:
    if target is None:
        return ["module defines no adapter class (name one `adapter`)"]
    if not callable(target):
        return [_ADAPTER_NOT_A_CLASS]
    problems: list[str] = []
    for name in REQUIRED_ATTRS:
        if not hasattr(target, name):
            problems.append(f"adapter has no {name}")
    for name in REQUIRED_METHODS:
        if not callable(getattr(target, name, None)):
            problems.append(f"adapter has no {name}()")
    if hasattr(target, "hosts") and not is_hosts(target.hosts):
        problems.append("adapter has hosts that are not a sequence of non-empty strings")
    return problems
