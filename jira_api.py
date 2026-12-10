"""Client for the Jira Cloud REST API and the Automation rule management API.

The write methods refuse to send any rule state other than DISABLED, so nothing
built on this client can turn a rule on.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
DEFAULT_KEYCHAIN_SERVICE = "jira-automation-token"
DISABLED = "DISABLED"


class JiraError(Exception):
    pass


class HttpError(JiraError):
    def __init__(self, status: int, method: str, url: str, body: str):
        self.status = status
        self.body = body
        super().__init__(f"{method} {url} failed with HTTP {status}: {body[:1500]}")


@dataclass(frozen=True)
class Config:
    site: str
    email: str
    token: str
    automation_root: str = "https://api.atlassian.com"

    @property
    def base_url(self) -> str:
        return f"https://{self.site}"


def get_token(service: str) -> str:
    if os.environ.get("JIRA_API_TOKEN"):
        return os.environ["JIRA_API_TOKEN"]
    try:
        out = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                             capture_output=True, text=True, check=False)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except FileNotFoundError:
        pass
    raise JiraError(
        "No Jira API token found. Store it in the macOS Keychain with:\n"
        f"  security add-generic-password -U -a \"$USER\" -s {service} -w\n"
        "(or set the JIRA_API_TOKEN environment variable).")


def load_config(path: str | Path | None = None) -> Config:
    path = Path(os.environ.get("JIRA_AUTOMATION_CONFIG") or path or HERE / "config.json")
    data: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
    site = os.environ.get("JIRA_SITE") or data.get("jira_site") or ""
    email = os.environ.get("JIRA_EMAIL") or data.get("jira_email") or ""
    for name, value in (("jira_site", site), ("jira_email", email)):
        if not value or "yourcompany" in value:
            raise JiraError(f"Set '{name}' in {path} (copy config.example.json) "
                            f"or the {name.upper()} environment variable.")
    site = re.sub(r"^https?://", "", site).strip("/")
    token = get_token(data.get("keychain_service") or DEFAULT_KEYCHAIN_SERVICE)
    root = (data.get("automation_base_url") or "https://api.atlassian.com").rstrip("/")
    return Config(site=site, email=email, token=token, automation_root=root)


Transport = Callable[[str, str, Any, dict], tuple]


def urllib_transport(method: str, url: str, body: Any, headers: dict) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            try:
                return resp.status, (json.loads(raw) if raw else None)
            except ValueError:
                return resp.status, raw.decode(errors="replace")
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, method, url.split("?")[0], e.read().decode(errors="replace"))
    except urllib.error.URLError as e:
        raise JiraError(f"{method} {url.split('?')[0]} failed: {e.reason}")


def _require_disabled(state: Any) -> None:
    if state != DISABLED:
        raise JiraError(f"Refusing to send rule state {state!r}: this tool only creates or leaves rules turned off.")


class JiraApi:
    def __init__(self, config: Config, transport: Transport = urllib_transport):
        self.config = config
        self._transport = transport
        creds = f"{config.email}:{config.token}".encode()
        self._headers = {"Authorization": "Basic " + base64.b64encode(creds).decode()}
        self._cloud_id: str | None = None

    def _call(self, method: str, url: str, body: Any = None, auth: bool = True) -> Any:
        return self._transport(method, url, body, self._headers if auth else {})[1]

    def _jira(self, path: str) -> str:
        return f"{self.config.base_url}/rest/api/3{path}"

    def _automation(self, path: str) -> str:
        return f"{self.config.automation_root}/automation/public/jira/{self.cloud_id()}/rest/v1{path}"

    # ------------------------------------------------------------ Jira platform

    def cloud_id(self) -> str:
        if not self._cloud_id:
            data = self._call("GET", f"{self.config.base_url}/_edge/tenant_info", auth=False)
            self._cloud_id = data["cloudId"]
        return self._cloud_id

    def myself(self) -> dict:
        return self._call("GET", self._jira("/myself"))

    def project(self, key_or_id: str) -> dict:
        return self._call("GET", self._jira(f"/project/{urllib.parse.quote(str(key_or_id))}"))

    def search_projects(self, query: str = "", max_results: int = 50) -> list[dict]:
        q = urllib.parse.urlencode({"query": query, "maxResults": max_results, "orderBy": "key"})
        return (self._call("GET", self._jira(f"/project/search?{q}")) or {}).get("values") or []

    def can_administer(self, project_key: str) -> bool:
        q = urllib.parse.urlencode({"projectKey": project_key, "permissions": "ADMINISTER,ADMINISTER_PROJECTS"})
        perms = self._call("GET", self._jira(f"/mypermissions?{q}"))["permissions"]
        return any(bool(v.get("havePermission")) for v in perms.values())

    # ------------------------------------------------------------ automation rules

    def rule_summaries(self) -> list[dict]:
        base = self._automation("/rule/summary")
        url, out, seen = f"{base}?limit=100", [], set()
        while url:
            data = self._call("GET", url) or {}
            page = data.get("data") or []
            out.extend(page)
            nxt = (data.get("links") or {}).get("next")
            if not page or not nxt or nxt in seen:
                break
            seen.add(nxt)
            url = nxt if nxt.startswith("http") else base + ("" if nxt.startswith("?") else "?") + nxt
        return out

    def get_rule(self, rule_uuid: str) -> dict:
        """Return the full response: {"rule": {...}, "connections": [...]}."""
        return self._call("GET", self._automation(f"/rule/{urllib.parse.quote(rule_uuid)}"))

    def create_rule(self, rule: dict) -> str:
        _require_disabled(rule.get("state"))
        return (self._call("POST", self._automation("/rule"), {"rule": rule}) or {}).get("ruleUuid", "")

    def update_rule(self, rule_uuid: str, rule: dict) -> None:
        _require_disabled(rule.get("state"))
        self._call("PUT", self._automation(f"/rule/{urllib.parse.quote(rule_uuid)}"), {"rule": rule})

    def set_rule_state(self, rule_uuid: str, state: str) -> None:
        _require_disabled(state)
        self._call("PUT", self._automation(f"/rule/{urllib.parse.quote(rule_uuid)}/state"), {"value": state})

    def set_rule_scope(self, rule_uuid: str, scope_aris: list[str]) -> None:
        self._call("PUT", self._automation(f"/rule/{urllib.parse.quote(rule_uuid)}/rule-scope"),
                   {"ruleScopeARIs": scope_aris})

    def delete_rule(self, rule_uuid: str) -> None:
        self._call("DELETE", self._automation(f"/rule/{urllib.parse.quote(rule_uuid)}"))

    def search_templates(self, categories: list[str] | None = None, rule_home: str | None = None,
                         limit: int = 50) -> dict:
        body: dict[str, Any] = {"limit": limit}
        if categories:
            body["categories"] = categories
        if rule_home:
            body["ruleHome"] = rule_home
        return self._call("POST", self._automation("/template/search"), body) or {}

    def create_rule_from_template(self, template_id: str, rule_home: str,
                                  parameters: dict | None, state: str) -> str:
        _require_disabled(state)
        body: dict[str, Any] = {"templateId": template_id, "ruleHome": rule_home, "state": state}
        if parameters:
            body["parameters"] = parameters
        return (self._call("POST", self._automation("/template/create"), body) or {}).get("ruleUuid", "")
