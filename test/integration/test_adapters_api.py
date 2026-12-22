"""The adapters screen: what can read what, what holds it, and the one act an operator takes on it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app import adapters_runtime, repo

SITE = "goodsite"
EXAMPLE = Path(__file__).resolve().parents[2] / "adapters" / "examples" / "shape_a.py"


def source_for(version: str, *, trailing: str = "") -> str:
    """The reference shape re-declared as this site, so what the tests install really loads.

    Its hosts are renamed too: an adapter registered under shape A's hosts would answer for a
    different test's URLs for the rest of the session.
    """
    text = EXAMPLE.read_text(encoding="utf-8")
    text = text.replace('SITE_ID = "shape_a"', f'SITE_ID = "{SITE}"', 1)
    text = re.sub(r"HOSTS: tuple\[str, \.\.\.\] = \([^)]*\)", f'HOSTS: tuple[str, ...] = ("{SITE}.example",)', text, count=1)
    return text.replace('ADAPTER_VERSION = "1.0.0"', f'ADAPTER_VERSION = "{version}"', 1) + trailing


@pytest.fixture
def two_versions(db, store, novel):
    """A first version and then a second one, as a redraft leaves the site."""
    adapters_runtime.install(db, store, site_id=SITE, source=source_for("1.0.0"), version="1.0.0", hosts=("goodsite.example",))
    adapters_runtime.install(
        db,
        store,
        site_id=SITE,
        source=source_for("1.1.0", trailing="\n# 1.1.0: the chapter list moved into a <nav>\n"),
        version="1.1.0",
        hosts=("goodsite.example",),
        model="radiance",
        pi_session_id="pi-session-abcdef1234",
    )
    repo.set_novel_adapter(db, novel, SITE)
    return db


# --- the screen --------------------------------------------------------------


def test_a_site_carries_one_adapter_and_the_newest_version_is_it(two_versions, ui_client):
    body = ui_client.get("/api/adapters").json()
    assert [r["site_id"] for r in body["adapters"]] == [SITE], "one card per site, one adapter on it"
    running = body["adapters"][0]
    assert running["version"] == "1.1.0" and running["state"] == "active"
    # provenance: the run that wrote it, the model, and when
    assert running["run"] == "pi-session-a" and running["model"] == "radiance" and running["source"] == "agent"
    assert running["created_at"] > 0
    # blast radius: the novel recorded against the site
    assert running["novels"] == 1
    assert running["hosts"] == ["goodsite.example"]
    assert len(running["digest"]) == 64 and running["stored"]
    assert "diff_path" not in running and "hosts_json" not in running, "the panel gets facts, not store paths"


def test_a_new_version_replaces_the_one_before_it_rather_than_joining_it(two_versions):
    rows = repo.adapter_rows(two_versions)
    assert len(rows) == 1, f"the older version is gone, not kept: {[tuple(r) for r in rows]}"
    assert str(rows[0]["adapter_version"]) == "1.1.0"


def test_installing_the_same_version_string_again_replaces_it(db, store):
    """The old row was matched on (site, version), so a re-install of a version number silently
    left the site with nothing in service at all."""
    first = adapters_runtime.install(db, store, site_id=SITE, source=source_for("1.0.0"), version="1.0.0")
    again = adapters_runtime.install(db, store, site_id=SITE, source=source_for("1.0.0", trailing="\n# re-drafted\n"), version="1.0.0")
    assert again["digest"] != first["digest"], "a re-draft is a different object"
    assert len(repo.adapter_rows(db)) == 1
    assert repo.active_adapter(db, SITE)["adapter_version"] == "1.0.0"
    assert store.read_text(repo.adapter_row(db, SITE)["diff_path"]).endswith("# re-drafted\n")


def test_a_quarantined_site_is_shown_as_out_of_service(two_versions, ui_client):
    adapters_runtime.quarantine(two_versions, SITE, "it kept the page furniture in the body")
    row = ui_client.get("/api/adapters").json()["adapters"][0]
    assert row["state"] == "quarantined" and row["version"] == "1.1.0"


def test_the_screen_says_whether_the_box_holds_the_adapter(two_versions, store, ui_client_with_vm, vm):
    """The one honest answer to "is this running anywhere": what the guest says it loaded."""
    from app.vm_client import VMClient

    guest = VMClient("127.0.0.1", vm.port, "vm-token")
    assert adapters_runtime.sync_to_vm(guest, two_versions, store)["pushed"] == [SITE]
    row = ui_client_with_vm.get("/api/adapters").json()["adapters"][0]
    assert row["in_guest"] is True, row


def test_the_screen_says_nothing_about_a_box_it_cannot_ask(two_versions, ui_client):
    """No guest configured is not the same as a guest that does not hold it."""
    row = ui_client.get("/api/adapters").json()["adapters"][0]
    assert row["in_guest"] is None, row


# --- reading the code -------------------------------------------------------


def test_the_source_comes_back_as_text_and_never_as_a_path(two_versions, ui_client):
    r = ui_client.get(f"/api/adapters/{SITE}/source")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert f'SITE_ID = "{SITE}"' in r.text and 'ADAPTER_VERSION = "1.1.0"' in r.text
    assert ui_client.get("/api/adapters/nosuchsite/source").status_code == 404


# --- the one act ------------------------------------------------------------


def test_quarantine_takes_it_out_of_service(two_versions, ui_client):
    r = ui_client.post(f"/api/adapters/{SITE}/quarantine", json={"reason": "mis-parsed the table of contents"})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == "1.1.0"
    assert repo.adapter_row(two_versions, SITE)["state"] == "quarantined"
    assert repo.active_adapter(two_versions, SITE) is None, "a quarantined adapter is no longer in service"
    events = [e["message"] for e in two_versions.conn.execute("select message from events").fetchall()]
    assert any("mis-parsed the table of contents" in m for m in events), "a quarantine with no reason is a rumour"
    assert ui_client.post("/api/adapters/nosuchsite/quarantine", json={}).status_code == 404


def test_quarantine_by_site_at_version_takes_it_out_of_service(two_versions, ui_client):
    """The guest reports `site@version`; a quarantine asked for in that form must change the
    row, not just report success — the lookup found it, so the update has to too."""
    r = ui_client.post(f"/api/adapters/{SITE}@1.1.0/quarantine", json={"reason": "mis-parsed the table of contents"})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] == 1
    assert repo.adapter_row(two_versions, SITE)["state"] == "quarantined"
    assert repo.active_adapter(two_versions, SITE) is None


def test_a_new_version_puts_a_quarantined_site_back_in_service(two_versions, store, ui_client):
    """Quarantine stops the site; the way back is an adapter, not a rollback."""
    ui_client.post(f"/api/adapters/{SITE}/quarantine", json={"reason": "wrong button"})
    assert repo.active_adapter(two_versions, SITE) is None
    adapters_runtime.install(
        two_versions,
        store,
        site_id=SITE,
        source=source_for("1.2.0", trailing="\n# 1.2.0: re-drafted after the review\n"),
        version="1.2.0",
    )
    body = ui_client.get("/api/adapters").json()
    assert body["adapters"][0]["state"] == "active" and body["adapters"][0]["version"] == "1.2.0"
    assert 'ADAPTER_VERSION = "1.2.0"' in ui_client.get(f"/api/adapters/{SITE}/source").text


def test_adding_a_novel_for_a_quarantined_site_is_refused(two_versions, ui_client):
    adapters_runtime.quarantine(two_versions, SITE, "mis-parsed the table of contents")
    url = f"https://{SITE}.example/read/1"
    for _ in range(2):
        r = ui_client.post("/api/novels", json={"url": url})
        assert r.status_code == 409 and "quarantined" in r.json()["error"], r.text
    assert two_versions.conn.execute("select count(*) from novels where url = ?", (url,)).fetchone()[0] == 0


def test_an_explicit_adapter_id_cannot_sneak_past_the_quarantine(two_versions, ui_client):
    adapters_runtime.quarantine(two_versions, SITE, "mis-parsed the table of contents")
    url = f"https://{SITE}.example/read/9"
    r = ui_client.post("/api/novels", json={"url": url, "adapter_id": SITE})
    assert r.status_code == 409 and "quarantined" in r.json()["error"], r.text
    assert two_versions.conn.execute("select count(*) from novels where url = ?", (url,)).fetchone()[0] == 0


def test_quarantining_twice_says_it_was_already_out_of_service(two_versions, ui_client):
    adapters_runtime.quarantine(two_versions, SITE, "first")
    r = ui_client.post(f"/api/adapters/{SITE}/quarantine", json={"reason": "second"})
    assert r.status_code == 200 and r.json()["changed"] == 0
    events = [e["message"] for e in two_versions.conn.execute("select message from events").fetchall()]
    assert any("was already out of service" in m for m in events), events


def test_an_adapter_installed_while_the_panel_was_asleep_is_still_found(two_versions, ui_client):
    body = ui_client.post("/api/novels", json={"url": f"https://{SITE}.example/read/2"}).json()
    assert body["note"] == "no VM configured: recorded, not probed"
    assert repo.get_novel(two_versions, body["novel_id"])["adapter_id"] == SITE


def test_a_quarantined_site_gets_no_new_draft(two_versions, novel):
    from app import adapter_loop

    adapters_runtime.quarantine(two_versions, SITE, "out of service")
    assert adapter_loop.enqueue_draft(two_versions, novel_id=novel, url=f"https://{SITE}.example/read/1", site_id=SITE) is None


# --- what a quarantine means for the queue ----------------------------------


def test_a_quarantined_adapter_is_not_dispatched_even_though_the_box_still_holds_it(db, store, vm, submit_server):
    """The guest keeps what it was last pushed until it is replaced or rebuilt, so the app is the gate."""
    from app.vm_client import VMClient
    from app.worker import Worker

    client = VMClient("127.0.0.1", vm.port, "vm-token")
    adapters_runtime.install(db, store, site_id=SITE, source=source_for("1.0.0"), version="1.0.0")
    adapters_runtime.sync_to_vm(client, db, store)
    assert SITE in (vm.healthz().get("adapter_digests") or {}), "the box holds it, as it would after a quarantine"

    worker = Worker(db, store, vm=client, submit_url=submit_server.base_url, purpose="scrape")
    assert worker.guest_is_ready_for(SITE) is None

    adapters_runtime.quarantine(db, SITE, "the reviewer found a mis-parse")
    reason = worker.guest_is_ready_for(SITE)
    assert reason and "is quarantined" in reason and "1.0.0" in reason, reason
