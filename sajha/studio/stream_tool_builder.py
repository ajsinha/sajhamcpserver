"""
SAJHA MCP Studio — the Stream creator: a streaming tool config from a form, with no code.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A streaming tool is an ordinary tool config with a ``stream`` block (docs/architecture/Streaming
Tools.md §1A, §3). This module turns the creator's form into that config, checks it, and deploys it.

* **Source kinds come from the registry** (``sajha.streams.sources.kinds``): each kind's form is what
  its class declares (``StreamSource.FORM``, ``EVENT_FIELDS``, ``SUMMARY``). A kind that declares no
  form (a plugin's) is still offered; the page then asks for its ``stream.source`` settings as a JSON
  object. Nothing here lists the kinds.
* **One validator.** :func:`check` runs the code the loader and lint run, not a copy:
  ``sajha.streams.tool.validate_block`` (the loader refuses a config it faults; lint reports it as
  ``stream-config``), ``sajha.quality.lint.lint_tool`` (the schema linter), ``sajha.streams.gate.refusal``
  (would the registry hold it back now; lint's ``stream-held``) and ``sajha.streams.topics.check`` (the
  retention ceilings the Topics page enforces). Its messages are attributed to form fields by the
  config path they name; the creator adds only checks of what the pickers chose (the tool exists and the
  caller may call it, the connection and topic are allowed, the resource is approved).
* **The deploy gate is Describe a tool's** (docs/architecture/Tool Generation.md §6): explicit
  ``approve``, the hash of the reviewed config (``hash`` from :func:`build`; a change since is refused),
  no errors, the name still free, and the policy engine's ``studio.deploy`` with
  ``{"tool": <name>, "kind": "stream"}`` (deny refuses; require_approval asks an administrator).
  The config is then written into the chosen tool folder and hot-loaded; a tool that does not load is
  removed again.

Guide: docs/studio/MCP Studio Stream Tool Creator Guide.md.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from sajha.studio.llm_tool_builder import BuildError

logger = logging.getLogger(__name__)

IMPLEMENTATION = 'sajha.streams.tool.StreamingTool'
NAME_RE = re.compile(r'^[a-z][a-z0-9_]{2,63}$')
MODES = ('state', 'digest', 'events')
CREATOR = 'stream'
TAIL = ('Returns stream_id, cursor, mode, expires_at and a first result. '
        'Read more with sajha_stream_read {stream_id, cursor, wait_ms}; close with sajha_stream_close.')


def _registry():
    try:
        from sajha.app import tools_registry
        return tools_registry
    except Exception:
        return None


def _settings():
    from sajha.streams import settings
    return settings


# ── what the form offers ─────────────────────────────────────────────

def source_kinds() -> List[Dict[str, Any]]:
    """Every registered source kind with its form (None when the kind declares none) and switch."""
    from sajha.streams.sources import kinds, source_class
    st = _settings()
    out = []
    for kind in kinds():
        try:
            cls = source_class({'type': kind})
        except Exception as e:                       # a kind whose module fails: shown, not offered
            out.append({'kind': kind, 'summary': '', 'enabled': False, 'why_off': str(e), 'form': None,
                        'event_fields': []})
            continue
        on = st.source_kind_enabled(kind)
        out.append({'kind': kind, 'summary': getattr(cls, 'SUMMARY', '') or (cls.__doc__ or '').strip()[:200],
                    'enabled': on, 'why_off': '' if on else f'streams.sources.{kind}.enabled is off',
                    'form': cls.form() if hasattr(cls, 'form') else None,
                    'event_fields': list(getattr(cls, 'EVENT_FIELDS', []) or [])})
    return out


def _is_stream_config(cfg: Any) -> bool:
    return isinstance(cfg, dict) and isinstance(cfg.get('stream'), dict)


def _remote(tool: Any) -> bool:
    from sajha.streams.sources.poll import _remote as remote
    return remote(tool)


def pollable_tools(auth: Any = None, registry=None) -> List[Dict[str, Any]]:
    """The tools a poll source may wrap for this caller: this server's own, not streaming, callable."""
    reg = registry if registry is not None else _registry()
    out = []
    for name, tool in sorted((getattr(reg, 'tools', {}) or {}).items()):
        cfg = getattr(tool, 'config', None) or {}
        if _is_stream_config(cfg) or _remote(tool) or not getattr(tool, 'enabled', True):
            continue
        if auth is not None and not getattr(auth, 'is_admin', False) and not auth.has_tool_access(name):
            continue
        out.append({'name': name, 'description': str(getattr(tool, 'description', '') or '').split('\n')[0][:160]})
    return out


def schema_paths(schema: Any) -> Dict[str, Any]:
    """Where lists are in a tool's output (``$.a.b``) and the fields of their items, from its outputSchema."""
    lists: List[str] = []
    fields: Dict[str, List[str]] = {}

    def walk(s: Any, path: str, depth: int) -> None:
        if not isinstance(s, dict) or depth > 4:
            return
        if s.get('type') == 'array' or isinstance(s.get('items'), dict):
            lists.append(path)
            item = s.get('items') if isinstance(s.get('items'), dict) else {}
            fields[path] = ['$.' + k for k in (item.get('properties') or {})]
            return
        for k, sub in (s.get('properties') or {}).items() if isinstance(s.get('properties'), dict) else ():
            if re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', str(k)):
                walk(sub, f'{path}.{k}', depth + 1)

    walk(schema, '$', 0)
    return {'lists': lists, 'fields': fields}


def tool_detail(name: str, auth: Any = None, registry=None) -> Dict[str, Any]:
    """What the form needs of a tool to poll: its input properties and where its output has lists."""
    reg = registry if registry is not None else _registry()
    tool = reg.get_tool(name) if reg is not None else None
    if tool is None or name not in {t['name'] for t in pollable_tools(auth, reg)}:
        raise BuildError(f'{name} is not a tool you may poll', 404)
    schema = tool.get_input_schema() or {}
    out_schema = tool.get_output_schema() or {}
    ann = (getattr(tool, 'config', None) or {}).get('annotations') or {}
    return {'name': name, 'input_schema': schema, 'required': list(schema.get('required') or []),
            'paths': schema_paths(out_schema), 'has_output_schema': bool(out_schema),
            'open_world': ann.get('openWorldHint', True) is not False}


def broker_connections(auth: Any = None) -> List[Dict[str, Any]]:
    """Enabled broker connections of Data Connectors (every kind of the stream family: kafka, activemq, a
    plugin's), each with its kind and the literal topics its allowlist names."""
    out = []
    try:
        from sajha.connectors import store
        for cid in store.ids():
            conn, _ = store.get(cid)
            if conn is None or conn.family != 'stream' or not conn.enabled:
                continue
            if auth is not None and not getattr(auth, 'is_admin', False) and not auth.has_tool_access(f'{cid}__stream'):
                continue
            literal = [t for t in conn.allow_tables if not any(ch in t for ch in '*?[') and conn.topic_allowed(t)]
            out.append({'id': cid, 'kind': conn.kind, 'label': conn.label, 'allow': list(conn.allow_tables),
                        'topics': literal})
    except Exception as e:
        logger.debug(f'stream creator: connections unavailable: {e}')
    return out


kafka_connections = broker_connections      # the name before other broker kinds


def broker_topics(cid: str, auth: Any = None) -> Dict[str, Any]:
    """The topics a broker connection's allowlist lets through, from the broker when it answers."""
    conn = next((c for c in broker_connections(auth) if c['id'] == cid), None)
    if conn is None:
        raise BuildError(f'{cid} is not a broker connection you may use', 404)
    try:
        from sajha.connectors import broker, store
        listed = broker.list_topics(store.get(cid)[0])
        return {'connection': cid, 'topics': [t['topic'] for t in listed.get('topics') or []], 'from': 'broker'}
    except Exception as e:
        return {'connection': cid, 'topics': conn['topics'], 'from': 'allowlist',
                'note': f'the broker did not answer ({e.__class__.__name__}); these are the names the allowlist '
                        'spells out'}


def _is_broker_kind(kind: Any) -> bool:
    try:
        from sajha.streams.brokers import driver_class
        return bool(kind) and driver_class(str(kind)) is not None
    except Exception:
        return kind == 'kafka'


def _broker_topic_allowed(conn: Any, topic: Any) -> bool:
    """The allowlist check the source makes: on the driver's allowlist name (``queue/x`` for ActiveMQ)."""
    try:
        from sajha.streams.brokers import driver
        drv = driver(conn.kind)
        return conn.topic_allowed(drv.allowlist_name(drv.destination(str(topic))))
    except Exception:
        return conn.topic_allowed(str(topic))


def sql_connections(auth: Any = None) -> List[Dict[str, Any]]:
    """Enabled SQL connections of Data Connectors a change feed may read (the caller may describe their tables)."""
    out = []
    try:
        from sajha.connectors import store
        for cid in store.ids():
            conn, _ = store.get(cid)
            if conn is None or conn.family != 'sql' or not conn.enabled or not conn.tool_enabled('stream'):
                continue
            if auth is not None and not getattr(auth, 'is_admin', False) \
                    and not auth.has_tool_access(f'{cid}__describe_table'):
                continue
            out.append({'id': cid, 'label': conn.label, 'kind': conn.kind})
    except Exception as e:
        logger.debug(f'stream creator: SQL connections unavailable: {e}')
    return out


def sql_tables(cid: str, auth: Any = None) -> Dict[str, Any]:
    """The tables a SQL connection's allowlist lets through (for a change feed's table picker)."""
    if not any(c['id'] == cid for c in sql_connections(auth)):
        raise BuildError(f'{cid} is not a SQL connection you may use', 404)
    from sajha.connectors import engine, store
    try:
        tables, _ = engine.allowed_tables(store.get(cid)[0])
    except Exception as e:
        return {'connection': cid, 'tables': [], 'note': f'the database did not answer ({e.__class__.__name__})'}
    return {'connection': cid, 'tables': [f'{t["schema"]}.{t["name"]}' if t.get('schema') else t['name']
                                          for t in tables]}


def proxied_resources() -> List[Dict[str, Any]]:
    try:
        from sajha.federation.manager import get_federation
        m = get_federation()
        if m is None:
            return []
        return [{'uri': d.get('uri'), 'name': d.get('name') or d.get('title') or d.get('uri')}
                for d in m.resource_definitions() if d.get('uri')]
    except Exception:
        return []


def options(auth: Any = None, registry=None) -> Dict[str, Any]:
    from sajha.streams import gate
    from sajha.streams.digest import AGGREGATES
    st = _settings()
    return {
        'kinds': source_kinds(),
        'tools': pollable_tools(auth, registry),
        'connections': broker_connections(auth),
        'sql_connections': sql_connections(auth),
        'resources': proxied_resources(),
        'modes': list(MODES), 'modes_on': {m: bool(st.get(f'modes.{m}')) for m in MODES},
        'aggregates': list(AGGREGATES) + ['top:5'],
        'limits': {'max_events': st.get('retention.max_events'),
                   'max_events_limit': st.get('retention.max_events_limit'),
                   'max_age_seconds': st.get('retention.max_age_seconds'),
                   'max_age_limit_seconds': st.get('retention.max_age_limit_seconds'),
                   'settings': {'sources.poll.min_interval_seconds': st.get('sources.poll.min_interval_seconds')}},
        'topics': {'default_enabled': bool(st.get('topics.default_enabled')),
                   'allow_materialize': bool(st.get('topics.allow_materialize'))},
        'gate': gate.status(),
        'is_admin': bool(getattr(auth, 'is_admin', False)),
    }


# ── form -> config ───────────────────────────────────────────────────

def _int(v: Any) -> Any:
    """A whole number from a form value; the raw value when it is not one (the validators say so)."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v
    try:
        f = float(str(v).strip())
        return int(f) if f == int(f) else v
    except (TypeError, ValueError):
        return v


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or v == [] or v == {}


def _source_settings(form: Dict[str, Any]) -> Dict[str, Any]:
    src = form.get('source') if isinstance(form.get('source'), dict) else {}
    kind = str(src.get('type') or '').strip()
    raw = src.get('settings') if isinstance(src.get('settings'), dict) else {}
    out: Dict[str, Any] = {'type': kind}
    fields = None
    try:
        from sajha.streams.sources import source_class
        fields = source_class({'type': kind}).form() if kind else None
    except Exception:
        fields = None
    if fields is None:                               # a kind with no form: its settings as given
        out.update({k: v for k, v in raw.items() if k != 'type'})
        return out
    for f in fields:
        v = raw.get(f['name'])
        if _blank(v):
            continue
        if f.get('type') in ('integer',):
            v = _int(v)
        elif f.get('type') == 'number':
            try:
                v = float(v)
            except (TypeError, ValueError):
                pass
        elif f.get('type') in ('text', 'path', 'tool', 'connection', 'broker_topic', 'resource', 'choice', 'table'):
            v = str(v).strip()
        out[f['name']] = v
    return out


def build_config(form: Dict[str, Any], registry=None) -> Dict[str, Any]:
    """The streaming tool config the form describes (unchecked; :func:`check` says what is wrong)."""
    if not isinstance(form, dict):
        raise BuildError('send {"form": {...}}')
    reg = registry if registry is not None else _registry()
    st = _settings()
    name = str(form.get('name') or '').strip().lower()
    source = _source_settings(form)
    kind = source.get('type')
    description = str(form.get('description') or '').strip()
    if description and 'sajha_stream_read' not in description:
        description = description.rstrip() + '\n' + TAIL

    properties: Dict[str, Any] = {}
    keys: List[str] = []
    open_world = kind != 'internal'
    if kind == 'poll' and source.get('tool') and reg is not None:
        wrapped = reg.get_tool(source['tool'])
        if wrapped is not None:
            props = (wrapped.get_input_schema() or {}).get('properties') or {}
            for k in form.get('key_arguments') or []:
                if k in props:
                    properties[k] = copy.deepcopy(props[k])
                    keys.append(k)
                else:
                    keys.append(k)                   # check() reports the unknown argument
            ann = (getattr(wrapped, 'config', None) or {}).get('annotations') or {}
            open_world = ann.get('openWorldHint', True) is not False

    modes = [m for m in (form.get('modes') or []) if isinstance(m, str)]
    default_mode = str(form.get('default_mode') or '').strip()
    block: Dict[str, Any] = {'source': source}
    if keys:
        block['key'] = keys
    key_field = str(form.get('key_field') or '').strip()
    if key_field:
        block['key_field'] = key_field
    block['modes'] = modes
    if default_mode:
        block['default_mode'] = default_mode
    ret = form.get('retention') if isinstance(form.get('retention'), dict) else {}
    block['retention'] = {'max_events': _int(ret.get('max_events') if not _blank(ret.get('max_events'))
                                             else st.get('retention.max_events')),
                          'max_age_seconds': _int(ret.get('max_age_seconds') if not _blank(ret.get('max_age_seconds'))
                                                  else st.get('retention.max_age_seconds'))}
    block['read'] = {'max_events': st.get('limits.max_events_per_read'), 'max_bytes': st.get('limits.max_result_bytes'),
                     'max_event_bytes': st.get('limits.max_event_bytes'), 'max_wait_ms': st.get('long_poll.max_wait_ms')}
    digest: Dict[str, List[str]] = {}
    for row in form.get('digest') or []:
        if isinstance(row, dict) and not _blank(row.get('path')):
            digest[str(row['path']).strip()] = [str(a) for a in (row.get('aggregates') or [])]
    if digest:
        block['digest'] = {'fields': digest}
    conf = form.get('conflate') if isinstance(form.get('conflate'), dict) else {}
    if not _blank(conf.get('interval_ms')) and conf.get('interval_ms') not in (0, '0'):
        block['conflate'] = {'key': str(conf.get('key') or key_field or '').strip(),
                             'interval_ms': _int(conf.get('interval_ms'))}

    schema: Dict[str, Any] = {'type': 'object', 'properties': properties}
    example: Dict[str, Any] = {}
    if default_mode:
        example['mode'] = default_mode
    for k in keys:
        p = properties.get(k) or {}
        if 'default' in p:
            example[k] = p['default']
        elif isinstance(p.get('examples'), list) and p['examples']:
            example[k] = p['examples'][0]
        elif isinstance(p.get('enum'), list) and p['enum']:
            example[k] = p['enum'][0]
    schema['examples'] = [example]
    return {
        'name': name,
        'implementation': IMPLEMENTATION,
        'description': description,
        'version': '1.0.0',
        'enabled': True,
        'inputSchema': schema,
        'annotations': {'readOnlyHint': True, 'idempotentHint': False, 'openWorldHint': bool(open_world)},
        'stream': block,
        'metadata': {'studio_creator': CREATOR},
    }


def config_hash(config: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode('utf-8')).hexdigest()


# ── check ────────────────────────────────────────────────────────────

def field_of(message: str) -> str:
    """The form field a validator's message is about, from the config path it names ('' when none)."""
    m = str(message or '')
    if 'needs stream.key_field' in m:
        return 'key_field'
    hit = re.search(r'stream\.([a-z_]+)(?:\.([a-z_]+))?', m)
    if hit:
        top, sub = hit.group(1), hit.group(2)
        if top == 'source':
            if sub and sub != 'implementation':
                return f'source.{sub}'
            return 'source.type'
        if top == 'retention':
            return f'retention.{sub}' if sub in ('max_events', 'max_age_seconds') else 'retention.max_events'
        if top in ('digest', 'conflate', 'modes', 'default_mode', 'key_field', 'key'):
            return 'key_arguments' if top == 'key' else top
        return ''
    hit = re.match(r'retention\.(max_events|max_age_seconds)\b', m)
    if hit:
        return f'retention.{hit.group(1)}'
    return ''


def _taken(name: str, registry=None) -> bool:
    from sajha.studio.llm_tool_builder import _taken as taken
    return taken(name, registry)


def _input_checks(config: Dict[str, Any], form: Dict[str, Any], auth: Any, reg: Any,
                  add, warn) -> None:
    """What the pickers chose: the tool, connection, topic or resource exists and the caller may use it."""
    src = (config.get('stream') or {}).get('source') or {}
    kind = src.get('type')
    is_admin = bool(getattr(auth, 'is_admin', False)) if auth is not None else True
    if kind == 'poll' and src.get('tool'):
        name = src['tool']
        tool = reg.get_tool(name) if reg is not None else None
        if tool is None:
            add('source.tool', f'no tool named {name} is loaded')
        elif _is_stream_config(getattr(tool, 'config', None)):
            add('source.tool', f'{name} is a streaming tool; poll a request/response tool')
        elif _remote(tool):
            add('source.tool', f'{name} is a tool of another server (a proxy); a poll source reads only this '
                               "server's own tools")
        elif auth is not None and not is_admin and not auth.has_tool_access(name):
            add('source.tool', f'you may not call {name}')
        else:
            props = (tool.get_input_schema() or {}).get('properties') or {}
            for k in (config.get('stream') or {}).get('key') or []:
                if k not in props:
                    add('key_arguments', f'{name} has no argument {k}')
            for k in (src.get('arguments') or {}) if isinstance(src.get('arguments'), dict) else ():
                if k not in props:
                    add('source.arguments', f'{name} has no argument {k}')
        try:
            least = int(_settings().get('sources.poll.min_interval_seconds'))
            if isinstance(src.get('interval_seconds'), int) and 0 < src['interval_seconds'] < least:
                warn('source.interval_seconds', f'the interval is raised to {least} seconds '
                                                '(streams.sources.poll.min_interval_seconds)')
        except Exception:
            pass
    elif _is_broker_kind(kind) and src.get('connection'):
        from sajha.connectors import store
        conn, err = store.get(str(src['connection']))
        if conn is None:
            add('source.connection', err or f'no connection {src["connection"]}')
        elif conn.kind != kind:
            add('source.connection', f'{conn.id} is not a {kind} connection')
        elif not conn.enabled:
            add('source.connection', f'{conn.id} is disabled')
        elif auth is not None and not is_admin and not auth.has_tool_access(f'{conn.id}__stream'):
            add('source.connection', f'you may not read {conn.id} ({conn.id}__stream)')
        elif not src.get('topic'):
            add('source.topic', 'choose a broker topic')
        elif not _broker_topic_allowed(conn, src['topic']):
            add('source.topic', f'topic {src["topic"]} is not in the allowlist of connection {conn.id}')
    elif kind == 'change_feed' and src.get('connection'):
        from sajha.connectors import engine, store
        conn, err = store.get(str(src['connection']))
        if conn is None:
            add('source.connection', err or f'no connection {src["connection"]}')
        elif conn.family != 'sql':
            add('source.connection', f'{conn.id} is not a SQL connection')
        elif not conn.enabled:
            add('source.connection', f'{conn.id} is disabled')
        elif auth is not None and not is_admin and not auth.has_tool_access(f'{conn.id}__describe_table'):
            add('source.connection', f'you may not read {conn.id} ({conn.id}__describe_table)')
        elif src.get('table'):
            try:
                allowed, _ = engine.allowed_tables(conn)
                schema, name = engine.resolve_table(conn, src['table'], allowed)
                cols = {c['name'].lower() for c in engine.table_detail(conn, schema, name).get('columns') or []}
                for f in ('watermark', 'key'):
                    if src.get(f) and str(src[f]).lower() not in cols:
                        add(f'source.{f}', f'{schema}.{name} has no column {src[f]}')
                    elif src.get(f) and conn.mask_rules_for(str(src[f]), [(schema, name)]) is not None:
                        add(f'source.{f}', f'column {src[f]} is masked on {conn.id}; it cannot order or identify rows')
            except Exception as e:
                add('source.table', str(e))
    elif kind == 'federated' and src.get('uri'):
        try:
            from sajha.federation.manager import get_federation
            m = get_federation()
        except Exception:
            m = None
        if m is None:
            warn('source.uri', 'federation is off on this server (federation.enabled); the source will report it')
        elif src['uri'] not in {r['uri'] for r in proxied_resources()}:
            add('source.uri', f'{src["uri"]} is not an approved resource of a proxied server')
    if form.get('materialized') or form.get('enable_topic'):
        if not is_admin:
            add('topic', 'only an administrator enables or materializes a topic (Streams > Topics)')
        else:
            from sajha.streams import topics
            try:
                topics.check({k: True for k in ('enabled', 'materialized')
                              if form.get('enable_topic' if k == 'enabled' else 'materialized')})
            except ValueError as e:
                add('topic', str(e))


def check(config: Dict[str, Any], form: Optional[Dict[str, Any]] = None, auth: Any = None,
          registry=None) -> Dict[str, Any]:
    """Validate a streaming tool config with the loader's and lint's own code:
    ``{errors: [{field, message}], warnings: [...], lint: [...], held, valid, hash}``."""
    from sajha.quality.lint import lint_tool
    from sajha.streams import gate, topics
    from sajha.streams.tool import validate_block
    from sajha.tools.naming import reserved_name_problem
    reg = registry if registry is not None else _registry()
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []

    def add(field: str, message: str) -> None:
        if not any(e['message'] == message for e in errors):
            errors.append({'field': field, 'message': message})

    def warn(field: str, message: str) -> None:
        warnings.append({'field': field, 'message': message})

    name = str(config.get('name') or '')
    if not NAME_RE.match(name):
        add('name', 'name must be 3-64 characters: a lowercase letter, then lowercase letters, digits or underscores')
    elif reserved_name_problem(name):
        add('name', reserved_name_problem(name))
    elif _taken(name, reg):
        add('name', f'a tool named {name} exists already')
    # the loader's check (lint: stream-config)
    for p in validate_block(name, config):
        add(field_of(p), p)
    # the retention ceilings the Topics page enforces
    try:
        topics.check({'retention': (config.get('stream') or {}).get('retention') or {}})
    except (ValueError, TypeError) as e:
        add(field_of(str(e)) or 'retention.max_events', str(e))
    # the schema linter
    lint = [f.to_dict() for f in lint_tool(name, config)]
    for f in lint:
        field = {'name': 'name', 'description': 'description'}.get(f['rule'], '')
        if f['level'] == 'error':
            add(field, f['message'])
        elif f['level'] == 'warning':
            warn(field, f['message'])
    # would the registry hold it back now (lint: stream-held)
    held = gate.refusal(config)
    if held:
        add('source.type' if 'sources.' in held else '', f'the registry would hold this tool back: {held}')
    _input_checks(config, form or {}, auth, reg, add, warn)
    for m in ((config.get('stream') or {}).get('modes') or []):
        if m in MODES and not _settings().get(f'modes.{m}'):
            warn('modes', f'{m} mode is switched off on this server (streams.modes.{m})')
    return {'errors': errors, 'warnings': warnings, 'lint': lint, 'held': held, 'valid': not errors,
            'hash': config_hash(config)}


def policy_preview(name: str, auth: Any = None) -> Dict[str, Any]:
    from sajha.studio.describe import policy_preview as preview
    return preview({'name': name, 'kind': CREATOR}, auth)


def build(form: Dict[str, Any], auth: Any = None, registry=None) -> Dict[str, Any]:
    """The config for the form, checked, with the hash a deploy must name and the policy preview."""
    config = build_config(form, registry)
    result = check(config, form, auth, registry)
    return {'config': config, 'check': result, 'hash': result['hash'],
            'policy': policy_preview(config['name'] or 'unnamed', auth)}


# ── deploy ───────────────────────────────────────────────────────────

def _policy_gate(name: str, auth: Any) -> Optional[Dict[str, Any]]:
    """Describe a tool's deploy gate for ``{"tool": name, "kind": "stream"}``; returns the grant used."""
    from sajha.studio.describe import DescribeError, _policy_gate as gate
    try:
        return gate({'name': name, 'kind': CREATOR}, auth)
    except DescribeError as e:
        raise BuildError(str(e), getattr(e, 'status', 403), **(getattr(e, 'extra', {}) or {}))


def deploy(form: Dict[str, Any], reviewed_hash: str, approve: bool, auth: Any = None,
           registry=None) -> Dict[str, Any]:
    """Deploy exactly the reviewed config. Every precondition is checked here, server side."""
    from sajha.core.storage import write_tool_config
    from sajha.routes.studio_routes import _hot_load, _unload
    from sajha.studio.ownership import stamp
    from sajha.tools.tool_files import clean_folder, delete_config, folder_problem
    if not approve:
        raise BuildError('a deploy needs explicit approval (approve: true) after you have reviewed the config')
    reg = registry if registry is not None else _registry()
    config = build_config(form, reg)
    result = check(config, form, auth, reg)
    if result['errors']:
        raise BuildError('the stream has errors; fix them first', 400, check=result)
    if str(reviewed_hash or '') != result['hash']:
        raise BuildError('the config changed since you reviewed it; review the current version and deploy again',
                         409, hash=result['hash'])
    folder = clean_folder(form.get('folder'))
    why = folder_problem(folder)
    if why:
        raise BuildError(why, 400)
    name = config['name']
    grant = _policy_gate(name, auth)
    user = str(getattr(auth, 'user_id', '') or '')
    stamp(config, user, CREATOR)
    path = write_tool_config(f'{name}.json', json.dumps(config, indent=2) + '\n', folder=folder)
    loaded, err = _hot_load(name)
    if not loaded:
        _unload(name)
        delete_config(name)
        raise BuildError(f'the tool was written but failed to load, so it was removed: {err}', 500)
    topic = None
    changes = {k: True for k, f in (('enabled', 'enable_topic'), ('materialized', 'materialized')) if form.get(f)}
    if changes:
        from sajha.streams import topics
        if changes.get('materialized'):
            changes['enabled'] = True
        topic = topics.save(name, changes, user)
    _audit(auth, {'name': name, 'kind': (config['stream'].get('source') or {}).get('type'), 'hash': result['hash'],
                  'file': path, 'approval': (grant or {}).get('id'), 'topic': changes or None})
    return {'name': name, 'file': path, 'check': result, 'approval': (grant or {}).get('id'), 'topic': topic,
            'message': f'Deployed {name}; it is callable now'
                       + ('' if topic or _settings().get('topics.default_enabled')
                          else ' once an administrator enables its topic (Streams > Topics)') + '.'}


def _audit(auth: Any, details: Dict[str, Any]) -> None:
    try:
        from sajha.core.audit import AuditLogger
        AuditLogger().config_changed('studio.stream.deploy', by_user=getattr(auth, 'user_id', None),
                                     details=json.dumps(details, default=str)[:2000])
    except Exception as e:
        logger.debug(f'stream creator audit: {e}')
