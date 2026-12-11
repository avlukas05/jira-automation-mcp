# Jira automation MCP server

A local MCP server that lets an AI agent (Droid, Claude Code, or any MCP client) read, build and copy **Jira Cloud automation rules** across projects (spaces).

It uses Atlassian's [Automation rule management API](https://developer.atlassian.com/cloud/automation/rest/api-group-rule-management/), which the Jira connector and Atlassian's Rovo MCP server don't cover.

**It never turns rules on.** Every rule it creates or edits is saved turned off. A person reviews it and turns it on in Jira.

## Safety rules

- New, copied, edited and template rules are always sent as `DISABLED`. The API client refuses any other state, and there is no "enable" tool.
- Rules that are on can't be edited or moved to other projects. The agent has to run `disable_rule` first.
- Before any update, scope change, disable or delete, the old rule JSON is saved to `backups/` (readable only by you). A deleted rule can be recreated from its backup with `create_rule`.
- `delete_rule` only works on rules that are off, and needs the exact rule name in `confirm_name`.
- Every write tool takes `dry_run: true`, which returns the exact JSON without sending anything.

## One-time setup

### 0. Get the code

Needs [uv](https://docs.astral.sh/uv/). uv installs Python 3.12 and the MCP SDK for you.

```bash
git clone https://github.com/avlukas05/jira-automation-mcp.git ~/jira-automation-mcp
```

### 1. API token in the macOS Keychain

The server signs in to Jira with your email plus an Atlassian **API token**, which works like a password for scripts. The token has the same access as your account. Use a **Jira site admin** (global administrator) account: Atlassian refuses rule listing and management (HTTP 403) for project admins, even in their own projects. Atlassian's template search works without admin rights.

1. Go to https://id.atlassian.com/manage-profile/security/api-tokens, signed in as that account.
2. Select **Create API token**. Don't choose **Create API token with scopes**: scoped tokens only work through `api.atlassian.com/ex/...` URLs, and the automation API doesn't document any scopes.
3. Name it `jira-automation-mcp` and pick an expiry. The maximum is 365 days. When it expires, create a new token and store it again with the command below.
4. Select **Create**, then **Copy to clipboard**. Atlassian shows the token only once.
5. Set up `config.json` (step 2 below), then, with the token still on the clipboard, run:

```bash
python3 store_token.py
```

It reads the token from the clipboard, checks with Jira that it works, saves it to the Keychain, and clears the clipboard. It never prints the token, and it saves nothing if Jira rejects the token. Don't paste the token into a `security ... -w` prompt: that prompt keeps only the first 128 characters, and Atlassian tokens are longer.

To revoke the token, use the same Atlassian page. If your organization blocks API tokens, an Atlassian org admin has to allow them.

### 2. Config

```bash
cd ~/jira-automation-mcp
cp config.example.json config.json
```

Edit `config.json` and set `jira_site` (for example `mach.atlassian.net`) and `jira_email` (the token owner's email).

You can also set `JIRA_SITE`, `JIRA_EMAIL` and `JIRA_API_TOKEN` as environment variables. These override the file and the Keychain.

### 3. Install and test

```bash
cd ~/jira-automation-mcp
uv sync                                          # creates .venv with Python 3.12 and the MCP SDK
uv run python -m unittest discover -s tests -v   # offline tests, no Jira calls
```

### 4. Register with Droid

```bash
cd ~/jira-automation-mcp
droid mcp add jira-automation "$PWD/.venv/bin/python" "$PWD/server.py"
droid mcp list
```

Start a new Droid session. The tools appear under `jira-automation`. In Claude Code, register it with `claude mcp add jira-automation -- <same command>`.

## First run against Jira (in your test space)

Ask the agent, one step at a time:

1. "Run check_setup." You should see your name, the cloud ID and how many rules are visible.
2. "List projects and show which ones I can manage rules in."
3. "List the rules in TCT." Then "Show me the JSON for <rule name>."
4. "Copy <rule name> to TCT as 'MCP test copy'. Do a dry run first." Read the dry run, then let it go ahead.
5. Check the new rule in Jira: **Space settings > Automation**. It should be there and turned off.
6. "Delete 'MCP test copy'." The agent has to give the exact name.

## Everyday use

Examples of what to ask:

- "Create a rule in TCT and OPS that assigns new bugs to the component lead. Use existing rules as examples."
- "Copy the 'Close stale tickets' rule from TCT to every software project I admin."
- "Add OPS to the scope of the 'Weekly digest' rule." If the rule is on, the agent will ask to disable it first.
- "Which rules in OPS are turned off?"

The agent follows this flow: find similar rules or component examples, build the JSON, show you a dry run, create the rule turned off, and tell you to review it. **You turn it on in Jira.**

### Why it copies examples

Each trigger, condition and action has its own config format (`value`), and Atlassian doesn't document them. The agent builds rules accurately when it copies a real example.

- `find_component_examples` returns real JSON for a component type, such as `jql.condition` or `send.web.request`, taken from your existing rules.
- If a component type isn't used anywhere yet, build one sample rule with it in your test space, leave it off, and the agent can copy from it.
- Atlassian's built-in templates (`search_templates`, `create_rule_from_template`) are another reliable starting point.

## Tools

| Tool | What it does |
|---|---|
| `check_setup` | Sign-in, cloud ID, automation API access |
| `list_projects` | Projects with key, ID, type, and whether you can manage rules there |
| `list_rules` | Rules, filtered by project, state or name |
| `get_rule` | A rule's full JSON |
| `list_component_types` | Trigger, condition and action types used on your site |
| `find_component_examples` | Real JSON for a component type |
| `create_rule` | New rule (off) in one or more projects, or all projects |
| `copy_rule` | Copy a rule into other projects (off) |
| `update_rule` | Change fields of a rule that is off |
| `set_rule_scope` | Replace the projects a rule that is off runs in |
| `disable_rule` | Turn a rule off |
| `delete_rule` | Delete a rule that is off (exact name required) |
| `search_templates` | Atlassian's built-in templates |
| `create_rule_from_template` | Rule from a template (off) |

## Limits

- Rule management needs a Jira site admin. With project admin only, `check_setup` signs in but reports that listing rules was refused (HTTP 403).
- Rules that use connections (for example to another Atlassian site or an OAuth service) can't be copied through the API. Duplicate those in Jira.
- Atlassian says Forge and OAuth apps can't use this API. That's why this server uses an API token.
- The API calls go to `api.atlassian.com`. If your site needs the site-local gateway instead, set `"automation_base_url": "https://<your-site>/gateway/api"` in `config.json`.

## Files

- `server.py`: the MCP tools
- `rules.py`: safety checks, scope handling, backups, component examples
- `jira_api.py`: Jira and Automation API client (built-in Python libraries only)
- `tests/test_rules.py`: offline tests against a fake Jira
- `config.json`, `backups/`: local and private, and git-ignored
