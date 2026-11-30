# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
The recipe for proxying streaming platforms' own MCP servers (docs/architecture/Streaming Tools.md
section 8): the mcpServers template parses with the loader, and the example policy, switched on,
refuses non-SELECT SQL to Lenses, holds vendor writes for approval, redacts and meters reads. The
vendors' servers are not started here (they need their platforms); proxied tools are stood in by
tools with the same namespaced names and annotations.
"""

import json
import textwrap
from pathlib import Path

import pytest

from sajha.policy.engine import PolicyEngine, set_engine
from sajha.policy.errors import ApprovalRequired, PolicyDenied
from sajha.policy.loader import PolicySet
from sajha.policy.model import parse_text
from sajha.tools.base_mcp_tool import BaseMCPTool

ROOT = Path(__file__).resolve().parents[1]


class Proxied(BaseMCPTool):
    namespaced_name = True
    upstream_id = 'vendor'

    def __init__(self, name, read_only=True, output=None):
        super().__init__({'name': name, 'annotations': {'readOnlyHint': read_only}})
        self.output = output or {'ok': True}

    def get_input_schema(self):
        return {'type': 'object', 'properties': {}}

    def get_output_schema(self):
        return {}

    def execute(self, arguments):
        return self.output


@pytest.fixture
def policy():
    text = (ROOT / 'config/policies/example-streaming-vendors.yaml').read_text(encoding='utf-8')
    assert 'enabled: false' in text                              # shipped switched off
    ps = PolicySet()
    ps.set_policies([parse_text(text.replace('enabled: false', 'enabled: true', 1), 'vendors', 'v.yaml')])
    set_engine(PolicyEngine(ps))
    yield
    set_engine(None)


def test_template_names_read_tools_only_and_is_disabled():
    doc = json.loads((ROOT / 'config/mcp_servers/16_streaming_vendors.json.example').read_text(encoding='utf-8'))
    servers = doc['mcpServers']
    assert set(servers) == {'confluent', 'streamnative', 'lenses'}
    assert all(s['enabled'] is False for s in servers.values())
    for s in servers.values():
        assert not [t for t in s.get('tools', []) if any(w in t for w in ('produce', 'create', 'delete', 'alter',
                                                                           'update'))]
    assert '--read-only' in servers['streamnative']['args']


def test_lenses_sql_must_be_a_select(policy):
    sql = Proxied('lenses__execute_sql')
    assert sql.execute_with_tracking({'environment': 'dev', 'sql': 'SELECT * FROM orders LIMIT 10'})['ok']
    for bad in ('DELETE FROM orders', 'INSERT INTO orders VALUES (1)', 'select 1; drop table x'):
        with pytest.raises(PolicyDenied):
            sql.execute_with_tracking({'environment': 'dev', 'sql': bad})


def test_vendor_writes_wait_for_approval(policy):
    with pytest.raises(ApprovalRequired):
        Proxied('confluent__produce-message', read_only=False).execute_with_tracking({})


def test_reads_are_redacted(policy):
    consume = Proxied('confluent__consume-messages', output={'messages': [{'value': 'mail a.person@example.com'}]})
    out = consume.execute_with_tracking({})
    assert 'a.person@example.com' not in json.dumps(out)
