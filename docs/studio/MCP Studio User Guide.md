# MCP Studio User Guide

MCP Studio is SAJHA's visual tool designer. Each creator turns a source you already have (a Python function, a REST endpoint, a SQL query, a script, a PowerBI report or dataset, an IBM LiveLink or SharePoint repository, an OLAP dataset) into an MCP tool: a JSON tool config plus, for most creators, a generated Python implementation that the tools registry loads like any built-in tool. The Stream creator writes a streaming tool (a realtime feed) over a polled tool, a Kafka topic, SAJHA's own events or a proxied resource. The LLM tool creator writes a tool whose work a language model does, and the planner editor (administrators) edits the planner files those tools run.

This guide covers what every creator has in common. The per-creator guides listed in [Creator guides](#creator-guides) cover only their own forms and options.

---

## Where Studio lives

All Studio pages are server-rendered under `/studio` (see `sajha/routes/studio_routes.py`).

| Page | Path | What it is |
|------|------|------------|
| Studio home | `/studio` | Cards for every creator, plus the Python Code Tool Creator itself (lower on the same page) |
| Describe a tool | `/studio/describe` | A tool proposed from a sentence, tested and deployed through a gate ([Describe a tool](#describe-a-tool)) |
| REST service tool | `/studio/rest` | REST Tool Creator |
| Import an API | `/studio/api-import` | API Import: an OpenAPI 3.x / Swagger 2.0 spec or a GraphQL schema to one tool per selected operation (section below) |
| DB query tool | `/studio/dbquery` | Database Query Tool Creator |
| Script tool | `/studio/script` | Script Tool Creator |
| PowerBI report | `/studio/powerbi` | PowerBI Report Tool Creator |
| PowerBI DAX query | `/studio/powerbidax` | PowerBI DAX Query Tool Creator |
| IBM LiveLink | `/studio/livelink` | LiveLink Document Tool Creator |
| SharePoint | `/studio/sharepoint` | SharePoint Tool Creator |
| OLAP dataset | `/studio/olap` | OLAP Dataset Creator |
| LLM tool | `/studio/llm` | LLM Tool Creator: a tool whose work a language model does ([its guide](MCP%20Studio%20LLM%20Tool%20Creator%20Guide.md)); `?edit=<tool>` opens an existing one |
| Streaming tool | `/studio/stream` | Stream creator: a realtime feed as a streaming tool, with no code ([its guide](MCP%20Studio%20Stream%20Tool%20Creator%20Guide.md)); only while streams are on |
| Import JSON | `/studio/json` | A tool config pasted or uploaded as JSON; administrators only ([Import JSON](#import-json)) |
| Planner editor | `/studio/planners` | Planner files: findings, graph, dry run, new versions; administrators only ([Planner Reference](../architecture/Planner%20Reference.md#141-the-planner-editor)) |
| Examples | `/studio/examples` | `@sajhamcptool` decorator reference and starter code for the Python creator |

How to get there in the UI:

- **Top navigation → MCP Studio** (shown to everyone who may use Studio; see [Permissions](#permissions)). It lists Studio home and the creators the caller's permissions open: Describe a tool, the Python, REST, Import an API, DB query and script creators, the PowerBI, PowerBI DAX, LiveLink, SharePoint and OLAP creators, the Stream creator (while streams are on), the LLM tool creator and (administrators) the planner editor, and the Composite builder.
- **Studio sub-navigation**: a row of chips at the top of each Studio page (Home, Describe, Python, REST, Import an API, DB Query, Script, PowerBI, DAX, LiveLink, SharePoint, OLAP, Stream, LLM tool, Import JSON, Planners, Composite), again only those the caller may use.
- **Studio home cards**: one card per creator. Import JSON has no card and is not in the top navigation menu; use its sub-navigation chip or the direct URL.
- The **Dashboard** quick actions also link to `/studio`.

The Composite builder (`/composite/builder`) appears in the Studio menus but is a separate feature; see [Composition Framework](../architecture/Composition%20Framework.md).

---

## Common workflow

Every creator follows the same shape:

1. **Name the tool.** Tool names are lowercase letters, digits and underscores, never two underscores in a row: `__` is reserved for namespaced tools (federated and external servers' `<prefix>__<tool>`, [Federation](../architecture/Federation.md#names)), and every creator refuses it. The name becomes the tool's MCP name and the base of every generated file name, so it must not clash with an existing tool.
2. **Describe it.** Fill in the creator's form (or, for Python, write a decorated function). The description is what AI clients see when they list tools, so make it specific.
3. **Preview.** Most creators have a Preview (Python: **Analyze Code**) step that shows the generated JSON config and, where there is one, the generated Python before anything is written.
4. **Deploy.** Deploy writes the files listed in [Where generated tools are stored](#where-generated-tools-are-stored).
5. **Registration.** The tools registry picks the new config up without a restart (see [Hot reload and registration](#hot-reload-and-registration)). The tool then appears under **Tools** and in MCP `tools/list`.
6. **Test.** Run the tool from its page under **Tools** (`/tools/<tool_name>/execute`) before pointing an AI client at it.

Deploy refuses a name that is already in use. To change a deployed tool, delete it (the Python creator's **Delete if Exists** button, or `POST /admin/studio/delete`) and deploy again under the same name, or edit the generated files directly. The LLM tool creator edits in place: it opens an existing LLM tool and saves over its config.

### Action endpoints: deploy, load and delete

The page buttons post JSON to endpoints under `/admin/studio/` (the `/admin` prefix is historical; they need Studio access, not the admin role):

| Creator | Endpoints |
|---------|-----------|
| Python code | `analyze`, `deploy`, `validate-name` |
| REST, DB query, Script, PowerBI, PowerBI DAX, LiveLink, SharePoint | `<creator>/preview`, `<creator>/deploy` (`rest`, `dbquery`, `script`, `powerbi`, `powerbidax`, `livelink`, `sharepoint`) |
| OLAP dataset | `olap/deploy`, `olap/delete` (body `{"name": ...}`) |
| LLM tool | `llm/build`, `llm/check`, `llm/match`, `llm/test`, `llm/deploy` (reads under `/api/studio/llm/`) |
| Streaming tool | `stream/build`, `stream/deploy` (reads under `/api/studio/stream/`) |
| Describe a tool | `describe/propose`, `describe/revise`, `describe/test`, `describe/deploy` |
| Import an API | `api-import/parse`, `api-import/test`, `api-import/deploy`, `api-import/delete` |
| Import JSON | `json/preview`, `json/deploy` |
| Planner editor | `planners/check`, `planners/save` (reads under `/api/studio/planners`) |
| Any tool Studio generated | `delete` (body `{"tool_name": ...}`) |

All of them need a signed-in session or bearer token for a user with the permission for that creator ([Permissions](#permissions)); API keys do not carry it. Every request body and answer is in the [API Reference](../protocol/API%20Reference.md). Each answers `{"success": true, ...}` or `{"success": false, "error": "..."}`.

- **Deploy** validates the name (3 to 64 characters: a lowercase letter, then lowercase letters, digits or underscores; not already a tool), writes the generated module and, last, the JSON config, then loads the tool into the running registry. The tool is in MCP `tools/list` and callable as soon as the response arrives. If the generated tool fails to load, its files are removed and the load error is returned.
- **Deploy records who made the tool**: `metadata.created_by` (the user id) and `metadata.studio_creator` in the tool config.
- **Delete** unregisters the tool and removes the files Studio generated for it: the JSON config, the generated module and, for script tools, the script. It refuses (HTTP 403) any tool Studio did not generate, so shipped tools cannot be deleted from here, and a non-admin's request for a tool someone else made.
- **OLAP deploy** adds the dataset to `config/olap/datasets.json`, adds any new dimension and measure definitions from the page to `dimensions.json` and `measures.json`, and re-creates the OLAP tools so they see the dataset. **OLAP delete** removes only datasets Studio created, together with the definitions it added for them.

The generator classes in `sajha.studio` (`ToolCodeGenerator`, `RESTToolGenerator`, `DBQueryToolGenerator`, `ScriptToolGenerator`, `PowerBIToolGenerator`, `PowerBIDAXToolGenerator`, `LiveLinkToolGenerator`, and `SharePointToolGenerator` in `sajha.studio.sharepoint_tool_generator`) can also be called from Python; the module docstring in `sajha/studio/__init__.py` has a usage example for each. Files written that way are picked up by the registry's config watcher rather than loaded at once.

---

## Where generated tools are stored

| Creator | Tool config | Generated implementation | Other files |
|---------|-------------|--------------------------|-------------|
| Python code | `config/tools/[<folder>/]<name>.json` | `sajha/tools/impl/studio_<name>.py` | none |
| REST service | `config/tools/[<folder>/]<name>.json` | `sajha/tools/impl/rest_<name>.py` | none |
| DB query | `config/tools/[<folder>/]<name>.json` | `sajha/tools/impl/dbquery_<name>.py` | none |
| Script | `config/tools/[<folder>/]<name>.json` | `sajha/tools/impl/<name>_script_tool.py` | the script itself, `config/scripts/<name>.<ext>` |
| PowerBI report | `config/tools/[<folder>/]<name>.json` | `sajha/tools/impl/powerbi_<name>.py` | none |
| PowerBI DAX | `config/tools/[<folder>/]<name>.json` | `sajha/tools/impl/powerbidax_<name>.py` | none |
| IBM LiveLink | `config/tools/[<folder>/]<name>.json` | `sajha/tools/impl/livelink_<name>.py` | none |
| SharePoint | `config/tools/[<folder>/]<name>.json` | none (points at the built-in `sajha.tools.impl.sharepoint_tool` classes) | none |
| Import an API | `config/tools/<prefix>/<name>.json`, one per operation | none (every tool uses `sajha.api_import.executor.ImportedAPITool`) | the import record, `config/api_imports/<api_id>.json` |
| Import JSON | `config/tools/[<folder>/]<name>.json`, the config as given less its `folder` key | none (the config names its own `implementation`) | none |
| OLAP dataset | none | none | dataset definitions under `config/olap/` |
| LLM tool | `config/tools/[<folder>/]<name>.json` | none (every LLM tool uses `sajha.ai.llm_tools.LLMTool`) | none |
| Streaming tool | `config/tools/[<folder>/]<name>.json` | none (every streaming tool uses `sajha.streams.tool.StreamingTool`) | the topic record in `<streams.records_dir>/topics.json` when an administrator enables or materializes the topic on deploy |
| Planner editor | none | none | `config/planners/<name>.yaml`, the replaced version kept as `<name>@<version>.yaml` |

`[<folder>/]` is the **Folder** field at the top of each creator page: the tool folder the new tool's config is filed in (empty: the root of `config/tools`; the LLM tool creator's default is `llm`, API Import's the import's prefix, Describe a tool's the proposed category when that is a valid folder name). The folder files a tool; it does not change its name, and an edit keeps a tool where it is. A name may exist in one place only, so a creator refuses a name that exists in the root or any folder. When the chosen folder has a domain description (its `domain.txt`), the field shows it, because SAJHA adds that text after the tool's own description when it serves the tool. The rules are in [Architecture](../architecture/Architecture.md#tool-config-files-and-folders).

Tool configs are written through the storage layer (`write_tool_config` in `sajha/core/storage.py`, which asks the tool file index in `sajha/tools/tool_files.py` for the path). They land at the storage key `config/tools/[<folder>/]<name>.json` in whichever backend is configured: local disk, S3, Azure Blob or GCS. Generated `.py` files, and script files, are always written to the local filesystem of the instance that ran the generator, because Python has to import them from the package. In a multi-instance or cloud-storage deployment, every instance therefore needs those generated modules. See the [Storage Guide](../getting-started/Storage%20Guide.md).

---

## Hot reload and registration

- With the local storage backend, the tools registry (`sajha/tools/tools_registry.py`) polls `config/tools` and its tool folders every few seconds. It loads new configs, reloads changed ones and unregisters deleted ones (a removed folder unregisters its tools). It also tracks changes to the modules in `sajha/tools/impl/`.
- With a cloud storage backend the local poller is disabled. Reloads come from the object-store sync manager instead (the backend's `sync_interval` under `storage` in `config/application.yml`).
- The separate hot-reload manager (`hot_reload` in `config/application.yml`) runs the same scan of the tools directory on every check, and watches implementation modules. A tool that failed to load is retried on its own (`tools.retry_failed_seconds`).
- OLAP dataset definitions in `config/olap/` are not watched. A Studio OLAP deploy or delete re-creates the OLAP tools itself; after editing the files by hand, use **Reload All** on the Tools admin page, or restart the server.
- When the registry changes, connected MCP clients that support it get a `tools/list_changed` notification.
- Python code tools and script tools are loaded as sandboxed stand-ins: their code runs in the [sandbox](../architecture/Sandbox.md) at call time and is never imported into the server, so an edit to the generated module or script takes effect on the next call. The other creators generate in-process tools from SAJHA's own templates.

---

## Sandboxed creators

The Python code and script creators write a `sandbox` block into the tool config (`{"network": "none"}`, plus the script's timeout for script tools); keys it leaves out take the administrator's `sandbox.defaults`, and every value is capped by `sandbox.max`. The **Runs in the sandbox** panel on those creator pages shows the policy a new tool gets and what the active backend enforces on this host. With `sandbox.enforce_for_generated_tools: false` the panel says the sandbox is off and these tools load in-process, so only an administrator can deploy them. What each backend guarantees, and every key of a tool's `sandbox` block, is in [Sandbox](../architecture/Sandbox.md); [Tutorial 14](../tutorials/TUTORIAL_14_sandboxed_studio_tools.md) walks through it.

## Import an API

**Import an API** (`/studio/api-import`) builds many tools at once from an API description
instead of one endpoint at a time:

1. **Source.** An OpenAPI 3.x or Swagger 2.0 spec by URL (fetched through the SSRF guard),
   upload or paste; or, with **GraphQL**, an endpoint (read by introspection) or an
   introspection result. Pick a **prefix**: it starts every tool name and identifies the import.
2. **API and base URL.** Choose one of the spec's servers and its variables, or type a base
   URL; set a per-call timeout and an optional calls-per-minute limit.
3. **Authentication.** One row per security scheme the spec declares (API key, bearer,
   basic, OAuth 2.0 client credentials, or the caller's
   [connected account](../architecture/Connected%20Accounts.md)); secrets are secret references such as `env:PETSTORE_KEY`. **Add a
   credential** applies one to every operation.
4. **Operations.** Filter by tag, method or path; each row shows the proposed tool name
   (editable), its hints (read-only, destructive, idempotent, paged, file upload), the
   **Pages** setting (following pages for a GET operation; off by default) and any flag
   (an unsupported body type, a name already used by another tool). Select and **Deploy
   selected**: the configs are written and the tools are live at once.
5. **Test-call** any operation once without deploying it.

Importing again under the same prefix compares the spec with the import record: each
operation is **new**, **changed** or **unchanged**, and those gone from the spec are listed
for removal; a deploy updates changed tools in place. **Imported APIs** lists every import
with **Re-import** and **Delete** (which removes all its tools). Studio's ordinary delete
also removes a single imported tool. The mapping rules, the guard and the limits are in
[API Import](../architecture/API%20Import.md); [Tutorial 19](../tutorials/TUTORIAL_19_import_an_openapi_spec.md)
walks through the petstore spec.

## Describe a tool

**Describe a tool** (`/studio/describe`) starts from a sentence instead of a form: "get the
10-year US treasury yield and its change over 30 days", "query table orders by region",
"wrap this REST endpoint https://…". The model behind the `toolsmith` alias (the offline
`mock-toolsmith` out of the box) proposes the kind (Python code, REST, DB query, composite
of existing tools, or an OpenAPI import), the name, the schemas, the implementation and
test cases, or an LLM tool (summarise, classify, extract, an assistant over named tools, or
questions answered from document search).

1. **Describe it**, and optionally pick the kind.
2. **Read the proposal**: errors block it, warnings (a host your description does not
   mention, a risky import, a removed credential header) are for you to judge, and the
   policy line says whether the policy engine would allow the deploy.
3. **Read the files** a deploy would write, the same files the creators write.
4. **Change it** if needed (the code, or the whole proposal as JSON); every change is
   checked again and needs its tests run again.
5. **Run the tests**: Python cases in the sandbox, REST cases against canned replies, DB
   queries read-only, LLM tools on the mock model; live cases only when you tick "include
   live tests".
6. **Approve and deploy**: tick that you reviewed this version; failed or skipped tests
   need a second tick. An OpenAPI proposal goes on to Import an API instead.

How the proposal is checked, the deploy gate and the limits are in
[Tool Generation](../architecture/Tool%20Generation.md);
[Tutorial 24](../tutorials/TUTORIAL_24_describe_a_tool.md) walks through it.

## Import JSON

**Import JSON** (`/studio/json`, administrators only) deploys a tool from a tool config you paste or
upload: the same JSON a file in `config/tools` holds. Its **Folder** field is filled from the config's
optional top-level `"folder"` key, else from `metadata.category` made into a folder name (`"Market
Data"` becomes `market_data`) when that is a valid one, else left empty (the root); you may change it.
The `folder` key is a filing instruction, not part of the tool, so it is not saved in the config.
**Check** (`POST /admin/studio/json/preview`) shows where the config would be saved and what is wrong
with it: a name that exists anywhere, a `__` in the name, no `implementation`, a folder name that is not
valid. **Deploy** (`POST /admin/studio/json/deploy`) writes it, records you as its creator and loads it;
a config that does not load is removed again. Studio's `delete` removes an imported tool's config.

## Other ways in

- **Command line:** `sajha studio deploy <file.py>` analyses and deploys a decorated function, `sajha studio import-openapi <url|file>` imports an API description, `sajha studio describe "<text>"` proposes and tests a tool from a description (`--deploy` to approve it), and `sajha studio delete <name>` removes a tool ([Command Line](../clients/Command%20Line.md)).
- **Python Playground:** **Open in playground** on the Python creator sends the function to the [Python Playground](../getting-started/Python%20Playground.md) with a cell that calls it, so you can try it before deploying.

---

## Permissions

Studio access is per creator (`sajha/auth/__init__.py`: `require_creator`, `can_use_creator`). A role permission with resource type `studio` names the creator it opens in its resource name; this guide writes it `studio:<creator>`:

| Permission | Opens |
|---|---|
| `studio:*` (resource name `*`) | every creator below. The seeded `developer` role has it, and it is what the single `studio` permission always meant, so existing roles keep their access. |
| `studio:python`, `studio:rest`, `studio:api_import`, `studio:dbquery`, `studio:script`, `studio:powerbi`, `studio:powerbidax`, `studio:livelink`, `studio:sharepoint`, `studio:olap`, `studio:composite`, `studio:describe`, `studio:llm`, `studio:stream` | that creator's page, its `/admin/studio/<creator>/…` actions and its `/api/studio/<creator>/…` reads. The seeded `llm_author` role has `studio:llm` only. The Stream creator exists only while `streams.enabled` is true and `streams.studio.enabled` allows it (else its routes answer 404 for everyone). |
| none (administrators only) | the planner editor (`/studio/planners`): a planner decides how much every tool that uses it may spend ([LLM Tools](../architecture/LLM%20Tools.md) §9.10); Import JSON (`/studio/json`, `require_creator('json')`): a config names the Python class that runs it. |

Permissions are data (rows in `permissions`, actions `*` or `use`): give a role more by adding rows, no migration. Studio home, the Examples page and `delete` need any Studio permission. Describe a tool needs `studio:describe` to propose and test, and its deploy also needs the permission of the kind deployed (`studio:python`, `studio:rest`, `studio:dbquery`, `studio:composite`, `studio:llm`; an OpenAPI proposal goes to Import an API, `studio:api_import`). Anyone without the permission, `user` and `viewer` included, gets *Access Forbidden* (403); API keys never have Studio access. The **MCP Studio** menu, the Studio sub-navigation and the Dashboard links show only what the caller may use.

**Ownership.** Every Studio deploy records its creator (`metadata.created_by` in the tool config; `created_by` on a composite; `created_by` in an API import record; on an OLAP dataset `created_by_user`). A non-admin may change or delete only what records them; an administrator may change or delete anything Studio made. A tool that records no creator (shipped tools, tools made before creators were recorded) is the administrators'. The rules for everyone:

- **Developers can deploy and delete Studio tools**, including Describe a tool proposals and streaming tools (the Stream creator uses the same gate without the tests): the deploy gate is the same for everyone (reviewed hash, explicit approval, passing tests or `accept_failures`, and the policy engine's `studio.deploy` decision, so a policy can deny developers or `require_approval` for them). A developer sees and deploys only their own Describe drafts; an administrator sees all of them.
- **Admin only:** the planner editor; Import JSON; deploying a Python code or script tool while `sandbox.enforce_for_generated_tools` is `false` (that code would run inside the server, so a developer gets 403); changing the sandbox policy and its `sandbox.max` limits (configuration); and deleting tools Studio did not create (refused for everyone; use Admin > Tools). Federation, data connectors, policies, approvals, audit, users and API keys stay admin only.
- Deploying writes to `config/tools/` (and its tool folders), `sajha/tools/impl/` and, for scripts, `config/scripts/`. The server process needs write access to those paths, and to the configured storage backend.

The threat model behind these rules is in the [Security Model](../security/Security%20Model.md).

Generated tools are ordinary tools once registered. Who can see and run them is governed by the normal tool permissions and API-key scopes.

---

## Creator guides

| Creator | Page | Guide |
|---------|------|-------|
| Python code (`@sajhamcptool`) | `/studio` | [Python Code Tool Creator Guide](MCP%20Studio%20Python%20Code%20Tool%20Creator%20Guide.md) |
| REST service | `/studio/rest` | [REST Tool Creator Guide](MCP%20Studio%20REST%20Tool%20Creator%20Guide.md) |
| Import an API | `/studio/api-import` | [API Import](../architecture/API%20Import.md) |
| Describe a tool | `/studio/describe` | [Tool Generation](../architecture/Tool%20Generation.md) |
| Database query | `/studio/dbquery` | [DBQuery Tool Creator Guide](MCP%20Studio%20DBQuery%20Tool%20Creator%20Guide.md) |
| Script | `/studio/script` | [Script Tool Creator Guide](MCP%20Studio%20Script%20Tool%20Creator%20Guide.md) |
| PowerBI report | `/studio/powerbi` | [PowerBI Tool Creator Guide](MCP%20Studio%20PowerBI%20Tool%20Creator%20Guide.md) |
| PowerBI DAX query | `/studio/powerbidax` | [PowerBI DAX Tool Creator Guide](MCP%20Studio%20PowerBI%20DAX%20Tool%20Creator%20Guide.md) |
| IBM LiveLink | `/studio/livelink` | [LiveLink Tool Creator Guide](MCP%20Studio%20LiveLink%20Tool%20Creator%20Guide.md) |
| SharePoint | `/studio/sharepoint` | [SharePoint Tool Creator Guide](MCP%20Studio%20SharePoint%20Tool%20Creator%20Guide.md) |
| OLAP dataset | `/studio/olap` | [OLAP Tool Creator Guide](MCP%20Studio%20OLAP%20Tool%20Creator%20Guide.md) |
| LLM tool | `/studio/llm` | [LLM Tool Creator Guide](MCP%20Studio%20LLM%20Tool%20Creator%20Guide.md) |
| Streaming tool | `/studio/stream` | [Stream Tool Creator Guide](MCP%20Studio%20Stream%20Tool%20Creator%20Guide.md) |
| Planner editor (administrators) | `/studio/planners` | [Planner Reference](../architecture/Planner%20Reference.md#141-the-planner-editor) |

---

## Related documentation

- [Architecture](../architecture/Architecture.md): tools registry, storage and hot reload in context
- [Composition Framework](../architecture/Composition%20Framework.md): composite tools built with the Composite builder
- [Storage Guide](../getting-started/Storage%20Guide.md): where configs live for each storage backend
- [API Reference](../protocol/API%20Reference.md)
- [Glossary](../../GLOSSARY.md)

---

Copyright © 2025–2030, Ashutosh Sinha. All rights reserved.
