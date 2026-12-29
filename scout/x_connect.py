"""Authorize a native X app from a private operator terminal using OAuth 2.0 PKCE."""

import argparse
import base64
import getpass
import hashlib
import http.client
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .local import ScoutError, private_directory
from .x_publish import XAPI

CALLBACK = "http://127.0.0.1:8765/callback"
SCOPES = {"tweet.read", "tweet.write", "users.read"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reviewer-id", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--approve-metered-identity-read", action="store_true", required=True)
    args = parser.parse_args()
    private_directory(args.output.parent)
    if args.output.exists():
        parser.error("Use a new protected output file.")
    client_id = input("X native app Client ID: ").strip()
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    print("Open this URL in a browser signed in as @The_MissAI:")
    print("https://x.com/i/oauth2/authorize?" + urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": CALLBACK,
        "scope": " ".join(sorted(SCOPES)), "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }))
    redirect = urlsplit(getpass.getpass("Paste the redirected URL from the browser address bar: "))
    params = parse_qs(redirect.query)
    if redirect._replace(query="", fragment="").geturl() != CALLBACK or params.get("state") != [state]:
        parser.error("X returned an unexpected redirect or state.")
    code = params.get("code", [])
    if len(code) != 1:
        parser.error("X did not return an authorization code.")
    connection = http.client.HTTPSConnection("api.x.com", timeout=10)
    try:
        connection.request("POST", "/2/oauth2/token", urlencode({
            "grant_type": "authorization_code", "client_id": client_id, "redirect_uri": CALLBACK,
            "code": code[0], "code_verifier": verifier,
        }), {"Content-Type": "application/x-www-form-urlencoded"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ScoutError(f"X rejected the token exchange (HTTP {response.status}).")
            token = json.loads(response.read(65_537))
        if not SCOPES <= set(token["scope"].split()):
            raise ScoutError("The connection is missing a required read or write scope.")
        identity = XAPI(token["access_token"]).identity()
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            json.dump({"reviewer_id": args.reviewer_id, "billing_approved": True, "account_id": identity,
                       "access_token": token["access_token"], "expires_at": time.time() + int(token["expires_in"])}, stream)
    except (ScoutError, OSError, http.client.HTTPException, ValueError, TypeError, KeyError) as error:
        parser.exit(1, (str(error) if isinstance(error, ScoutError) else "Could not finish the X connection.") + "\n")
    finally:
        connection.close()
    print("Verified @The_MissAI. Connection written to the protected file.")


if __name__ == "__main__":
    main()
