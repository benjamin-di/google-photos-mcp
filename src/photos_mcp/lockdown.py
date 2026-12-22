"""Give up, for good, everything a process does not need in order to turn bytes it already has into other bytes.

``enter()`` installs a seccomp filter over the whole process (Linux, x86-64 and arm64): a short list of system calls
for memory, for time, and for reading and writing descriptors that are already open. Everything else is refused with
EPERM: opening, creating, deleting or renaming files, sockets, starting processes, signalling or inspecting others.
It cannot be undone. Import and warm up everything first.
"""

from __future__ import annotations

import ctypes
import os
import platform
import struct
import sys

# name: (x86-64, arm64), from asm/unistd_64.h and asm-generic/unistd.h.
ALLOWED = {
    "read": (0, 63), "write": (1, 64), "close": (3, 57), "fstat": (5, 80), "lseek": (8, 62), "mmap": (9, 222),
    "mprotect": (10, 226), "munmap": (11, 215), "brk": (12, 214), "rt_sigaction": (13, 134),
    "rt_sigprocmask": (14, 135), "rt_sigreturn": (15, 139), "pread64": (17, 67), "writev": (20, 66),
    "sched_yield": (24, 124), "mremap": (25, 216), "madvise": (28, 233), "getpid": (39, 172), "exit": (60, 93),
    "sigaltstack": (131, 132), "gettid": (186, 178), "futex": (202, 98), "sched_getaffinity": (204, 123),
    "clock_gettime": (228, 113), "clock_nanosleep": (230, 115), "exit_group": (231, 94), "getrandom": (318, 278),
    "rseq": (334, 293),
}  # fmt: skip
# machine: (column above, AUDIT_ARCH_*, number of seccomp(2))
MACHINES = {"x86_64": (0, 0xC000003E, 317), "aarch64": (1, 0xC00000B7, 277)}

PR_SET_NO_NEW_PRIVS = 38
SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_TSYNC = 1, 1
RET_KILL_PROCESS, RET_ERRNO_EPERM, RET_ALLOW = 0x80000000, 0x00050001, 0x7FFF0000
LOAD, JUMP_EQUAL, RETURN = 0x20, 0x15, 0x06  # BPF_LD|W|ABS, BPF_JMP|JEQ|K, BPF_RET|K
NR_OFFSET, ARCH_OFFSET = 0, 4  # in struct seccomp_data


def supported() -> bool:
    return sys.platform == "linux" and platform.machine() in MACHINES and sys.maxsize > 2**32


def program(machine: str) -> bytes:
    """The filter: another architecture's calls end the process, listed calls pass, the rest are refused."""
    column, arch, _ = MACHINES[machine]
    numbers = sorted(numbers[column] for numbers in ALLOWED.values())
    steps = [
        (LOAD, 0, 0, ARCH_OFFSET),
        (JUMP_EQUAL, 1, 0, arch),
        (RETURN, 0, 0, RET_KILL_PROCESS),
        (LOAD, 0, 0, NR_OFFSET),
        *((JUMP_EQUAL, len(numbers) - index, 0, number) for index, number in enumerate(numbers)),
        (RETURN, 0, 0, RET_ERRNO_EPERM),
        (RETURN, 0, 0, RET_ALLOW),
    ]
    return b"".join(struct.pack("=HBBI", *step) for step in steps)


class _Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def enter() -> None:
    """Raises OSError when the kernel does not take the filter: then do not go on."""
    if not supported():
        raise OSError("no system-call filter for this platform")
    code = program(platform.machine())
    buffer = ctypes.create_string_buffer(code, len(code))
    prog = _Program(len(code) // 8, ctypes.addressof(buffer))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "no_new_privs refused")
    number = ctypes.c_long(MACHINES[platform.machine()][2])
    flags = ctypes.c_uint(SECCOMP_FILTER_FLAG_TSYNC)  # every thread, or none
    if libc.syscall(number, ctypes.c_uint(SECCOMP_SET_MODE_FILTER), flags, ctypes.byref(prog)) != 0:
        raise OSError(ctypes.get_errno(), "seccomp filter refused")
    assert os.getpid()  # still alive and allowed
