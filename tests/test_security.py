from pwdlib import PasswordHash
from pwdlib.hashers.bcrypt import BcryptHasher

from app.core.security import verify_and_upgrade, verify_password

PASSWORD = "correct-horse-battery-1"


def test_bcrypt_hash_is_lazily_upgraded_to_argon2() -> None:
    legacy_hash = PasswordHash([BcryptHasher()]).hash(PASSWORD)
    assert legacy_hash.startswith("$2")

    valid, upgraded_hash = verify_and_upgrade(PASSWORD, legacy_hash)

    assert valid is True
    assert upgraded_hash is not None
    assert upgraded_hash.startswith("$argon2")
    assert verify_password(PASSWORD, upgraded_hash) is True
    assert verify_and_upgrade(PASSWORD, upgraded_hash) == (True, None)
    assert verify_and_upgrade("wrong-password", legacy_hash) == (False, None)
