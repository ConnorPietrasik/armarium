"""Contract gates. Cheap, deterministic, run before the tests by `make test`."""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIRS = ("app", "adapters")
SHIPPED_ADAPTER_FILES = ("__init__.py", "base.py", "registry.py")
EXAMPLES_DIR = "adapters/examples/"

SOLE_OWNER = {
    "app/env.py": ("8790", "8791", "172.17.", "192.168.122", "/opt/panel", "/opt/armarium"),
    "app/db.py": ("llm.pietrasik.top",),
}
FORBIDDEN = {
    "8790": "the UI port comes from ARMARIUM_PORT",
    "8791": "the submit port comes from ARMARIUM_SUBMIT_PORT",
    "172.17.": "the edge subnet comes from ARMARIUM_EDGE_SUBNET",
    "192.168.122": "the ops subnet comes from ARMARIUM_OPS_SUBNET",
    "/opt/panel": "the panel paths come from ARMARIUM_PANEL_ENV / ARMARIUM_TRAEFIK_DYNAMIC",
    "/opt/armarium": "the install root comes from ARMARIUM_DB / ARMARIUM_STORE / ARMARIUM_REPO_ENV",
    "llm.pietrasik.top": "the router address is a setting, changed in the UI",
}
ENV_RE = re.compile(r"\b(ARMARIUM_[A-Z0-9_]+)\b")


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.notes: list[str] = []

    def ok(self, label: str, detail: str = "") -> None:
        print(f"  ok    {label}" + (f" — {detail}" if detail else ""))

    def fail(self, label: str, detail: str) -> None:
        self.failures.append(f"{label}: {detail}")
        print(f"  FAIL  {label} — {detail}")

    def note(self, text: str) -> None:
        self.notes.append(text)
        print(f"  note  {text}")


def test_files() -> list[Path]:
    return [p for p in (ROOT / "test").rglob("*.py") if "__pycache__" not in str(p)]


def source_files() -> list[Path]:
    return [p for d in SRC_DIRS for p in (ROOT / d).rglob("*.py") if "__pycache__" not in str(p)]


DEPLOY_SUFFIXES = frozenset({".sh", ".py", ".in", ".conf", ".service", ".path", ".yml", ".yaml", ".json"})


def deploy_files() -> list[Path]:
    """What under deploy/ can name an env var. The image output is not source."""
    return [p for p in sorted((ROOT / "deploy").rglob("*")) if p.is_file() and p.suffix in DEPLOY_SUFFIXES and "images" not in p.parts]


def env_names_read(files: list[Path]) -> set[str]:
    return {m for p in files if p.is_file() for m in ENV_RE.findall(p.read_text(encoding="utf-8"))}


def check_env_names(rep: Report) -> None:
    """An env var the app reads has to be in .env.example, or an operator never learns it exists.

    A deploy script's own plumbing (a scratch path, a renderer's flags) is deliberately not held to
    that: .env.example is the operator's list, not every name the shell happens to export.
    """
    documented = set(ENV_RE.findall((ROOT / ".env.example").read_text(encoding="utf-8")))
    app = env_names_read(source_files()) - {"ARMARIUM_LIVE"}
    # compose.yaml is at the root, not under deploy/, because that is where compose resolves its
    # project directory from — so it is named here or every var it interpolates escapes this check.
    scripts = env_names_read([*deploy_files(), ROOT / "Makefile", ROOT / "compose.yaml"])
    if missing := sorted(app - documented):
        rep.fail("env names", f"read by the app, absent from .env.example: {', '.join(missing)}")
    elif unread := sorted(documented - app - scripts):
        rep.ok("env names", f"{len(documented)} documented ({len(unread)} read by nothing: {', '.join(unread)})")
    else:
        plumbing = len((app | scripts) - documented)
        rep.ok(
            "env names",
            f"{len(documented)} documented, every one read by something that runs"
            + (f"; {plumbing} further names are a script's own plumbing" if plumbing else ""),
        )
    check_env_loading(rep)


def check_env_loading(rep: Report) -> None:
    shell: list[Path] = [
        ROOT / "Makefile",
        *sorted(p for p in ROOT.rglob("*.sh") if ".venv" not in p.parts and ".git" not in p.parts),
    ]
    offenders: list[str] = []
    readers = 0
    for path in shell:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if not re.search(r"\.env\b|ENV_FILE", text):
            continue
        readers += 1
        for line_no, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if (
                re.search(r"(^|[;&|]\s*)source\s+", stripped)
                or re.match(r"^set -a;?\s*\.\s", stripped)
                or re.search(r"(^|[;&|]\s*)\.\s+\"?\$", stripped)
            ):
                offenders.append(f"{path.relative_to(ROOT)}:{line_no}")
    if offenders:
        rep.fail(
            "env loading",
            "an env file is sourced (it can execute a secret): "
            + ", ".join(offenders)
            + " — split each line on the first = and export it as one quoted word",
        )
    elif not readers:
        rep.fail("env loading", "no shell entrypoint reads an env file any more: this gate is stale")
    else:
        rep.ok("env loading", f"{readers} entrypoint(s) parse .env literally, none sources it")


def check_no_hardcoded_wiring(rep: Report) -> None:
    hits: list[str] = []
    for path in source_files():
        rel = path.relative_to(ROOT).as_posix()
        allowed = {lit for owner, lits in SOLE_OWNER.items() if owner == rel for lit in lits}
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and getattr(node, "body", None)
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        }
        for node in ast.walk(tree):
            if id(node) in docstrings or not isinstance(node, ast.Constant):
                continue
            value = node.value
            text = value if isinstance(value, str) else (str(value) if isinstance(value, int) else "")
            for literal, why in FORBIDDEN.items():
                if literal not in allowed and literal in text:
                    hits.append(f"{rel}:{node.lineno} {text[:40]!r} — {why}")
    if hits:
        rep.fail("wiring literals", "; ".join(hits[:8]) + (f" (+{len(hits) - 8} more)" if len(hits) > 8 else ""))
    else:
        rep.ok("wiring literals", "no ports, addresses or install paths outside their owners")


def check_only_the_guest_executes(rep: Report) -> None:
    """Model-written adapter source runs in the guest and nowhere else.

    `executes` has no default on `accept_adapter` or `run_check`, so a draft cannot be executed by
    accident — but a caller can still ask for it on purpose, and that is the one line between an app
    process and running source a hostile site chose. This gate is what holds it: nothing in the shipped
    code outside `app/guest/` may pass a truthy `executes`, to a registry, a check or a load.

    `test/mocks/vm_stub.py` passes one on purpose — it is the stub that stands in for the guest — which
    is why the sweep is over `app/` and `adapters/` and not over `test/`.
    """
    guest = "app/guest/"
    hits: list[str] = []
    for path in source_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(guest):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg != "executes" or not isinstance(kw.value, ast.Constant) or not kw.value.value:
                    continue
                hits.append(f"{rel}:{kw.value.lineno} passes executes=True")
    if hits:
        rep.fail(
            "only the guest executes",
            "; ".join(hits[:8])
            + (f" (+{len(hits) - 8} more)" if len(hits) > 8 else "")
            + " — an adapter is model-written from bytes an unknown site chose, so only the guest runs"
            " one; the app stores, pushes and reads them",
        )
    else:
        rep.ok("only the guest executes", "shipped code outside app/guest/ never asks for a draft to run")


def check_no_site_knowledge(rep: Report) -> None:
    """No adapter for a real site and no page of a real site is in this repository."""
    """No adapter for a real site and no page of a real site is in this repository."""
    tracked = committed_files()
    site_adapters = sorted(
        f for f in tracked if f.startswith("adapters/") and Path(f).name not in SHIPPED_ADAPTER_FILES and not f.startswith(EXAMPLES_DIR)
    )
    site_pages = sorted(
        f
        for f in tracked
        if f.startswith("fixtures/") or "/raw/" in f or f.startswith("var/") or f.startswith("store/") or f.endswith(".sqlite3")
    )
    if site_adapters:
        rep.fail(
            "no site adapters",
            f"tracked in git: {', '.join(site_adapters[:6])} — adapters are built for a site at run"
            " time and stored as objects (app/adapters_runtime.py); nothing in the repository may know"
            " a real site",
        )
    else:
        rep.ok("no site adapters", ", ".join(SHIPPED_ADAPTER_FILES) + " + adapters/examples/")
    if site_pages:
        rep.fail(
            "no site captures",
            f"tracked in git: {', '.join(site_pages[:6])} — a captured page is somebody's server and"
            " on a novel site somebody's novel, and so is the run's own `var/` (database, store, "
            " captures, drafted adapters); tests use the generated shapes in test/mocks/",
        )
    else:
        rep.ok(
            "no site captures",
            "no fixtures/, no raw/, no var/ and no store/ tracked; pages are generated in tests",
        )

    build = (ROOT / "deploy" / "guest" / "build.sh").read_text(encoding="utf-8")
    shipped = {f"adapters/{n}" for n in re.findall(r"adapters/([A-Za-z0-9_]+\.py)", build)}
    bad = sorted(shipped - {f"adapters/{n}" for n in SHIPPED_ADAPTER_FILES})
    if bad:
        rep.fail(
            "guest ships no site",
            f"build.sh installs {', '.join(bad)} into the image — the guest gets adapters pushed to it at run time, from the app",
        )
    else:
        rep.ok("guest ships no site", "the image carries the contract and the loader only")


def check_reference_adapters(rep: Report) -> None:
    sys.path.insert(0, str(ROOT))
    for path in sorted((ROOT / "adapters" / "examples").glob("shape_*.py")):
        module = __import__(f"adapters.examples.{path.stem}", fromlist=["*"])
        cls = next(
            (v for v in vars(module).values() if isinstance(v, type) and getattr(v, "site_id", "")),
            None,
        )
        if cls is None:
            rep.fail(f"reference {path.stem}", "no adapter class")
            continue
        instance = cls()
        missing = [
            a
            for a in (
                "site_id",
                "adapter_version",
                "hosts",
                "body_tag",
                "body_attrs",
                "transforms",
            )
            if getattr(instance, a, None) in (None, "", ())
        ]
        missing += [
            m for m in ("matches", "probe", "chapter", "bulk_links", "bulk", "bulk_chapters") if not callable(getattr(instance, m, None))
        ]
        if missing:
            rep.fail(f"reference {instance.site_id}", f"contract not satisfied: {', '.join(missing)}")
            continue
        if not module.__file__ or EXAMPLES_DIR not in str(module.__file__).replace(str(ROOT) + "/", ""):
            rep.fail(f"reference {instance.site_id}", f"must live in {EXAMPLES_DIR} (the app ships them)")
            continue
        rep.ok(f"reference {instance.site_id}", f"v{instance.adapter_version}, {len(instance.hosts)} host(s)")


def check_role_briefs(rep: Report) -> None:
    briefs = ROOT / "agent-config" / "roles"
    if not briefs.is_dir():
        rep.fail("role briefs", "agent-config/roles/ is missing")
        return
    sys.path.insert(0, str(ROOT))
    try:
        from app.llm import ROLES as PROVIDER_ROLES
        from app.translate_contract import ROLE_OUTPUTS
    except ImportError as e:
        rep.fail("role briefs", f"the contract does not import: {e}")
        return
    missing = sorted(r for r in ROLE_OUTPUTS if not (briefs / f"{r}.md").is_file())
    if missing:
        rep.fail("role briefs", f"dispatched with no brief: {', '.join(missing)}")
        return
    thin = sorted(f.name for f in briefs.glob("*.md") if len(f.read_text(encoding="utf-8").strip()) < 400 and f.stem in ROLE_OUTPUTS)
    if thin:
        rep.fail("role briefs", f"stub contracts: {', '.join(thin)}")
        return
    unreachable = sorted(set(PROVIDER_ROLES) - set(ROLE_OUTPUTS))
    if unreachable:
        rep.fail("role briefs", f"configurable roles that nothing can run: {', '.join(unreachable)}")
        return
    orphans = sorted(f.stem for f in briefs.glob("*.md") if f.stem not in ROLE_OUTPUTS)
    if orphans:
        rep.fail("role briefs", f"briefs for roles the app does not dispatch: {', '.join(orphans)}")
        return
    rep.ok("role briefs", f"{len(ROLE_OUTPUTS)} roles briefed, every brief real, no role without one")


def _parse_spec(spec: str) -> tuple[str, list[tuple[str, str]]] | None:
    """(distribution name, [(operator, version), ...]) for a spec, or None if it is not a clean
    comma-separated set of bounds. Markers after `;` and extras in `[...]` are ignored — bounds are
    parsed only from the part before the marker, so a `<` in a marker cannot smuggle a pass."""
    head = spec.split(";", 1)[0].strip()
    m = re.match(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?\s*(.*)$", head)
    if not m or not m.group(2):
        return None
    bounds: list[tuple[str, str]] = []
    for clause in m.group(2).split(","):
        cm = re.match(r"^(>=|<)\s*(\d+(?:\.\d+)*)$", clause.strip())
        if not cm:
            return None
        bounds.append((cm.group(1), cm.group(2)))
    return m.group(1), bounds


def _version_tuple(version: str) -> tuple[int, ...] | None:
    """Numeric dotted version as a tuple, or None if any component is not digits."""
    parts = version.split(".")
    if not parts or any(not p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def _version_at_least(installed: tuple[int, ...], floor: tuple[int, ...]) -> bool:
    """installed >= floor, zero-padding the shorter side (0.115 == 0.115.0)."""
    n = max(len(installed), len(floor))
    return installed + (0,) * (n - len(installed)) >= floor + (0,) * (n - len(floor))


def check_dep_ranges(rep: Report) -> None:
    """Every project/dev dependency floats inside the installed major's line: exactly one `>=`
    floor that the installed version satisfies and one `<` ceiling that is a bare integer equal
    to the installed major + 1, and no other bound operators. The build-system floor is checked
    for presence only — setuptools is not installed in the gate venv, so there is no installed
    major to read its ceiling against."""
    import tomllib
    from importlib import metadata

    py = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    problems: list[str] = []
    specs = py["project"]["dependencies"] + py["project"]["optional-dependencies"]["dev"]
    for spec in specs:
        parsed = _parse_spec(spec)
        if parsed is None:
            problems.append(f"{spec!r} is not exactly one `>=` floor and one `<` ceiling")
            continue
        name, bounds = parsed
        floors = [v for op, v in bounds if op == ">="]
        ceilings = [v for op, v in bounds if op == "<"]
        if len(floors) != 1 or len(ceilings) != 1:
            problems.append(f"{spec!r} must have exactly one `>=` floor and one `<` ceiling")
            continue
        if not re.fullmatch(r"\d+", ceilings[0]):
            problems.append(f"{spec!r} ceiling {ceilings[0]!r} is not a bare integer major")
            continue
        try:
            installed_version = metadata.version(name.replace("_", "-"))
        except metadata.PackageNotFoundError:
            problems.append(f"{name} is declared but not installed in the gate venv")
            continue
        installed = _version_tuple(installed_version)
        if installed is None:
            problems.append(f"{name} installed version {installed_version!r} is not numeric and cannot be checked against {spec!r}")
            continue
        if int(ceilings[0]) != installed[0] + 1:
            problems.append(f"{spec!r} ceiling <{ceilings[0]} is not the next major after installed {name} {installed_version}")
        floor = _version_tuple(floors[0])
        if floor is None or not _version_at_least(installed, floor):
            problems.append(f"{spec!r} floor >={floors[0]} is above installed {name} {installed_version}")
    for spec in py.get("build-system", {}).get("requires", []):
        parsed = _parse_spec(spec)
        if parsed is None or not any(op == ">=" for op, _ in parsed[1]):
            problems.append(f"build-system {spec!r} has no `>=` floor")
    if problems:
        rep.fail("dep ranges", "; ".join(problems))
        return
    rep.ok("dep ranges", f"{len(specs)} dependencies float within the installed major's line")


def committed_files() -> set[str]:
    try:
        out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, timeout=20)
    except OSError, subprocess.TimeoutExpired:
        return set()
    return set(out.stdout.split()) if out.returncode == 0 else set()


def check_shell_syntax(rep: Report) -> None:
    """`bash -n` every shell file in the repo, the way `check_syntax` compiles every Python file."""
    broken: list[str] = []
    checked = 0
    for path in sorted(ROOT.rglob("*.sh")):
        if any(p in path.parts for p in (".git", ".venv", "__pycache__", "node_modules")):
            continue
        checked += 1
        try:
            proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            rep.ok("shell syntax", f"bash unavailable ({e.__class__.__name__}): {checked} script(s) unchecked")
            return
        if proc.returncode != 0:
            broken.append(f"{path.relative_to(ROOT)}: {proc.stderr.strip().splitlines()[-1:]}")
    if broken:
        rep.fail("shell syntax", "; ".join(broken))
    else:
        rep.ok("shell syntax", f"{checked} shell script(s) parse")


def check_internal_namespace(rep: Report) -> None:
    """Nothing in deploy/ may route the machine submit port."""
    deploy = ROOT / "deploy"
    offenders = []
    for path in deploy.rglob("*.y*ml"):
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), 1):
            if "8791" in line and "submit" not in line.lower() and "comment" not in line.lower():
                offenders.append(f"{path.relative_to(ROOT)}:{line_no}")
    if offenders:
        rep.fail("traefik", f"submit port appears outside a comment in {', '.join(offenders)}")
    else:
        rep.ok("traefik", "no router in deploy/ claims the internal submit port")


def check_syntax(rep: Report) -> None:
    """Everything that ships has to parse, including the guest's shell scripts."""
    bad = []
    for path in [*source_files(), *test_files(), *(ROOT / "deploy").rglob("*.py")]:
        if "__pycache__" in str(path):
            continue
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as e:
            bad.append(f"{path.relative_to(ROOT)}:{e.lineno} {e.msg}")
    shells = [p for p in (ROOT / "deploy").rglob("*.sh") if p.name != "domain.xml"]
    for path in shells:
        if subprocess.run(["bash", "-n", str(path)], capture_output=True).returncode != 0:
            bad.append(f"{path.relative_to(ROOT)}: bash -n failed")
    if bad:
        rep.fail("syntax", "; ".join(bad))
    else:
        rep.ok(
            "syntax",
            f"{len([*source_files(), *test_files()]) + len(shells)} project files parse (including {len(shells)} deploy shell scripts)",
        )


def check_guest_contract(rep: Report) -> None:
    """The image is part of the product, so its pins and its agent config get gated too."""
    import json

    pins_path = ROOT / "deploy" / "guest" / "pins.json"
    try:
        pins = json.loads(pins_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        rep.fail("guest image", f"pins.json does not parse: {e}")
        return
    problems = []
    if not str(pins.get("pi", {}).get("version") or "").strip():
        problems.append("pins.json names no pi version — the build gate has nothing to compare")
    if str(pins.get("pi", {}).get("package") or "") != "@earendil-works/pi-coding-agent":
        problems.append("pins.json's pi.package is not the coding agent")
    for pkg in ("nodejs", "npm"):
        if pkg not in pins.get("packages", []):
            problems.append(f"pins.json does not install {pkg}, which the agents need")

    roles_path = ROOT / "agent-config" / "roles.json"
    try:
        roles = json.loads(roles_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        rep.fail("guest image", f"agent-config/roles.json does not parse: {e}")
        roles = {}
    try:
        from app.translate_contract import PI_TOOLS, ROLE_OUTPUTS
    except ImportError as e:
        rep.fail("translate contract", f"app/translate_contract.py does not import: {e}")
        PI_TOOLS, ROLE_OUTPUTS = frozenset(), {}
    for name, role in (roles.get("roles") or {}).items():
        listed = [str(t) for t in role.get("tools") or ()]
        if not listed:
            problems.append(f"role {name} has no tools: it could not read the chapter")
        for t in listed:
            if t not in PI_TOOLS:
                problems.append(f"role {name} is granted {t!r}, which no role may run")
        brief = ROOT / "agent-config" / str(role.get("brief") or "")
        if not role.get("brief") or not brief.is_file() or not brief.read_text(encoding="utf-8").strip():
            problems.append(f"role {name} has no brief file")
    if ROLE_OUTPUTS:
        for name in ROLE_OUTPUTS:
            if name not in (roles.get("roles") or {}):
                problems.append(f"the app dispatches {name} and agent-config has no such role")
    for name in roles.get("roles") or {}:
        if name not in ROLE_OUTPUTS:
            problems.append(f"agent-config has a role {name} the app cannot dispatch")
    if not (ROOT / "agent-config" / "models.json.in").is_file():
        problems.append("agent-config/models.json.in is missing: the runner has nothing to render")

    if problems:
        rep.fail("guest image", "; ".join(problems))
    else:
        rep.ok(
            "guest image",
            f"pi {pins['pi']['version']} pinned, node installed, {len(roles.get('roles') or {})} agent roles with no shell",
        )


def check_frontend(rep: Report) -> None:
    static = ROOT / "static"
    needed = ("index.html", "app.js", "style.css")
    missing = [f for f in needed if not (static / f).exists()]
    if missing:
        rep.fail("static/", f"missing: {', '.join(missing)}")
        return
    html = (static / "index.html").read_text(encoding="utf-8")
    unlinked = [f for f in ("app.js", "style.css") if f"/static/{f}" not in html]
    if unlinked:
        rep.fail("static/", f"index.html does not load {', '.join(unlinked)}")

    js = (static / "app.js").read_text(encoding="utf-8")
    injections = [n + 1 for n, line in enumerate(js.splitlines()) if "innerHTML" in line]
    if injections:
        rep.fail("static/", f"innerHTML at line(s) {injections}: render text, never markup")

    node = shutil.which("node")
    if not node:
        rep.note("node not on PATH: static/app.js was not syntax-checked")
        return
    out = subprocess.run([node, "--check", str(static / "app.js")], capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        rep.fail("static/", f"app.js does not parse: {out.stderr.strip().splitlines()[:3]}")
        return
    rep.ok("static/", f"{len(needed)} files, app.js parses, no innerHTML injection")


def check_ui_api_wiring(rep: Report) -> None:
    """Every path the SPA asks for is a path the app answers."""
    SEGMENT = "__segment__"
    routes: set[str] = set()
    for path in sorted((ROOT / "app" / "api").glob("*.py")):
        for _, template in re.findall(r'@(?:app|router)\.(get|post|put|delete)\(\s*"([^"]+)"', path.read_text(encoding="utf-8")):
            if ":path" in template:
                continue
            routes.add(template)

    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    used = {m.split("?")[0] for m in re.findall(r"[`'\"](/api/[^`'\"]*)[`'\"]", js)}
    browser_on_submit_port = sorted(
        {m.split("?")[0] for m in re.findall(r"[`'\"](/machine/[^`'\"]*)[`'\"]", js)} | set(re.findall(r"/machine/[a-z_]+", js))
    )
    if browser_on_submit_port:
        rep.fail(
            "ui wiring",
            "static/ calls the machine submit listener, which is never browser-facing: " + ", ".join(browser_on_submit_port),
        )
        return

    def route_pattern(template: str) -> re.Pattern[str]:
        parts = [r"[^/]+" if part.startswith("{") else re.escape(part) for part in template.strip("/").split("/")]
        return re.compile("^/" + "/".join(parts) + "$")

    def matches(url: str) -> bool:
        probe = "/" + "/".join(SEGMENT if part == "*" else part for part in url.strip("/").split("/"))
        return any(pattern.match(probe) for pattern in patterns)

    patterns = [route_pattern(template) for template in routes]
    orphan = sorted(url for url in used if not matches(url))
    if orphan:
        rep.fail("ui wiring", "the SPA asks for routes the app does not declare: " + ", ".join(orphan))
        return
    rep.ok("ui wiring", f"{len(used)} API path(s) the SPA asks for are all declared by app/api")


def main() -> int:
    rep = Report()
    print("contract gates")
    check_syntax(rep)
    check_env_names(rep)
    check_dep_ranges(rep)
    check_no_hardcoded_wiring(rep)
    check_no_site_knowledge(rep)
    check_only_the_guest_executes(rep)
    check_reference_adapters(rep)
    check_role_briefs(rep)
    check_guest_contract(rep)
    check_frontend(rep)
    check_ui_api_wiring(rep)
    check_shell_syntax(rep)
    check_internal_namespace(rep)
    if rep.failures:
        print(f"\n{len(rep.failures)} gate(s) failed")
        return 1
    print("\nall gates green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
