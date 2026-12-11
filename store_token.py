#!/usr/bin/env python3
"""Store the Atlassian API token from the clipboard in the macOS Keychain.

Copy the token in Atlassian, then run:  python3 store_token.py
It checks that Jira accepts the token before saving it, never prints it,
and clears the clipboard afterwards. Uses only built-in Python libraries.
"""
from __future__ import annotations

import base64
import getpass
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def status_for(url: str, email: str, token: str) -> tuple[int, dict]:
    auth = base64.b64encode(f"{email}:{token}".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def main() -> int:
    config_path = HERE / "config.json"
    if not config_path.exists():
        print(f"Create {config_path} first (copy config.example.json and set jira_site and jira_email).")
        return 1
    cfg = json.loads(config_path.read_text())
    site = cfg["jira_site"].removeprefix("https://").strip("/")
    email = cfg["jira_email"]
    service = cfg.get("keychain_service") or "jira-automation-token"

    token = "".join(subprocess.run(["pbpaste"], capture_output=True, text=True).stdout.split())
    if not token.startswith("ATATT"):
        print("The clipboard doesn't hold an Atlassian API token. In Atlassian, select Copy to clipboard, then rerun this.")
        return 1
    print(f"Token on clipboard: {len(token)} characters. Checking it with {site} as {email}...")

    status, me = status_for(f"https://{site}/rest/api/3/myself", email, token)
    if status != 200:
        tenant = json.loads(urllib.request.urlopen(f"https://{site}/_edge/tenant_info", timeout=20).read())
        scoped, _ = status_for(f"https://api.atlassian.com/ex/jira/{tenant['cloudId']}/rest/api/3/myself", email, token)
        if scoped == 200:
            print("This is a token 'with scopes'. Create a classic one instead (Create API token, without scopes).")
        else:
            print(f"Jira rejected the token (HTTP {status}). Check that it belongs to {email}, isn't expired or "
                  f"revoked, and that you copied all of it. If it was made by another account, change jira_email "
                  f"in config.json.")
        print("Nothing was saved.")
        return 1

    subprocess.run(["security", "add-generic-password", "-U", "-a", getpass.getuser(), "-s", service, "-w", token],
                   check=True, capture_output=True)
    stored = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                            capture_output=True, text=True).stdout.strip()
    if stored != token:
        print("The Keychain didn't save the full token. Nothing else changed.")
        return 1
    subprocess.run(["pbcopy"], input="", text=True)
    print(f"Saved to the Keychain as '{service}'. Signed in as {me.get('displayName')}. Clipboard cleared.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
