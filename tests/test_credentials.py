"""p6mcp.credentials: the logic on an in-memory keyring (every test but one), and one round trip through the real
Windows Credential Manager. The real store was intermittent under pytest-xdist (several workers writing and
reading it at once): the real-store test runs in the xdist group "credential_store" (one worker, shared with the
supervisor test that reads a real token), with names of its own and a short retry on each step."""

import time
import uuid

import pytest
from keyring.errors import PasswordDeleteError

from p6mcp import credentials


class FakeKeyring:
    """keyring's get_password / set_password / delete_password on a dict (deleting a missing entry raises
    PasswordDeleteError, as keyring does)."""

    def __init__(self):
        self.vault: dict = {}

    def get_password(self, service, name):
        return self.vault.get((service, name))

    def set_password(self, service, name, value):
        self.vault[(service, name)] = value

    def delete_password(self, service, name):
        if (service, name) not in self.vault:
            raise PasswordDeleteError(name)
        del self.vault[(service, name)]


@pytest.fixture
def vault(monkeypatch) -> dict:
    fake = FakeKeyring()
    monkeypatch.setenv("P6MCP_SECRET_SERVICE", "P6MCP-test-fake")
    monkeypatch.setattr(credentials, "_keyring", lambda: fake)
    return fake.vault


def test_set_get_delete(vault):
    assert credentials.get("x") is None
    credentials.set("x", "value-1")
    assert credentials.get("x") == "value-1" and vault == {("P6MCP-test-fake", "x"): "value-1"}
    assert credentials.delete("x") is True
    assert credentials.get("x") is None
    assert credentials.delete("x") is False


def test_http_token_created_once_and_regenerated(vault):
    t1 = credentials.http_token()
    assert len(t1) >= 40 and credentials.http_token() == t1
    t2 = credentials.regenerate_http_token()
    assert t2 != t1 and credentials.http_token() == t2


def test_database_password_key_and_empty_refused(vault):
    credentials.set(credentials.db_key("demo"), "pw")
    assert credentials.get("db:demo") == "pw"
    with pytest.raises(ValueError):
        credentials.set("x", "")


def test_store_errors_become_secret_store_errors(monkeypatch):
    class Broken:
        def get_password(self, *a):
            raise OSError("vault locked")
        set_password = delete_password = get_password
    monkeypatch.setattr(credentials, "_keyring", lambda: Broken())
    for call in (lambda: credentials.get("x"), lambda: credentials.set("x", "v"), lambda: credentials.delete("x")):
        with pytest.raises(credentials.SecretStoreError, match="vault locked"):
            call()


def test_mask():
    assert credentials.mask("abcdef123456").endswith("3456") and "abcdef" not in credentials.mask("abcdef123456")
    assert credentials.mask(None) == ""


def settle(step, ok=lambda v: True, tries: int = 5, pause: float = 0.2):
    """step() until it neither raises SecretStoreError nor gives a value ok() refuses, a few short tries apart
    (the last try's outcome is returned or raised)."""
    for k in range(tries):
        try:
            v = step()
        except credentials.SecretStoreError:
            if k == tries - 1:
                raise
        else:
            if ok(v) or k == tries - 1:
                return v
        time.sleep(pause)


@pytest.mark.xdist_group("credential_store")
def test_real_credential_manager_round_trip(monkeypatch):
    monkeypatch.setenv("P6MCP_SECRET_SERVICE", f"P6MCP-test-{uuid.uuid4().hex}")
    name, value = f"x-{uuid.uuid4().hex[:8]}", f"value-{uuid.uuid4().hex}"
    try:
        settle(lambda: credentials.get("probe"))
    except credentials.SecretStoreError as e:
        pytest.skip(f"no usable credential store here: {e}")
    try:
        assert settle(lambda: credentials.get(name), lambda v: v is None) is None
        settle(lambda: credentials.set(name, value))
        assert settle(lambda: credentials.get(name), lambda v: v == value) == value
        assert settle(lambda: credentials.delete(name)) in (True, False)  # False: a retried delete after it worked
        assert settle(lambda: credentials.get(name), lambda v: v is None) is None
    finally:
        try:
            credentials.delete(name)
        except credentials.SecretStoreError:
            pass
