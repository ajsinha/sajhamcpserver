"""
"About this page": the short help at the foot of every console page.

Each page ends with one line saying what it is for, the terms it uses (as tiles), and
the guide that owns its topic ("Full reference"), plus related help from the catalog.
The definitions are NOT written here: every term is looked up in GLOSSARY.md, the single
source of definitions (sajha/web/glossary.py). This replaced 25 hand-written
``{% block page_glossary %}`` blocks that had drifted from the glossary and the code.

One entry per page, keyed by the route's endpoint name (the FastAPI route name, which is
the handler's function name unless the route sets ``name=``). ``tests/`` fail when a
console page has no entry, when a term is not in GLOSSARY.md, or when a guide does not
exist, so a new screen cannot be added without saying what it is.

    endpoint: {"what": one line, "terms": [glossary term names], "guide": guide file name}

Copyright All rights Reserved 2025-2030, Ashutosh Sinha
"""

from __future__ import annotations

from typing import Optional

_TOOLS_TERMS = ['Tool', 'Tool group', 'Enabled / Tool Status', 'Semantic tool search']
_PROMPT_LIST_TERMS = ['Prompt', 'Prompt template / Template', 'Variable substitution',
                      'Prompts Registry', 'Category', 'Arguments (prompt)']

PAGE_HELP: dict = {
    # ── Use ──────────────────────────────────────────────────────────────────
    'dashboard': {
        'what': 'Server status at a glance: system notices that need attention, what is loaded, '
                'operational metrics, and where to start.',
        'terms': ['System notice', 'Tool', 'Prompt', 'Circuit breaker', 'Tool cache / cache_ttl'],
        'guide': 'Quick Start.md'},
    'tools_list': {
        'what': 'Every tool you may use here: this server\'s own, proxied MCP servers\' and, in a SAJHA Net, other '
                'instances\' (with net badges and local or remote filters); open one to inspect its schema, run it or '
                'see its configuration. Tools are grouped by tool folder; tools at the root are Unfiled, a proxied '
                'server\'s tools by their prefix.',
        'terms': _TOOLS_TERMS + ['Namespaced tool', 'Proxy tool', 'Tool folder', 'Unfiled (tool)'],
        'guide': 'TUTORIAL_01_getting_started.md'},
    'tools_domains': {
        'what': 'The tools you may use, by domain: one card per tool folder, proxied MCP server and Unfiled, with its '
                'tool count and, for a folder with one, its domain description; a card opens the Tools page '
                'filtered to that domain.',
        'terms': ['Tool domain', 'Tool folder', 'Domain description', 'Unfiled (tool)', 'Proxy tool'],
        'guide': 'Architecture.md'},
    'tool_execute_page': {
        'what': 'Run one tool with arguments you enter, and see the result exactly as an MCP client would.',
        'terms': ['Execute', 'Input Schema', 'Arguments (tool)', 'Execution Result',
                  'JSON-RPC 2.0', 'Execution History'],
        'guide': 'TUTORIAL_01_getting_started.md'},
    'tool_schema_page': {
        'what': "A tool's contract: the arguments it accepts and the result it returns.",
        'terms': ['JSON Schema', 'Input Schema', 'Output Schema', 'Properties', 'Required', 'Type'],
        'guide': 'TUTORIAL_02_create_a_custom_tool.md'},
    'tool_config_page': {
        'what': "A tool's JSON configuration as loaded from the tools directory (config.tools.dir) or one of its tool folders, and the file it is in.",
        'terms': ['Tool configuration', 'Tool folder', 'JSON Schema', 'Input Schema', 'Output Schema',
                  'Hot-reload', 'Enabled / Tool Status'],
        'guide': 'TUTORIAL_02_create_a_custom_tool.md'},
    'reports_dashboard': {
        'what': 'Usage (the usage dashboard; "Usage" in the menu): tool calls, errors and latency over time, by tool '
                'and by user. Report definitions and their runs are on Reports (/reports/library).',
        'terms': ['Execution count', 'Error rate', 'Latency', 'User activity', 'Audit log'],
        'guide': 'Observability.md'},
    'report_library_page': {
        'what': 'The reports you may run: Run opens the report\'s tool with its parameters; History and files lists '
                'your runs (every run for administrators) and downloads their rendered files.',
        'terms': ['Report definition', 'Report library', 'Report run', 'Numbers check', 'Provenance appendix'],
        'guide': 'Reports.md'},
    'report_library_detail': {
        'what': 'One report: its parameters and sections, and the runs you may see with a download link for each '
                'rendered file.',
        'terms': ['Report definition', 'Report run', 'Provenance appendix', 'Numbers check'],
        'guide': 'Reports.md'},
    # ── Prompts ──────────────────────────────────────────────────────────────
    'prompts_list': {
        'what': 'The prompt library: reusable templates that MCP clients list and fill in.',
        'terms': _PROMPT_LIST_TERMS, 'guide': 'Prompts Management Guide.md'},
    'prompts_by_category': {
        'what': 'The prompts in one category.',
        'terms': _PROMPT_LIST_TERMS, 'guide': 'Prompts Management Guide.md'},
    'prompts_by_tag': {
        'what': 'The prompts carrying one tag.',
        'terms': _PROMPT_LIST_TERMS, 'guide': 'Prompts Management Guide.md'},
    'prompt_detail': {
        'what': "One prompt: its template, its arguments and its configuration.",
        'terms': ['Prompt', 'Prompt template / Template', 'Arguments (prompt)', 'Category',
                  'JSON Configuration', 'Test (prompt)'],
        'guide': 'Prompts Management Guide.md'},
    'prompt_test': {
        'what': 'Fill in a prompt\'s arguments and see the messages it renders, before a client does.',
        'terms': ['Test (prompt)', 'Render', 'Variable substitution', 'Arguments (prompt)',
                  'Output (prompt)', 'Copy'],
        'guide': 'Prompts Management Guide.md'},
    'prompt_create_page': {
        'what': 'Write a new prompt: its template, its arguments and where it is listed.',
        'terms': ['Prompt template / Template', 'Variable substitution', 'Arguments (prompt)',
                  'Category', 'Description', 'Jinja2'],
        'guide': 'Prompts Management Guide.md'},
    'admin_prompts': {
        'what': 'Create, edit and retire prompts; changes reach clients without a restart.',
        'terms': ['Prompt management', 'Prompt template / Template', 'Variable substitution',
                  'Hot-reload', 'Category', 'Arguments (prompt)'],
        'guide': 'Prompts Management Guide.md'},
    # ── AI ───────────────────────────────────────────────────────────────────
    'ask_page': {
        'what': 'Ask a question in plain words: SAJHA picks tools, runs them with your permissions, '
                'and answers with its sources and a confidence score, drawing each step on the tool sky. '
                'Follow-up questions use the earlier turns; New chat starts a new conversation.',
        'terms': ['Ask SAJHA', 'Intelligence layer', 'Semantic tool search', 'Confidence score',
                  'destructiveHint', 'Mock provider', 'Planner', 'Plan event', 'Conversation memory',
                  'sajha_search_docs'],
        'guide': 'Intelligence Layer.md'},
    'conversations_page': {
        'what': 'Your own conversations with Ask SAJHA and with LLM tools that remember: open one, continue it in Ask, '
                'delete one or all. Administrators also see how many are stored per scope, never what they say.',
        'terms': ['Conversations page', 'Conversation memory', 'Conversation handle', 'LLM tool', 'Ask SAJHA'],
        'guide': 'LLM Tools.md'},
    'playground_page': {
        'what': 'Run Python in your browser (Pyodide): numpy, pandas and matplotlib, with import sajha '
                'to call this server\'s tools under your own permissions. Nothing runs on the server.',
        'terms': ['Playground', 'Pyodide', 'WebAssembly', 'Cross-origin isolation', 'Tool'],
        'guide': 'Python Playground.md'},
    'ai_settings_page': {
        'what': 'LLM providers, their models and the default the server uses, and how tools are found by search.',
        'terms': ['LLM factory', 'Governed model', 'LLM gateway', 'LLM provider', 'Mock provider', 'Semantic tool search',
                  'Embedding', 'bm25 (embedder)', 'gateway (embedder)'],
        'guide': 'Intelligence Layer.md'},
    # ── Monitor ──────────────────────────────────────────────────────────────
    'monitoring_tools': {
        'what': 'Calls, latency and errors per tool, refreshed while the page is open.',
        'terms': ['Monitoring', 'Execution count', 'Average execution time', 'Error rate',
                  'Latency', 'Real-time updates'],
        'guide': 'Observability.md'},
    'monitoring_users': {
        'what': 'Who is signed in, and who called what, and when.',
        'terms': ['User activity', 'Session (web)', 'Active users', 'Request count',
                  'Last activity', 'Audit log'],
        'guide': 'Security Model.md'},
    'monitoring_usage': {
        'what': 'Tokens, LLM spend, tool calls, errors and latency by user, API key, role, model and tool, '
                'with today\'s budgets and the alert rules; administrators see everyone, others their own calls.',
        'terms': ['Usage ledger', 'Token budget', 'Latency percentile', 'Error rate', 'Prometheus',
                  'Alert rule'],
        'guide': 'Observability.md'},
    # ── Admin ────────────────────────────────────────────────────────────────
    'admin_tools_page': {
        'what': 'Enable, disable and reload tools, with their call counts, timings and tool folders (search folder:<name>).',
        'terms': ['Tool management', 'Tool folder', 'Hot-reload', 'Execution count', 'Average execution time',
                  'Enabled / Tool Status', 'Force reload'],
        'guide': 'TUTORIAL_02_create_a_custom_tool.md'},
    'admin_users_page': {
        'what': 'Accounts and their roles, including any linked or created at single sign-on; the Users file '
                'button opens config/users.json, whose users win over the database.',
        'terms': ['RBAC', 'User ID', 'Role', 'Credential storage', 'Users file', 'Console single sign-on',
                  'Session token', 'Account status'],
        'guide': 'Security Model.md'},
    'change_password_page': {
        'what': 'Change your own password; required while it is a default or an administrator set it.',
        'terms': ['Credential storage', 'Password hash', 'Must change password', 'Account lockout', 'Session token'],
        'guide': 'Security Model.md'},
    'account_connections_page': {
        'what': 'Link your accounts at other services once (GitHub, Slack, Google, Microsoft 365, ...); tools that '
                'need one then act as you there. Tokens stay encrypted on the server and are never shown.',
        'terms': ['Connected account', 'Connected-account provider', 'Token vault', 'PKCE', 'Scope'],
        'guide': 'Connected Accounts.md'},
    'account_server_connections_page': {
        'what': 'Your own sign-in to each proxied MCP server that acts as you: connected, needs re-connect or not '
                'connected, with the scopes and expiry of an OAuth sign-in; open one to connect, replace or remove.',
        'terms': ['Per-user token', 'Server connection', 'Credential mode', 'Token vault', 'Proxied MCP server'],
        'guide': 'Per-User Sign-In for Proxied Servers.md'},
    'account_server_connect_page': {
        'what': 'Connect one proxied server as yourself: save a personal token (tested with a tools/list first), or '
                'sign in at the vendor with OAuth (read access, plus changes only if you allow them). Encrypted, '
                'sent only to that server on your calls, never shown; disconnecting revokes it.',
        'terms': ['Per-user token', 'Server connection', 'Write scopes', 'PKCE', 'Resource indicator', 'Token vault',
                  'Proxied MCP server'],
        'guide': 'Per-User Sign-In for Proxied Servers.md'},
    'account_server_oauth_callback': {
        'what': 'Where a vendor sends you back after you sign in for a proxied server; it saves the sign-in and returns '
                'you to Server connections, or says plainly what went wrong.',
        'terms': ['Server connection', 'PKCE', 'Resource indicator', 'Token vault'],
        'guide': 'Per-User Sign-In for Proxied Servers.md'},
    'account_connections_callback': {
        'what': 'Where a service sends you back after you approve a link; on a problem it explains what went wrong.',
        'terms': ['Connected account', 'PKCE', 'Token vault'],
        'guide': 'Connected Accounts.md'},
    'admin_user_create_page': {
        'what': 'Create an account and give it a role.',
        'terms': ['User ID', 'RBAC', 'Credential storage', 'Password hash', 'Role', 'Tool access', 'Account status'],
        'guide': 'Security Model.md'},
    'apikeys_file_page': {
        'what': 'The administrators\' API keys file (config/apikeys.json): keys here are checked first and win over '
                'the database; test admin keys sign in as an administrator, here and across SAJHA Net, while '
                'sajhanet.test_admin_key.enabled is on.',
        'terms': ['API keys file', 'API key', 'Persistent API key', 'Keys database dump', 'Test admin', 'Credential storage'],
        'guide': 'Security Model.md'},
    'users_file_page': {
        'what': 'The administrators\' users file (config/users.json): users here are written to the database at start-up and on every change, and win over it.',
        'terms': ['Users file', 'Test admin', 'Credential storage', 'Role'],
        'guide': 'Security Model.md'},
    'apikeys_list': {
        'what': 'Every API key, its owner and state: assign owners to older keys, rotate, disable, revoke; the Keys '
                'file button opens config/apikeys.json, whose keys win over the database.',
        'terms': ['API key', 'Key owner', 'API keys file', 'Default API key', 'Persistent API key', 'Tool access mode',
                  'Key rotation', 'Key revocation'],
        'guide': 'Security Model.md'},
    'apikey_create_page': {
        'what': 'Create an API key for a user (or without an owner) and choose the tools it may call. The key is shown once.',
        'terms': ['API key', 'Key owner', 'Tool access mode', 'Allowlist', 'Denylist', 'Regex pattern',
                  'Expiration', 'Persistent API key'],
        'guide': 'Security Model.md'},
    'apikey_view': {
        'what': 'One API key: its owner, access, state and use, and every action on it.',
        'terms': ['API key', 'Key owner', 'X-API-Key header', 'Tool access', 'Key rotation', 'Key revocation',
                  'Persistent API key'],
        'guide': 'Security Model.md'},
    'account_apikeys_page': {
        'what': 'Your API keys: they sign in as you. Create, rotate and revoke them; sign out everywhere.',
        'terms': ['API key', 'Default API key', 'Tool access mode', 'Key rotation', 'Key revocation',
                  'Sign out everywhere', 'Token version'],
        'guide': 'Security Model.md'},
    'admin_system_monitor_page': {
        'what': 'The process: CPU, memory, connections, each worker\'s database connection pool, provider health '
                'and the tool cache.',
        'terms': ['Monitoring', 'Database connection pool', 'Overflow connection', 'Pool checkout timeout',
                  'Circuit breaker', 'ProviderHealth', 'Tool cache / cache_ttl', 'Latency'],
        'guide': 'TUTORIAL_06_configure_tool_caching.md'},
    'admin_federation_page': {
        'what': 'Proxied MCP servers: every MCP server this instance embeds and proxies calls to (federation), from '
                'federation.upstreams, config/mcp_servers.json and this page, with its vendor, whether it is internal '
                'or external, its prefix, state and tools, and approval of what it offers.',
        'terms': ['Federation', 'Proxied MCP server', 'Proxied MCP servers (page)', 'Upstream', 'External server',
                  'mcpServers file', 'Namespaced tool', 'Vendor', 'Circuit breaker', 'Tool access'],
        'guide': 'Federation.md'},
    'admin_plugin_catalog_page': {
        'what': 'Plugins signed by a trusted publisher, from the configured catalog sources (folders, storage '
                'prefixes, remote indexes through the outbound fetch guard): review a package\'s files, then approve '
                'its install, which the policy engine sees as studio.deploy.',
        'terms': ['Plugin', 'Plugin manifest', 'Publisher signature', 'Trusted publisher key', 'Plugin catalog',
                  'Policy engine', 'Outbound fetch guard'],
        'guide': 'Security Model.md'},
    'admin_sajhanet_page': {
        'what': 'The SAJHA Nets this server belongs to: its name and certificate in each, whether it has joined, the '
                'members it knows and their states; add a peer by address and remove runtime seeds; the admission '
                'panel (first-use keys, pins or the CA); blocks, remote users, links and role maps, and the net key '
                'directory of each net.',
        'terms': ['SAJHA Net', 'Net name', 'Instance name', 'Seed', 'Net of one', 'Member state', 'Name conflict',
                  'Admission mode', 'First-use key', 'Manual mode', 'SAJHA Net CA', 'Saved peer list', 'Net block', 'Net user', 'User link', 'Role map',
                  'Net key directory'],
        'guide': 'SAJHA Net.md'},
    'net_instances_page': {
        'what': 'Every instance in the SAJHA Nets this server is in, this server first (a net of one when SAJHA Net '
                'is off or nobody else has joined): kind, region, labels, state with when it was last seen, and how '
                'many of its tools you may use from here. Open an instance to see and try those tools.',
        'terms': ['SAJHA Net', 'Net of one', 'Instance name', 'Participant', 'Member state', 'Net badge',
                  'Proxy tool'],
        'guide': 'SAJHA Net.md'},
    'net_instance_page': {
        'what': 'The tools one instance offers you through this server: name, qualified name and alias, '
                'description, inputs and outputs, health and latency, with the Try it form of the Tools page. The '
                'host checks your access again on every call. Administrators also see its traffic, users, keys, blocks '
                'and history tabs, block it, set its trust and undo changes.',
        'terms': ['Proxy tool', 'Qualified tool name', 'Bare alias', 'Host instance', 'Home instance',
                  'Quarantine', 'Net change'],
        'guide': 'SAJHA Net.md'},
    'net_this_instance_page': {
        'what': 'This server as an instance of its first net: the tools of this server you may use, with '
                'their inputs and outputs and the Try it form of the Tools page.',
        'terms': ['Net of one', 'Instance name', 'Proxy tool', 'Qualified tool name'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_tools_page': {
        'what': 'The host and tool table: every tool other instances offer this server with its net, host, '
                'version, contract hash, trust and state, and where it stands in the resolution order; approve or '
                'withdraw tools held under review trust; the contract conflicts and description warnings.',
        'terms': ['Host and tool table', 'Resolution order', 'Trust level', 'Contract hash',
                  'Contract conflict', 'Quarantine', 'Bare alias'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_overview_page': {
        'what': 'One net at a glance: the members and their states on a topology map (with a table), how this server is '
                'admitted (first-use keys with Forget in open mode, pins in manual mode, the CA in builtin_ca mode), gossip '
                'health, open notices, quarantined and held tools, blocks, and from the audit chain the recent forwarded '
                'calls with trace ids, call-chain refusals and residency decisions.',
        'terms': ['Net overview', 'Topology map', 'Member state', 'Gossip', 'Admission mode', 'First-use key',
                  'Open mode', 'Manual mode', 'SAJHA Net CA', 'Enrollment token', 'Revocation list', 'Quarantine',
                  'Trust level', 'Net block', 'Forwarded call', 'Call chain budget', 'Residency', 'System notice'],
        'guide': 'SAJHA Net.md'},
    'net_access_page': {
        'what': 'Every tool other instances offer through this server, by name: each host offering it in resolution '
                'order, its state, and whether this server lets you call it there, with Try it. The host checks your '
                'access again on every call.',
        'terms': ['Net access page', 'Proxy tool', 'Bare alias', 'Resolution order', 'Host instance', 'Quarantine',
                  'Member state'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_reviews_page': {
        'what': 'What in one net needs a person: contract conflicts with every offer and hash (block an odd copy), tools '
                'held under review trust (approve, reject, approve several with one reason), name conflicts, description '
                'differences, own tools refused for their published name and flagged catalogs.',
        'terms': ['Conflicts and reviews queue', 'Contract conflict', 'Quarantine', 'Trust level', 'Name conflict',
                  'Net block', 'Blast radius', 'Net change'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_users_page': {
        'what': 'For each other instance of a net: its users seen calling here and how each resolved, with their last '
                'call; link and unlink remote users, block one, set the role map and turn name matching on or off.',
        'terms': ['Net user', 'User link', 'Name matching', 'Role map', 'Net block', 'Net change'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_blocks_page': {
        'what': 'Who may call whom in a net, as a matrix of callers and hosts from this server\'s blocks and the blocks '
                'the others publish; the blocks set here with reasons, who set them and expiries; add and end blocks after '
                'seeing their blast radius.',
        'terms': ['Access matrix', 'Net block', 'Blast radius', 'Net change', 'Undo (net change)'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_keys_page': {
        'what': 'The net key directory as this server holds it: per home the record count, revoked and disabled records, '
                'version and when last received, and one home\'s records; force a re-sync. Read-only: only a key\'s home '
                'changes it.',
        'terms': ['Net key directory', 'Key record', 'Home instance', 'Per-member key'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_snapshots_page': {
        'what': 'The retained snapshots with time, size, contents, chain and signature status; compare two, download '
                'one, and restore the roles, users and persistent key records one holds and the database lacks.',
        'terms': ['Snapshot', 'Net key directory', 'Host and tool table'],
        'guide': 'Policy and Audit.md'},
    'admin_sajhanet_activity_page': {
        'what': 'Cross-instance calls as they reach the audit chain, sent and served, drawn between instances and listed; '
                'filter by instance, user, tool or outcome, pause, and open one call\'s records by trace id here and on '
                'the other instance.',
        'terms': ['Live activity', 'Forwarded call', 'Home instance', 'Host instance', 'Waterfall fallback',
                  'Call chain budget'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_certificates_page': {
        'what': 'This server\'s certificate in each net (renew), and where it runs the net\'s CA the certificates it '
                'issued (revoke, re-issue), enrollment tokens (create one, shown once) and the revocation list.',
        'terms': ['SAJHA Net CA', 'Enrollment token', 'Revocation list', 'Certificate lineage', 'Admission mode'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_settings_page': {
        'what': 'The nets this server is in, in preference order: its name, region and labels there, certificate, '
                'configured and runtime seeds (add a peer, remove a seed), gossip health, routing preferences with '
                'entries that match nothing flagged, and the user defaults, each naming its configuration key.',
        'terms': ['Net name', 'Instance name', 'Seed', 'Gossip', 'Resolution order', 'Waterfall fallback',
                  'Trust level', 'Name matching'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_sponsored_page': {
        'what': 'The proxied MCP servers this server sponsors into its nets, with their state, certificate and tools; '
                'sponsor another, stop sponsoring one, or enroll one with the net\'s CA.',
        'terms': ['Sponsored MCP server', 'Participant', 'Vendor', 'SAJHA Net CA', 'Net change'],
        'guide': 'SAJHA Net.md'},
    'admin_sajhanet_changes_page': {
        'what': 'Every change made to a net at this server, newest first, with who made it, the reason and the '
                'summary; undo a change that has an inverse (the undo is a change of its own).',
        'terms': ['Net change', 'Undo (net change)', 'Blast radius'],
        'guide': 'SAJHA Net.md'},
    'admin_connections_page': {
        'what': 'Which services each user has linked, with what access and when last used; unlink an account, '
                're-encrypt the vault after a key change. Never a token.',
        'terms': ['Connected account', 'Token vault', 'Vault key', 'Audit log'],
        'guide': 'Connected Accounts.md'},
    'admin_server_connections_page': {
        'what': 'Which users signed in or saved their own token for each proxied server that acts as them, its status, '
                'scopes and last use; revoke one (an OAuth sign-in is revoked at the vendor too). Never a token.',
        'terms': ['Server connection', 'Per-user token', 'Credential mode', 'Token vault', 'Audit log'],
        'guide': 'Per-User Sign-In for Proxied Servers.md'},
    'admin_connectors_page': {
        'what': 'Databases, warehouses, vector stores and search clusters behind governed, read-only tools: add and '
                'test a connection, browse its catalog, mask columns, build curated views.',
        'terms': ['Data connector', 'Connection record', 'Statement guard', 'Read-only session', 'Schema catalog',
                  'Table allowlist', 'Column masking', 'Curated view', 'Secret reference'],
        'guide': 'Data Connectors.md'},
    'admin_streams_page': {
        'what': 'Whether streaming tools run here (and why not), the state backend, and every live stream topic with '
                'the worker holding its source lease, its retained events, freshness and subscribers.',
        'terms': ['Streaming tool', 'Stream topic', 'Stream source', 'Source lease', 'Stream event log', 'State store'],
        'guide': 'Streaming Tools.md'},
    'admin_streams_topics_page': {
        'what': 'Every stream topic: enable or disable it, set its retention and idle TTL within the configured '
                'ceilings, materialize it so its source runs with no reader, or purge its retained events.',
        'terms': ['Stream topic', 'Stream event log', 'Materialized topic', 'Peek read', 'Configuration ceiling'],
        'guide': 'Streaming Tools.md'},
    'admin_streams_subscriptions_page': {
        'what': 'Open stream subscriptions: who holds each, where it was opened from (this server or another '
                'instance of a SAJHA Net), its tool and topic, how far its cursor is behind the head and what it has '
                'been served; force-close one with a reason its owner sees. Below, the remote handles this '
                'server\'s users hold at other instances.',
        'terms': ['Stream subscription', 'Stream cursor', 'Stop reason', 'Remote handle', 'Net binding',
                  'Audit log'],
        'guide': 'Streaming Tools.md'},
    'admin_streams_watches_page': {
        'what': 'Stream watches: the condition each watches, its owner, state, fires and workflow hand-off; pause, '
                'resume or delete one.',
        'terms': ['Stream watch', 'Window digest', 'Stream hint', 'Workflow run'],
        'guide': 'Streaming Tools.md'},
    'admin_streams_settings_page': {
        'what': 'Every streams.* key with its configured value and origin, the runtime override and the value in '
                'effect: switch features off or tighten limits on every worker, and restore them.',
        'terms': ['Configuration ceiling', 'Streaming tool', 'State view', 'Window digest'],
        'guide': 'Streaming Tools.md'},
    'admin_policies_page': {
        'what': 'The policy files: rules evaluated before every tool call on every path, and a test bench that '
                'answers "would this call be allowed?" without running it.',
        'terms': ['Policy engine', 'Policy rule', 'Policy effect', 'Argument constraint', 'Quota',
                  'Output redaction', 'Output screening', 'Policy test bench'],
        'guide': 'Policy and Audit.md'},
    'admin_approvals_page': {
        'what': 'Tool calls a policy holds for a human decision: approve or deny each; an approval lets the '
                'same caller make the same call once.',
        'terms': ['Require approval', 'Approval grant', 'Call fingerprint', 'State store'],
        'guide': 'Policy and Audit.md'},
    'admin_audit_page': {
        'what': 'The tamper-evident audit: verify every hash chain, read recent records across workers, '
                'anchor the chain head, watch the SIEM sinks.',
        'terms': ['Audit log', 'Audit hash chain', 'Audit anchor', 'SIEM export', 'CEF', 'OCSF'],
        'guide': 'Policy and Audit.md'},
    'workflows_page': {
        'what': 'Workflows: DAGs of tool, composite and Ask SAJHA steps with branches, loops, waits and approvals; '
                'their schedules and triggers, and every run with its step timeline. Steps run as the owner.',
        'terms': ['Workflow', 'Workflow step', 'Join rule', 'Workflow trigger', 'Cron schedule', 'Signed webhook',
                  'Run as', 'Workflow run', 'Run resume', 'Re-run from a step', 'Published workflow'],
        'guide': 'Workflows.md'},
    'admin_tool_health_page': {
        'what': 'Tool quality at a glance: scheduled health probes and their history, saved runs of the test '
                'harness (run them here against cassettes or live), and the schema linter.',
        'terms': ['Tool test case', 'Test assertion', 'HTTP cassette', 'Health probe', 'Schema lint', 'JUnit XML',
                  'State store'],
        'guide': 'Tool Quality.md'},
    'admin_tool_versions_page': {
        'what': 'Tools with several versions behind one name: routing (canary, role, user and API-key pins), '
                'per-version calls and errors, automatic rollbacks, sunset dates; edit, promote, clear.',
        'terms': ['Tool version', 'Canary', 'Version pin', 'Automatic rollback', 'Sunset date', 'State store'],
        'guide': 'Tool Quality.md'},
    'admin_evals_page': {
        'what': 'Golden question sets for Ask SAJHA: run one on a model and planner, read each answer, and compare '
                'two runs for tool-selection accuracy, answer checks, steps, tokens, cost and latency.',
        'terms': ['Eval set', 'Tool-selection accuracy', 'Answer check', 'Planner', 'Mock provider'],
        'guide': 'Tool Quality.md'},
    'admin_planner_routing_page': {
        'what': 'Planners ranked per tool and question class from eval runs and recorded outcomes: review a proposal, '
                'approve it as a new version or reject it, roll back to any version, and stop or resume the online bandit.',
        'terms': ['Planner', 'Question class', 'Planner routing rules', 'Routing proposal', 'Planner bandit',
                  'Eval set', 'State store'],
        'guide': 'LLM Tools.md'},
    'admin_async_tasks_page': {
        'what': 'Background tool runs submitted for asynchronous execution, and where their results go.',
        'terms': ['Async execution', 'AsyncTask', 'DeliveryRouter', 'Backpressure'],
        'guide': 'TUTORIAL_07_submit_async_tool_execution.md'},
    # ── MCP Studio ───────────────────────────────────────────────────────────
    'studio_home': {
        'what': 'Build tools in the browser; this page is also the Python code tool creator.',
        'terms': ['MCP Studio', 'Creator', '@sajhamcptool decorator', 'AST', 'Type hints',
                  'Code generation', 'Sandbox', 'Sandbox policy'],
        'guide': 'MCP Studio User Guide.md'},
    'studio_describe': {
        'what': 'Describe a tool in plain words; review the proposed files, run its tests, approve the deploy.',
        'terms': ['Describe a tool', 'Tool proposal', 'toolsmith (model alias)', 'Proposal hash', 'Live test',
                  'Test fixture', 'Sandbox', 'Policy engine'],
        'guide': 'Tool Generation.md'},
    'studio_examples': {
        'what': 'Worked examples to start a Python code tool from.',
        'terms': ['Template (Studio)', '@sajhamcptool decorator', 'Type hints', 'Docstring'],
        'guide': 'MCP Studio Python Code Tool Creator Guide.md'},
    'studio_rest': {
        'what': 'Wrap an HTTP endpoint as a tool.',
        'terms': ['REST', 'HTTP method', 'Endpoint', 'Path parameter', 'Content-Type',
                  'Basic authentication', 'API key (REST creator)', 'JSON Schema'],
        'guide': 'MCP Studio REST Tool Creator Guide.md'},
    'studio_api_import': {
        'what': 'Import an OpenAPI, Swagger or GraphQL API: preview its operations, set credentials, test one, deploy the ones you choose.',
        'terms': ['API Import', 'OpenAPI', 'Swagger 2.0', 'GraphQL introspection', '$ref', 'Import record',
                  'Secret reference', 'Annotations', 'SSRF'],
        'guide': 'API Import.md'},
    'studio_dbquery': {
        'what': 'Turn a parameterised SQL query into a tool.',
        'terms': ['Query template', 'Parameter escaping', 'Connection string', 'DuckDB',
                  'SQLite', 'PostgreSQL', 'MySQL', 'Literature'],
        'guide': 'MCP Studio DBQuery Tool Creator Guide.md'},
    'studio_script': {
        'what': 'Run a shell or Python script as a tool, in a sandbox.',
        'terms': ['Creator', 'Sandbox', 'Sandbox backend', 'Sandbox policy', 'Input Schema',
                  'Code generation'],
        'guide': 'MCP Studio Script Tool Creator Guide.md'},
    'studio_powerbi': {
        'what': 'Export a Power BI report as a tool.',
        'terms': ['Power BI', 'Creator', 'Code generation'],
        'guide': 'MCP Studio PowerBI Tool Creator Guide.md'},
    'studio_powerbidax': {
        'what': 'Run a DAX query against a Power BI dataset as a tool.',
        'terms': ['DAX', 'Power BI', 'Creator'],
        'guide': 'MCP Studio PowerBI DAX Tool Creator Guide.md'},
    'studio_livelink': {
        'what': 'Search and fetch IBM LiveLink documents as a tool.',
        'terms': ['LiveLink', 'Creator', 'Code generation'],
        'guide': 'MCP Studio LiveLink Tool Creator Guide.md'},
    'studio_sharepoint': {
        'what': 'Search and fetch SharePoint content as a tool.',
        'terms': ['SharePoint', 'Creator', 'Code generation'],
        'guide': 'MCP Studio SharePoint Tool Creator Guide.md'},
    'studio_olap': {
        'what': 'Slice an OLAP dataset as a tool.',
        'terms': ['OLAP', 'DuckDB', 'Creator'],
        'guide': 'MCP Studio OLAP Tool Creator Guide.md'},
    'studio_llm': {
        'what': 'Create or change an LLM tool: mode, model, instructions, allowed tools (matched live), limits within '
                'the ceilings, memory and planner; checked by the loader, tried on the mock model, deployed as a config file.',
        'terms': ['LLM tool creator', 'LLM tool', 'Mode (LLM tool)', 'Planner', 'Conversation memory',
                  'Sampling (LLM tools)', 'Mock provider', 'Studio permission', 'Tool creator (ownership)'],
        'guide': 'MCP Studio LLM Tool Creator Guide.md'},
    'studio_stream': {
        'what': 'Make a streaming tool with no code: choose a source kind from the source registry (a polled tool, a '
                'Kafka topic, SAJHA\'s own events or a proxied resource), its key field, modes, retention within the '
                'ceilings, digest fields and conflation; checked by the loader\'s and lint\'s own rules and deployed '
                'through the review and policy gate.',
        'terms': ['Streaming tool', 'Stream source', 'Stream topic', 'State view', 'Window digest', 'Conflation',
                  'Materialized topic', 'Peek read', 'Configuration ceiling', 'Proposal hash', 'Policy engine',
                  'Studio permission'],
        'guide': 'MCP Studio Stream Tool Creator Guide.md'},
    'studio_json': {
        'what': 'Deploy a tool from a pasted or uploaded tool config (administrators), filed in a tool folder you choose.',
        'terms': ['Import JSON', 'Tool configuration', 'Tool folder', 'Creator'],
        'guide': 'MCP Studio User Guide.md'},
    'studio_planners': {
        'what': 'Edit planner files (administrators): load problems, schema and P-rule findings, the graph of stages and '
                'bounded edges, a dry run on the mock model, and saving new versions.',
        'terms': ['Planner editor', 'Planner file', 'Stage (planner)', 'Outcome (planner)', 'Bounded edge',
                  'P-rule', 'Dry run (planner)', 'Last good version (planner)'],
        'guide': 'Planner Reference.md'},
    'composite_builder': {
        'what': 'Chain tools into one composite tool, with the confidence of its result tracked.',
        'terms': ['Composite tool', 'Sibling (composite)', 'Parent-child (composite)',
                  'ParamLens', 'EntropyGuard', 'Confidence score'],
        'guide': 'Composition Framework.md'},
    # ── Not a route: common/error.html asks for this entry by name ──────────
    'error': {
        'what': 'Something went wrong; the message above says what.',
        'terms': ['Error', 'HTTP status code', 'Exception'],
        'guide': 'How SAJHA Fits Together.md'},
}

#: Keys that are not route names (looked up explicitly by a template).
NON_ROUTE_KEYS = {'error'}


def endpoint_of(request) -> Optional[str]:
    """The FastAPI route name that served ``request``, or None (e.g. a 404)."""
    try:
        route = request.scope.get('route')
    except Exception:
        return None
    return getattr(route, 'name', None)


def page_help(endpoint: Optional[str], gettext=None) -> Optional[dict]:
    """The rendered panel for a page: {what, terms: [glossary rows], guide: {file,
    title, url}, related: help_related} or None when the page has no entry. ``gettext``
    translates the "what" line into the console language (sajha/web/i18n.py; the
    glossary terms and the guide stay English)."""
    entry = PAGE_HELP.get(endpoint or '')
    if not entry:
        return None
    from sajha.web.glossary import lookup
    from sajha.web.guides import guide_url
    from sajha.web.help_catalog import related_for
    terms = [t for t in (lookup(n) for n in entry['terms']) if t]
    guide = entry.get('guide')
    return {
        'what': gettext(entry['what']) if gettext else entry['what'],
        'terms': terms,
        'guide': {'file': guide, 'title': guide[:-3], 'url': guide_url(guide)} if guide else None,
        'related': related_for(endpoint),
    }
