"""Offline tests against an in-memory fake of the Jira and Automation APIs."""
from __future__ import annotations

import copy
import json
import re
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jira_api import Config, HttpError, JiraApi, JiraError  # noqa: E402
from rules import RuleManager, SafetyError, iter_components, strip_component_ids  # noqa: E402

CLOUD = "cloud-123"
SITE = "example.atlassian.net"
AUTO = f"https://api.atlassian.com/automation/public/jira/{CLOUD}/rest/v1"
PROJECTS = {
    "10001": {"id": "10001", "key": "TCT", "name": "Testing Company Tools", "projectTypeKey": "software"},
    "10002": {"id": "10002", "key": "OPS", "name": "Operations", "projectTypeKey": "business"},
}


def ari(pid: str) -> str:
    return f"ari:cloud:jira:{CLOUD}:project/{pid}"


def sample_rule(uuid: str, name: str, state: str = "DISABLED", pid: str = "10001", with_ids: bool = True) -> dict:
    action = {"component": "ACTION", "type": "jira.issue.assign", "value": {"assignType": "SPECIFIC_USER"}}
    condition = {"component": "CONDITION", "type": "jira.jql.condition", "value": "priority = High"}
    if with_ids:
        action.update(id="3", parentId="1")
        condition.update(id="2")
    return {
        "uuid": uuid, "name": name, "state": state, "created": 1, "updated": 2, "authorAccountId": "acc-1",
        "ruleScopeARIs": [ari(pid)], "description": "",
        "trigger": {"id": "1", "component": "TRIGGER", "type": "jira.issue.event.trigger:created", "value": {}},
        "components": [{"id": "4", "component": "BRANCH", "type": "jira.issue.related",
                        "conditions": [condition], "children": [action], "value": {}}],
    }


class FakeJira:
    """Routes HTTP calls the way Jira Cloud would, and records every write."""

    def __init__(self) -> None:
        self.rules: dict[str, dict] = {
            "r-on": {"rule": sample_rule("r-on", "Assign new bugs", "ENABLED"), "connections": []},
            "r-off": {"rule": sample_rule("r-off", "Comment on done"), "connections": []},
            "r-ops": {"rule": sample_rule("r-ops", "OPS triage", pid="10002"), "connections": []},
        }
        self.writes: list[tuple[str, str, object]] = []
        self.reject_component_ids = False
        self.page_size = 2
        self.counter = 0

    def __call__(self, method, url, body, headers):
        parsed = urllib.parse.urlparse(url)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if path == "/_edge/tenant_info":
            assert not headers, "tenant_info must be called without credentials"
            return 200, {"cloudId": CLOUD}
        assert headers.get("Authorization", "").startswith("Basic "), url
        if method != "GET":
            self.writes.append((method, path, copy.deepcopy(body)))
        if path == "/rest/api/3/myself":
            return 200, {"displayName": "Andrea", "accountId": "acc-1"}
        if path == "/rest/api/3/project/search":
            return 200, {"values": list(PROJECTS.values())}
        if path == "/rest/api/3/mypermissions":
            admin = query["projectKey"][0] == "TCT"
            return 200, {"permissions": {"ADMINISTER": {"havePermission": False},
                                         "ADMINISTER_PROJECTS": {"havePermission": admin}}}
        m = re.fullmatch(r"/rest/api/3/project/([^/]+)", path)
        if m:
            key = urllib.parse.unquote(m.group(1))
            for p in PROJECTS.values():
                if key in (p["id"], p["key"]):
                    return 200, p
            raise HttpError(404, method, url, "not found")
        auto = f"/automation/public/jira/{CLOUD}/rest/v1"
        assert path.startswith(auto), url
        sub = path[len(auto):]
        if sub == "/rule/summary" and method == "GET":
            uuids = sorted(self.rules)
            start = int(query.get("cursor", ["0"])[0])
            page = uuids[start:start + self.page_size]
            nxt = start + self.page_size
            links = {"next": f"?cursor={nxt}&limit=100"} if nxt < len(uuids) else {}
            data = [{k: self.rules[u]["rule"].get(k) for k in ("uuid", "name", "state", "ruleScopeARIs")}
                    for u in page]
            return 200, {"data": data, "links": links}
        if sub == "/rule" and method == "POST":
            rule = body["rule"]
            if self.reject_component_ids and any("id" in n for n in iter_components(rule)):
                raise HttpError(400, method, url, "component ids not allowed")
            self.counter += 1
            uuid = f"new-{self.counter}"
            self.rules[uuid] = {"rule": {**copy.deepcopy(rule), "uuid": uuid}, "connections": []}
            return 201, {"ruleUuid": uuid}
        m = re.fullmatch(r"/rule/([^/]+)(/state|/rule-scope)?", sub)
        if m:
            uuid, tail = m.group(1), m.group(2)
            if uuid not in self.rules:
                raise HttpError(404, method, url, "no rule")
            rule = self.rules[uuid]["rule"]
            if tail == "/state":
                rule["state"] = body["value"]
                return 200, None
            if tail == "/rule-scope":
                rule["ruleScopeARIs"] = body["ruleScopeARIs"]
                return 200, None
            if method == "GET":
                return 200, copy.deepcopy(self.rules[uuid])
            if method == "PUT":
                self.rules[uuid]["rule"] = {**copy.deepcopy(body["rule"]), "uuid": uuid}
                return 200, None
            if method == "DELETE":
                if rule["state"] != "DISABLED":
                    raise HttpError(400, method, url, "rule must be disabled")
                del self.rules[uuid]
                return 200, None
        if sub == "/template/search":
            return 200, {"data": [{"id": "software_template_20", "name": "Auto-assign"}], "links": {}}
        if sub == "/template/create":
            return 200, {"ruleUuid": "from-template"}
        raise AssertionError(f"unexpected call {method} {url}")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeJira()
        self.api = JiraApi(Config(site=SITE, email="me@example.com", token="t"), transport=self.fake)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backups = Path(self.tmp.name) / "backups"
        self.m = RuleManager(self.api, backup_dir=self.backups)

    def new_rule(self) -> dict:
        rule = sample_rule("ignored", "Close stale tickets", state="ENABLED")
        return rule


class ApiGuardTests(Base):
    def test_api_never_sends_enabled_state(self):
        for call in (lambda: self.api.create_rule({"state": "ENABLED"}),
                     lambda: self.api.update_rule("r-off", {"state": "ENABLED"}),
                     lambda: self.api.set_rule_state("r-off", "ENABLED"),
                     lambda: self.api.create_rule_from_template("t", ari("10001"), None, "ENABLED")):
            with self.assertRaises(JiraError):
                call()
        self.assertEqual(self.fake.writes, [])

    def test_summaries_follow_relative_cursor_links(self):
        self.assertEqual(sorted(s["uuid"] for s in self.api.rule_summaries()), ["r-off", "r-on", "r-ops"])


class ReadTests(Base):
    def test_list_rules_filters_by_project_and_shows_keys(self):
        out = self.m.list_rules(project_key="OPS")
        self.assertEqual([r["name"] for r in out["rules"]], ["OPS triage"])
        self.assertEqual(out["rules"][0]["scope"], ["OPS"])

    def test_list_rules_filters_by_state_and_name(self):
        out = self.m.list_rules(state="enabled")
        self.assertEqual([r["uuid"] for r in out["rules"]], ["r-on"])
        self.assertEqual(self.m.list_rules(name_contains="TRIAGE")["total"], 1)

    def test_list_projects_reports_admin(self):
        projects = {p["key"]: p["can_manage_rules"] for p in self.m.list_projects()}
        self.assertEqual(projects, {"TCT": True, "OPS": False})

    def test_component_catalog_and_examples_include_nested_components(self):
        types = {t["type"] for t in self.m.component_types()["types"]}
        self.assertTrue({"jira.issue.event.trigger:created", "jira.jql.condition", "jira.issue.assign"} <= types)
        ex = self.m.component_examples("issue.assign")["examples"]
        self.assertEqual(ex[0]["component"]["value"], {"assignType": "SPECIFIC_USER"})


class CreateTests(Base):
    def test_create_forces_off_scopes_projects_and_drops_read_only_fields(self):
        out = self.m.create_rule(self.new_rule(), project_keys=["TCT", "ops"])
        self.assertEqual(out["state"], "DISABLED")
        self.assertEqual(out["scope"], ["TCT", "OPS"])
        sent = self.fake.writes[-1][2]["rule"]
        self.assertEqual(sent["state"], "DISABLED")
        self.assertEqual(sent["ruleScopeARIs"], [ari("10001"), ari("10002")])
        for key in ("uuid", "created", "updated", "authorAccountId"):
            self.assertNotIn(key, sent)

    def test_create_accepts_json_string_and_get_rule_response(self):
        self.m.create_rule(json.dumps({"rule": self.new_rule()}), project_keys=["TCT"])
        self.assertEqual(self.fake.writes[-1][2]["rule"]["name"], "Close stale tickets")

    def test_all_projects_uses_site_scope(self):
        self.m.create_rule(self.new_rule(), all_projects=True)
        self.assertEqual(self.fake.writes[-1][2]["rule"]["ruleScopeARIs"], [f"ari:cloud:jira::site/{CLOUD}"])

    def test_dry_run_sends_nothing(self):
        out = self.m.create_rule(self.new_rule(), project_keys=["TCT"], dry_run=True)
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["would_create"]["state"], "DISABLED")
        self.assertEqual(self.fake.writes, [])

    def test_scope_is_required_and_exclusive(self):
        with self.assertRaises(JiraError):
            self.m.create_rule(self.new_rule())
        with self.assertRaises(JiraError):
            self.m.create_rule(self.new_rule(), project_keys=["TCT"], all_projects=True)
        with self.assertRaises(JiraError):
            self.m.create_rule(self.new_rule(), project_keys=["NOPE"])

    def test_rule_without_trigger_is_rejected(self):
        with self.assertRaises(JiraError):
            self.m.create_rule({"name": "x"}, project_keys=["TCT"])

    def test_retries_without_component_ids_on_400(self):
        self.fake.reject_component_ids = True
        out = self.m.create_rule(self.new_rule(), project_keys=["TCT"])
        posts = [w for w in self.fake.writes if w[0] == "POST"]
        self.assertEqual(len(posts), 2)
        self.assertFalse(any("id" in n for n in iter_components(posts[1][2]["rule"])))
        self.assertIn(out["created"], self.fake.rules)

    def test_copy_rule_to_other_project(self):
        out = self.m.copy_rule("r-on", project_keys=["OPS"])
        new = self.fake.rules[out["created"]]["rule"]
        self.assertEqual(new["name"], "Assign new bugs (copy)")
        self.assertEqual(new["state"], "DISABLED")
        self.assertEqual(new["ruleScopeARIs"], [ari("10002")])
        self.assertEqual(self.fake.rules["r-on"]["rule"]["state"], "ENABLED")

    def test_copy_refuses_rules_with_connections(self):
        self.fake.rules["r-off"]["connections"] = [{"id": "c1"}]
        with self.assertRaises(SafetyError):
            self.m.copy_rule("r-off", project_keys=["OPS"])

    def test_template_rule_is_created_off(self):
        self.m.create_rule_from_template("software_template_20", "TCT")
        self.assertEqual(self.fake.writes[-1][2]["state"], "DISABLED")
        self.assertEqual(self.fake.writes[-1][2]["ruleHome"], ari("10001"))


class ChangeTests(Base):
    def test_update_refuses_rules_that_are_on(self):
        with self.assertRaises(SafetyError):
            self.m.update_rule("r-on", {"name": "x"})
        self.assertEqual(self.fake.writes, [])

    def test_update_merges_fields_keeps_scope_and_backs_up(self):
        out = self.m.update_rule("r-off", {"name": "Renamed", "state": "ENABLED",
                                           "ruleScopeARIs": [ari("10002")]})
        rule = self.fake.rules["r-off"]["rule"]
        self.assertEqual(rule["name"], "Renamed")
        self.assertEqual(rule["state"], "DISABLED")
        self.assertEqual(rule["ruleScopeARIs"], [ari("10001")])
        self.assertEqual(rule["trigger"]["type"], "jira.issue.event.trigger:created")
        self.assertEqual(sorted(out["ignored_fields"]), ["ruleScopeARIs", "state"])
        backup = json.loads(Path(out["backup"]).read_text())
        self.assertEqual(backup["rule"]["name"], "Comment on done")
        self.assertEqual(Path(out["backup"]).stat().st_mode & 0o777, 0o600)

    def test_set_scope_requires_off_and_replaces_scope(self):
        with self.assertRaises(SafetyError):
            self.m.set_rule_scope("r-on", project_keys=["OPS"])
        out = self.m.set_rule_scope("r-off", project_keys=["TCT", "OPS"])
        self.assertEqual(out["scope_after"], ["TCT", "OPS"])
        self.assertEqual(self.fake.rules["r-off"]["rule"]["ruleScopeARIs"], [ari("10001"), ari("10002")])

    def test_disable_then_edit_flow(self):
        out = self.m.disable_rule("r-on")
        self.assertTrue(Path(out["backup"]).exists())
        self.assertEqual(self.fake.rules["r-on"]["rule"]["state"], "DISABLED")
        self.assertIn("Already", self.m.disable_rule("r-on")["note"])
        self.m.update_rule("r-on", {"description": "edited"})
        self.assertEqual(self.fake.rules["r-on"]["rule"]["description"], "edited")

    def test_delete_requires_off_and_exact_name(self):
        with self.assertRaises(SafetyError):
            self.m.delete_rule("r-on", "Assign new bugs")
        with self.assertRaises(SafetyError):
            self.m.delete_rule("r-off", "comment on done")
        self.assertIn("r-off", self.fake.rules)
        out = self.m.delete_rule("r-off", "Comment on done")
        self.assertNotIn("r-off", self.fake.rules)
        self.assertEqual(json.loads(Path(out["backup"]).read_text())["rule"]["uuid"], "r-off")

    def test_deleted_rule_can_be_recreated_from_backup(self):
        out = self.m.delete_rule("r-off", "Comment on done")
        backup = json.loads(Path(out["backup"]).read_text())
        created = self.m.create_rule(backup, project_keys=["TCT"])
        self.assertEqual(self.fake.rules[created["created"]]["rule"]["name"], "Comment on done")


class HelperTests(unittest.TestCase):
    def test_strip_component_ids_is_deep(self):
        rule = sample_rule("u", "n")
        stripped = strip_component_ids(rule)
        self.assertFalse(any(k in n for n in iter_components(stripped) for k in ("id", "parentId")))
        self.assertIn("id", rule["trigger"])


class ServerToolTests(Base):
    def setUp(self) -> None:
        super().setUp()
        import server
        self.server = server
        server.set_manager(self.m)
        self.addCleanup(server.set_manager, None)

    def test_no_enable_tool_is_exposed(self):
        names = {name for name in dir(self.server) if not name.startswith("_")}
        self.assertFalse({n for n in names if "enable" in n and n != "disable_rule"})

    def test_errors_become_tool_errors(self):
        from mcp.server.mcpserver.exceptions import ToolError
        with self.assertRaises(ToolError):
            self.server.update_rule("r-on", {"name": "x"})

    def test_check_setup_explains_rejected_sign_in(self):
        from mcp.server.mcpserver.exceptions import ToolError
        real = self.fake.__call__

        def reject(method, url, body, headers):
            if url.endswith("/rest/api/3/myself"):
                raise HttpError(401, method, url, "Client must be authenticated")
            return real(method, url, body, headers)

        self.api._transport = reject
        with self.assertRaisesRegex(ToolError, "128 characters"):
            self.server.check_setup()

    def test_check_setup_reports_missing_admin_rights(self):
        real = self.fake.__call__

        def forbid(method, url, body, headers):
            if "/rule/summary" in url:
                raise HttpError(403, method, url, "")
            return real(method, url, body, headers)

        self.api._transport = forbid
        out = self.server.check_setup()
        self.assertIn("403", out["automation_api"])
        from mcp.server.mcpserver.exceptions import ToolError
        with self.assertRaisesRegex(ToolError, "site admin"):
            self.server.list_rules()

    def test_check_setup(self):
        out = self.server.check_setup()
        self.assertEqual(out["cloud_id"], CLOUD)
        self.assertEqual(out["rules_visible"], 3)


if __name__ == "__main__":
    unittest.main()
