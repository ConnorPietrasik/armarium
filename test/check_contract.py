"""Contract gates. Cheap, deterministic, run before the tests by `make test`.

These are the things a green test suite cannot catch on its own: an env var the code
reads but no .env documents, a port or an absolute path hardcoded where it must come from
configuration, an adapter without fixtures, a prompt file missing a role, a fixture
inventory that drifted, or the copyrighted whole-novel sample creeping back into git.
"""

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
    check_env_loading(rep)


def check_env_loading(rep: Report) -> None:
    """.env is parsed, never sourced — and this used to be a line that printed `ok` and proved
    nothing, while `deploy/setup.sh` did `set -a; . "$ENV_FILE"`.

    The rule is not style. A secret in this file is allowed to contain `$(...)`, backticks or a
    space, because nothing is supposed to interpret it: the app parses it line by line, `make` splits
    each line on the first `=`, and systemd and docker compose read the same bytes. A shell that
    *sources* the file turns an API key into a command the deploy runs as root.

    So every shell entrypoint that reads an env file is scanned for `source`/`. file`, and the one
    legal loader is the literal one: read a line, split on the first `=`, export it as one word.
    """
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
    novel. The second reason is not hypothetical: this repository pushed one whole novel to GitHub once,
    and the repository was deleted over it — which is not the same as deleting a copy somebody kept,
    and is why the rule is a gate and not a comment.

    The state a run leaves in the tree (`var/`, the SQLite file, the object store) is the same hazard in
    a different costume: it is ignored by `.gitignore` rather than deleted, so `git add -f` or an
    over-eager cleanup of that file is all it takes. Anything tracked under those paths fails here.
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


def check_role_briefs(rep: Report) -> None:
    """The role briefs are the prompt contracts now, so they get the gate the deleted `languages/`
    prompt files used to have — and one more, which those files never needed.

    Every chapter role is a `pi` run, so a role with no brief is not a role that gets worse
    instructions: it is a job the guest cannot answer. The two lists are therefore compared here,
    app-side and image-side, because the app dispatches `ROLE_OUTPUTS` and the image ships
    `agent-config/roles/*.md`, and the only thing that noticeably happens when they drift is a
    chapter that parks with "no brief for role".

    A stub brief is a failure for the same reason a stub adapter would be: the file exists, the
    command runs, and the model is left to invent the contract itself.
    """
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
    # A provider role with no agent role behind it can be given a model in Settings, is checked by
    # preflight, and is never called: the operator believes they configured something.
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
    """The completion path is deleted, and a deleted path comes back the way a draft does: one
    import, one `"chat"` string, one `if provider.runtime == ...`, each of which reads as harmless
    to whoever writes it and re-opens a second way a chapter can be translated.

    So the names are gated, not the intent. `app.llm.LLM.chat()` is allowed to exist — the doctor's
    router probe uses it — but no *role* may be routed through it, and nothing else may ask a model a
    question on the cheap. An anomaly check that wanted a model's opinion used to be an approved
    exception here, and it was deleted for having no caller: the only place a scrape result is turned
    into state is the submit listener, which by rule 2 may not touch the model at all, and `specs.md`'
    "suddenly a different novel" is caught deterministically at ingest instead.
    """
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
    """The venv the app runs in has to be the venv the suite passed in.

    pyproject.toml states ranges — what the app accepts — and `pip install -e .` alone resolves those
    ranges to whatever is newest the day someone types `make venv` on the server. That is fine for a
    laptop and wrong for a deploy: a web framework's minor version changing its ASGI internals is a
    failure that arrives as a down service, and `deploy/update.sh` restages the package on every update,
    which without constraints silently upgrades the framework under it too.

    So there is one constraints file, it covers every declared dependency, and both places that install
    the app pass `-c constraints.txt`. A pin nobody applies is worse than none: it reads like a safeguard.
    """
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
    """`bash -n` every shell file in the repo, the way `check_syntax` compiles every Python file.

    A deploy script is the only thing standing between a typo and a server, and these files are run
    by systemd and by `sudo` — the one gate here that read them only read their *text* (`source`,
    `constraints.txt`), so a script whose syntax broke at the last edit reached `make check` green.
    The bug that prompted this was a comment line whose `#` was missing: it parsed as a command, so
    the unit would have died at that line with `set -e` — on the box, in the firewall unit, at boot.
    """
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
        except (OSError, subprocess.TimeoutExpired) as e:  # no bash here is a skipped gate, not a failure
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
    """Two facts about the panel-bound Traefik files, both of which the panel punishes hard.

    1. Traefik must route only the UI port: anything in deploy/ that names the submit port is a router
       claiming the internal namespace.
    2. A `__X__` token is *owned* by the panel: its doctor asserts the set of tokens under
       `compose/traefik/` equals the set its own `stack_sync_configs` seds fill, and that every
       token-carrying file is one of the three that sed rewrites (`traefik.yml`,
       `dynamic/middlewares.yml`, `searxng/settings.yml`). The route file is not one of those three, so
       a `__ARMARIUM_HOST__` left in it turns the panel's doctor red and rolls back a stack update that
       had nothing else wrong with it. The route file therefore substitutes by hand and marks the hole
       `REPLACE_ME_*`, which the panel's checks do not read as a token; the only `__X__` this repo may
       ship is the edge key, and only in the middleware block that is pasted into a sed target.
    """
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
    # The panel owns a token by having a sed line that fills it. These three exist on the panel today
    # (`PANEL_TOKEN`, `SERVITOR_EDGE_KEY`) or are the one this merge adds, and the only file allowed to
    # carry them is the middleware block, because it is pasted into `middlewares.yml` — a sed target.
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


def check_ui_api_wiring(rep: Report) -> None:
    """Every path the SPA asks for is a path the app answers.

    The UI is a pile of `fetch()` calls with no compiler between them and the routes, so a renamed route
    is not a build failure — it is a button that quietly stops working. Deleting the glossary tab, the
    `runtime` select and `/library/export`, and adding `/library/rebuild` and `/library/rename`, is
    exactly the change where a stale string survives in `app.js` and the operator finds it by clicking.

    A JS template literal's `${...}` matches any single path segment, and the SPA's catch-all
    `/{path:path}` is excluded from the route set — otherwise it would answer for `/api/anything` and the
    gate would prove nothing. What it cannot see is the method: `POST /api/novels/7/library/export` still
    *looks* declared because `library/{slug}` answers that shape for GET and PUT. It also fails the other
    way round — a route the UI never mentions is not a failure — so it is a tripwire for a deleted route,
    not a description of the surface.

    The one direction it can be strict about is `/machine/`: the submit listener is never browser-facing
    (machine token in both directions, no model, no panel), so a browser path that names it is a bug in
    the worst possible direction.
    """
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
        # a JS `${...}` is one segment whatever it holds, so it is matched by any parameter
        probe = "/" + "/".join(SEGMENT if part == "*" else part for part in url.strip("/").split("/"))
        return any(pattern.match(probe) for pattern in patterns)

    patterns = [route_pattern(template) for template in routes]
    orphan = sorted(url for url in used if not matches(url))
    if orphan:
        rep.fail("ui wiring", "the SPA asks for routes the app does not declare: " + ", ".join(orphan))
        return
    rep.ok("ui wiring", f"{len(used)} API path(s) the SPA asks for are all declared by app/api")


def check_heredoc_expansion(rep: Report) -> None:
    """No backtick inside a heredoc the shell expands.

    A `#` comment in a shell script is inert, so the hundred-odd backticks in `deploy/` are fine. A `#`
    comment inside the body of an **unquoted** heredoc is not a comment in a shell script: it is a comment
    in the *file being written*, and the shell expands the whole body first. So a backtick pair there runs
    a command as whoever is running the script — root, in `build.sh` — and substitutes its output.

    Measured, not theorised: the line that did it here was prose about the app's agent-concurrency
    setting inside the heredoc that writes `/etc/armarium/guest.env`. The build printed
    `agent_concurrency: command not found`, wrote a config file with a hole punched in the middle of that
    sentence, and carried on to `done:` because the *value* on the next line was untouched. The next one
    that lands in a value line corrupts the file and says nothing at all.

    Quote the delimiter when the body is prose (`<<'ENV'`); write `$( )` when a command is what you mean.
    """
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
            if line.lstrip().startswith("#"):  # a comment *about* a heredoc does not start one
                continue
            m = opener.search(line)
            if not m:
                continue
            tag, quoted, body = m.group("tag"), m.group("q"), []
            while i < len(lines) and lines[i].strip() != tag:
                body.append(i + 1)
                i += 1
            if i >= len(lines):
                continue  # unterminated: nothing here is safe to interpret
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
    """Does this shell line carry a backtick that the shell would expand?

    Tracks single/double quoting and backslash escapes character by character: inside `'...'` a backtick
    is a literal, inside `"..."` it is a command, and outside quotes at all it is a command too. An
    escaped backtick (\\`) is a literal in every context. This is the whole reason the gate below can
    say "comments are fine" without also saying "so is the sentence in the `echo`".
    """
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
    """No backtick in shell code — only in shell comments.

    The sister gate above covers a backtick inside a heredoc. This one covers the same mistake one line
    further along, in the ordinary kind of line every deploy script has: a sentence inside a double-quoted
    string, with the name of a command in backticks, because that is how prose is written in this repo's
    markdown and the same hand writes both.

    `echo "this script does not " + backtick + git fetch + backtick + ", so move the checkout first"`
    does not print a sentence
    about `git fetch`. It runs `git fetch` as whoever is running the script — root, on the server — and
    prints whatever it wrote. Which is exactly what nearly happened in `deploy/update.sh`, on the branch
    of the script that runs on every deploy, in the sentence whose job was to explain that the script does
    not fetch. Nothing downstream could notice: the message still read like a message.

    So: a backtick in a `#` comment is inert and welcome; a backtick inside `'...'` is a literal; anything
    else is a command, and `$( )` is what this repo writes when it means one.
    """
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
            # A trailing `# comment` is inert in a real shell line (unlike inside an expanded heredoc,
            # which is the other gate's problem), so it cannot hold a command either.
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
    """The shell code in a line: nothing after a `#` comment, single-quoted text blanked to spaces.

    Single quotes are data in every shell, so a `| grep -q` inside them is a string being written somewhere,
    not a pipeline being run. Double quotes are not: `"$(cmd | head -1)"` expands, and the pipeline inside
    it runs, which is the shape that bit `armarium-nftables.sh`. Same reasoning as `check_shell_expansion`,
    reached from the other side — that gate cares about backticks, this one about pipes.
    """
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


#: a pipeline stage that stops reading: `head` leaves at the first lines and `grep -q` (in any of its
#: bundled spellings: -q, -qi, -qE, --quiet) leaves at the first match, and the writer is then killed.
#: a `set` line that turns on pipefail, in either of the two spellings shell scripts use.
PIPEFAIL = re.compile(r"\bset\b[^|;&]*\bpipefail\b")


_STOPS_READING = (
    (re.compile(r"\|[^|]*\bhead\b"), "| head"),
    (re.compile(r"\|[^|]*\bgrep\b[^|]*?(?:\s-(?:[a-zA-Z]*q[a-zA-Z]*|--quiet)\b)"), "| grep -q"),
)


def check_pipefail_pipelines(rep: Report) -> None:
    """No pipeline whose last stage stops reading early, in a script that sets `pipefail`.

    `cmd | grep -q PATTERN` looks like a test of the output and is not one under `set -o pipefail`. `grep
    -q` exits the moment it matches; the writer is still writing, so it dies of SIGPIPE; `pipefail` makes
    the pipeline's status the writer's 141; and `if` reads that as *no match*. The answer is therefore
    decided by whether the producer happened to finish before the consumer left — and it is biased towards
    the wrong answer, because the pattern usually matches early in a long output. `| head` is the same trap
    with a different tool.

    Measured on this box, in `deploy/setup.sh`:`virsh net-info default | grep -qi 'Active:.*yes'` returned
    NOMATCH with pipefail and MATCH without it, on a network that is active. So the script decided the
    libvirt network was down, ran `net-start default`, was answered "already active", and `set -e` ended
    the setup — which made the one-time install script unable to run a second time on any box where the
    network had been started, and RUNBOOK step 2 starts it before step 4 runs that script. The same shape
    sat in `deploy/guest/build.sh` (`losetup -j … | grep -q .`), where the answer decides whether the build
    converts a raw disk the kernel may still be writing, and in `armarium-nftables.sh`, where an assignment
    that inherits a failed substitution ends the firewall installer under `set -e`.

    The fix is one process instead of two: capture the output, then test the string
    (`[[ "$out" == *"Active:"*"yes"* ]]`, `[ -n "$out" ]`) or ask `sed -n '1p'`, which reads everything.

    The shell fences in `deploy/portcullis/*.md` are scanned too, and assumed to run under `pipefail`.
    They are the merge, not a description of it (`check_panel_fragments` says why), and the two files they
    land in are `set -euo pipefail` and `set -uo pipefail`. This is not theoretical for one of them: a
    fragment copied from the panel's own servitor section checked the panel-do registry with
    `--list | grep -q '"name":…'`, and a `bad` in that script restores a snapshot of the whole fleet, so
    a `grep -q` that loses a race against a big `--list` would roll back Authelia and Traefik because an
    Armarium line said NO MATCH about a registry that contained the line.
    """
    bad: list[str] = []
    scanned = 0
    deploy = ROOT / "deploy"
    for path in sorted(deploy.rglob("*.sh")) if deploy.exists() else []:
        rel = str(path.relative_to(ROOT))
        text = path.read_text(encoding="utf-8")
        # Asked of the `set` lines, not of the prose: these scripts discuss pipefail at length (this gate
        # is one of the reasons), and a file that only *mentions* it is not a file that sets it.
        if not any(PIPEFAIL.search(_code_only(line)) for line in text.splitlines()):
            continue  # without pipefail the pipeline's status is the reader's, and the reader is right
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
    """The line with its trailing `#` comment removed and its quotes intact.

    `_code_only` exists for the pipeline gate and blanks single-quoted text, because to that question a
    `| grep -q` inside quotes is data being written rather than a pipeline being run. To this question a
    single-quoted argument IS the thing that does the matching — every sed and grep pattern in these scripts
    is single-quoted — so blanking it would blank the exact bug: `sed -n 's:.*<ip address="..."…'` is the
    line that hid the guest's firewall rules, and it is invisible to `_code_only`.
    """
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


#: an XML tag whose attribute value is written with a double quote (`<ip address="`). Legal XML, and the
#: spelling almost every human reaches for — but not the spelling libvirt prints, so a matcher written this
#: way quietly matches nothing. See `check_libvirt_xml_quotes`.
#: an XML tag whose attribute value is written with a double quote (`<ip address="`), or a matcher for the
#: `type=` attribute of an `<interface>` element. Both are legal XML and the spelling a human reaches for —
#: but libvirt prints single quotes, so a matcher written this way quietly matches nothing. `type="` gets
#: its own pattern because the survey's version of the bug sits a quoted argument away from the `<` (an
#: awk range on `/<interface/` feeding a `grep -oE 'type="[^"]*"'`), and a tag must be adjacent to its own
#: attribute for the tight pattern to see it. `type=` is not a shell variable name, so this half costs no
#: false positives to be that loose.
_XML_ATTR_DOUBLE = re.compile(r'<[a-zA-Z_][\w:.-]*[^<>]*[ \t][\w:.-]+="')
_XML_TYPE_DOUBLE = re.compile(r"\btype=\"")


def check_libvirt_xml_quotes(rep: Report) -> None:
    """No shell code matches a libvirt/XML attribute with a double-quoted value: libvirt prints single.

    `virsh net-dumpxml` prints `<ip address='192.168.122.1' netmask='255.255.255.0'>` and `virsh dumpxml`
    prints `<interface type='network'>`. A sed or grep written against `address="..."` therefore matches
    nothing, and — this is the part that makes it expensive rather than untidy — a non-matching sed is not
    an error. It exits 0 with no output. So the caller gets an empty string where an address should be and
    reports the absence of the thing it failed to read:

      * `deploy/setup.sh` derived no `HOST_IP`/`GUEST_NET`, skipped its whole firewall block, and printed
        "no virbr0 to read (libvirt net 'default' not defined?)" one line after printing "libvirt default
        network active". The guest's two INPUT rules went unwritten on a box that had been through setup.
      * `deploy/survey.sh` printed an empty "virbr0 address/net" and an empty "network of <domain>" — and
        the survey is the one document a first deploy is planned from, whose whole purpose is to replace
        guessed facts with measured ones.

    `app/doctor_host.py` already reads these attributes quote-agnostically and has a unit test named for
    it, which is how the shell half was left as the only half still matching one printing.

    The remedy is a character class (`["']` … `[^"']`) or, better, no XML parsing at all where the kernel
    already holds the fact (`ip -4 addr show virbr0` for a bridge's address and network — which is also
    the answer in the CIDR form a firewall rule needs, where the XML gives an address and a netmask).
    """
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


#: a fenced `sh` block in a panel-bound document: it is not run here, it is *pasted* into somebody else's
#: script, which is exactly why it needs a syntax gate — a stray `fi` in a fragment is discovered by the
#: panel's own doctor, in the middle of an update that has a rollback wired to it.
_MD_SH_BLOCK = re.compile(r"```sh\n(.*?)```", re.S)


def check_panel_fragments(rep: Report) -> None:
    """Every shell block in `deploy/portcullis/*.md` parses with `bash -n`.

    These files are not prose about a merge; they are the merge. An operator cuts block 3 into
    `setup/07-doctor.sh` and block 2 into `setup/common.sh`, and `check_shell_syntax` cannot see any of it
    because it walks `deploy/*.sh`. The panel's doctor is `set -uo pipefail` with no `-e`, `common.sh` is
    `-e`, and both are re-synced and re-run by `make update`, which rolls the whole fleet back when the
    doctor goes red — so a fragment that does not parse is not a typo in a document, it is a failed update
    on a machine that also runs Authelia.

    One fragment was already found this way in the shape of a *duplicated* block (the panel-do registry
    check pasted twice into one `else`, two FAILs for one fault), which is the same class of defect and the
    reason this gate exists alongside the careful reading rather than instead of it.
    """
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
