"""The gates that read the deploy scripts have to be able to fail."""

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
        "cat > f <<'PY'\n# `not a command`\nPY\n",
        "# the app's `agent_concurrency` setting goes in guest.env\ncat > f <<ENV\nA=1\nENV\n",
        "cat > f <<ENV\n# `dangling\n",
    ],
)
def test_the_thing_a_backtick_sits_in_decides_whether_it_runs(tmp_path, monkeypatch, script):
    rep = run("check_heredoc_expansion", tmp_path, monkeypatch, {"build.sh": script})
    assert rep.failures == [], rep.failures


def test_a_backtick_in_a_double_quoted_message_is_a_command_too(tmp_path, monkeypatch):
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
        "# push the site allowlist and the `active` adapters by digest\necho ok\n",
        "echo 'use `ls` to see it'\n",
        'echo "  checkout: $(git_at) as it stands"\n',
        'echo "run \\`make lock\\` first"\n',
        'echo ok  # would have run `rm -rf` if this were a heredoc\n',
    ],
)
def test_a_backtick_outside_shell_code_is_typography(tmp_path, monkeypatch, script):
    rep = run("check_shell_expansion", tmp_path, monkeypatch, {"doctor.sh": script})
    assert rep.failures == [], rep.failures


def test_the_real_deploy_scripts_pass_the_real_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(check_contract, "ROOT", check_contract.ROOT)
    rep = Report()
    check_contract.check_heredoc_expansion(rep)
    assert rep.failures == [], rep.failures

def test_a_pipeline_that_stops_reading_is_not_a_test_under_pipefail(tmp_path, monkeypatch):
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
        'set -euo pipefail\nout="$(virsh net-info default)"\n[[ "$out" == *"Active:"*"yes"* ]]\n',
        "set -euo pipefail\nfirst=\"$(printf '%s\\n' \"$xml\" | sed -n '1p')\"\n",
        "set -eu\nif losetup -j f | grep -q .; then echo attached; fi\n",
        "# this file deliberately does not set pipefail\ncat f | grep -q x\n",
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
    """`deploy/portcullis/*.md` is the merge, so the merge is scanned like a script."""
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
            "doctor.sh": "set -euo pipefail\nout=\"$(deploy/doctor.sh --host)\"\n",
        },
    )
    assert len(rep.failures) == 1, rep.failures
    assert "fragments.md" in rep.failures[0], "the gate has to name the document, not just the rule"
    assert "| grep -q" in rep.failures[0]


def test_the_real_deploy_scripts_pass_the_pipefail_gate():
    rep = Report()
    check_contract.check_pipefail_pipelines(rep)
    assert rep.failures == [], rep.failures


def test_matching_a_libvirt_attribute_by_double_quote_reads_a_live_box_as_an_empty_one(tmp_path, monkeypatch):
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
        """BRIDGE="$(printf '%s\\n' "$NET_XML" | sed -n "s:.*<bridge name=[\\"']\\([^\\"']*\\)[\\"'].*:\\1:p")"\n""",
        'GUEST_NET="$(ip -o -4 route show dev "$BRIDGE" | awk \'$1 ~ /\\// {print $1; exit}\')"\n',
        "# the sed that used to read them matched `<ip address=\"...\">` — double quotes, and it matched nothing\n",
        'NET_WHY="libvirt defines \'default\' on $BRIDGE, but $BRIDGE carries no IPv4 address"\n',
    ],
)
def test_a_quote_agnostic_matcher_is_not_the_bug(tmp_path, monkeypatch, script):
    rep = run("check_libvirt_xml_quotes", tmp_path, monkeypatch, {"setup.sh": script})
    assert rep.failures == [], rep.failures


def test_the_real_deploy_scripts_pass_the_libvirt_quote_gate():
    rep = Report()
    check_contract.check_libvirt_xml_quotes(rep)
    assert rep.failures == [], rep.failures


def test_a_fragment_that_does_not_parse_is_a_failed_update(tmp_path, monkeypatch):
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
