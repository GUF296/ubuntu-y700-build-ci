#!/usr/bin/python3 -I
"""Keep the image's unchanged local test credential out of SSH password authentication.

Used only by the explicit test-secret build path. Installed PAM code never
reads a password or standard input; ordinary authentication remains pam_unix.
"""
import hashlib
import hmac
import os
import re
import stat
import sys
import tempfile

STATE = "/etc/tb321fu-ssh-bootstrap"
PAM = "/etc/pam.d/sshd"
EXEC = "/usr/libexec/tb321fu-ssh-test-credential.py"
# Exact vendor PAM text in Ubuntu's Resolute ARM64 OpenSSH 10.2p1-2ubuntu3.8.
# A changed vendor file must be reviewed rather than guessing a safe insertion.
STOCK_PAM = "d72d52e69884891a1ab0a8f377e3d6ee3d74065e08b8537a30235306c0d50e23"
STOCK_CONFIG = "f5f0b40412fd9a84b787d967efbcb576728d398e8d40d0d32c825004a04a4999"
SAFE = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK


def require(ok):
    if not ok:
        raise ValueError("unexpected local authentication policy")


def read_private(name, limit, mode=None, directory=None):
    with os.fdopen(os.open(name, os.O_RDONLY | SAFE, dir_fd=directory), "rb") as fp:
        s = os.fstat(fp.fileno())
        require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == 0)
        if mode is None:  # /etc/shadow can be owned by group shadow and 0640.
            require(not s.st_mode & 0o027)
        else:
            require(s.st_gid == 0 and stat.S_IMODE(s.st_mode) == mode)
        require(0 < s.st_size <= limit)
        data = fp.read(limit + 1)
        require(len(data) == s.st_size and len(data) <= limit)
        return data


def verifier(user):
    entries = []
    for line in read_private("/etc/shadow", 1 << 20).splitlines():
        fields = line.split(b":")
        if fields[0] == user.encode("ascii"):
            require(len(fields) == 9 and re.fullmatch(rb"\$[A-Za-z0-9.-]+\$[A-Za-z0-9./=$,-]{8,512}", fields[1]))
            entries.append(fields[1])
    require(len(entries) == 1)
    return hashlib.sha256(b"tb321fu:ssh-bootstrap:v1\0" + user.encode("ascii") + b"\0" + entries[0]).hexdigest().encode() + b"\n"


def state(user, seed=False):
    value = verifier(user)
    if seed:
        os.mkdir(STATE, 0o700)  # Never silently reseed on reinstall or after a password change.
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | SAFE)
    try:
        s = os.fstat(fd)
        require(s.st_uid == s.st_gid == 0 and stat.S_IMODE(s.st_mode) == 0o700)
        if seed:
            with os.fdopen(os.open("v1", os.O_WRONLY | os.O_CREAT | os.O_EXCL | SAFE, 0o400, dir_fd=fd), "wb") as fp:
                fp.write(value)
                fp.flush()
                os.fsync(fp.fileno())
            os.fsync(fd)
        original = read_private("v1", 65, 0o400, fd)
        require(re.fullmatch(rb"[0-9a-f]{64}\n", original))
        return hmac.compare_digest(value, original)
    finally:
        os.close(fd)


def pam_block(user):
    return (f"auth [success=1 default=ignore] pam_succeed_if.so quiet user != {user}\n"
            f"auth requisite pam_exec.so quiet quiet_log type=auth {EXEC} check {user}\n").encode()


def guarded(data, user):
    anchor = b"@include common-auth\n"
    gate = pam_block(user) + anchor
    return data.count(gate) == 1 and hashlib.sha256(data.replace(gate, anchor)).hexdigest() == STOCK_PAM


def stock_server_policy():
    # PAMServiceName can also be set in Match, so validating one sampled
    # address does not authenticate all network paths. Stock's only Include
    # is /etc/ssh/sshd_config.d/*.conf. Only the dedicated profile is closed.
    require(hashlib.sha256(read_private("/etc/ssh/sshd_config", 16384, 0o644)).hexdigest()==STOCK_CONFIG)
    fd = os.open("/etc/ssh/sshd_config.d", os.O_RDONLY | os.O_DIRECTORY | SAFE)
    try:
        s = os.fstat(fd)
        require(s.st_uid == s.st_gid == 0 and not s.st_mode & 0o022 and
                not any(name.endswith(".conf") for name in os.listdir(fd)))
    finally:
        os.close(fd)
    defaults=read_private("/etc/default/ssh", 16384, 0o644)
    require([l.strip() for l in defaults.splitlines() if l.strip() and not l.lstrip().startswith(b"#")] == [b"SSHD_OPTS="])


def policy(user, install):
    anchor = b"@include common-auth\n"
    block = pam_block(user)
    data = read_private(PAM, 16384, 0o644)
    if install:
        require(data.count(anchor) == 1 and hashlib.sha256(data).hexdigest() == STOCK_PAM)
        fd, temporary = tempfile.mkstemp(dir="/etc/pam.d", prefix=".tb321fu-test-")
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(data.replace(anchor, block + anchor))
                fp.flush()
                os.fchmod(fp.fileno(), 0o644)
                os.fsync(fp.fileno())
            os.replace(temporary, PAM)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)
    else:
        require(guarded(data, user))


def main(args):
    require(len(args) == 2 and os.geteuid() == 0)
    mode, user = args
    require(user != "root" and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", user))
    if mode == "check":
        require(os.environ.get("PAM_TYPE") == "auth" and os.environ.get("PAM_SERVICE") == "sshd"
                and os.environ.get("PAM_USER") == user)
        return 1 if state(user) else 0
    require(os.getuid() == 0 and "PAM_TYPE" not in os.environ and mode in ("install", "seal"))
    stock_server_policy()
    if mode == "install":
        require(state(user, seed=True))
        policy(user, install=True)
    policy(user, install=False)
    require(state(user))
    return 0


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except (ValueError, OSError, UnicodeError):
        code = 1
    raise SystemExit(code)
