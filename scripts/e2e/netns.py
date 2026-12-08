#!/usr/bin/env python3
"""LR-026 §3.1: run a command in a network namespace with no route out.

    sudo -E python3 scripts/e2e/netns.py --user <name> -- <command> [args...]

As root it creates a fresh network namespace, in which only the loopback
interface exists, brings `lo` up, verifies that nothing else is present, then
drops to the named unprivileged user and execs the command. Every process the
command starts (database, Redis, doubles, API, worker, ticker, web, browser)
inherits the namespace, so nothing can reach the outside: not a client that
ignores HTTPS_PROXY, not a raw socket, not DNS, not the browser.

There is no fallback. If the namespace cannot be created, `lo` cannot be
brought up, another interface is present, or privileges cannot be dropped, it
exits non-zero and runs nothing (Codex, #339 §10.4: refuse the run if isolation
cannot be established).
"""
import argparse
import ctypes
import fcntl
import os
import pwd
import socket
import struct
import sys

CLONE_NEWNET = 0x40000000
SIOCGIFFLAGS, SIOCSIFFLAGS, IFF_UP = 0x8913, 0x8914, 0x1


def refuse(message):
    print(f"netns: REFUSED, nothing was run: {message}", file=sys.stderr)
    sys.exit(2)


def interfaces():
    # if_nameindex() asks the kernel about the CURRENT network namespace; unlike
    # /sys/class/net it needs no remount, so the host is never touched.
    return sorted(name for _, name in socket.if_nameindex())


def isolate():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.unshare(CLONE_NEWNET) != 0:
        refuse(f"unshare(CLONE_NEWNET) failed: {os.strerror(ctypes.get_errno())}")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    flags = struct.unpack("16sH", fcntl.ioctl(sock, SIOCGIFFLAGS, struct.pack("16sH", b"lo", 0)))[1]
    fcntl.ioctl(sock, SIOCSIFFLAGS, struct.pack("16sH", b"lo", flags | IFF_UP))
    sock.close()
    found = interfaces()
    if found != ["lo"]:
        refuse(f"expected only lo in the namespace, found {found}")


def drop_to(user):
    try:
        entry = pwd.getpwnam(user)
    except KeyError:
        refuse(f"unknown user {user!r}")
    if entry.pw_uid == 0:
        refuse("the workload must not run as root")
    os.initgroups(entry.pw_name, entry.pw_gid)
    os.setgid(entry.pw_gid)
    os.setuid(entry.pw_uid)
    if os.geteuid() == 0 or os.getuid() == 0:
        refuse("could not drop root privileges")
    os.environ.update(HOME=entry.pw_dir, USER=entry.pw_name, LOGNAME=entry.pw_name)
    os.environ["E2E_NETNS"] = "1"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--user", required=True, help="unprivileged user to run the command as")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        refuse("no command given")
    if os.geteuid() != 0:
        refuse("must start as root (use sudo -E) to create the namespace")
    isolate()
    drop_to(args.user)
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()
