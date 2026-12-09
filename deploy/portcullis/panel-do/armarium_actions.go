// CANONICAL: portcullis panel-do/main.go — an "armarium (translation agent VM)"
// block in the ACTIONS section, plus the five registry entries at the end of
// its `registry` map.
//
// This file is the armarium repo's record of the merged integration.
// It is NOT built here — if it and portcullis ever disagree, PORTCULLIS
// WINS: it is what builds, installs, and runs (`make panel-do` there). It
// exists so this repo documents the exact integration surface without
// depending on the other repo, and so the merge into a fresh portcullis
// clone is a mechanical diff.
//
// Unlike the servitor equivalent, this file WAS compiled: dropped into a
// scratch module next to portcullis's real panel-do/main.go (`go build`) on
// 2026-12-08, with go 1.27. That answers the objection that stopped it being
// written — "a file that looks merged and has never compiled is worse than no
// file" (deploy/portcullis/fragments.md §5). It does not answer the other
// objection: nothing here has been *run*, because no armarium.service existed
// on a build box to act on.
//
//   armarium-status      virsh domstate of armarium-guest + the app's /healthz
//                        (which carries the queue loop's heartbeat age)
//   armarium-vm-restart  virsh reboot (planned). The guest's only writable
//                        path is tmpfs, so a reboot costs it its adapters,
//                        its site allowlist and its router exception — and
//                        the app re-pushes all three before the next dispatch
//   armarium-sync        /opt/armarium-repo/deploy/sync.sh — asks the guest
//                        what it holds and pushes only a difference
//   armarium-doctor      /opt/armarium-repo/deploy/doctor.sh --host — the
//                        app's doctor plus the host checks, which need root
//   armarium-update      /opt/armarium-repo/deploy/update.sh — refuses while
//                        an agent run is in flight, and refuses to call the
//                        update done until the worker heartbeat is fresh
//
// Contract points the merged code enforces (violations would be
// portcullis bugs, not armarium's):
//   - exec ONLY via runCmd(ctx, "/abs/path", ...) — no shell, no relative
//     paths, scrubbed env (PATH and LC_ALL only, no HOME). Every armarium
//     deploy script `cd`s to its own checkout and parses its own `.env`
//     literally, so a scrubbed env is the environment they were written for;
//   - all three scripts pass checkManagedScript before ANY exec — the same
//     anti-swap standard as portcullis's auto-update clone scripts and the
//     servitor actions. They run as ROOT out of a checkout an admin can edit,
//     which is exactly why;
//   - the healthz probe target (ARMARIUM_BIND/ARMARIUM_PORT from armarium's
//     .env) is validated as plain IPv4 + port before use, and the request
//     carries NO credential: /healthz is the one route armarium serves
//     unauthenticated (its container healthcheck has no key), so unlike the
//     servitor probe nothing secret touches argv or even stdin here;
//   - no action takes arguments, and no action deletes anything. Armarium's
//     object store is immutable for the life of a novel and the purge route
//     (the only thing in the system that destroys stored bytes) is deliberately
//     not wired to the panel: `python -m app.adapters_runtime quarantine
//     --site <id>` is the operator's destructive door, and it is the same door
//     the pipeline uses, so there is no way through it that skips the checks.

package main

// The functions below (and the registry entries at the end) drop into
// portcullis's panel-do/main.go ACTIONS section; the helpers they call —
// runCmd, checkManagedScript, logf — live in that file too.

// ── armarium (translation agent VM) ─────────────────────────────────────────
//
// Armarium is a separate project (its own repo, checked out on the host at
// /opt/armarium-repo) that portcullis fronts rather than hosts: a host
// process behind the edge (traefik/dynamic/armarium.yml — auth-chain plus the
// armarium-edge middleware that injects X-Armarium-Edge-Key), with its own
// scraper VM out on libvirt's default network. The app authenticates no user:
// Authelia gates the human and the edge credential is what the app
// re-verifies on every route including the SSE stream, and it re-checks the
// admins group on top.
//
// Two ports, and only one of them is ever routed. ARMARIUM_SUBMIT_PORT is the
// machine listener the guest posts chapters and chapter answers back to; a
// panel action that probed it would need the machine token, and a route to it
// would put a browser in front of that door. So `armarium-status` probes the
// UI port's /healthz and never the submit port.
//
// The `servitor*` names above are unchanged on purpose: same file, same
// package, and a helper collision between the two projects would be a build
// error in portcullis discovered by the person trying to ship armarium.

const (
	armariumRepoPath = "/opt/armarium-repo"
	armariumVMName   = "armarium-guest"
)

// armariumIPRe / armariumPortRe — the healthz probe target must be a plain
// IPv4 + port. The values come from the armarium checkout's .env (below) and
// no caller can supply them, but they are validated before use anyway: a
// malformed value must degrade the probe, not become a URL.
var armariumIPRe = regexp.MustCompile(`^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$`)
var armariumPortRe = regexp.MustCompile(`^\d{1,5}$`)

// armariumEnvKV reads ONE key from the armarium checkout's .env. It never
// sources the file — a secret is allowed to contain `$(...)`, and a shell that
// sources the file runs it (armarium's own AGENTS rule, and the reason
// deploy/guest/parse_env.py exists) — and it returns only the one value asked
// for: the same file holds the edge key, the machine token and the model key,
// and no action needs two of those three.
func armariumEnvKV(key string) (string, error) {
	data, err := os.ReadFile(armariumRepoPath + "/.env")
	if err != nil {
		return "", err
	}
	for _, line := range strings.Split(string(data), "\n") {
		line = strings.TrimSpace(line)
		if !strings.HasPrefix(line, key+"=") {
			continue
		}
		v := strings.TrimSpace(strings.TrimPrefix(line, key+"="))
		return strings.Trim(v, `"'`), nil
	}
	return "", fmt.Errorf("%s not set in %s/.env", key, armariumRepoPath)
}

// probeArmariumHealth — best-effort liveness probe of the APP (not the guest)
// from the host. `armarium-status` already knows whether the VM is running
// from virsh; what virsh cannot say is whether the process behind the edge is
// working the queue.
//
// The body answers `{"ok": true, "store_free_gb": …, "worker_age_s": …}`, and
// `worker_age_s` is the reason the probe is worth a request: Armarium runs the
// UI, the submit listener and the queue loop in one process, and a unit can
// serve HTTP forever with a dead queue loop inside it. `ok: true` alone cannot
// say the difference — that was a real deployment state once, with a green
// Operations page next to it.
//
// A deliberate exception to panel-do's "no network" rule, bounded on both
// ends: a 5 s one-shot curl to a fixed, fully-validated target no caller input
// can influence, with no credential on it (/healthz is exempt from the edge
// gate by design, so there is nothing to leak and nothing to keep off argv).
// Every probe failure degrades to a string: status is a viewer, not a gate.
func probeArmariumHealth(ctx context.Context) string {
	bind, err1 := armariumEnvKV("ARMARIUM_BIND")
	port, err2 := armariumEnvKV("ARMARIUM_PORT")
	if err1 != nil || err2 != nil {
		return "(no probe: .env incomplete — ARMARIUM_BIND/ARMARIUM_PORT)"
	}
	if bind == "0.0.0.0" || bind == "::" || bind == "*" {
		// A wildcard bind is answered on loopback. Armarium refuses to start
		// with one while a guest is configured (the guest would be told to post
		// its answers to itself), so reaching here means a box with no guest —
		// probe what the bind does mean rather than reporting a healthy app
		// unreachable because its address is not a unicast one.
		bind = "127.0.0.1"
	}
	if m := armariumIPRe.FindStringSubmatch(bind); m == nil {
		return "(no probe: ARMARIUM_BIND is not a plain IPv4)"
	} else {
		for _, oct := range m[1:5] {
			if n, _ := strconv.Atoi(oct); n > 255 {
				return "(no probe: ARMARIUM_BIND is not a plain IPv4)"
			}
		}
	}
	if !armariumPortRe.MatchString(port) {
		return "(no probe: ARMARIUM_PORT is not a number)"
	}
	if n, _ := strconv.Atoi(port); n < 1 || n > 65535 {
		return "(no probe: ARMARIUM_PORT out of range)"
	}
	out, err := runCmd(ctx, "/usr/bin/curl", "-s", "-m", "5", "http://"+bind+":"+port+"/healthz")
	if err != nil {
		if t := strings.TrimSpace(out); t != "" {
			return "(unreachable: " + t + ")"
		}
		return "(unreachable)"
	}
	return strings.TrimSpace(out)
}

// armariumStatus — VM domain state + the app's own /healthz. No args;
// read-only. Prints a short human-readable summary (the panel's Actions view
// renders the action's stdout).
func armariumStatus(ctx context.Context, args []string, logf func(string, ...any)) error {
	state, err := runCmd(ctx, "/usr/bin/virsh", "domstate", armariumVMName)
	if err != nil {
		// "Domain not found" from the SYSTEM uri is a real answer (the guest
		// was never defined here); from a session uri it would be a lie. The
		// scrubbed env cannot change which uri virsh defaults to, but pin it
		// anyway: the boot unit defines the guest on qemu:///system as root.
		return fmt.Errorf("virsh domstate %s: %v: %s", armariumVMName, err, strings.TrimSpace(state))
	}
	state = strings.TrimSpace(state)
	health := probeArmariumHealth(ctx)
	logf("armarium status: vm=%s healthz=%s", state, health)
	fmt.Printf("vm: %s\nhealthz: %s\n", state, health)
	fmt.Printf("read healthz as: worker_age_s null or large = the queue loop is not running, however well the HTTP face answers\n")
	return nil
}

// armariumVMRestart — planned reboot of the SCRAPER guest. Safe by
// construction: /var/lib/armarium is tmpfs and named in ReadWritePaths=, so
// the box holds nothing worth a disk — not its adapters, not the site
// allowlist, not the router exception. The app pushes all three again before
// the next dispatch and believes the guest's reply rather than its own memory,
// so a reboot costs the site one paced visit and no state. virsh reboot (ACPI)
// is used, never destroy.
func armariumVMRestart(ctx context.Context, args []string, logf func(string, ...any)) error {
	out, err := runCmd(ctx, "/usr/bin/virsh", "reboot", armariumVMName)
	if err != nil {
		return fmt.Errorf("virsh reboot %s: %v: %s", armariumVMName, err, strings.TrimSpace(out))
	}
	logf("armarium VM reboot requested")
	return nil
}

// armariumScriptTail — the shared exec tail for sync/doctor/update: on success
// the script's stdout IS the result, so print its last 4 KB to stdout (the
// panel surfaces the action's stdout) and log the full output to journald; on
// failure the same output rides the error (panel-api surfaces it). The scripts
// are verbose on purpose — a deploy script that prints nothing and exits 0 is
// how an update that installed nothing gets called finished.
func armariumScriptTail(what, script, out string, err error, logf func(string, ...any)) error {
	out = strings.TrimSpace(out)
	if len(out) > 4096 {
		out = "…" + out[len(out)-4096:]
	}
	if err != nil {
		logf("armarium-%s failed (%v):\n%s", what, err, out)
		return fmt.Errorf("armarium-%s: %v\n%s", what, err, out)
	}
	logf("armarium-%s ok:\n%s", what, out)
	fmt.Println(out)
	return nil
}

// armariumSync — reconcile the guest's config with the app's database: the
// site allowlist and the run-time adapters, both pushed by digest, both into
// the guest's tmpfs. It asks the guest what it HOLDS before pushing anything,
// so it is idempotent and cheap when nothing moved, and it is the only path
// that writes site knowledge into the box (adapters never ship in the image
// and none is ever committed). Read-only in effect for the app's own state, so
// it is safe next to a run in flight.
func armariumSync(ctx context.Context, args []string, logf func(string, ...any)) error {
	script, err := checkManagedScript(armariumRepoPath, filepath.Join("deploy", "sync.sh"))
	if err != nil {
		return err
	}
	out, err := runCmd(ctx, script)
	return armariumScriptTail("sync", script, out, err, logf)
}

// armariumDoctor — the armarium deploy gate. `--host` is what makes this
// worth a panel action at all: the host checks (the systemd unit and its
// ReadWritePaths drop-in, the libvirt domain and network, the two host firewall
// rules the guest needs, who owns the state directories, whether the guest can
// get out at all) run commands that need root, and the app cannot ask them of
// itself from inside the unit. Read-only — every check that cannot run on this
// box says skip, so it is safe on a box that is not the server, and it spends
// no model call (its router probe is a GET to /models).
func armariumDoctor(ctx context.Context, args []string, logf func(string, ...any)) error {
	script, err := checkManagedScript(armariumRepoPath, filepath.Join("deploy", "doctor.sh"))
	if err != nil {
		return err
	}
	out, err := runCmd(ctx, script, "--host")
	return armariumScriptTail("doctor", script, out, err, logf)
}

// armariumUpdate — restage the checkout into the venv and restart the unit.
// Two guards live in the script, not here, and they are the reason it may be
// a button: it refuses to run while any agent run is `dispatched` or `running`
// (a chapter is a model call the guest is being billed for), and it refuses to
// call the update finished until the worker heartbeat is fresh, so "deployed"
// means "and somebody is inside the process". Rollback is NOT an action:
// `deploy/update.sh --ref <previous>` is a deliberate act with an argument, and
// an argument a caller supplies is an argument this whitelist would have to
// pattern-match. Run it over ssh, the way the RUNBOOK's step 7 says.
func armariumUpdate(ctx context.Context, args []string, logf func(string, ...any)) error {
	script, err := checkManagedScript(armariumRepoPath, filepath.Join("deploy", "update.sh"))
	if err != nil {
		return err
	}
	out, err := runCmd(ctx, script)
	return armariumScriptTail("update", script, out, err, logf)
}

// registry entries (as they sit at the end of the `registry` map in
// portcullis main.go — wrapped so this file parses as Go; it is never built
// here, and it did compile against main.go on 2026-12-08):
var _ = map[string]Action{
	"armarium-status": {
		Summary: "Armarium VM state + app /healthz probe, worker heartbeat included (read-only)",
		Group:   "armarium",
		Args:    nil,
		Timeout: 30 * time.Second,
		Confirm: false,
		Run:     armariumStatus,
	},
	"armarium-vm-restart": {
		Summary: "Reboot the armarium scraper VM (its only writable path is tmpfs; the app re-pushes what it loses)",
		Group:   "armarium",
		Args:    nil,
		Timeout: 60 * time.Second,
		Confirm: true,
		Run:     armariumVMRestart,
	},
	"armarium-sync": {
		Summary: "Push the site allowlist and the active adapters into the scraper VM (by digest, only what differs)",
		Group:   "armarium",
		Args:    nil,
		// 10 min with the servitor actions: the pushes are seconds, but a
		// sync that cannot reach the guest must be able to say so after the
		// guest's own timeouts rather than after panel-api's. Keep at or
		// below 650 s: panel-api clamps the subprocess to timeout_sec + 10,
		// capped at 660 s, so a bigger budget here would be dead config.
		Timeout: 600 * time.Second,
		Confirm: true,
		Run:     armariumSync,
	},
	"armarium-doctor": {
		Summary: "Run the armarium deploy doctor including the host checks (unit, drop-in, libvirt, firewall, state ownership)",
		Group:   "armarium",
		Args:    nil,
		// 10 min: every host command the checks run has its own 20 s cap, and
		// there are a dozen of them plus a live HTTP probe of the router and
		// the guest. No model call. Same panel-api clamp as armarium-sync.
		Timeout: 600 * time.Second,
		Confirm: false,
		Run:     armariumDoctor,
	},
	"armarium-update": {
		Summary: "Update armarium from its checkout (refuses while an agent run is in flight; waits for a fresh worker heartbeat)",
		Group:   "armarium",
		Args:    nil,
		// 10 min: the long part is the venv restage against
		// constraints.txt, then the restart and the heartbeat wait (the unit
		// beats every 15 s, so the wait is seconds when the loop is alive).
		// Same panel-api clamp; rollback is `--ref`, over ssh, on purpose.
		Timeout: 600 * time.Second,
		Confirm: true,
		Run:     armariumUpdate,
	},
}
