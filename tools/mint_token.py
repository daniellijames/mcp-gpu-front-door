"""Mint a designer bearer token and store only its hash."""

import argparse
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import secrets
import sys
from tempfile import NamedTemporaryFile

import yaml

# Support direct execution from a source checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from comfyui_mcp_server.auth import read_tokens, tokens_path


def mint_token(token_id: str, name: str) -> str:
    if not token_id.strip() or not name.strip():
        raise ValueError("id and name must be nonempty")
    path = tokens_path()
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        rows = read_tokens(path) if path.exists() else []
        if any(row["id"] == token_id for row in rows):
            raise ValueError("token id already exists")
        token = secrets.token_urlsafe(32)
        rows.append({"id": token_id, "name": name, "sha256": sha256(token.encode()).hexdigest(), "enabled": True})
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as staged:
            temporary = Path(staged.name)
            try:
                yaml.safe_dump({"tokens": rows}, staged)
                staged.flush()
                os.fsync(staged.fileno())
                temporary.replace(path)
                os.fsync(directory)
            finally:
                temporary.unlink(missing_ok=True)
        return token
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id")
    parser.add_argument("name")
    args = parser.parse_args()
    try:
        token = mint_token(args.id, args.name)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(token)


if __name__ == "__main__":
    main()
