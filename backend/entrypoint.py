"""Prepare PDF isolation before starting the web application in production.
For security, the backend and PDF supervisor run as separate Linux users.
"""

import ctypes
import os
import select
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from backend.integrations.pdf_isolation import OWNER_ENV, SOCKET_ENV, SUPERVISOR_ENV
from backend.integrations.pdf_worker import _bounded_volume


_BACKEND_UID = 12001
_PDF_UID = 12002


def main():
    """Require a private 128 MiB memory volume and drop privileges before serving."""
    if sys.platform != "linux" or os.getuid() != 0:
        raise RuntimeError("Start the PDF isolation launcher as container root on Linux")
    if ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0):
        raise RuntimeError("Could not prevent privilege escalation")
    project = Path(__file__).resolve().parent.parent
    if (project / ".env").exists():
        raise RuntimeError("Do not include a .env file in the PDF isolation container")

    volume = Path(os.environ.get("DONAPT_PDF_VOLUME", "/pdf-tmp")).resolve(strict=True)
    if not _bounded_volume(volume) or any(volume.iterdir()):
        raise RuntimeError("Provide an empty, dedicated PDF volume of at most 128 MiB")
    os.chmod(volume, 0o700)
    os.chown(volume, _PDF_UID, _PDF_UID)

    private = Path(tempfile.mkdtemp(prefix="donapt-", dir="/tmp"))
    endpoint = private / "pdf.sock"
    ready_read, ready_write = os.pipe()
    owner_read, owner_write = os.pipe()
    supervisor = None
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(endpoint))
            os.chmod(endpoint, 0o600)
            os.chown(endpoint, _BACKEND_UID, _BACKEND_UID)
            listener.listen(1)
            supervisor = subprocess.Popen(
                [sys.executable, "-B", "-s", "-m", "backend.integrations.pdf_worker", "serve",
                 str(listener.fileno()), str(ready_write), str(owner_read), str(volume)],
                env={"PATH": os.defpath, "PYTHONPATH": str(project)},
                user=_PDF_UID, group=_PDF_UID, extra_groups=[],
                pass_fds=(listener.fileno(), ready_write, owner_read),
            )
            os.close(ready_write)
            ready_write = None
            os.close(owner_read)
            owner_read = None
            if not select.select([ready_read], [], [], 5)[0] or os.read(ready_read, 1) != b"1":
                raise RuntimeError("PDF supervisor could not start")
        os.close(ready_read)
        ready_read = None
        os.set_inheritable(owner_write, True)
        os.chown(private, _BACKEND_UID, _BACKEND_UID)
        environment = os.environ | {
            SOCKET_ENV: str(endpoint), OWNER_ENV: str(owner_write), SUPERVISOR_ENV: str(supervisor.pid),
            "TMPDIR": str(private), "TEMP": str(private), "TMP": str(private),
        }
        os.setgroups([])
        os.setresgid(_BACKEND_UID, _BACKEND_UID, _BACKEND_UID)
        os.setresuid(_BACKEND_UID, _BACKEND_UID, _BACKEND_UID)
        if (os.getresuid() != (_BACKEND_UID,) * 3 or os.getresgid() != (_BACKEND_UID,) * 3
                or os.getgroups()):
            raise RuntimeError("Could not drop backend privileges")
        os.execve(sys.executable, [
            sys.executable, "-m", "uvicorn", "backend.app:create_app", "--factory",
            "--host", "0.0.0.0", "--port", environment.get("PORT", "8080"), "--workers", "1",
        ], environment)
    finally:
        for fd in (ready_read, ready_write, owner_read, owner_write):
            if fd is not None:
                os.close(fd)
        if supervisor is not None:
            supervisor.wait(timeout=5)
        endpoint.unlink(missing_ok=True)
        private.rmdir()


if __name__ == "__main__":
    main()
