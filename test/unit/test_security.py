"""The gates: edge key + admins group on every route, machine token both directions,
and the rule that an unkeyed app may never listen on a network address."""

from __future__ import annotations

import pytest

from app.api.security import (
    ADMIN_GROUP,
    EDGE_HEADER,
    GROUPS_HEADER,
    EdgeGuard,
    GuardError,
    bearer,
    bind_allowed,
    is_loopback,
    token_ok,
)

KEY = "test-edge-key"


def hdr(key: str | None = KEY, groups: str | None = ADMIN_GROUP) -> dict[str, str]:
    out = {}
    if key is not None:
        out[EDGE_HEADER] = key
    if groups is not None:
        out[GROUPS_HEADER] = groups
    return out


# --- dev mode can never be open ------------------------------------------------


@pytest.mark.parametrize("bind", ["127.0.0.1", "localhost", "::1"])
def test_dev_mode_may_bind_loopback(bind):
    assert bind_allowed(bind, None) is True


@pytest.mark.parametrize("bind", ["0.0.0.0", "172.17.0.4", "192.168.1.20"])
def test_dev_mode_refuses_a_network_bind(bind):
    assert bind_allowed(bind, None) is False, "unkeyed + routable is never allowed"


@pytest.mark.parametrize("bind", ["0.0.0.0", "172.17.0.4"])
def test_with_a_key_any_bind_is_fine(bind):
    assert bind_allowed(bind, KEY) is True


def test_loopback_detection_covers_names_and_addresses():
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("172.17.0.1") and not is_loopback(None) and not is_loopback("")


# --- edge guard ---------------------------------------------------------------


def test_keyed_guard_accepts_key_plus_admins():
    EdgeGuard(KEY).check(hdr())


def test_missing_edge_key_is_403():
    with pytest.raises(GuardError) as exc:
        EdgeGuard(KEY).check(hdr(key=None))
    assert exc.value.status == 403 and "edge key" in exc.value.reason


def test_wrong_edge_key_is_403_not_500():
    with pytest.raises(GuardError) as exc:
        EdgeGuard(KEY).check(hdr(key="a-partial-prefix-of-the-real-key"))
    assert exc.value.status == 403


def test_missing_admins_group_is_403():
    with pytest.raises(GuardError) as exc:
        EdgeGuard(KEY).check(hdr(groups=None))
    assert exc.value.status == 403 and "Remote-Groups" in exc.value.reason


def test_wrong_group_is_403():
    with pytest.raises(GuardError):
        EdgeGuard(KEY).check(hdr(groups="everyone"))


def test_group_list_is_parsed_case_insensitively_and_with_semicolons():
    EdgeGuard(KEY).check(hdr(groups="readers; Admins"))


def test_allowed_group_is_configurable_for_a_read_only_surface():
    reader = EdgeGuard(KEY, allowed_groups=frozenset({"readers"}))
    reader.check(hdr(groups="readers"))
    with pytest.raises(GuardError):
        reader.check(hdr(groups="admins"))


def test_require_admin_false_means_any_keyed_request():
    open_to_family = EdgeGuard(KEY, require_admin=False)
    open_to_family.check(hdr(groups="everyone"))
    open_to_family.check(hdr(groups=None))
    with pytest.raises(GuardError), open_to_family.check(hdr(key=None)):
        pass


def test_headers_are_case_insensitive_because_http_is():
    from fastapi.datastructures import Headers

    EdgeGuard(KEY).check(Headers({EDGE_HEADER.title(): KEY, GROUPS_HEADER.title(): ADMIN_GROUP}))


def test_dev_guard_allows_everything_because_startup_guarded_the_bind():
    EdgeGuard(None).check({})


# --- machine tokens -----------------------------------------------------------


def test_token_check_is_strict_and_empty_expected_never_matches():
    assert token_ok("vm-token", "vm-token") is True
    assert token_ok("vm-toke", "vm-token") is False
    assert token_ok(None, "vm-token") is False
    assert token_ok("anything", "") is False, "an unset token must not accept the world"


def test_bearer_prefix_is_optional_and_whitespace_tolerant():
    assert bearer("Bearer vm-token") == "vm-token"
    assert bearer("bearer   vm-token ") == "vm-token"
    assert bearer("vm-token") == "vm-token"
    assert bearer(None) == ""
