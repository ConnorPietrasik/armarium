#!/usr/bin/env bash
# Does the translation agent runtime actually work in THIS box?
#
# `pi --version` is half the question, and it is the half a build gate already answers. The
# other half is what a green build cannot see: an agent process, started as the unprivileged
# agent user, that reads a chapter from a work dir with its tools, reaches the model router
# through a firewall whose only route to the internet is the proxy plus one pushed exception,
# and leaves a file behind. Every one of those has failed independently at some point in this
# project, and none of them fail in a way an offline test can see.
#
# Run it from the host over ssh (deploy/guest/local-loop.sh does, when ARMARIUM_PI_MODEL is
# set), or by hand inside the guest:
#
#   ARMARIUM_ROUTER_BASE_URL=https://router.example/v1 ARMARIUM_PI_MODEL=some-model \
#     /usr/local/bin/armarium-agent-smoke.sh
#
# It costs one small model call. It writes only under /var/lib/armarium (tmpfs) and cleans up.
set -uo pipefail

ENV_FILE=/etc/armarium/guest.env
# Literal parse, never `source`. A value in this file is allowed to contain `$(...)`, a backtick or
# a space, because nothing is meant to interpret it: the app parses it line by line, `make` splits
# each line on the first `=`, and systemd and docker compose read the same bytes. A shell that
# sources the file instead runs whatever a secret happens to say — as root, in the guest's case.
load_env() { # load_env <file>: export every NAME=value line, each as one literal word
  local _line _n _v
  while IFS= read -r _line || [ -n "$_line" ]; do
    case "$_line" in
      ''|'#'*) continue ;;
      [A-Za-z_]*) ;;
      *) continue ;;
    esac
    _n=${_line%%=*}
    _v=${_line#*=}
    _v=${_v%\"}; _v=${_v#\"}; _v=${_v%\'}; _v=${_v#\'}
    export "$_n=$_v"
  done < "$1"
  return 0
}

[[ -r $ENV_FILE ]] && load_env "$ENV_FILE"

BASE="${ARMARIUM_ROUTER_BASE_URL:?ARMARIUM_ROUTER_BASE_URL (the router the agent must reach)}"
MODEL="${ARMARIUM_PI_MODEL:?ARMARIUM_PI_MODEL (which model to run the smoke test with)}"
AGENT_USER=armarium
CONFIG=/opt/armarium/agent-config
fail() { echo "smoke: FAIL: $*" >&2; exit 1; }

[[ -f $CONFIG/roles.json ]] || fail "no $CONFIG/roles.json — the image has no agent config"
command -v pi >/dev/null || fail "no pi on PATH"
[[ -n ${ARMARIUM_LLM_API_KEY:-} ]] || fail "no ARMARIUM_LLM_API_KEY in $ENV_FILE — the guest has no key"

TOOLS="$(/usr/bin/python -c "
import json
print(','.join(json.load(open('$CONFIG/roles.json'))['roles']['translator']['tools']))
")" || fail "could not read the translator's tool list out of roles.json"
[[ -n $TOOLS ]] || fail "the translator's tool list in roles.json is empty"
case ",$TOOLS," in
*bash*) fail "the translator's tool list contains bash — that is the one line that must never be true" ;;
esac

# Every variable this script needs must be read out of roles.json *here*, in the part that is
# allowed to fail loudly. A `BRIEF` typo once survived four builds because it sat inside the agent
# user's `bash -c` string, where bash could not see it until the run — and the run's stderr went to
# a file the failure branch only reads when pi itself exited nonzero, so what came back was
# "SMOKE_RC=1" with no reason at all. A check that dies before it starts looks exactly like a check
# that failed, so the cheap questions get asked where the answers are visible.
BRIEF_REL="$(/usr/bin/python -c "
import json
print(json.load(open('$CONFIG/roles.json'))['roles']['translator']['brief'])
")" || fail "could not read the translator's brief out of roles.json"
[[ -n $BRIEF_REL && -f "$CONFIG/$BRIEF_REL" ]] || fail "roles.json points at '$BRIEF_REL' and the image has no such brief"
KEY='${ARMARIUM_LLM_API_KEY:-}'
[[ ${#KEY} -ge 20 ]] || fail "the key in $ENV_FILE is ${#KEY} characters — too short to be a key"
# The real role brief, as the real runner will pass it: --system-prompt, not a message. A smoke
# test that hands the brief in as the prompt while production puts it in the system prompt is
# proving a run nobody will ever do.
echo "    pi $(pi --version 2>&1 | tail -1), node $(node --version)"
echo "    translator tools: $TOOLS (no bash, by gate); brief: $BRIEF_REL as the system prompt"

WORK="$(mktemp -d /var/lib/armarium/smoke.XXXXXX 2>/dev/null)" || fail "cannot write under /var/lib/armarium"
AGENT_DIR="$WORK/agent"
mkdir -p "$AGENT_DIR" "$WORK/library/cast"
# No $ expansion here. models.json.in carries "apiKey": "$ARMARIUM_LLM_API_KEY" *literally*,
# because pi is what expands it (the docs' own syntax for keeping a key out of a committed file).
# sed-substituting it would not be redundant, it would be a leak: the rendered file sits in a
# directory the agent can read, and a model file with the secret in it is one `read` away from a
# model that has been fed a hostile chapter.
#
# Rendered through the runner's own module rather than by hand, and that is not ceremony: the template
# carries four placeholders and this script filled two of them, so `"contextWindow": @ARMARIUM_PI_CONTEXT@`
# survived into the file the smoke test handed pi. Invalid JSON makes pi load *no* models, and what it says
# is `Model "armarium/Qwen3.8-27B" not found` followed by `No models available` — a sentence that reads
# exactly like a wrong model name or a refused thinking level, from a script whose only job is to prove the
# box can run a chapter. `app.guest.agent` owns the placeholder names and both numbers, so the smoke test
# now renders the same bytes the runner would and cannot fall behind the template again.
BASE="$BASE" MODEL="$MODEL" SRC="$CONFIG/models.json.in" DST="$AGENT_DIR/models.json" \
  /usr/bin/python - <<'PY' || fail "could not render models.json the way the runner does"
import json, os, pathlib, sys

sys.path.insert(0, "/opt/armarium")
from app.guest import agent

src, dst = pathlib.Path(os.environ["SRC"]), pathlib.Path(os.environ["DST"])
context = int(os.environ.get("ARMARIUM_PI_CONTEXT") or agent.PI_DEFAULT_CONTEXT)
tokens = int(os.environ.get("ARMARIUM_PI_MAX_TOKENS") or max(context - agent.PI_OUTPUT_MARGIN, 1))
text = (
    src.read_text(encoding="utf-8")
    .replace(agent.BASE_PLACEHOLDER, os.environ["BASE"])
    .replace(agent.MODEL_PLACEHOLDER, os.environ["MODEL"])
    .replace(agent.CONTEXT_PLACEHOLDER, str(context))
    .replace(agent.MAX_TOKENS_PLACEHOLDER, str(tokens))
)
left = [w for w in agent.PLACEHOLDERS if w in text]
if left:
    raise SystemExit("placeholders the runner would have filled are still here: " + ", ".join(left))
if agent.KEY_PLACEHOLDER not in text:
    raise SystemExit("the rendered models.json lost the key placeholder pi is meant to expand")
json.loads(text)  # pi's own error for this is "No models available", which names nothing at all
dst.write_text(text, encoding="utf-8")
PY
chmod 600 "$AGENT_DIR/models.json" 2>/dev/null || true

# An invented two-line chapter. The names are the ones the library briefs use, and the point is
# the shape of the job — a file to read, an index that points at entries, tools to follow them.
cat >"$WORK/chapter.md" <<'CHAPTER'
# 第一章

青云宗的山门在云上。明野站了很久，还是没有上去。
CHAPTER
cat >"$WORK/index.md" <<'INDEX'
- 青云宗 → Qingyun Sect · organisation — read cast/qingyun-zong.md before you write about it
- 明野 → Ming Ye · he · the protagonist — read cast/ming-ye.md before you write about it
INDEX
cat >"$WORK/brief.md" <<'TASKCARD'
Translate chapter.md into English. Read index.md, and read the library file it points at for
every name before you use it. Write the translation to draft.md and nothing else.
TASKCARD
printf -- '---\nterm: 青云宗\nkind: org\ntarget: Qingyun Sect\nliteral: "Blue Cloud Sect"\n---\n\n## who\nThe protagonist'"'"'s sect; its gate is above the clouds.\n' \
  >"$WORK/library/cast/qingyun-zong.md"
printf -- '---\nterm: 明野\nkind: person\ntarget: Ming Ye\ngender: male\n---\n\n## who\nStanding outside the gate, not going up.\n' \
  >"$WORK/library/cast/ming-ye.md"
chown -R "$AGENT_USER:$AGENT_USER" "$WORK" 2>/dev/null || true

echo "    running one translator turn against $BASE ($MODEL) as $AGENT_USER"
# Outside the work directory on purpose. With `read` and `find` available, an agent that finds
# its own event stream reads it — one did, spent turns reporting that it was "just a log of my
# own session", and the run that followed was worse for it.
OUT="/tmp/armarium-agent-smoke.$$.jsonl"
# The key comes from the env file, as it does for the real runner, and reaches pi twice: in the
# agent's environment, and on the command line as --api-key. Not for convenience. `apiKey: "$NAME"`
# in models.json interpolates *in principle* — measured in this box, in order: key in the
# environment + interpolation in the file gave "No API key found for armarium"; the key written
# into the file gave "401 invalid api key", i.e. pi sent the literal `$ARMARIUM_LLM_API_KEY` as a
# password. A mechanism whose two failure modes are "no key" and "leak the placeholder as the key"
# is not a mechanism, so this uses the one documented source that outranks models.json
# (`--api-key`, docs/models.md) and proves the rest. models.json still carries the `$NAME` form, so
# nothing on disk contains a secret. The command line is no subtler than the environment about
# readers: this guest has no shell access, and `ps` there is readable by root and by the agent —
# the two principals that already hold the key.
runuser -u "$AGENT_USER" -- env HOME="$WORK" PYTHONPATH=/opt/armarium \
  ARMARIUM_LLM_API_KEY="$KEY" /usr/bin/bash -c "
  cd '$WORK' && timeout 300 pi --agent-dir '$AGENT_DIR' --model armarium/$MODEL \
    --api-key \"$ARMARIUM_LLM_API_KEY\" --no-session \\
    --no-extensions --no-skills --no-context-files --tools '$TOOLS' \\
    --system-prompt '$CONFIG/$BRIEF_REL' --mode json \\
    \"\$(cat brief.md)\"
" >"$OUT" 2>"$WORK/stderr"
RC=$?
if [[ $RC -ne 0 ]]; then
  echo "    pi exited $RC; stderr:" >&2
  tail -5 "$WORK/stderr" >&2
  tail -5 "$WORK/events.jsonl" >&2
  fail "the agent run did not complete (rc $RC)"
fi

/usr/bin/python - "$OUT" "$WORK/draft.md" "$TOOLS" <<'PY'
import json, pathlib, sys

events, tools, text = [], [], []
by_type: dict[str, list[dict]] = {}
for line in pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines():
    try:
        e = json.loads(line)
    except ValueError:
        continue
    events.append(e.get("type") or "")
    by_type.setdefault(e.get("type") or "", []).append(e)
    if e.get("type") == "tool_execution_start":
        tools.append(str(e.get("toolName") or "?"))
    if e.get("type") == "text":
        text.append(str(e.get("text") or ""))
allowed = set(sys.argv[3].split(","))
draft = pathlib.Path(sys.argv[2])
used = [t for t in tools if t in allowed]
off = [t for t in tools if t not in allowed]
print(f"    events: {len(events)}, tools used: {', '.join(tools) or 'none'}")
print(f"    answer: {' '.join(text).strip()[:200] or '(no text event)'}")
# When the run does not do what it was asked, the event stream is the only witness. Types alone
# told me "37 events, no tools" and nothing about why, which is not what a diagnostic is for.
counts: dict[str, int] = {}
for e in events:
    counts[e] = counts.get(e, 0) + 1
print("    event types: " + ", ".join(f"{k}×{v}" for k, v in sorted(counts.items())))
for key in ("error", "turn_end", "agent_end"):
    for e in by_type.get(key, [])[-2:]:
        print(f"    last {key}: " + json.dumps(e, ensure_ascii=False)[:400])
bad = []
if off:
    bad.append(f"used a tool that is not on its allowlist: {off}")
if not used:
    # A model that answers without reading the library is a real finding, not a passing run: the
    # whole design is that an agent looks a name up instead of guessing it from the index line.
    bad.append("used none of its tools: it did not look anything up")
if not draft.exists() or not draft.read_text(encoding="utf-8").strip():
    bad.append("wrote no draft.md")
# A run that read the library and then wrote nothing is a different failure from a run that could
# not reach the model at all, and the second one is the one that has actually happened here four
# times: no DNS, no route, no key, a 10s connect timeout. So name the cause out of the events, in
# the pass case as well as the fail case — "used none of its tools" is a fair summary of a run
# whose every request died, and it sends you to look at the model's judgement instead of the route.
for kind in ("error", "auto_retry_start"):
    n = len(by_type.get(kind, []))
    if not n:
        continue
    why = ""
    for e in by_type.get("error", []) + by_type.get("turn_end", []):
        m = e.get("message") if isinstance(e.get("message"), dict) else {}
        msg = str(m.get("errorMessage") or e.get("errorMessage") or "")
        if msg:
            why = f": {msg[:160]}"
            break
    if kind == "error":
        note = f"{n} error event(s){why}"
    else:
        note = f"it retried {n} time(s){why}"
    if bad:
        bad.append(note)
    else:
        print(f"    note: {note}")
if bad:
    print("smoke: FAIL: " + "; ".join(bad), file=sys.stderr)
    raise SystemExit(1)
print(f"    draft.md: {len(draft.read_text(encoding='utf-8').split())} words")
PY
RC=$?
if [[ $RC -ne 0 ]]; then
  # Keep the evidence. This script exists to answer "why can't an agent run in this box", and a
  # failing run that deletes its own work directory answers that with a line and a half.
  echo "    left for inspection: $WORK and $OUT" >&2
  exit "$RC"
fi
rm -rf "$WORK" "$OUT"
echo "smoke: ok — the agent ran here, read with its tools, and reached $BASE"
