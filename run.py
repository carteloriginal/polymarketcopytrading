"""Update a Git checkout before importing and starting the trading code."""
from pathlib import Path
import os
import subprocess
import sys


REPOSITORY = "carteloriginal/polymarketcopytrading"
UPDATE_URL = "https://github.com/carteloriginal/polymarketcopytrading.git"


def update_checkout():
    root = Path(__file__).resolve().parent
    git = ["git", "-C", str(root)]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")

    def command(*args, timeout=30):
        return subprocess.run(git + list(args), cwd=root, env=env,
                              capture_output=True, text=True, timeout=timeout)

    try:
        top = command("rev-parse", "--show-toplevel")
        if top.returncode or Path(top.stdout.strip()).resolve() != root:
            print("UPDATE: not a Git checkout; starting installed version", flush=True)
            return True
        remote = command("remote", "get-url", "origin")
        if remote.returncode or REPOSITORY not in remote.stdout.lower():
            print("UPDATE: origin is not the Crypto Cartel robot repository; "
                  "starting installed version", flush=True)
            return True
        status = command("status", "--porcelain", "--untracked-files=no")
        if status.returncode or status.stdout.strip():
            print("UPDATE: tracked local changes found; refusing automatic update", flush=True)
            return True
        before = command("rev-parse", "HEAD")
        if before.returncode:
            print("UPDATE: cannot read installed revision; starting installed version", flush=True)
            return True
        print("UPDATE: checking GitHub...", flush=True)
        # The repository is public. Fetch over HTTPS explicitly so end users
        # never need the maintainer's SSH key or a GitHub personal token.
        pulled = command("pull", "--ff-only", UPDATE_URL, "main", timeout=45)
        if pulled.returncode:
            details = (pulled.stderr + pulled.stdout).lower()
            if any(word in details for word in ("divergent", "fast-forward", "local changes")):
                print("UPDATE: fast-forward unavailable; starting installed version", flush=True)
            else:
                print("NETWORK: GitHub update check failed; starting installed version", flush=True)
            return True
        after = command("rev-parse", "HEAD")
        if after.returncode or after.stdout.strip() == before.stdout.strip():
            print("UPDATE: already up to date", flush=True)
            return True
        print("UPDATE: source updated; installing required packages", flush=True)
        try:
            installed = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", str(root / "requirements.txt")],
                cwd=root, env=env, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            print("UPDATE: dependency installation timed out; startup aborted", flush=True)
            return False
        if installed.returncode:
            print("UPDATE: dependency installation failed; startup aborted", flush=True)
            return False
        print("UPDATE: ready", flush=True)
        return True
    except subprocess.TimeoutExpired:
        print("NETWORK: GitHub update check timed out; starting installed version", flush=True)
        return True
    except OSError:
        print("UPDATE: Git or Python environment unavailable; starting installed version", flush=True)
        return True


if __name__ == "__main__":
    if not update_checkout():
        raise SystemExit(1)
    from cartel.cli import main
    raise SystemExit(main())
