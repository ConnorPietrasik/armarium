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
