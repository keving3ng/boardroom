"""Boardroom-minted bearer tokens for participants (Chief of Staff, Bullpen, ...).

Only a SHA-256 hash of each token is stored; the token itself is shown once, when it is minted.
Tokens minted elsewhere (for example by Workbench) are never in this table, so Boardroom refuses them.

Mint, list and revoke from a shell that can open the database:
    python3 -m boardroom.tokens mint chief-of-staff boardroom_write
    python3 -m boardroom.tokens list
    python3 -m boardroom.tokens revoke <token id>
"""

import argparse
import hashlib
import os
import secrets
import sqlite3
import sys
from pathlib import Path
from typing import Any

from boardroom import model_settings, store

WRITE = "boardroom_write"
APPROVE = "boardroom_approve"
MODELS = "model_settings"
CAPABILITIES = (WRITE, APPROVE, MODELS)
TOKEN_PREFIX = "br_"
OWNER_KEY_FILE = Path(__file__).with_name("owner_key.sha256")


class UnknownToken(LookupError):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _participant_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > 64 or not all(c.isalnum() or c in "-_." for c in name):
        raise store.InvalidInput("participant must be 1-64 letters, digits, '-', '_' or '.'")
    return name


def _capabilities(capabilities: list[str]) -> list[str]:
    unknown = sorted(set(capabilities) - set(CAPABILITIES))
    if not capabilities or unknown:
        raise store.InvalidInput(f"capabilities must be some of {', '.join(CAPABILITIES)}")
    return sorted(set(capabilities))


def mint(connection: sqlite3.Connection, participant: str, capabilities: list[str]) -> dict[str, Any]:
    """Create the participant if needed and return a new token. The token is only ever returned here."""
    name = _participant_name(participant)
    granted = _capabilities(capabilities)
    if MODELS in granted and name != model_settings.OWNER:
        raise store.InvalidInput(f"only {model_settings.OWNER} may hold {MODELS}")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = store._now()
    with connection:
        connection.execute(
            "INSERT INTO participants (name, created_at) VALUES (?, ?) ON CONFLICT (name) DO NOTHING", (name, now)
        )
        participant_id = connection.execute("SELECT id FROM participants WHERE name = ?", (name,)).fetchone()[0]
        cursor = connection.execute(
            "INSERT INTO tokens (participant_id, token_hash, capabilities, created_at) VALUES (?, ?, ?, ?)",
            (participant_id, _hash(token), " ".join(granted), now),
        )
    return {"id": cursor.lastrowid, "participant": name, "capabilities": granted, "token": token}


def _is_owner_key(token: str) -> bool:
    if not OWNER_KEY_FILE.is_file():
        return False
    return secrets.compare_digest(_hash(token), OWNER_KEY_FILE.read_text(encoding="ascii").strip())


def authenticate(connection: sqlite3.Connection, token: str) -> dict[str, Any] | None:
    """Return the participant and capabilities for a live Boardroom token, or None."""
    if not token.startswith(TOKEN_PREFIX):
        return None
    if _is_owner_key(token):
        return {"token_id": None, "participant": model_settings.OWNER, "capabilities": [MODELS]}
    row = connection.execute(
        "SELECT tokens.id, participants.name, tokens.capabilities FROM tokens "
        "JOIN participants ON participants.id = tokens.participant_id "
        "WHERE tokens.token_hash = ? AND tokens.revoked_at IS NULL",
        (_hash(token),),
    ).fetchone()
    if row is None:
        return None
    return {"token_id": row["id"], "participant": row["name"], "capabilities": row["capabilities"].split()}


def revoke(connection: sqlite3.Connection, token_id: int) -> None:
    with connection:
        cursor = connection.execute(
            "UPDATE tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (store._now(), token_id)
        )
    if cursor.rowcount == 0 and connection.execute("SELECT 1 FROM tokens WHERE id = ?", (token_id,)).fetchone() is None:
        raise UnknownToken(token_id)


def list_tokens(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT tokens.id, participants.name AS participant, tokens.capabilities, tokens.created_at, tokens.revoked_at "
        "FROM tokens JOIN participants ON participants.id = tokens.participant_id ORDER BY tokens.id"
    ).fetchall()
    return [dict(row) for row in rows]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m boardroom.tokens", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    mint_parser = commands.add_parser("mint", help="mint a token; it is printed once and never stored")
    mint_parser.add_argument("participant")
    mint_parser.add_argument("capabilities", nargs="+", choices=CAPABILITIES)
    commands.add_parser("list", help="list tokens (never their values)")
    revoke_parser = commands.add_parser("revoke", help="revoke a token by id")
    revoke_parser.add_argument("token_id", type=int)
    args = parser.parse_args(argv)

    connection = store.open_store(os.environ[store.DATABASE_ENV])
    try:
        if args.command == "mint":
            minted = mint(connection, args.participant, args.capabilities)
            print(f"token id {minted['id']} for {minted['participant']} ({' '.join(minted['capabilities'])})", file=sys.stderr)
            print(minted["token"])
        elif args.command == "list":
            for row in list_tokens(connection):
                state = f"revoked {row['revoked_at']}" if row["revoked_at"] else "live"
                print(f"{row['id']}\t{row['participant']}\t{row['capabilities']}\t{row['created_at']}\t{state}")
        else:
            revoke(connection, args.token_id)
    except (store.InvalidInput, UnknownToken) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
