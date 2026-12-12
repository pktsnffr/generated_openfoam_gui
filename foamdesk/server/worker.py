"""Detached job supervisor. Jobs and exit records survive agent/SSH restarts."""

import json
import os
import shlex
import signal
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from .runtime import atomic_json, foam_command


def main():
    record_path = Path(sys.argv[1])
    record = json.loads(record_path.read_text())
    process = None
    cancel_file = record_path.with_suffix(".cancel")
    temporary_export = Path(record["cwd"]) / f".foamdesk-export-{record['id']}.zip"
    try:
        with Path(record["log"]).open("ab", buffering=0) as log:
            started_ns = time.time_ns()
            cancelled = False
            code = 0
            for arguments in [*record.get("before", []), record["arguments"]]:
                if cancel_file.exists():
                    cancelled = True
                    break
                log.write(f"\n$ {shlex.join(arguments)}\n".encode())
                process = subprocess.Popen(
                    foam_command(record["bashrc"], arguments),
                    cwd=record["cwd"],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                record.update(status="running", worker_pid=os.getpid(), pid=process.pid)
                atomic_json(record_path, record)
                while process.poll() is None:
                    if cancel_file.exists():
                        cancelled = True
                        os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=8)
                        except subprocess.TimeoutExpired:
                            os.killpg(process.pid, signal.SIGKILL)
                        break
                    time.sleep(0.2)
                code = process.wait()
                if code or cancelled:
                    break
            if code == 0 and not cancelled and record["operation"] == "export":
                root = Path(record["cwd"])
                with zipfile.ZipFile(temporary_export, "w", zipfile.ZIP_DEFLATED) as archive:
                    for file in sorted((root / "VTK").rglob("*")):
                        if (
                            file.is_file()
                            and not file.is_symlink()
                            and file.stat().st_mtime_ns >= started_ns
                        ):
                            archive.write(file, file.relative_to(root))
                os.replace(temporary_export, root / "foamdesk-export.zip")
            record.update(
                status="cancelled" if cancelled else ("completed" if code == 0 else "failed"),
                exit_code=code,
                finished=time.time(),
            )
            if record["operation"] == "clear":
                root = Path(record.get("case_root", record["cwd"]))
                if root.is_dir():
                    (root / "case.foam").touch()
    except Exception as error:
        if process and process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        with Path(record["log"]).open("a") as log:
            log.write(f"\nFoamDesk supervisor failed: {error}\n")
        record.update(status="failed", error=str(error), finished=time.time())
    finally:
        try:
            atomic_json(record_path, record)
        finally:
            cancel_file.unlink(missing_ok=True)
            temporary_export.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
