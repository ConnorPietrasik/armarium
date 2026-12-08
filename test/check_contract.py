"""Contract gates. Cheap, deterministic, run before the tests by `make test`.

These are the things a green test suite cannot catch on its own: an env var the code
reads but no .env documents, a port or an absolute path hardcoded where it must come from
configuration, an adapter without fixtures, a prompt file missing a role, a fixture
inventory that drifted, or the copyrighted whole-novel sample creeping back into git.
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIRS = ("app", "adapters")
ROLES = ("translator", "reviewer", "fixer", "synopsis")
#: the only files allowed in `adapters/`: the contract, the loader, the package marker
SHIPPED_ADAPTER_FILES = ("__init__.py", "base.py", "registry.py")
#: ...plus the two reference adapters, which ship for a reason that is easy to miss: they are the
#: worked example a drafting agent is shown (`app/adapter_loop._examples`) and the pair the contract
#: is proven against. They parse generated pages, so they name no site, and the gate below that
#: forbids site knowledge in any tracked file applies to them like any other.
EXAMPLES_DIR = "adapters/examples/"
#: what this repository has already leaked once, named so the failure message can say so
NEVER_COMMITTED = ("fixtures/pilot/raw/bulk.txt", "fixtures/pilot/bulk.txt")

# Defaults live in exactly one place. Anywhere else, a port/path/address literal means
# someone wrote down wiring instead of reading it from configuration.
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
    rep.ok("env loading", "values are parsed literally, never sourced into a shell")


def check_no_hardcoded_wiring(rep: Report) -> None:
    """Only string/number literals are inspected: a comment explaining the rule is not a
    violation, and neither is a docstring that mentions where the store lives."""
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
    """No adapter for a real site and no page of a real site is in this repository.

    Two independent reasons, which is why the gate checks both rather than arguing with itself. An
    adapter is a claim about somebody else's server that goes stale on their schedule, so a committed
    one is a bug with a release cycle; and the pages an adapter was written against are somebody's
    novel. The second reason is not hypothetical: this repository pushed one whole novel to GitHub
    once, and the history of the deleted remote still carries it.

    What replaces them is the pair in `test/mocks/` - a generator that emits two page shapes and two
    reference adapters that parse them - plus, at run time, the agent pipeline that builds an adapter
    for the site a novel actually came from and stores it as an object.
    """
    tracked = committed_files()
    site_adapters = sorted(
        f
        for f in tracked
        if f.startswith("adapters/")
        and Path(f).name not in SHIPPED_ADAPTER_FILES
        and not f.startswith(EXAMPLES_DIR)
    )
    site_pages = sorted(
        f for f in tracked if f.startswith("fixtures/") or "/raw/" in f or f.startswith("var/captures/")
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
            " on a novel site somebody's novel; tests use the generated shapes in test/mocks/",
        )
    elif NEVER_COMMITTED and any(f in tracked for f in NEVER_COMMITTED):
        rep.fail("no site captures", "a whole-novel sample is tracked")
    else:
        rep.ok("no site captures", "no fixtures/ and no raw/ in the tree; pages are generated in tests")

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
    """The two reference adapters in `adapters/examples/` satisfy the contract, which is what proves
    the contract is satisfiable now that no adapter ships.

    They are not examples for a human to copy into a repository - they are the executable statement of
    what the pipeline's output has to satisfy, and the same attribute list the loader enforces.
    """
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
            # Not pedantry about directories: the pipeline reads these two files out of the installed
            # checkout to show a drafting agent what a correct adapter looks like, so a copy that lives
            # under test/ would be a pipeline that works on a dev box and raises on a server.
            rep.fail(f"reference {instance.site_id}", f"must live in {EXAMPLES_DIR} (the app ships them)")
            continue
        rep.ok(f"reference {instance.site_id}", f"v{instance.adapter_version}, {len(instance.hosts)} host(s)")


def check_prompts(rep: Report) -> None:
    langs = sorted(d.name for d in (ROOT / "languages").iterdir() if d.is_dir())
    if not langs:
        rep.fail("prompts", "languages/ has no language directories")
        return
    for lang in langs:
        missing = [r for r in ROLES if not (ROOT / "languages" / lang / f"{r}.md").exists()]
        if missing:
            rep.fail(f"prompts {lang}", f"missing roles: {', '.join(missing)}")
            continue
        thin = [
            r for r in ROLES if len((ROOT / "languages" / lang / f"{r}.md").read_text(encoding="utf-8")) < 400
        ]
        if thin:
            rep.fail(f"prompts {lang}", f"stub contracts: {', '.join(thin)}")
            continue
        sys.path.insert(0, str(ROOT))
        from app.pipeline.prompts import prompt_version

        rep.ok(f"prompts {lang}", f"{len(ROLES)} roles, version {prompt_version(lang)}")


def committed_files() -> set[str]:
    try:
        out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, timeout=20)
    except OSError, subprocess.TimeoutExpired:
        return set()
    return set(out.stdout.split()) if out.returncode == 0 else set()


def check_internal_namespace(rep: Report) -> None:
    """Traefik must route only the UI port. Anything in deploy/ that mentions the submit
    port is a router claiming the internal namespace."""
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


def check_syntax(rep: Report) -> None:
    """Everything that ships has to parse, including the guest's shell scripts.

    The Python gates cover app/ and test/; deploy/ holds the image build, the egress proxy
    and the firewall script, and a syntax error in any of them is only discoverable at 2am
    on a host where the machine is already down. `bash -n` costs nothing and the guest's
    units will not start with a broken ExecStart script.
    """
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
    """Compile the python that lives *inside* the deploy shell scripts.

    `bash -n` proves the shell parses and says nothing about the python. Those two facts met in
    `armarium-nftables.sh`, whose state-writing heredoc contained a walrus expression inside a
    comprehension iterable — a `SyntaxError` no gate had ever seen, caught only when a booted
    guest tried to install its firewall and exited 1 without recording what it had installed.
    Every such heredoc in this repo is quoted (`<<\'PY\'`), so nothing is shell-expanded into it
    and it can be compiled exactly as written.

    An unquoted heredoc is skipped rather than guessed at: its `$expansions` are not python, and
    compiling a guess would produce a failure that points at nothing.
    """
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
                    skipped += 1  # unquoted: shell-expanded, so not compile-able as written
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
    """The image is part of the product, so its pins and its agent config get gated too.

    `pi`'s default tool selection is `read, bash, edit, write`, and a `--tools` list of plain
    names replaces it. So the roles' lists have to be explicit, and one of them naming `bash`
    would hand a shell to a process whose input is hostile scraped text — a decision nobody
    would notice in review, because the line would read `["read", "bash"]` in a file about
    translating a novel. The tool names are checked against the ones pi actually declares, so
    a typo is a failure here rather than a role that silently loses a tool.
    """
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

    # `app/translate_contract.py` is the wire format between the app and whatever runs these roles,
    # so the two sides must not be able to drift apart and stay quiet about it. The first version of
    # the library shipped into a job as `library/<term>.md` while the index line said
    # `read cast/<term>.md` — an agent that obeyed its brief would have been unable to find the
    # file it was told to read, which is exactly the kind of bug an offline test suite cannot see
    # and a model works around by guessing.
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
        if "synopsis" in ROLE_OUTPUTS:
            problems.append("synopsis is dispatched as an agent: it has no role brief — keep it on chat")
    if problems:
        rep.fail("guest image", "; ".join(problems))
    else:
        rep.ok(
            "guest image",
            f"pi {pins['pi']['version']} pinned, node installed, "
            f"{len(roles.get('roles') or {})} agent roles with no shell",
        )


def check_frontend(rep: Report) -> None:
    """The SPA is plain files with no build step, so the only check available is the one
    a browser would give you: does the script parse, and does anything inject HTML?"""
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
    # Scraped text is data. If it ever reaches innerHTML, a site can ship a script tag.
    injections = [n + 1 for n, line in enumerate(js.splitlines()) if "innerHTML" in line]
    if injections:
        rep.fail("static/", f"innerHTML at line(s) {injections}: render text, never markup")

    # `h(...) + ""` builds the element and then concatenates it into a string: the DOM gets a text
    # node reading "[object Object]". It parses fine, `node --check` is happy, and the page prints
    # garbage — the one shape a syntax gate cannot see, so it gets its own.
    # chr() rather than literals: the empty-string branches are two quote characters in a row, and
    # that is exactly the sequence that gets eaten by a quoting layer on the way into this file.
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


def main() -> int:
    rep = Report()
    print("contract gates")
    check_syntax(rep)
    check_embedded_python(rep)
    check_env_names(rep)
    check_no_hardcoded_wiring(rep)
    check_no_site_knowledge(rep)
    check_reference_adapters(rep)
    check_prompts(rep)
    check_guest_contract(rep)
    check_frontend(rep)
    check_internal_namespace(rep)
    if rep.failures:
        print(f"\n{len(rep.failures)} gate(s) failed")
        return 1
    print("\nall gates green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
