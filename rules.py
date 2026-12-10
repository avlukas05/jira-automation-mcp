"""Rule operations with safety checks on top of JiraApi.

Safety rules:
- Every rule this module creates or updates is sent as DISABLED. There is no way to enable one.
- Rules that are turned on can't be edited or re-scoped here; disable them first.
- Updates, scope changes, disables and deletes save the previous rule JSON to the backup folder.
- Deletes require the rule to be off and the exact rule name as confirmation.
- Every write takes dry_run=True to return the exact payload without sending it.
"""
from __future__ import annotations

import copy
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

from jira_api import DISABLED, HERE, HttpError, JiraApi, JiraError

BACKUP_DIR = HERE / "backups"
READ_ONLY_KEYS = ("uuid", "created", "updated", "authorAccountId")
COMPONENT_ID_KEYS = ("id", "parentId", "conditionParentId")
PROJECT_ARI_RE = re.compile(r"^ari:cloud:jira:[^:]*:project/(\d+)$")
ENABLE_IN_JIRA = "The rule is turned off. Review it in Jira (Space settings > Automation) and turn it on there."


class SafetyError(JiraError):
    pass


def project_ari(cloud_id: str, project_id: str) -> str:
    return f"ari:cloud:jira:{cloud_id}:project/{project_id}"


def site_ari(cloud_id: str) -> str:
    return f"ari:cloud:jira::site/{cloud_id}"


def parse_rule(rule: dict | str) -> dict:
    """Accept a rule object, a JSON string, or a full get_rule response."""
    if isinstance(rule, str):
        try:
            rule = json.loads(rule)
        except ValueError as e:
            raise JiraError(f"rule is not valid JSON: {e}")
    if not isinstance(rule, dict):
        raise JiraError("rule must be a JSON object")
    if isinstance(rule.get("rule"), dict):
        rule = rule["rule"]
    return copy.deepcopy(rule)


def strip_component_ids(rule: dict) -> dict:
    rule = copy.deepcopy(rule)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in COMPONENT_ID_KEYS:
                node.pop(key, None)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(rule.get("trigger"))
    walk(rule.get("components"))
    return rule


def iter_components(rule: dict) -> Iterator[dict]:
    """Yield the trigger and every nested component (children and conditions included)."""
    stack: list[Any] = [rule.get("trigger")] + list(reversed(rule.get("components") or []))
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        yield node
        for key in ("conditions", "children"):
            stack.extend(reversed(node.get(key) or []))


class RuleManager:
    def __init__(self, api: JiraApi, backup_dir: Path = BACKUP_DIR):
        self.api = api
        self.backup_dir = Path(backup_dir)
        self._projects_by_id: dict[str, dict] = {}

    # ------------------------------------------------------------ projects and scope

    def _remember(self, project: dict) -> dict:
        info = {"id": str(project["id"]), "key": project.get("key"), "name": project.get("name"),
                "type": project.get("projectTypeKey")}
        self._projects_by_id[info["id"]] = info
        return info

    def resolve_project(self, key_or_id: str) -> dict:
        key_or_id = str(key_or_id).strip()
        if key_or_id in self._projects_by_id:
            return self._projects_by_id[key_or_id]
        if not key_or_id.isdigit():
            key_or_id = key_or_id.upper()
        for info in self._projects_by_id.values():
            if info["key"] == key_or_id:
                return info
        try:
            return self._remember(self.api.project(key_or_id))
        except HttpError as e:
            raise JiraError(f"Project '{key_or_id}' not found or you have no access (HTTP {e.status}).")

    def scope_aris(self, project_keys: list[str] | None, all_projects: bool) -> list[str]:
        keys = [k for k in (project_keys or []) if str(k).strip()]
        if all_projects and keys:
            raise JiraError("Pass either project_keys or all_projects=true, not both.")
        if all_projects:
            return [site_ari(self.api.cloud_id())]
        if not keys:
            raise JiraError("Pass at least one project key in project_keys, or all_projects=true.")
        cloud = self.api.cloud_id()
        return list(dict.fromkeys(project_ari(cloud, self.resolve_project(k)["id"]) for k in keys))

    def describe_scope(self, aris: list[str] | None) -> list[str]:
        out = []
        for ari in aris or []:
            match = PROJECT_ARI_RE.match(ari)
            if match:
                try:
                    out.append(self.resolve_project(match.group(1))["key"])
                except JiraError:
                    out.append(f"project id {match.group(1)} (no access)")
            elif ari.startswith("ari:cloud:jira::site/"):
                out.append("all projects")
            else:
                out.append(ari)
        return out

    def list_projects(self, query: str = "", max_results: int = 50, check_admin: bool = True) -> list[dict]:
        projects = [self._remember(p) for p in self.api.search_projects(query, max_results)]
        if check_admin:
            for p in projects:
                try:
                    p = dict(p)
                    p["can_manage_rules"] = self.api.can_administer(p["key"])
                except JiraError:
                    p["can_manage_rules"] = None
                self._projects_by_id[p["id"]] = p
        return [self._projects_by_id[p["id"]] for p in projects]

    # ------------------------------------------------------------ reading

    def summarize(self, summary: dict) -> dict:
        return {
            "uuid": summary.get("uuid"),
            "name": summary.get("name"),
            "state": summary.get("state"),
            "scope": self.describe_scope(summary.get("ruleScopeARIs")),
            "description": summary.get("description") or "",
            "labels": summary.get("labels") or [],
        }

    def list_rules(self, project_key: str | None = None, state: str | None = None,
                   name_contains: str | None = None, limit: int = 200) -> dict:
        summaries = self.api.rule_summaries()
        if project_key:
            cloud = self.api.cloud_id()
            wanted = {project_ari(cloud, self.resolve_project(project_key)["id"]), site_ari(cloud)}
            summaries = [s for s in summaries if wanted & set(s.get("ruleScopeARIs") or [])]
        if state:
            summaries = [s for s in summaries if (s.get("state") or "").upper() == state.upper()]
        if name_contains:
            needle = name_contains.lower()
            summaries = [s for s in summaries if needle in (s.get("name") or "").lower()]
        shown = summaries[:limit]
        return {"total": len(summaries), "truncated": len(summaries) > len(shown),
                "rules": [self.summarize(s) for s in shown]}

    def get_rule(self, rule_uuid: str) -> dict:
        full = self.api.get_rule(rule_uuid)
        return {"scope": self.describe_scope((full.get("rule") or {}).get("ruleScopeARIs")), **full}

    def _scan(self, max_rules: int) -> list[dict]:
        rules = []
        for summary in self.api.rule_summaries()[:max_rules]:
            try:
                rules.append(self.api.get_rule(summary["uuid"])["rule"])
            except JiraError:
                continue
        return rules

    def component_types(self, max_rules: int = 100) -> dict:
        counts: Counter = Counter()
        kinds: dict[str, str] = {}
        rules = self._scan(max_rules)
        for rule in rules:
            for node in iter_components(rule):
                if node.get("type"):
                    counts[node["type"]] += 1
                    kinds.setdefault(node["type"], node.get("component") or "")
        return {"rules_scanned": len(rules),
                "types": [{"type": t, "component": kinds[t], "count": n} for t, n in counts.most_common()]}

    def component_examples(self, type_contains: str, max_examples: int = 3, max_rules: int = 100) -> dict:
        needle = type_contains.lower()
        examples = []
        rules = self._scan(max_rules)
        for rule in rules:
            for node in iter_components(rule):
                if needle in (node.get("type") or "").lower():
                    example = {k: v for k, v in node.items() if k not in ("children", "conditions")}
                    examples.append({"rule_name": rule.get("name"), "rule_uuid": rule.get("uuid"),
                                     "component": example})
                    break
            if len(examples) >= max_examples:
                break
        return {"rules_scanned": len(rules), "examples": examples}

    # ------------------------------------------------------------ writing

    def _backup(self, rule_uuid: str, action: str, full: dict) -> str:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.backup_dir, 0o700)
        path = self.backup_dir / f"{time.strftime('%Y%m%dT%H%M%S')}-{action}-{rule_uuid}.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(full, f, indent=2)
        return str(path)

    def _current(self, rule_uuid: str) -> dict:
        full = self.api.get_rule(rule_uuid)
        if not isinstance(full, dict) or not isinstance(full.get("rule"), dict):
            raise JiraError(f"Rule {rule_uuid} returned no rule body.")
        return full

    @staticmethod
    def _require_off(rule: dict, action: str) -> None:
        if (rule.get("state") or "").upper() != DISABLED:
            raise SafetyError(f"Rule '{rule.get('name')}' is turned on. This tool won't {action} a rule that is on. "
                              "Run disable_rule first (or turn it off in Jira), then try again.")

    @staticmethod
    def _new_payload(rule: dict, aris: list[str]) -> dict:
        payload = parse_rule(rule)
        for key in READ_ONLY_KEYS:
            payload.pop(key, None)
        if not payload.get("name"):
            raise JiraError("The rule needs a 'name'.")
        if not isinstance(payload.get("trigger"), dict):
            raise JiraError("The rule needs a 'trigger' object. Use find_component_examples to see real triggers.")
        payload.setdefault("components", [])
        payload["ruleScopeARIs"] = aris
        payload["state"] = DISABLED
        return payload

    def _create(self, payload: dict) -> str:
        try:
            return self.api.create_rule(payload)
        except HttpError as e:
            stripped = strip_component_ids(payload)
            # Component ids copied from an exported rule are sometimes rejected on create.
            if e.status != 400 or stripped == payload:
                raise
            return self.api.create_rule(stripped)

    def create_rule(self, rule: dict | str, project_keys: list[str] | None = None,
                    all_projects: bool = False, dry_run: bool = False) -> dict:
        aris = self.scope_aris(project_keys, all_projects)
        payload = self._new_payload(parse_rule(rule), aris)
        scope = self.describe_scope(aris)
        if dry_run:
            return {"dry_run": True, "scope": scope, "would_create": payload}
        rule_uuid = self._create(payload)
        return {"created": rule_uuid, "name": payload["name"], "state": DISABLED, "scope": scope,
                "next_step": ENABLE_IN_JIRA}

    def copy_rule(self, rule_uuid: str, project_keys: list[str] | None = None, all_projects: bool = False,
                  new_name: str | None = None, dry_run: bool = False) -> dict:
        full = self._current(rule_uuid)
        if full.get("connections"):
            raise SafetyError("This rule uses connections (for example to another Atlassian site). "
                              "They can't be copied through the API; duplicate the rule in Jira instead.")
        source = full["rule"]
        aris = self.scope_aris(project_keys, all_projects)
        payload = self._new_payload(source, aris)
        payload["name"] = new_name or f"{source.get('name')} (copy)"
        scope = self.describe_scope(aris)
        if dry_run:
            return {"dry_run": True, "source": source.get("name"), "scope": scope, "would_create": payload}
        new_uuid = self._create(payload)
        return {"created": new_uuid, "name": payload["name"], "copied_from": rule_uuid, "state": DISABLED,
                "scope": scope, "next_step": ENABLE_IN_JIRA}

    def update_rule(self, rule_uuid: str, changes: dict | str, dry_run: bool = False) -> dict:
        full = self._current(rule_uuid)
        current = full["rule"]
        self._require_off(current, "edit")
        changes = parse_rule(changes)
        ignored = [k for k in ("ruleScopeARIs", "state", *READ_ONLY_KEYS) if k in changes]
        payload = {k: v for k, v in copy.deepcopy(current).items() if k not in READ_ONLY_KEYS}
        payload.update({k: v for k, v in changes.items() if k not in ignored})
        payload["ruleScopeARIs"] = current.get("ruleScopeARIs") or []
        payload["state"] = DISABLED
        result: dict[str, Any] = {"name": payload.get("name"), "changed_fields": sorted(set(changes) - set(ignored))}
        if ignored:
            result["ignored_fields"] = ignored
            result["note"] = "Use set_rule_scope to change scope. State always stays off."
        if dry_run:
            return {"dry_run": True, **result, "would_send": payload}
        backup = self._backup(rule_uuid, "update", full)
        self.api.update_rule(rule_uuid, payload)
        return {"updated": rule_uuid, **result, "backup": backup, "next_step": ENABLE_IN_JIRA}

    def set_rule_scope(self, rule_uuid: str, project_keys: list[str] | None = None,
                       all_projects: bool = False, dry_run: bool = False) -> dict:
        full = self._current(rule_uuid)
        current = full["rule"]
        self._require_off(current, "change the scope of")
        aris = self.scope_aris(project_keys, all_projects)
        before, after = self.describe_scope(current.get("ruleScopeARIs")), self.describe_scope(aris)
        if dry_run:
            return {"dry_run": True, "name": current.get("name"), "scope_before": before, "scope_after": after}
        backup = self._backup(rule_uuid, "scope", full)
        self.api.set_rule_scope(rule_uuid, aris)
        return {"updated": rule_uuid, "name": current.get("name"), "scope_before": before,
                "scope_after": after, "backup": backup}

    def disable_rule(self, rule_uuid: str, dry_run: bool = False) -> dict:
        full = self._current(rule_uuid)
        current = full["rule"]
        if (current.get("state") or "").upper() == DISABLED:
            return {"name": current.get("name"), "state": DISABLED, "note": "Already turned off. Nothing changed."}
        if dry_run:
            return {"dry_run": True, "name": current.get("name"), "would_change_state": f"{current.get('state')} -> {DISABLED}"}
        backup = self._backup(rule_uuid, "disable", full)
        self.api.set_rule_state(rule_uuid, DISABLED)
        return {"disabled": rule_uuid, "name": current.get("name"), "backup": backup}

    def delete_rule(self, rule_uuid: str, confirm_name: str, dry_run: bool = False) -> dict:
        full = self._current(rule_uuid)
        current = full["rule"]
        self._require_off(current, "delete")
        if (confirm_name or "").strip() != (current.get("name") or "").strip():
            raise SafetyError(f"confirm_name must exactly match the rule name: {current.get('name')!r}")
        if dry_run:
            return {"dry_run": True, "would_delete": rule_uuid, "name": current.get("name")}
        backup = self._backup(rule_uuid, "delete", full)
        self.api.delete_rule(rule_uuid)
        return {"deleted": rule_uuid, "name": current.get("name"), "backup": backup}

    # ------------------------------------------------------------ Atlassian templates

    def search_templates(self, project_key: str | None = None, categories: list[str] | None = None,
                         limit: int = 50) -> dict:
        home = None
        if project_key:
            home = project_ari(self.api.cloud_id(), self.resolve_project(project_key)["id"])
        return self.api.search_templates(categories, home, limit)

    def create_rule_from_template(self, template_id: str, project_key: str, parameters: dict | None = None,
                                  dry_run: bool = False) -> dict:
        project = self.resolve_project(project_key)
        home = project_ari(self.api.cloud_id(), project["id"])
        if dry_run:
            return {"dry_run": True, "template_id": template_id, "project": project["key"],
                    "parameters": parameters or {}, "state": DISABLED}
        rule_uuid = self.api.create_rule_from_template(template_id, home, parameters, DISABLED)
        return {"created": rule_uuid, "template_id": template_id, "project": project["key"], "state": DISABLED,
                "next_step": ENABLE_IN_JIRA}
