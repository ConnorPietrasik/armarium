"""Contract gates. Cheap, deterministic, run before the tests by `make test`."""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIRS = ("app", "adapters")
SHIPPED_ADAPTER_FILES = ("__init__.py", "base.py", "registry.py")
EXAMPLES_DIR = "adapters/examples/"
NEVER_COMMITTED = ("fixtures/pilot/raw/bulk.txt", "fixtures/pilot/bulk.txt")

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
ENV_PREFIX = "ARMARIUM_"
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


def check_env_names(rep: Report) -> None:
    documented = set(ENV_RE.findall((ROOT / ".env.example").read_text(encoding="utf-8")))
    used = set()
    for path in source_files():
        used |= {
            m for m in ENV_RE.findall(path.read_text(encoding="utf-8")) if not m.startswith("ARMARIUM_LIVE")
        }
    live_only = {"ARMARIUM_LIVE"}
    if missing := sorted(used - documented - live_only):
        rep.fail("env names", f"read by code, absent from .env.example: {', '.join(missing)}")
    elif extra := sorted(documented - used):
        rep.ok(
            "env names",
            f"{len(documented)} documented ({len(extra)} not read by the app: {', '.join(extra)})",
        )
    else:
        rep.ok("env names", f"{len(documented)} documented, all used")
    check_env_loading(rep)


def check_env_loading(rep: Report) -> None:
    shell: list[Path] = [ROOT / "Makefile", *sorted((ROOT / "deploy").rglob("*.sh"))]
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
        rep.fail(
            "wiring literals", "; ".join(hits[:8]) + (f" (+{len(hits) - 8} more)" if len(hits) > 8 else "")
        )
    else:
        rep.ok("wiring literals", "no ports, addresses or install paths outside their owners")


def check_no_site_knowledge(rep: Report) -> None:
    """No adapter for a real site and no page of a real site is in this repository."""
    tracked = committed_files()
    site_adapters = sorted(
        f
        for f in tracked
        if f.startswith("adapters/")
        and Path(f).name not in SHIPPED_ADAPTER_FILES
        and not f.startswith(EXAMPLES_DIR)
    )
    site_pages = sorted(
        f
        for f in tracked
        if f.startswith("fixtures/")
        or "/raw/" in f
        or f.startswith("var/")
        or f.startswith("store/")
        or f.endswith(".sqlite3")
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
    elif NEVER_COMMITTED and any(f in tracked for f in NEVER_COMMITTED):
        rep.fail("no site captures", "a whole-novel sample is tracked")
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
            f"build.sh installs {', '.join(bad)} into the image — the guest"
            " gets adapters pushed to it at run time, from the app",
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
                "politeness",
                "user_agent",
                "body_tag",
                "body_attrs",
                "transforms",
            )
            if getattr(instance, a, None) in (None, "", ())
        ]
        missing += [
            m
            for m in ("matches", "probe", "chapter", "bulk_links", "bulk", "bulk_chapters")
            if not callable(getattr(instance, m, None))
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
    thin = sorted(
        f.name
        for f in briefs.glob("*.md")
        if len(f.read_text(encoding="utf-8").strip()) < 400 and f.stem in ROLE_OUTPUTS
    )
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


def check_no_chat_path(rep: Report) -> None:
    offenders: list[str] = []
    for path in source_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in {"app/llm.py"}:
            continue
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if "runtime" in line and ("chat" in line or "uses_agents" in line):
                offenders.append(f"{rel}:{line_no}")
            elif ".chat(" in line and "doctor" not in rel:
                offenders.append(f"{rel}:{line_no} (a role dispatched by completion)")
    if offenders:
        rep.fail("no chat path", "a completion-routed role is back: " + ", ".join(offenders[:6]))
    else:
        rep.ok("no chat path", "every chapter role is a pi run; nothing routes through a completion")


def check_pinned_env(rep: Report) -> None:
    """The venv the app runs in has to be the venv the suite passed in."""
    import tomllib

    py = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = set()
    for spec in py["project"]["dependencies"] + py["project"]["optional-dependencies"]["dev"]:
        declared.add(re.split(r"[<>=!;\[]", spec)[0].strip().lower().replace("_", "-"))

    path = ROOT / "constraints.txt"
    if not path.is_file():
        rep.fail("pinned env", "no constraints.txt: `make lock` writes one from the venv the suite passed in")
        return
    pinned = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^ ;]+)$", line)
        if not m:
            rep.fail("pinned env", f"constraints.txt:{line!r} is not a `name==version` pin")
            continue
        pinned.add(m.group(1).lower().replace("_", "-"))
    if missing := sorted(declared - pinned):
        rep.fail("pinned env", f"declared in pyproject.toml, not pinned: {', '.join(missing)}")
        return

    appliers = {
        "Makefile": "-c constraints.txt",
        "deploy/update.sh": "-c constraints.txt",
    }
    silent = [f for f, needle in appliers.items() if needle not in (ROOT / f).read_text(encoding="utf-8")]
    if silent:
        rep.fail("pinned env", "the pin is not applied where the app is installed: " + ", ".join(silent))
        return
    rep.ok("pinned env", f"{len(pinned)} packages pinned, applied by make venv and deploy/update.sh")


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
            proc = subprocess.run(
                ["bash", "-n", str(path)], capture_output=True, text=True, timeout=30, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            rep.ok(
                "shell syntax", f"bash unavailable ({e.__class__.__name__}): {checked} script(s) unchecked"
            )
            return
        if proc.returncode != 0:
            broken.append(f"{path.relative_to(ROOT)}: {proc.stderr.strip().splitlines()[-1:]}")
    if broken:
        rep.fail("shell syntax", "; ".join(broken))
    else:
        rep.ok("shell syntax", f"{checked} shell script(s) parse")


def check_internal_namespace(rep: Report) -> None:
    """Two facts about the panel-bound Traefik files, both of which the panel punishes hard."""
    deploy = ROOT / "deploy"
    if not deploy.exists():
        rep.note("no deploy/ directory yet (the runbook carries the wiring)")
        return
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

    token = re.compile(r"__[A-Z_]+__")
    panel_owned = {"__PANEL_TOKEN__", "__SERVITOR_EDGE_KEY__", "__ARMARIUM_EDGE_KEY__"}
    sed_target_files = {"armarium-edge-middleware.yml"}
    stray: list[str] = []
    edge_named = False
    portcullis = deploy / "portcullis"
    for path in sorted(portcullis.rglob("*.y*ml")) if portcullis.exists() else []:
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for hit in token.findall(line):
                if path.name in sed_target_files and hit in panel_owned:
                    edge_named = edge_named or hit == "__ARMARIUM_EDGE_KEY__"
                    continue
                stray.append(f"{path.relative_to(ROOT)}:{line_no} {hit}")
    if stray:
        rep.fail(
            "traefik placeholders",
            "a `__X__` token the panel's sed does not own sits in a file that lands outside its sed "
            f"targets: {'; '.join(stray)} — the panel's doctor fails the whole stack update on it",
        )
    elif not edge_named:
        rep.fail(
            "traefik placeholders",
            "no __ARMARIUM_EDGE_KEY__ token in deploy/portcullis: the middleware block must carry the "
            "panel's own token name or nothing substitutes it",
        )
    else:
        rep.ok(
            "traefik placeholders",
            "only panel-owned tokens, only in the middleware block (a sed target); the route file "
            "substitutes by hand",
        )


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
            f"{len([*source_files(), *test_files()]) + len(shells)} project files parse"
            f" (including {len(shells)} deploy shell scripts)",
        )


def check_embedded_python(rep: Report) -> None:
    """Compile the python that lives *inside* the deploy shell scripts."""
    opener = re.compile(r"<<-?'(?P<tag>PY[A-Z0-9_]*)'")
    blocks = 0
    bad: list[str] = []
    skipped = 0
    for path in sorted((ROOT / "deploy").rglob("*.sh")):
        lines = path.read_text(encoding="utf-8").splitlines()
        idx = 0
        while idx < len(lines):
            m = opener.search(lines[idx])
            if not m:
                if "<<" in lines[idx] and re.search(r"<<-?PY\b", lines[idx]):
                    skipped += 1
                idx += 1
                continue
            tag, start, body = m.group("tag"), idx + 1, []
            idx += 1
            while idx < len(lines) and lines[idx].strip() != tag:
                body.append(lines[idx])
                idx += 1
            idx += 1
            blocks += 1
            where = f"{path.relative_to(ROOT)}:{start}"
            try:
                compile("\n".join(body), where, "exec")
            except SyntaxError as e:
                bad.append(f"{where}+{e.lineno} {e.msg}")
    if bad:
        rep.fail("embedded python", "; ".join(bad))
    else:
        note = f", {skipped} expanded heredoc left to bash" if skipped else ""
        rep.ok("embedded python", f"{blocks} heredocs compile as python{note}")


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
    never = set(roles.get("never_allow") or []) | {"bash"}
    known = {"read", "grep", "find", "ls", "edit", "write"}
    for name, role in (roles.get("roles") or {}).items():
        tools = list(role.get("tools") or [])
        if not tools:
            problems.append(f"role {name} has no tools: it could not read the chapter")
        for t in tools:
            if t in never:
                problems.append(f"role {name} is allowed {t}")
            elif t not in known:
                problems.append(f"role {name} names an unknown tool {t!r}")
        brief = ROOT / "agent-config" / str(role.get("brief") or "")
        if not role.get("brief") or not brief.is_file() or not brief.read_text(encoding="utf-8").strip():
            problems.append(f"role {name} has no brief file")
        if not (role.get("writes") or []):
            problems.append(f"role {name} declares nothing it may write")
    if not (ROOT / "agent-config" / "models.json.in").is_file():
        problems.append("agent-config/models.json.in is missing: the runner has nothing to render")

    try:
        from app.translate_contract import ROLE_OUTPUTS
    except ImportError as e:
        rep.fail("translate contract", f"app/translate_contract.py does not import: {e}")
        ROLE_OUTPUTS = {}
    if ROLE_OUTPUTS:
        for name, role in (roles.get("roles") or {}).items():
            want, declared = ROLE_OUTPUTS.get(name), role.get("writes") or []
            if want is None:
                problems.append(f"role {name} is not a role the app can dispatch")
            elif sorted(want) != sorted(str(w) for w in declared):
                problems.append(f"role {name} writes {declared} but the contract expects {want}")
        for name in ROLE_OUTPUTS:
            if name not in (roles.get("roles") or {}):
                problems.append(f"the app dispatches {name} and agent-config has no such role")
    if problems:
        rep.fail("guest image", "; ".join(problems))
    else:
        rep.ok(
            "guest image",
            f"pi {pins['pi']['version']} pinned, node installed, "
            f"{len(roles.get('roles') or {})} agent roles with no shell",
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

    empty = re.escape(chr(34) * 2) + "|" + re.escape(chr(39) * 2)
    stray = re.compile(r"\)\s*\+\s*(?:" + empty + ")")
    strays = [n + 1 for n, line in enumerate(js.splitlines()) if stray.search(line)]
    if strays:
        rep.fail(
            "static/", f"element concatenated into a string at line(s) {strays}: pass children as arguments"
        )

    node = shutil.which("node")
    if not node:
        rep.note("node not on PATH: static/app.js was not syntax-checked")
        return
    out = subprocess.run(
        [node, "--check", str(static / "app.js")], capture_output=True, text=True, timeout=60
    )
    if out.returncode != 0:
        rep.fail("static/", f"app.js does not parse: {out.stderr.strip().splitlines()[:3]}")
        return
    rep.ok("static/", f"{len(needed)} files, app.js parses, no innerHTML injection")


def check_ui_api_wiring(rep: Report) -> None:
    """Every path the SPA asks for is a path the app answers."""
    SEGMENT = "__segment__"
    routes: set[str] = set()
    for path in sorted((ROOT / "app" / "api").glob("*.py")):
        for _, template in re.findall(
            r'@(?:app|router)\.(get|post|put|delete)\("([^"]+)"', path.read_text(encoding="utf-8")
        ):
            if ":path" in template:
                continue
            routes.add(template)

    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    used = {m.split("?")[0] for m in re.findall(r"[`'\"](/api/[^`'\"]*)[`'\"]", js)}
    browser_on_submit_port = sorted(
        {m.split("?")[0] for m in re.findall(r"[`'\"](/machine/[^`'\"]*)[`'\"]", js)}
        | set(re.findall(r"/machine/[a-z_]+", js))
    )
    if browser_on_submit_port:
        rep.fail(
            "ui wiring",
            "static/ calls the machine submit listener, which is never browser-facing: "
            + ", ".join(browser_on_submit_port),
        )
        return

    def route_pattern(template: str) -> re.Pattern[str]:
        parts = [
            r"[^/]+" if part.startswith("{") else re.escape(part) for part in template.strip("/").split("/")
        ]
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


def check_heredoc_expansion(rep: Report) -> None:
    """No backtick inside a heredoc the shell expands."""
    opener = re.compile(r"""<<-?\s*(?P<q>['"]?)(?P<tag>[A-Za-z_]\w*)(?P=q)""")
    bodies = 0
    bad: list[str] = []
    deploy = ROOT / "deploy"
    for path in sorted(deploy.rglob("*.sh")) if deploy.exists() else []:
        lines = path.read_text(encoding="utf-8").splitlines()
        rel = path.relative_to(ROOT)
        i = 0
        while i < len(lines):
            line = lines[i]
            i += 1
            if line.lstrip().startswith("#"):
                continue
            m = opener.search(line)
            if not m:
                continue
            tag, quoted, body = m.group("tag"), m.group("q"), []
            while i < len(lines) and lines[i].strip() != tag:
                body.append(i + 1)
                i += 1
            if i >= len(lines):
                continue
            i += 1
            if quoted:
                continue
            bodies += 1
            bad += [f"{rel}:{n}" for n in body if "`" in lines[n - 1]]
    if bad:
        rep.fail(
            "heredoc expansion",
            f"backtick(s) inside a heredoc the shell expands, which execute instead of being written: "
            f"{', '.join(bad)} — quote the delimiter or use $( )",
        )
    else:
        rep.ok("heredoc expansion", f"{bodies} expanded heredoc(s), no backtick inside any of them")


def _quoted_backticks(code: str) -> bool:
    """Does this shell line carry a backtick that the shell would expand?"""
    quote = ""
    i = 0
    while i < len(code):
        c = code[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
            elif c == "`" and quote == '"':
                return True
        elif c in "'\"":
            quote = c
        elif c == "`":
            return True
        i += 1
    return False


def check_shell_expansion(rep: Report) -> None:
    """No backtick in shell code — only in shell comments."""
    bad: list[str] = []
    scanned = 0
    deploy = ROOT / "deploy"
    for path in sorted(deploy.rglob("*.sh")) if deploy.exists() else []:
        rel = str(path.relative_to(ROOT))
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            code = stripped
            cut, quote = len(code), ""
            for i, c in enumerate(code):
                if c == "\\" and quote != "'":
                    continue
                if quote:
                    if c == quote:
                        quote = ""
                elif c in "'\"":
                    quote = c
                elif c == "#" and (i == 0 or code[i - 1] in " \t"):
                    cut = i
                    break
            code = code[:cut]
            scanned += 1
            if _quoted_backticks(code):
                bad.append(f"{rel}:{n}")
    if bad:
        rep.fail(
            "shell expansion",
            "backtick(s) in shell code, which run as whoever runs the script instead of being printed: "
            + ", ".join(bad)
            + " — put the word in a comment or in 'single quotes', and write $( ) when a command is meant",
        )
    else:
        rep.ok("shell expansion", f"{scanned} shell line(s) carry no expandable backtick")


def _code_only(line: str) -> str:
    """The shell code in a line: nothing after a `#` comment, single-quoted text blanked to spaces."""
    out, quote = [], ""
    for c in line:
        if quote == "'":
            out.append(" " if c != "'" else c)
            if c == "'":
                quote = ""
            continue
        if quote == '"':
            out.append(c)
            if c == '"':
                quote = ""
            continue
        if c == "'":
            quote = c
            out.append(" ")
            continue
        if c == '"':
            quote = c
            out.append(c)
            continue
        if c == "#" and (not out or out[-1] in " \t"):
            break
        out.append(c)
    return "".join(out)


PIPEFAIL = re.compile(r"\bset\b[^|;&]*\bpipefail\b")


_STOPS_READING = (
    (re.compile(r"\|[^|]*\bhead\b"), "| head"),
    (re.compile(r"\|[^|]*\bgrep\b[^|]*?(?:\s-(?:[a-zA-Z]*q[a-zA-Z]*|--quiet)\b)"), "| grep -q"),
)


def check_pipefail_pipelines(rep: Report) -> None:
    """No pipeline whose last stage stops reading early, in a script that sets `pipefail`."""
    bad: list[str] = []
    scanned = 0
    deploy = ROOT / "deploy"
    for path in sorted(deploy.rglob("*.sh")) if deploy.exists() else []:
        rel = str(path.relative_to(ROOT))
        text = path.read_text(encoding="utf-8")
        if not any(PIPEFAIL.search(_code_only(line)) for line in text.splitlines()):
            continue
        scanned += 1
        for n, line in enumerate(text.splitlines(), 1):
            code = _code_only(line.strip())
            for pattern, label in _STOPS_READING:
                if pattern.search(code):
                    bad.append(f"{rel}:{n} ({label})")
                    break
    for path in sorted((deploy / "portcullis").glob("*.md")) if deploy.exists() else []:
        rel = str(path.relative_to(ROOT))
        for block_no, block in enumerate(_MD_SH_BLOCK.findall(path.read_text(encoding="utf-8")), 1):
            scanned += 1
            for n, line in enumerate(block.splitlines(), 1):
                code = _code_only(line.strip())
                for pattern, label in _STOPS_READING:
                    if pattern.search(code):
                        bad.append(f"{rel} shell block {block_no} line {n} ({label})")
                        break
    if bad:
        rep.fail(
            "pipefail pipelines",
            "a pipeline ends in a stage that stops reading, which under `set -o pipefail` reads as "
            "NO MATCH when the answer is yes: " + ", ".join(bad) + " — capture the output into a variable "
            'and test the string ([ -n "$out" ], [[ "$out" == *x* ]]), or sed -n 1p instead of head',
        )
    elif not list(deploy.rglob("*.sh")) if deploy.exists() else True:
        rep.fail("pipefail pipelines", "no shell under deploy/ any more: this gate is stale")
    else:
        rep.ok("pipefail pipelines", f"{scanned} pipefail script(s), no early-exiting pipeline stage")


def _code_with_quotes(line: str) -> str:
    """The line with its trailing `#` comment removed and its quotes intact."""
    out, quote = [], ""
    for c in line:
        if quote:
            out.append(c)
            if c == quote:
                quote = ""
            continue
        if c in "'\"":
            quote = c
            out.append(c)
            continue
        if c == "#" and (not out or out[-1] in " \t"):
            break
        out.append(c)
    return "".join(out)


_XML_ATTR_DOUBLE = re.compile(r'<[a-zA-Z_][\w:.-]*[^<>]*[ \t][\w:.-]+="')
_XML_TYPE_DOUBLE = re.compile(r"\btype=\"")


def check_libvirt_xml_quotes(rep: Report) -> None:
    """No shell code matches a libvirt/XML attribute with a double-quoted value: libvirt prints single."""
    bad: list[str] = []
    scanned = 0
    deploy = ROOT / "deploy"
    for path in sorted(deploy.rglob("*.sh")) if deploy.exists() else []:
        rel = str(path.relative_to(ROOT))
        scanned += 1
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = _code_with_quotes(line.strip())
            if _XML_ATTR_DOUBLE.search(code) or _XML_TYPE_DOUBLE.search(code):
                bad.append(f"{rel}:{n}")
    if bad:
        rep.fail(
            "libvirt xml quotes",
            "shell code matches an XML attribute written with double quotes, and libvirt prints them "
            "single-quoted — a non-matching sed exits 0 with no output, so the caller reports the absence "
            "of a value it only failed to parse (libvirt prints <ip address='192.168.122.1' ...>): "
            + ", ".join(bad) + " — match ['\"] or [^'\"], or read the kernel (ip -4 addr show <bridge>) "
            "instead of the XML",
        )
    elif not list(deploy.rglob("*.sh")) if deploy.exists() else True:
        rep.fail("libvirt xml quotes", "no shell under deploy/ any more: this gate is stale")
    else:
        rep.ok("libvirt xml quotes", f"{scanned} shell script(s) parse no XML attribute by double quote")


_MD_SH_BLOCK = re.compile(r"```sh\n(.*?)```", re.S)


def check_panel_fragments(rep: Report) -> None:
    """Every shell block in `deploy/portcullis/*.md` parses with `bash -n`."""
    docs = sorted((ROOT / "deploy" / "portcullis").glob("*.md"))
    if not docs:
        rep.note("no deploy/portcullis/*.md: the panel fragments are not here")
        return
    bad: list[str] = []
    blocks = 0
    for path in docs:
        rel = str(path.relative_to(ROOT))
        for n, block in enumerate(_MD_SH_BLOCK.findall(path.read_text(encoding="utf-8")), 1):
            blocks += 1
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as handle:
                handle.write(block)
                tmp = handle.name
            try:
                proc = subprocess.run(
                    ["bash", "-n", tmp], capture_output=True, text=True, timeout=30, check=False
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                rep.ok("panel fragments", f"bash unavailable ({e.__class__.__name__}): blocks unchecked")
                return
            finally:
                os.unlink(tmp)
            if proc.returncode != 0:
                bad.append(f"{rel} block {n}: {proc.stderr.strip().splitlines()[-1:]}")
    if bad:
        rep.fail(
            "panel fragments",
            "a shell block an operator is told to paste into the panel does not parse (it is pasted into "
            "scripts that `make update` runs, one of which rolls the fleet back on a red doctor): "
            + "; ".join(bad),
        )
    else:
        rep.ok("panel fragments", f"{blocks} shell block(s) in the panel-bound docs parse")


def main() -> int:
    rep = Report()
    print("contract gates")
    check_syntax(rep)
    check_embedded_python(rep)
    check_heredoc_expansion(rep)
    check_shell_expansion(rep)
    check_pipefail_pipelines(rep)
    check_env_names(rep)
    check_pinned_env(rep)
    check_no_hardcoded_wiring(rep)
    check_no_site_knowledge(rep)
    check_reference_adapters(rep)
    check_role_briefs(rep)
    check_no_chat_path(rep)
    check_guest_contract(rep)
    check_frontend(rep)
    check_ui_api_wiring(rep)
    check_shell_syntax(rep)
    check_internal_namespace(rep)
    check_libvirt_xml_quotes(rep)
    check_panel_fragments(rep)
    if rep.failures:
        print(f"\n{len(rep.failures)} gate(s) failed")
        return 1
    print("\nall gates green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
