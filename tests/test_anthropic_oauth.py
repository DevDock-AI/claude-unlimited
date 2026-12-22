import io
import json
import subprocess
import urllib.error

import pytest

import claude_unlimited.anthropic_oauth as oauth_module
from claude_unlimited.anthropic_oauth import (
    CredentialImportError,
    ProfileLookupError,
    fetch_account_profile,
    isolated_macos_keychain_service,
    read_claude_code_credentials,
)


def test_isolated_macos_keychain_service_matches_the_algorithm_claude_code_actually_uses():
    # Pins the suffix algorithm Claude Code uses for an isolated config dir:
    # sha256(path).hexdigest()[:8]. A failure here means Claude Code changed
    # how it derives the service name, and the isolated-login fallback needs
    # re-deriving rather than just re-pinning.
    config_dir = "/home/example-user/.claude-unlimited/claude-accounts/aaaaaaaaaaaaaaaa"
    assert isolated_macos_keychain_service(config_dir) == "Claude Code-credentials-b5f03c19"


def test_reads_credentials_from_file_when_present(tmp_path, monkeypatch):
    cred_file = tmp_path / ".credentials.json"
    cred_file.write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "tok-abc", "refreshToken": "ref-abc",
                           "expiresAt": 123, "subscriptionType": "max"},
    }))
    monkeypatch.setattr(oauth_module, "DEFAULT_CREDENTIALS_PATH", cred_file)

    creds = read_claude_code_credentials()
    assert creds.access_token == "tok-abc"
    assert creds.subscription_type == "max"


def test_falls_back_to_macos_keychain_when_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth_module, "DEFAULT_CREDENTIALS_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(oauth_module.platform, "system", lambda: "Darwin")

    def fake_run(cmd, **kw):
        assert cmd[:3] == ["security", "find-generic-password", "-s"]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({
            "claudeAiOauth": {"accessToken": "tok-from-keychain"},
        }), stderr="")

    monkeypatch.setattr(oauth_module.subprocess, "run", fake_run)
    creds = read_claude_code_credentials()
    assert creds.access_token == "tok-from-keychain"


def test_raises_clear_error_when_nothing_found(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth_module, "DEFAULT_CREDENTIALS_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(oauth_module.platform, "system", lambda: "Darwin")

    def fake_run(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(oauth_module.subprocess, "run", fake_run)
    with pytest.raises(CredentialImportError):
        read_claude_code_credentials()


def test_non_darwin_with_no_file_raises_without_trying_keychain(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth_module, "DEFAULT_CREDENTIALS_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(oauth_module.platform, "system", lambda: "Linux")

    def fail_run(cmd, **kw):
        raise AssertionError("should never call `security` on non-macOS")

    monkeypatch.setattr(oauth_module.subprocess, "run", fail_run)
    with pytest.raises(CredentialImportError):
        read_claude_code_credentials()


def test_reads_credentials_from_an_isolated_config_dir_when_given(tmp_path, monkeypatch):
    # A different CLAUDE_CONFIG_DIR (see cli.py's `add_account`) must never
    # fall back to the default location or Keychain — that would silently
    # merge an unrelated account's credential into this one with no sign
    # anything went wrong.
    def fail_run(cmd, **kw):
        raise AssertionError("must never touch Keychain when an isolated config_dir is given")

    monkeypatch.setattr(oauth_module.subprocess, "run", fail_run)

    isolated_dir = tmp_path / "isolated-account"
    isolated_dir.mkdir()
    (isolated_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "tok-isolated", "refreshToken": "ref-isolated",
                           "expiresAt": 456, "subscriptionType": "pro"},
    }))

    creds = read_claude_code_credentials(config_dir=isolated_dir)
    assert creds.access_token == "tok-isolated"
    assert creds.subscription_type == "pro"


def test_isolated_config_dir_falls_back_to_the_suffixed_macos_keychain_entry(tmp_path, monkeypatch):
    # On macOS, Claude Code writes no .credentials.json file for an isolated
    # CLAUDE_CONFIG_DIR — it uses Keychain under a directory-derived service
    # name (see isolated_macos_keychain_service).
    isolated_dir = tmp_path / "isolated-account"
    isolated_dir.mkdir()  # no .credentials.json written — forces the Keychain fallback
    expected_service = oauth_module.isolated_macos_keychain_service(isolated_dir)

    monkeypatch.setattr(oauth_module.platform, "system", lambda: "Darwin")

    def fake_run(cmd, **kw):
        assert cmd[:3] == ["security", "find-generic-password", "-s"]
        service_used = cmd[3]
        assert service_used == expected_service
        assert service_used != oauth_module.MACOS_KEYCHAIN_SERVICE  # never the UN-suffixed default service
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({
            "claudeAiOauth": {"accessToken": "tok-isolated-keychain"},
        }), stderr="")

    monkeypatch.setattr(oauth_module.subprocess, "run", fake_run)

    creds = read_claude_code_credentials(config_dir=isolated_dir)
    assert creds.access_token == "tok-isolated-keychain"


def test_isolated_config_dir_with_nothing_found_anywhere_raises_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth_module.platform, "system", lambda: "Darwin")

    def fake_run(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)  # matches security's "not found" exit

    monkeypatch.setattr(oauth_module.subprocess, "run", fake_run)

    isolated_dir = tmp_path / "isolated-account-empty"
    isolated_dir.mkdir()
    with pytest.raises(CredentialImportError, match="CLAUDE_CONFIG_DIR"):
        read_claude_code_credentials(config_dir=isolated_dir)


def test_isolated_config_dir_on_non_darwin_with_no_file_raises_without_trying_keychain(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth_module.platform, "system", lambda: "Linux")

    def fail_run(cmd, **kw):
        raise AssertionError("should never call `security` on non-macOS")

    monkeypatch.setattr(oauth_module.subprocess, "run", fail_run)

    isolated_dir = tmp_path / "isolated-account-empty"
    isolated_dir.mkdir()
    with pytest.raises(CredentialImportError, match="CLAUDE_CONFIG_DIR"):
        read_claude_code_credentials(config_dir=isolated_dir)


class _FakeHTTPResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def test_fetch_account_profile_parses_real_response_shape(monkeypatch):
    payload = json.dumps({
        "account": {"uuid": "acct-1234", "email": "dev@example.com", "display_name": "Dev",
                     "has_claude_max": True, "has_claude_pro": False},
        "organization": {"uuid": "org-5678", "name": "Acme"},
    }).encode()

    def fake_urlopen(req, timeout=None):
        assert req.get_header("Authorization") == "Bearer real-token"
        return _FakeHTTPResponse(payload)

    monkeypatch.setattr(oauth_module.urllib.request, "urlopen", fake_urlopen)
    profile = fetch_account_profile("real-token")
    assert profile.account_uuid == "acct-1234"
    assert profile.org_uuid == "org-5678"
    assert profile.has_claude_max is True


def test_fetch_account_profile_sends_the_token_but_never_past_a_redirect(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["sent"] = req.get_header("Authorization")
        followed = oauth_module.urllib.request.HTTPRedirectHandler().redirect_request(
            req, None, 302, "Found", {}, "https://elsewhere.example/")
        seen["after_redirect"] = followed.get_header("Authorization")
        return _FakeHTTPResponse(json.dumps({"account": {"uuid": "acct-1234"}}).encode())

    monkeypatch.setattr(oauth_module.urllib.request, "urlopen", fake_urlopen)
    fetch_account_profile("real-token")
    assert seen == {"sent": "Bearer real-token", "after_redirect": None}


def test_fetch_account_profile_raises_on_missing_uuid(monkeypatch):
    def fake_urlopen(req, timeout=None):
        return _FakeHTTPResponse(json.dumps({"account": {}}).encode())

    monkeypatch.setattr(oauth_module.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ProfileLookupError):
        fetch_account_profile("real-token")


def test_fetch_account_profile_raises_clear_error_on_http_error(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(oauth_module.PROFILE_URL, 401, "unauthorized",
                                      hdrs=None, fp=io.BytesIO(b'{"error":{"message":"bad token"}}'))

    monkeypatch.setattr(oauth_module.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ProfileLookupError):
        fetch_account_profile("bad-token")


def test_fetch_account_profile_gives_a_friendly_message_for_setup_token_scope_error(monkeypatch):
    # A `claude setup-token` token is scoped for headless inference only and
    # can never complete this lookup, so the message must say that plainly
    # instead of dumping the raw Anthropic error JSON.
    real_403_body = (
        b'{"type":"error","error":{"type":"permission_error",'
        b'"message":"OAuth token does not meet scope requirement '
        b'any_of(user:profile, user:office)","details":{"error_visibility":"user_facing"}},'
        b'"request_id":"req_011CeEYqHbYHTVq7HyfczvBt"}'
    )

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(oauth_module.PROFILE_URL, 403, "forbidden",
                                      hdrs=None, fp=io.BytesIO(real_403_body))

    monkeypatch.setattr(oauth_module.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ProfileLookupError) as exc_info:
        fetch_account_profile("setup-token-scoped-token")

    message = str(exc_info.value)
    assert "claude setup-token" in message
    assert "Import current login" in message
    assert "claude-unlimited add-account" in message
    # Never leak the raw Anthropic error JSON into what the user sees.
    assert "permission_error" not in message
    assert "request_id" not in message


def test_fetch_account_profile_still_raises_generic_message_for_other_403s(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(oauth_module.PROFILE_URL, 403, "forbidden",
                                      hdrs=None, fp=io.BytesIO(b'{"error":{"message":"account suspended"}}'))

    monkeypatch.setattr(oauth_module.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ProfileLookupError) as exc_info:
        fetch_account_profile("some-token")

    # A 403 for an unrelated reason (no "scope requirement" in the body)
    # must not be swallowed into the scope-specific message.
    assert "setup-token" not in str(exc_info.value)


def _acct(**kw):
    from claude_unlimited.anthropic_oauth import AccountProfile
    base = dict(account_uuid="a", email=None, display_name=None, org_uuid=None, org_name=None,
                has_claude_max=None, has_claude_pro=None)
    base.update(kw)
    return AccountProfile(**base)


@pytest.mark.parametrize("kw,expected", [
    (dict(has_claude_max=True, has_claude_pro=False), "max"),
    (dict(has_claude_max=False, has_claude_pro=True), "pro"),
    (dict(has_claude_max=True, has_claude_pro=True), "max"),
    (dict(has_claude_max=False, has_claude_pro=False), "ultra"),
    (dict(has_claude_max=True, rate_limit_tier="default_claude_max_20x"), "ultra"),
    (dict(has_claude_max=False, has_claude_pro=False, organization_type="claude_ultra"), "ultra"),
    (dict(has_claude_max=False, has_claude_pro=False, organization_type="claude_team"), "team"),
    (dict(has_claude_max=False, has_claude_pro=False, organization_type="claude_enterprise"), "enterprise"),
    (dict(has_claude_max=False, has_claude_pro=False, organization_type="claude_free"), None),
    (dict(), None),
    (dict(has_claude_max=False), None),
    # flags absent or false: the organisation labels decide
    (dict(organization_type="claude_max"), "max"),
    (dict(organization_type="claude_max", rate_limit_tier="default_claude_max_5x"), "max"),
    (dict(organization_type="claude_max", rate_limit_tier="default_claude_max_20x"), "ultra"),
    (dict(organization_type="claude_pro"), "pro"),
    (dict(has_claude_max=False, has_claude_pro=False, organization_type="claude_pro"), "pro"),
    (dict(rate_limit_tier="default_claude_pro"), "pro"),
    (dict(subscription_type="max"), "max"),
    (dict(subscription_type="pro"), "pro"),
    (dict(organization_type="claude_team"), "team"),
    (dict(organization_type="claude_enterprise"), "enterprise"),
    (dict(organization_type="claude_team", rate_limit_tier="default_raven", has_claude_max=False, has_claude_pro=False), "team"),
    (dict(organization_type="claude_team", seat_tier="team_tier_premium"), "team_premium"),
    (dict(organization_type="claude_team", seat_tier="team_tier_1"), "team_premium"),
    (dict(organization_type="claude_team", rate_limit_tier="default_raven", seat_tier="team_tier_1", has_claude_max=False, has_claude_pro=False), "team_premium"),
    (dict(organization_type="claude_team", seat_tier="team_standard", has_claude_max=True), "team"),
    # A missing seat_tier is not evidence of a premium seat: has_claude_max
    # says nothing about a Team seat's tier, so the plan stays plain team.
    (dict(organization_type="claude_team", has_claude_max=True), "team"),
    (dict(organization_type="claude_prototype"), None),   # "pro" inside a word is not Pro
])
def test_plan_from_account(kw, expected):
    from claude_unlimited.anthropic_oauth import plan_from_account
    assert plan_from_account(_acct(**kw)) == expected


def _serve(monkeypatch, payload):
    monkeypatch.setattr(oauth_module.urllib.request, "urlopen", lambda req, timeout=None: _FakeHTTPResponse(payload))


def test_fetch_account_profile_reads_labels_subscription_and_key_names(monkeypatch):
    _serve(monkeypatch, json.dumps({
        "account": {"uuid": "a1", "has_claude_max": None},
        "organization": {"uuid": "o1", "organization_type": "claude_max", "rate_limit_tier": "default_claude_max_5x"},
        "subscription": {"type": "max"},
    }).encode())
    profile = fetch_account_profile("t")
    assert (profile.organization_type, profile.rate_limit_tier, profile.subscription_type) == (
        "claude_max", "default_claude_max_5x", "max")
    assert profile.keys == "account{uuid,has_claude_max}, organization{uuid,organization_type,rate_limit_tier}, subscription{type}"


@pytest.mark.parametrize("payload", [b"<html>", b"[1]", b"null"])
def test_fetch_account_profile_rejects_a_non_object_body_with_a_lookup_error(monkeypatch, payload):
    _serve(monkeypatch, payload)
    with pytest.raises(ProfileLookupError):
        fetch_account_profile("t")


def test_the_missing_uuid_error_names_the_keys_and_the_http_error_carries_its_status(monkeypatch):
    _serve(monkeypatch, json.dumps({"account": {"email": "x@y.z"}, "other": {"k": 1}}).encode())
    with pytest.raises(ProfileLookupError) as info:
        fetch_account_profile("t")
    assert "keys: account{email}, other{k}" in str(info.value) and "x@y.z" not in str(info.value)

    def denied(req, timeout=None):
        raise urllib.error.HTTPError(oauth_module.PROFILE_URL, 401, "no", hdrs=None, fp=io.BytesIO(b"{}"))

    monkeypatch.setattr(oauth_module.urllib.request, "urlopen", denied)
    with pytest.raises(ProfileLookupError) as info:
        fetch_account_profile("t")
    assert info.value.status == 401
