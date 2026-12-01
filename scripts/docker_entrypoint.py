"""Container entrypoint: seed idempotently, then exec the server.

Python rather than a shell script so it behaves identically on every base image
and every host OS -- no shebang and no CRLF hazard. Both `docker compose up` and
every container deploy runs this; the database is seeded before the port binds, so a
fresh volume comes up as a working product (NFR-20). Set SKIP_SEED=1 to bypass
(useful when the schema is managed out-of-band).
"""
from __future__ import annotations

import os
import subprocess
import sys


def main() -> int:
    if os.environ.get("SKIP_SEED", "").lower() not in {"1", "true", "yes"}:
        print("[entrypoint] seeding: taxonomy, help documents, rates, demo logins",
              flush=True)
        code = subprocess.call([sys.executable, "scripts/seed.py"])
        if code != 0:
            # Keep booting so /readyz can report the real state instead of the
            # container silently restarting in a crash loop.
            print(f"[entrypoint] seed exited {code}; starting anyway so /readyz "
                  "can report it", flush=True)
    command = sys.argv[1:] or [
        "uvicorn", "app.main:app", "--host", "0.0.0.0",
        "--port", os.environ.get("PORT", "8000"),
    ]
    print(f"[entrypoint] exec: {' '.join(command)}", flush=True)
    os.execvp(command[0], command)
    return 0  # unreachable; execvp replaces this process


if __name__ == "__main__":
    sys.exit(main())
