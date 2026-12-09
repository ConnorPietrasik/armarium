#!/usr/bin/env bash
set -uo pipefail

ENV_FILE=/etc/armarium/guest.env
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

BRIEF_REL="$(/usr/bin/python -c "
import json
print(json.load(open('$CONFIG/roles.json'))['roles']['translator']['brief'])
")" || fail "could not read the translator's brief out of roles.json"
[[ -n $BRIEF_REL && -f "$CONFIG/$BRIEF_REL" ]] || fail "roles.json points at '$BRIEF_REL' and the image has no such brief"
KEY='${ARMARIUM_LLM_API_KEY:-}'
[[ ${#KEY} -ge 20 ]] || fail "the key in $ENV_FILE is ${#KEY} characters — too short to be a key"
echo "    pi $(pi --version 2>&1 | tail -1), node $(node --version)"
echo "    translator tools: $TOOLS (no bash, by gate); brief: $BRIEF_REL as the system prompt"

WORK="$(mktemp -d /var/lib/armarium/smoke.XXXXXX 2>/dev/null)" || fail "cannot write under /var/lib/armarium"
AGENT_DIR="$WORK/agent"
mkdir -p "$AGENT_DIR" "$WORK/library/cast"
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
OUT="/tmp/armarium-agent-smoke.$$.jsonl"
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
    bad.append("used none of its tools: it did not look anything up")
if not draft.exists() or not draft.read_text(encoding="utf-8").strip():
    bad.append("wrote no draft.md")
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
  echo "    left for inspection: $WORK and $OUT" >&2
  exit "$RC"
fi
rm -rf "$WORK" "$OUT"
echo "smoke: ok — the agent ran here, read with its tools, and reached $BASE"
