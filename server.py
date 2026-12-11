"""MCP server that lets an AI agent read and build Jira Cloud automation rules.

It never turns rules on: every rule it creates or edits stays off until a person
enables it in Jira. Run with `uv run server.py` (stdio transport).
"""
from __future__ import annotations

import functools
from typing import Any, Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from jira_api import HttpError, JiraApi, JiraError, load_config
from rules import RuleManager

INSTRUCTIONS = """\
Tools for Jira Cloud automation rules. Rules you create or edit are always turned off;
a person turns them on in Jira. Rule JSON has a 'trigger', a list of 'components'
(conditions, actions, branches) and each component has a type-specific 'value' that
Atlassian doesn't document, so copy real examples instead of guessing:

1. list_projects / list_rules to find the projects and any similar existing rules.
2. get_rule on a similar rule, or list_component_types + find_component_examples to
   get the exact JSON for the trigger and each action or condition you need.
   search_templates / create_rule_from_template is another option for common rules.
3. Build the rule, call create_rule (or copy_rule) with dry_run=true, show the user
   the payload, then call it again with dry_run=false.
4. Tell the user to review the rule and turn it on in Jira.

To change a rule that is on, disable_rule must run first. Deleting needs the rule to be
off and its exact name in confirm_name. Updates, scope changes, disables and deletes save
a backup of the previous rule JSON.
"""

mcp = MCPServer("jira-automation", instructions=INSTRUCTIONS)
_manager: RuleManager | None = None

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)


def manager() -> RuleManager:
    global _manager
    if _manager is None:
        _manager = RuleManager(JiraApi(load_config()))
    return _manager


def set_manager(value: RuleManager | None) -> None:
    global _manager
    _manager = value


def reports_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return Jira and safety errors to the agent as readable tool errors."""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except HttpError as e:
            if e.status == 403 and "/automation/public/" in str(e):
                raise ToolError(
                    f"{e}\nAtlassian refused this automation request (HTTP 403). Managing rules through the API "
                    "generally needs a Jira site admin (global administrator); project admin alone may not be "
                    "enough. Ask a Jira admin to grant that, or to run this tool with an admin account.") from e
            raise ToolError(str(e)) from e
        except JiraError as e:
            raise ToolError(str(e)) from e
    return wrapper


@mcp.tool(annotations=READ)
@reports_errors
def check_setup() -> dict[str, Any]:
    """Check sign-in, the Jira site's cloud id, and access to the automation API."""
    m = manager()
    try:
        me = m.api.myself()
    except HttpError as e:
        if e.status != 401:
            raise
        raise JiraError(
            f"Jira rejected the sign-in for {m.api.config.email} (HTTP 401). Check that the email owns the token, "
            "that it is a classic token (not 'with scopes') and not expired or revoked, and that it was stored "
            "in full: the 'security ... -w' prompt keeps only 128 characters, so store it with -w \"$(pbpaste)\".")
    result: dict[str, Any] = {"site": m.api.config.site, "signed_in_as": me.get("displayName"),
                              "account_id": me.get("accountId"), "cloud_id": m.api.cloud_id()}
    try:
        result["rules_visible"] = len(m.api.rule_summaries())
        result["automation_api"] = "rule management works"
    except HttpError as e:
        if e.status != 403:
            raise
        result["automation_api"] = ("sign-in works, but listing rules was refused (HTTP 403). Rule management "
                                    "through the API generally needs a Jira site admin.")
    return result


@mcp.tool(annotations=READ)
@reports_errors
def list_projects(query: str = "", max_results: int = 50, check_admin: bool = True) -> list[dict[str, Any]]:
    """List Jira projects (spaces) with key, id, name and type.

    query filters by name or key. With check_admin, each project also shows
    can_manage_rules (project admin or Jira admin), which creating rules there needs.
    """
    return manager().list_projects(query, max_results, check_admin)


@mcp.tool(annotations=READ)
@reports_errors
def list_rules(project_key: str | None = None, state: str | None = None,
               name_contains: str | None = None, limit: int = 200) -> dict[str, Any]:
    """List automation rules visible to you.

    project_key keeps rules that run in that project (including rules for all projects).
    state is ENABLED or DISABLED. name_contains is a case-insensitive name filter.
    """
    return manager().list_rules(project_key, state, name_contains, limit)


@mcp.tool(annotations=READ)
@reports_errors
def get_rule(rule_uuid: str) -> dict[str, Any]:
    """Get a rule's full JSON (trigger, components, scope, connections)."""
    return manager().get_rule(rule_uuid)


@mcp.tool(annotations=READ)
@reports_errors
def list_component_types(max_rules: int = 100) -> dict[str, Any]:
    """Count the trigger, condition, action and branch types used in existing rules.

    Reads up to max_rules rules. Use it to see which component types this site uses.
    """
    return manager().component_types(max_rules)


@mcp.tool(annotations=READ)
@reports_errors
def find_component_examples(type_contains: str, max_examples: int = 3, max_rules: int = 100) -> dict[str, Any]:
    """Return real JSON for components whose type contains the given text.

    Examples: 'jira.issue.event.trigger:created', 'jql.condition', 'jira.issue.assign',
    'send.web.request', 'jira.issue.comment'. Copy the 'value' shape exactly.
    """
    return manager().component_examples(type_contains, max_examples, max_rules)


@mcp.tool(annotations=WRITE)
@reports_errors
def create_rule(rule: dict[str, Any] | str, project_keys: list[str] | None = None,
                all_projects: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Create a new rule, always turned off.

    rule needs 'name', 'trigger' and 'components' in the same shape get_rule returns.
    project_keys sets which projects it runs in (several keys make a multi-project rule,
    which needs Jira admin). all_projects=true makes it global. Use dry_run=true first.
    """
    return manager().create_rule(rule, project_keys, all_projects, dry_run)


@mcp.tool(annotations=WRITE)
@reports_errors
def copy_rule(rule_uuid: str, project_keys: list[str] | None = None, all_projects: bool = False,
              new_name: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Copy an existing rule into other projects as a new rule, turned off.

    The new rule is named new_name, or '<original name> (copy)'.
    """
    return manager().copy_rule(rule_uuid, project_keys, all_projects, new_name, dry_run)


@mcp.tool(annotations=WRITE)
@reports_errors
def update_rule(rule_uuid: str, changes: dict[str, Any] | str, dry_run: bool = False) -> dict[str, Any]:
    """Edit a rule that is turned off.

    changes holds the top-level fields to replace, for example {'name': ...},
    {'components': [...]} or {'trigger': {...}}. Fields you leave out stay as they are.
    Scope and state can't be changed here. Saves a backup first.
    """
    return manager().update_rule(rule_uuid, changes, dry_run)


@mcp.tool(annotations=WRITE)
@reports_errors
def set_rule_scope(rule_uuid: str, project_keys: list[str] | None = None, all_projects: bool = False,
                   dry_run: bool = False) -> dict[str, Any]:
    """Replace the projects a turned-off rule runs in. Pass the full new list of keys."""
    return manager().set_rule_scope(rule_uuid, project_keys, all_projects, dry_run)


@mcp.tool(annotations=WRITE)
@reports_errors
def disable_rule(rule_uuid: str, dry_run: bool = False) -> dict[str, Any]:
    """Turn a rule off. Saves a backup first. There is no tool to turn rules on."""
    return manager().disable_rule(rule_uuid, dry_run)


@mcp.tool(annotations=DESTRUCTIVE)
@reports_errors
def delete_rule(rule_uuid: str, confirm_name: str, dry_run: bool = False) -> dict[str, Any]:
    """Delete a rule that is turned off. confirm_name must match the rule name exactly.

    Saves the rule JSON to the backup folder first, so it can be recreated with create_rule.
    """
    return manager().delete_rule(rule_uuid, confirm_name, dry_run)


@mcp.tool(annotations=READ)
@reports_errors
def search_templates(project_key: str | None = None, categories: list[str] | None = None,
                     limit: int = 50) -> dict[str, Any]:
    """Search Atlassian's built-in automation templates, optionally for one project."""
    return manager().search_templates(project_key, categories, limit)


@mcp.tool(annotations=WRITE)
@reports_errors
def create_rule_from_template(template_id: str, project_key: str, parameters: dict[str, Any] | None = None,
                              dry_run: bool = False) -> dict[str, Any]:
    """Create a rule in one project from an Atlassian template, turned off.

    parameters maps template parameter keys to {'type': 'TEXT'|'NUMBER'|'BOOLEAN', 'value': ...}.
    """
    return manager().create_rule_from_template(template_id, project_key, parameters, dry_run)


if __name__ == "__main__":
    mcp.run("stdio")
