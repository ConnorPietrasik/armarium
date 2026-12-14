"""The adapter registry: adapters are installed at run time, never committed."""

from __future__ import annotations

import ast
import builtins
import hashlib
import importlib.util
import re
import sys
import threading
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
    "user_agent",
    "transforms",
    "body_tag",
    "body_attrs",
)
REQUIRED_METHODS: tuple[str, ...] = ("matches", "probe", "chapter", "bulk_links", "bulk", "bulk_chapters")

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")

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


def _allowed() -> str:
    return ", ".join(sorted(ALLOWED_MODULES))


def check_source(source: str) -> list[str]:
    """Every reason this source must not be executed, [] when there is none."""
    problems: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return [f"does not parse: {e.msg} at line {e.lineno}"]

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
    """Adapters loaded from a directory of `.py` files, keyed by `site_id`."""

    def __init__(self) -> None:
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

    def by_url(self, url: str) -> Adapter | None:
        for adapter in self.values():
            if adapter.matches(url):
                return adapter
        return None

    def for_host(self, host: str) -> Adapter | None:
        host = (host or "").lower()
        for adapter in self.values():
            if any(host == h or host.endswith("." + h) for h in adapter.hosts):
                return adapter
        return None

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

    def register_class(self, cls, site_id: str | None = None, digest: str = "") -> Adapter:
        problems = _contract_problems(cls)
        if problems:
            raise AdapterRejected(site_id or getattr(cls, "site_id", "?"), problems)
        adapter: Adapter = cls()
        if site_id and adapter.site_id != site_id:
            raise AdapterRejected(site_id, [f"class says it is {adapter.site_id!r}, the caller said {site_id!r}"])
        with self._lock:
            self._adapters[adapter.site_id] = adapter
            self._digests[adapter.site_id] = digest
        return adapter

    def register(self, module: ModuleType, site_id: str | None = None, digest: str = "") -> Adapter:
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
        problems = check_source(source)
        if problems:
            raise AdapterRejected(site_id, problems)
        if not _NAME_RE.match(site_id or ""):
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


def _contract_problems(target) -> list[str]:
    if target is None:
        return ["module defines no adapter class (name one `adapter`)"]
    problems: list[str] = []
    for name in REQUIRED_ATTRS:
        if not hasattr(target, name):
            problems.append(f"adapter has no {name}")
    for name in REQUIRED_METHODS:
        if not callable(getattr(target, name, None)):
            problems.append(f"adapter has no {name}()")
    return problems


REGISTRY = Registry()
