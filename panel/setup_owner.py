import getpass
import os

from panel.auth import AUTH_PATH, PASSWORD_HASHER


def main():
    if AUTH_PATH.exists():
        raise SystemExit("Owner password already configured.")

    password = getpass.getpass("Owner password: ")
    confirmation = getpass.getpass("Repeat password: ")

    if password != confirmation:
        raise SystemExit("Passwords do not match.")

    if not 12 <= len(password) <= 256:
        raise SystemExit("Password must contain 12-256 characters.")

    password_hash = PASSWORD_HASHER.hash(password)

    AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL

    with os.fdopen(
        os.open(AUTH_PATH, flags, 0o600),
        "w",
        encoding="ascii",
    ) as file:
        file.write(password_hash)
        file.flush()
        os.fsync(file.fileno())

    print("OWNER PASSWORD CONFIGURED")


if __name__ == "__main__":
    main()
