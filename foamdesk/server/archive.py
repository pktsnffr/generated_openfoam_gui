"""Stream a complete, idle case as a ZIP over SSH."""

import argparse
import os
import re
import signal
import stat
import sys
import zipfile
from pathlib import Path

from .runtime import ACTIVE_JOBS
from .service import Service


def write_case_zip(service, case, output):
    root = service.case_path(case)

    def raise_walk_error(error):
        raise error

    with service.case_lock(case):
        if any(job["status"] in ACTIVE_JOBS for job in service.list_jobs(case)):
            raise ValueError("Wait for the case's active job to finish before downloading its ZIP")
        service.relocate_backups(case)
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            for directory, folders, files in os.walk(root, onerror=raise_walk_error):
                parent = Path(directory)
                archive.write(parent, parent.relative_to(root.parent).as_posix())
                folders[:] = sorted(
                    name
                    for name in folders
                    if name == ".foamdesk-backups" or not name.startswith(".foamdesk-")
                )
                links = [name for name in folders if (parent / name).is_symlink()]
                for name in sorted([*files, *links]):
                    if name.startswith(".foamdesk-") or re.search(r"\.upload-[0-9a-f]{32}$", name):
                        continue
                    path = parent / name
                    entry = path.relative_to(root.parent).as_posix()
                    mode = path.lstat().st_mode
                    if stat.S_ISLNK(mode):
                        target = path.resolve()
                        if not target.is_relative_to(root):
                            raise ValueError(f"Case link points outside the case: {entry}")
                        info = zipfile.ZipInfo(entry)
                        info.create_system = 3
                        info.external_attr = mode << 16
                        archive.writestr(info, os.fsencode(os.path.relpath(target, path.parent)))
                    elif stat.S_ISREG(mode):
                        archive.write(path, entry)
                    else:
                        raise ValueError(f"Case contains a non-regular file: {entry}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--case", required=True)
    args = parser.parse_args()
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    try:
        write_case_zip(Service(args.state), args.case, sys.stdout.buffer)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
