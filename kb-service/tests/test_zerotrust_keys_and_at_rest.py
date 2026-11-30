import stat

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from kb.zerotrust.at_rest import EncryptionError, decrypt_text, encrypt_text, load_or_generate_fernet_key
from kb.zerotrust.keys import load_or_generate_ed25519_key


def test_ed25519_key_generated_and_persisted(tmp_path):
    path = tmp_path / "notary.pem"
    assert not path.exists()
    key = load_or_generate_ed25519_key(path)
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_ed25519_key_reloaded_is_the_same_key(tmp_path):
    path = tmp_path / "notary.pem"
    key1 = load_or_generate_ed25519_key(path)
    key2 = load_or_generate_ed25519_key(path)  # second call loads, doesn't regenerate

    signature = key1.sign(b"test message")
    key2.public_key().verify(signature, b"test message")  # must not raise: same key


def test_ed25519_key_refuses_group_readable_file(tmp_path):
    path = tmp_path / "notary.pem"
    load_or_generate_ed25519_key(path)
    path.chmod(0o644)  # simulate a misconfigured, overly-permissive file

    with pytest.raises(PermissionError):
        load_or_generate_ed25519_key(path)


def test_fernet_key_generated_and_persisted(tmp_path):
    path = tmp_path / "at_rest.key"
    key = load_or_generate_fernet_key(path)
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(key) > 0


def test_encrypt_decrypt_round_trip(tmp_path):
    key = load_or_generate_fernet_key(tmp_path / "at_rest.key")
    plaintext = "sensitive artifact content, should not sit in the clear"
    token = encrypt_text(key, plaintext)
    assert plaintext not in token  # not just base64 of the same bytes
    assert decrypt_text(key, token) == plaintext


def test_decrypt_fails_with_wrong_key(tmp_path):
    key_a = load_or_generate_fernet_key(tmp_path / "a.key")
    key_b = load_or_generate_fernet_key(tmp_path / "b.key")
    token = encrypt_text(key_a, "secret")
    with pytest.raises(EncryptionError):
        decrypt_text(key_b, token)
