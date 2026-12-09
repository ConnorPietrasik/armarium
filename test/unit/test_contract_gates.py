"""The gates that read the deploy scripts have to be able to fail.

`make check` proves they pass today; it cannot prove they would notice. That difference is the one
this repository keeps being taught about — a check with no caller, or a check whose condition nobody
has ever seen fire, is a check people trust and that reads a red line as decoration (AGENTS rule 49
on the identity scan that had no caller for a month, rule 52 on the RUNBOOK table that promised a
check no code emitted).

These two gates walk files off disk, so the test builds a small tree and points `ROOT` at it.
"""

from __future__ import annotations

import pytest

from test import check_contract
from test.check_contract import Report


def run(rep_name: str, tmp_path, monkeypatch, files: dict[str, str]) -> Report:
    """One gate, over a tree of `deploy/` files that do not exist for real."""
    for name, text in files.items():
        path = tmp_path / "deploy" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(check_contract, "ROOT", tmp_path)
    rep = Report()
    getattr(check_contract, rep_name)(rep)
    return rep


def test_a_backtick_in_an_expanded_heredoc_is_a_command_not_a_comment(tmp_path, monkeypatch):
    """What actually happened: prose about a setting inside the heredoc that writes the guest's
    `guest.env`, whose backtick pair ran as root during the image build, printed
    `agent_concurrency: command not found`, and substituted *nothing* into the file being written —
    while the build carried on and reported success, because the next line's value was fine."""
    rep = run(
        "check_heredoc_expansion",
        tmp_path,
        monkeypatch,
        {
            "guest/build.sh": (
                'cat > "$WORK/disk/etc/armarium/guest.env" <<ENV\n'
                "# how many runs: the app's `agent_concurrency` setting\n"
                "ARMARIUM_GUEST_CONCURRENCY=${ARMARIUM_GUEST_CONCURRENCY:-1}\n"
                "ENV\n"
            )
        },
    )
    assert len(rep.failures) == 1, rep.failures
    assert "heredoc expansion" in rep.failures[0]
    assert "guest/build.sh:2" in rep.failures[0], "and it names the line that runs, not the heredoc"


@pytest.mark.parametrize(
    "script",
    [
        # a quoted delimiter: the body arrives literally, backticks and all
        "cat > f <<'PY'\n# `not a command`\nPY\n",
        # and a backtick in an ordinary shell comment, which is inert and is how these files
        # are written — a gate that flagged this would be switched off inside a week
        "# the app's `agent_concurrency` setting goes in guest.env\ncat > f <<ENV\nA=1\nENV\n",
        # a heredoc whose terminator never arrives is not something to guess about
        "cat > f <<ENV\n# `dangling\n",
    ],
)
def test_the_thing_a_backtick_sits_in_decides_whether_it_runs(tmp_path, monkeypatch, script):
    rep = run("check_heredoc_expansion", tmp_path, monkeypatch, {"build.sh": script})
    assert rep.failures == [], rep.failures


def test_a_backtick_in_a_double_quoted_message_is_a_command_too(tmp_path, monkeypatch):
    """The sister gate's bug, one line further along: prose inside an `echo "..."`, with a command name in
    backticks because that is how the same hand writes markdown. It runs the command as whoever runs the
    script (root, on the server) and prints whatever it wrote, in a message that still reads like a
    message. This nearly happened in `deploy/update.sh`, on the branch every deploy takes."""
    rep = run(
        "check_shell_expansion",
        tmp_path,
        monkeypatch,
        {"update.sh": 'echo "  this script does not `git fetch`, so move the checkout first"\n'},
    )
    assert len(rep.failures) == 1, rep.failures
    assert "shell expansion" in rep.failures[0]
    assert "update.sh:1" in rep.failures[0], "and it names the line that runs"


@pytest.mark.parametrize(
    "script",
    [
        # comments are inert, and this repo's deploy scripts are written with backticked prose in them
        "# push the site allowlist and the `active` adapters by digest\necho ok\n",
        # single quotes are literal, which is the legal way to mean the character
        "echo 'use `ls` to see it'\n",
        # $( ) is the way this repo writes a command it means
        'echo "  checkout: $(git_at) as it stands"\n',
        # an escaped backtick is a literal in every context (the Makefile's `lock` target writes one)
        'echo "run \\`make lock\\` first"\n',
        # a trailing comment cannot hold a command either
        'echo ok  # would have run `rm -rf` if this were a heredoc\n',
    ],
)
def test_a_backtick_outside_shell_code_is_typography(tmp_path, monkeypatch, script):
    rep = run("check_shell_expansion", tmp_path, monkeypatch, {"doctor.sh": script})
    assert rep.failures == [], rep.failures


def test_the_real_deploy_scripts_pass_the_real_gate(tmp_path, monkeypatch):
    """The tree under test is the checkout itself: this is the assertion `make check` makes, kept
    here so the gate has a name in the suite and not only in the Makefile."""
    monkeypatch.setattr(check_contract, "ROOT", check_contract.ROOT)
    rep = Report()
    check_contract.check_heredoc_expansion(rep)
    assert rep.failures == [], rep.failures

def test_a_pipeline_that_stops_reading_is_not_a_test_under_pipefail(tmp_path, monkeypatch):
    """The bug this gate exists for, measured on a live box: `virsh net-info default | grep -qi
    'Active:.*yes'` answered NO while the network was up, because `grep -q` left first, virsh took SIGPIPE,
    and `pipefail` reported 141. `deploy/setup.sh` then went to start an already-active network, was
    refused, and `set -e` ended the one-time install — so setup could never be run twice on a box whose
    network was up, which is every box, because RUNBOOK step 2 starts it before step 4 runs setup."""
    rep = run(
        "check_pipefail_pipelines",
        tmp_path,
        monkeypatch,
        {
            "setup.sh": (
                "set -euo pipefail\n"
                "if virsh net-info default | grep -qi 'Active:.*yes'; then echo up; fi\n"
            )
        },
    )
    assert len(rep.failures) == 1, rep.failures
    assert "setup.sh:2" in rep.failures[0]
    assert "| grep -q" in rep.failures[0], "and it names the stage that left the pipe early"


@pytest.mark.parametrize(
    "script",
    [
        # the answer comes from one process, so there is no second process to die of SIGPIPE
        'set -euo pipefail\nout="$(virsh net-info default)"\n[[ "$out" == *"Active:"*"yes"* ]]\n',
        # `sed -n '1p'` reads everything; `head` does not
        "set -euo pipefail\nfirst=\"$(printf '%s\\n' \"$xml\" | sed -n '1p')\"\n",
        # a script without pipefail takes the reader's status, and the reader is right
        "set -eu\nif losetup -j f | grep -q .; then echo attached; fi\n",
        # a mention of pipefail in a comment does not put the file under the rule
        "# this file deliberately does not set pipefail\ncat f | grep -q x\n",
        # a `-q` grep that is the FIRST stage is not the stage that left the pipe early
        "set -euo pipefail\ngrep -q x f | wc -l\n",
    ],
)
def test_the_shape_of_the_pipeline_is_what_matters(tmp_path, monkeypatch, script):
    rep = run("check_pipefail_pipelines", tmp_path, monkeypatch, {"doctor.sh": script})
    assert rep.failures == [], rep.failures


def test_a_head_at_the_end_of_a_pipe_is_the_same_trap(tmp_path, monkeypatch):
    rep = run(
        "check_pipefail_pipelines",
        tmp_path,
        monkeypatch,
        {"guest/guest/armarium-nftables.sh": "set -euo pipefail\nP=\"$(nft list table x | head -1)\"\n"},
    )
    assert len(rep.failures) == 1, rep.failures
    assert "armarium-nftables.sh:2" in rep.failures[0]


def test_a_panel_fragment_copied_into_a_pipefail_script_is_scanned_too(tmp_path, monkeypatch):
    """`deploy/portcullis/*.md` is the merge, so the merge is scanned like a script.

    The fragment this reproduces was copied verbatim from the panel's own servitor doctor section:
    `panel-do --list | grep -q '"name":"armarium-status"'`. `--list` prints a few dozen JSON objects,
    `grep -q` leaves at the first match, the writer takes SIGPIPE, `pipefail` makes the pipeline 141,
    and the `if` concludes the action is missing from a registry that contains it. In the panel's doctor
    a FAIL is not a message but `update_rollback_or_die`, so an Armarium line losing that race would
    restore a snapshot of Authelia, Traefik and the panel — rule 60's forbidden outcome, arriving from a
    pipe instead of from a VM.
    """
    rep = run(
        "check_pipefail_pipelines",
        tmp_path,
        monkeypatch,
        {
            "portcullis/fragments.md": (
                "# fragments\n\n```sh\n"
                "if sudo -u panel sudo -n /usr/local/libexec/panel-do --list 2>/dev/null \\\\"
                "    | grep -q '\"name\":\"armarium-status\"'; then ok yes; fi\n"
                "```\n"
            ),
            # at least one script must exist, or the gate reports a stale checkout rather than this
            "doctor.sh": "set -euo pipefail\nout=\"$(deploy/doctor.sh --host)\"\n",
        },
    )
    assert len(rep.failures) == 1, rep.failures
    assert "fragments.md" in rep.failures[0], "the gate has to name the document, not just the rule"
    assert "| grep -q" in rep.failures[0]


def test_the_real_deploy_scripts_pass_the_pipefail_gate():
    """Proves the gate against the checkout, which is what `make check` asserts: every script under
    deploy/ that sets pipefail now asks its questions of one process."""
    rep = Report()
    check_contract.check_pipefail_pipelines(rep)
    assert rep.failures == [], rep.failures


def test_matching_a_libvirt_attribute_by_double_quote_reads_a_live_box_as_an_empty_one(tmp_path, monkeypatch):
    """The two lines this gate was written for, both measured on a box whose network is up.

    libvirt prints `<ip address='192.168.122.1' netmask='255.255.255.0'>` — single quotes — and a sed
    written for `address="..."` matches nothing *without failing*: a sed that matches nothing exits 0 and
    prints nothing. So the caller reports the absence of the value it only failed to parse. `deploy/setup.sh`
    derived no HOST_IP/GUEST_NET, skipped its firewall block, and printed "no virbr0 to read (libvirt net
    'default' not defined?)" one line after printing "libvirt default network active" — leaving the guest's
    DNS and submit rules unwritten on a box that had been through setup. `deploy/survey.sh` printed an empty
    "virbr0 address/net" and an empty "network of <domain>", which is the topology note the RUNBOOK's whole
    step-0 argument rests on, in the one document a first deploy is planned from.
    """
    rep = run(
        "check_libvirt_xml_quotes",
        tmp_path,
        monkeypatch,
        {
            "setup.sh": (
                'HOST_IP="$(printf \'%s\\n\' "$NET_XML"\n'
                '  | sed -n \'s:.*<ip address="\\([^"]*\\)".*:\\1:p\' | sed -n 1p)"\n'
            ),
            "survey.sh": (
                '  kv "  network of $d" "$(virsh dumpxml "$d" | awk \'/<interface/,/<\\/interface>/\'\n'
                '    | grep -oE \'type="[^"]*"\' | tr \'\\n\' \' \')" \n'
            ),
        },
    )
    assert len(rep.failures) == 1, rep.failures
    detail = rep.failures[0]
    assert "setup.sh:2" in detail and "survey.sh:2" in detail, detail
    assert "exits 0 with no output" in detail, "the failure has to say why silence reads as absence"


@pytest.mark.parametrize(
    "script",
    [
        # a character class covering both printings, which is what `app/doctor_host.py` does
        """BRIDGE="$(printf '%s\\n' "$NET_XML" | sed -n "s:.*<bridge name=[\\"']\\([^\\"']*\\)[\\"'].*:\\1:p")"\n""",
        # no XML at all: a bridge's address and network, read from the kernel that owns them
        'GUEST_NET="$(ip -o -4 route show dev "$BRIDGE" | awk \'$1 ~ /\\// {print $1; exit}\')"\n',
        # prose about the old bug, which is what these scripts are full of, is a comment
        "# the sed that used to read them matched `<ip address=\"...\">` — double quotes, and it matched nothing\n",
        # a shell assignment is not an attribute: `NAME="` is the shape this must not learn to fear
        'NET_WHY="libvirt defines \'default\' on $BRIDGE, but $BRIDGE carries no IPv4 address"\n',
    ],
)
def test_a_quote_agnostic_matcher_is_not_the_bug(tmp_path, monkeypatch, script):
    rep = run("check_libvirt_xml_quotes", tmp_path, monkeypatch, {"setup.sh": script})
    assert rep.failures == [], rep.failures


def test_the_real_deploy_scripts_pass_the_libvirt_quote_gate():
    """The checkout passes it, which is what `make check` will assert from now on."""
    rep = Report()
    check_contract.check_libvirt_xml_quotes(rep)
    assert rep.failures == [], rep.failures


def test_a_fragment_that_does_not_parse_is_a_failed_update(tmp_path, monkeypatch):
    """`deploy/portcullis/*.md` is not documentation *about* the merge; the shell blocks in it *are* the
    merge, cut and pasted into `setup/common.sh` and `setup/07-doctor.sh`. `check_shell_syntax` walks
    `deploy/*.sh` and cannot see one of them, and the panel's `make update` runs both scripts and rolls the
    whole fleet back when its doctor goes red — so a missing `fi` in a fragment is a broken Authelia update
    on the operator's own server, found at the worst possible moment."""
    rep = run(
        "check_panel_fragments",
        tmp_path,
        monkeypatch,
        {
            "portcullis/fragments.md": (
                "## the section\n\n"
                "```sh\nif [ -x /opt/armarium-repo ]; then\n  ok \"there it is\"\n```\n"
            )
        },
    )
    assert len(rep.failures) == 1, rep.failures
    assert "fragments.md block 1" in rep.failures[0], rep.failures[0]
    assert "rolls the fleet back" in rep.failures[0], "the message has to say what a bad block costs"


def test_a_prose_block_is_not_a_shell_block(tmp_path, monkeypatch):
    """Only `sh`-tagged fences are checked, and a block that parses is not reported: these documents carry
    yaml, go and plain-text blocks beside the ones an operator pastes."""
    rep = run(
        "check_panel_fragments",
        tmp_path,
        monkeypatch,
        {
            "portcullis/fragments.md": (
                "```yaml\nrules:\n  - domain: armarium.pietrasik.top\n```\n"
                "```\nunterminated prose fence body, not shell\n```\n"
                "```sh\ncheck_armarium_edge_key() { return 0; }\n```\n"
            )
        },
    )
    assert rep.failures == [], rep.failures


def test_the_real_panel_fragments_parse():
    """The checkout's own fragments are what an operator pastes, so this is the one `make check` asserts."""
    rep = Report()
    check_contract.check_panel_fragments(rep)
    assert rep.failures == [], rep.failures
