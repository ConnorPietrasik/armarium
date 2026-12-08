"""The adapter registry: adapters are installed at run time, never committed.

Why this exists at all: an adapter is site knowledge — selectors, URL offsets, junk patterns — and site
knowledge in a repository is a liability twice over. It goes stale on somebody else's schedule, and the
test data it needs is a copyrighted document. So the shipped package carries the *contract*
(`adapters/base.py`) and the machinery (`app/text/*`), and a site's adapter is built for that site by
the agent pipeline, stored as an object, and pointed at by a row in the `adapters` table.

Because the guest executes this source, the guest has to be able to refuse it. `check_source` is
therefore called in the guest as well as in the app: an app that graded its own generated code would be
the app marking its own homework, and the box that runs the code is the one with something to lose.
The checks are deliberately boring — what an adapter may import, and which names it may call — because
the threat is not a malicious author so much as a model that pastes `import requests` into a scraper and
turns the one box with a route to the internet into an open proxy.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import re
import sys
import threading
from pathlib import Path
from types import ModuleType

from adapters.base import Adapter

#: A generated adapter may import the contract, the text machinery, and these stdlib modules. Anything
#: else is refused rather than sandboxed: a list is auditable, a sandbox is a hope.
ALLOWED_MODULES: frozenset[str] = frozenset(
    {
        # `from __future__ import annotations` is the first line of every module written this way,
        # including the two reference adapters. It sets compiler flags and imports nothing, and
        # refusing it would mean every honest draft fails the same gate as a smuggled socket.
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

#: Names an adapter may not call. `open` and `__import__` are the obvious ones; `getattr` is here
#: because a model that cannot write `import socket` will write `getattr(__import__, "x")` if it can.
FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {
        "breakpoint",
        "compile",
        "eval",
        "exec",
        "getattr",
        "globals",
        "inputs",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)

#: Attribute names that let a module reach out through an object it was handed.
FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {"__class__", "__bases__", "__subclasses__", "__globals__", "__code__", "__mro__", "__dict__"}
)

#: Every name the contract requires on the adapter class. Missing one is not a style problem: the
#: guest looks up an adapter by `site_id` and paces it by `politeness`, so a partial adapter either
#: fails at import or, worse, works until the first page it cannot parse.
REQUIRED_ATTRS: tuple[str, ...] = (
    "site_id",
    "adapter_version",
    "hosts",
    "user_agent",
    "politeness",
    "transforms",
    "body_tag",
    "body_attrs",
)
REQUIRED_METHODS: tuple[str, ...] = ("matches", "probe", "chapter", "bulk_links", "bulk", "bulk_chapters")

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")


class AdapterRejected(RuntimeError):
    """A source text that will not be loaded, with every reason attached."""

    def __init__(self, site_id: str, problems: list[str]) -> None:
        self.site_id = site_id
        self.problems = problems
        super().__init__(f"adapter {site_id} refused: " + "; ".join(problems))


def check_source(source: str) -> list[str]:
    """Every reason this source must not be executed, [] when there is none.

    Reported as a list rather than raised at the first problem because the caller is a pipeline that
    sends the reasons back to the drafting agent: "no sockets" and "also no pathlib" in one pass beats
    three rounds of discovery.
    """
    problems: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return [f"does not parse: {e.msg} at line {e.lineno}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_MODULES:
                    problems.append(f"imports {alias.name!r}, which is not on the allowed list")
        elif isinstance(node, ast.ImportFrom):
            root = node.module or ""
            if root not in ALLOWED_MODULES and not any(root.startswith(a + ".") for a in ALLOWED_MODULES):
                problems.append(f"imports from {root!r}, which is not on the allowed list")
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in FORBIDDEN_CALLS:
                problems.append(f"calls {fn.id}(), which an adapter may not use")
            if isinstance(fn, ast.Attribute) and fn.attr in FORBIDDEN_ATTRS:
                problems.append(f"reads {fn.attr}, which reaches around the allowed interface")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS:
            problems.append(f"names {node.attr}, which reaches around the allowed interface")
    return sorted(set(problems))


def sha256(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


class Registry:
    """Adapters loaded from a directory of `.py` files, keyed by `site_id`.

    The directory is app state, not source: the app writes it from the object store, the guest writes it
    from what the app pushed, and both call `load()` at start-up. An empty registry is a normal state —
    it means no site has been taught yet, which is what a fresh install looks like.
    """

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
        """What is loaded, byte-for-byte. The doctor compares this to what the app believes it
        installed, because a guest that silently kept an older adapter is the same class of bug as a
        guest that reported an allowlist nothing enforced."""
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
        """Install an adapter class the caller already has - which is what a test does, and what the
        app does when it materialises a stored source it has already checked."""
        problems = _contract_problems(cls)
        if problems:
            raise AdapterRejected(site_id or getattr(cls, "site_id", "?"), problems)
        adapter: Adapter = cls()
        if site_id and adapter.site_id != site_id:
            raise AdapterRejected(
                site_id, [f"class says it is {adapter.site_id!r}, the caller said {site_id!r}"]
            )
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
            raise AdapterRejected(
                site_id, [f"module says it is {adapter.site_id!r}, the caller said {site_id!r}"]
            )
        with self._lock:
            self._adapters[adapter.site_id] = adapter
            self._digests[adapter.site_id] = digest or sha256(_source_of(module))
        return adapter

    def load_text(self, site_id: str, source: str) -> Adapter:
        """Compile and register a source string. Nothing here touches the disk: the caller decides
        where the file lives, because in the guest that answer is a tmpfs path under a read-only root."""
        problems = check_source(source)
        if problems:
            raise AdapterRejected(site_id, problems)
        if not _NAME_RE.match(site_id or ""):
            raise AdapterRejected(site_id, [f"site_id {site_id!r} is not a lowercase identifier"])
        module = importlib.util.module_from_spec(
            importlib.util.spec_from_loader(f"armarium_adapter_{site_id}", loader=None)
        )
        module.__dict__["__name__"] = f"armarium_adapter_{site_id}"
        try:
            exec(compile(source, f"<adapter:{site_id}>", "exec"), module.__dict__)
        except Exception as e:  # reported, never swallowed: a module that fails to build is a finding
            raise AdapterRejected(site_id, [f"executing the module raised {type(e).__name__}: {e}"]) from e
        sys.modules[module.__name__] = module
        return self.register(module, site_id, sha256(source))

    def load_dir(self, directory: Path) -> list[str]:
        """Import every adapter the directory holds. Returns the site ids now loaded; a file that is
        refused is skipped and stays on disk, because a broken adapter must not take the working ones
        down with it - the caller reports which ones were skipped."""
        loaded: list[str] = []
        if not directory.is_dir():
            return loaded
        for path in sorted(directory.glob("*.py")):
            if path.name.startswith("_"):
                continue
            source = path.read_text(encoding="utf-8")
            try:
                self.load_text(path.stem, source)
            except AdapterRejected:
                continue
            loaded.append(path.stem)
        return loaded


def _source_of(module: ModuleType) -> str:
    file = getattr(module, "__file__", None)
    return Path(file).read_text(encoding="utf-8") if file else ""


def _adapter_class(module: ModuleType):
    """The class to instantiate. `adapter` is the name a generated module is told to use; falling back
    to the one class in the module that satisfies the contract is for the reference adapters in
    `test/mocks/`, which were written by hand and name themselves properly."""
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


#: The process-wide registry. The app's UI, the worker and the guest agent all read this one object;
#: who installed what and why is the `adapters` table's business, not the registry's.
REGISTRY = Registry()
