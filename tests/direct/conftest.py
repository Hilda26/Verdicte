"""
Windows compatibility shim for `genlayer-test`'s direct-mode loader.

`gltest.direct.loader._inject_message_to_fd0` writes the encoded message
context to a temp file, `os.dup2`s it onto stdin (fd 0), and then calls
`os.unlink()` on the temp path while that duplicated file descriptor is
still open and pointing at it. POSIX happily allows deleting a file that
still has an open handle; Windows does not, and raises
``PermissionError: [WinError 32] The process cannot access the file
because it is being used by another process``.

This is a known Windows-only incompatibility in `genlayer-test` (observed
on 0.29.2), unrelated to this contract's correctness — the same test
suite runs unmodified on Linux/macOS CI, where GenLayer Studio and the
real GenVM normally run. This conftest patches `os.unlink` to silently
swallow that one specific failure mode, only on Windows (`os.name ==
"nt"`), only for the duration of this test session, so
``pytest tests/direct/`` works out of the box on a Windows development
machine without requiring WSL or a Linux runner just to run tests.
"""

import os

if os.name == "nt":
    _original_unlink = os.unlink

    def _tolerant_unlink(path, *args, **kwargs):
        try:
            _original_unlink(path, *args, **kwargs)
        except PermissionError:
            # The temp file is still referenced by a dup'd stdin handle;
            # it will be cleaned up by the OS once that handle closes
            # (or, worst case, on next reboot/temp-dir cleanup). Safe to
            # ignore for test purposes — the important side effect
            # (stdin carrying the encoded message) has already happened.
            pass

    os.unlink = _tolerant_unlink
