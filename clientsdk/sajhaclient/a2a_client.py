# Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""
SAJHA MCP Server — Client SDK A2A (Agent-to-Agent) Protocol Client

Implements Google's A2A protocol for agent-to-agent communication.
See: https://google.github.io/A2A/

    from sajhaclient import SajhaConfig
    from sajhaclient.a2a_client import A2AClient

    config = SajhaConfig(base_url="http://localhost:3002")
    a2a = A2AClient(config)

    # Discover agent capabilities
    card = a2a.get_agent_card()
    print(f"Agent: {card['name']} with {len(card['skills'])} skills")

    # Send a task
    task = a2a.send_task("Analyze the latest AAPL earnings report")
    print(f"Task {task['id']}: {task['status']['state']}")

    # Check status
    status = a2a.get_task(task['id'])

    # Stream a long call: the Task, then status and artifact updates, the last one final
    for event in a2a.stream_message("run my_slow_tool"):
        print(event.get('kind'), event.get('status', {}).get('state'))

    # Push notifications: SAJHA POSTs the Task to your webhook when its state moves
    cfg = a2a.set_push_config(task['id'], "https://hooks.example.com/a2a")
    # in the webhook: verify_push_notification(body, headers, cfg['pushNotificationConfig']['token'])
"""

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
import logging
from typing import Optional, Dict, Any, Iterator, List, Mapping, AsyncIterator

from sajhaclient._version import __version__
from sajhaclient.config import SajhaConfig
from sajhaclient.auth import AuthProvider, NoAuth, ApiKeyAuth, JWTAuth
from sajhaclient.exceptions import SajhaA2AError, SajhaConnectionError

logger = logging.getLogger(__name__)

# terminal task states ('canceled' is the A2A spelling; older servers said 'cancelled')
_DONE = ('completed', 'failed', 'canceled', 'cancelled', 'rejected')


class A2AClient:
    """
    A2A (Agent-to-Agent) protocol client.

    Enables inter-agent communication using Google's A2A spec.
    Supports task submission, status tracking, and cancellation.
    """

    def __init__(self, config: Optional[SajhaConfig] = None, auth: Optional[AuthProvider] = None):
        self.config = config or SajhaConfig()
        self._auth = auth

        if not self._auth:
            if self.config.api_key:
                self._auth = ApiKeyAuth(self.config.api_key)
            elif self.config.username and self.config.password:
                self._auth = JWTAuth(self.config.base_url, self.config.username, self.config.password)
            else:
                self._auth = NoAuth()

        self._request_id = 0
        self._agent_card: Optional[Dict] = None

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _rpc(self, method: str, params: Dict) -> Any:
        """Send an A2A JSON-RPC 2.0 request."""
        self._auth.refresh_if_needed()

        body = json.dumps({
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params,
        }).encode('utf-8')

        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': f'sajhaclient-a2a/{__version__}',
            **self._auth.get_headers(),
        }

        try:
            req = urllib.request.Request(self.config.a2a_url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                response = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            raise SajhaA2AError(f"A2A request failed ({e.code}): {e.read().decode()}")
        except urllib.error.URLError as e:
            raise SajhaConnectionError(f"Cannot connect: {e.reason}")

        if 'error' in response:
            err = response['error']
            raise SajhaA2AError(f"A2A error {err.get('code')}: {err.get('message')}")

        return response.get('result')

    # ── Agent Discovery ──────────────────────────────────────────

    def get_agent_card(self) -> Dict:
        """
        Fetch the agent card (/.well-known/agent.json).

        Returns agent name, description, capabilities, skills, and auth schemes.
        Use this to discover what the agent can do before sending tasks.
        """
        headers = {
            'Accept': 'application/json',
            **self._auth.get_headers(),
        }
        try:
            req = urllib.request.Request(self.config.agent_card_url, headers=headers)
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                self._agent_card = json.loads(resp.read().decode('utf-8'))
                return self._agent_card
        except Exception as e:
            raise SajhaA2AError(f"Failed to fetch agent card: {e}")

    def list_skills(self) -> List[Dict]:
        """Get the agent's skill list (fetches agent card if needed)."""
        if not self._agent_card:
            self.get_agent_card()
        return self._agent_card.get('skills', [])

    # ── Task Lifecycle ───────────────────────────────────────────

    def send_task(self, text: str, session_id: Optional[str] = None,
                  metadata: Optional[Dict] = None) -> Dict:
        """
        Send a task to the agent.

        Args:
            text: Task description / instruction in natural language
            session_id: Optional session ID for multi-turn conversations
            metadata: Optional metadata dict

        Returns:
            Task result with id, status, and artifacts

        Example:
            task = a2a.send_task("Get the current stock price of AAPL")
            print(task['status']['state'])  # 'completed'
            print(task['artifacts'])         # result data
        """
        params = {
            'message': {
                'parts': [{'type': 'text', 'text': text}],
            }
        }
        if session_id:
            params['sessionId'] = session_id
        if metadata:
            params['metadata'] = metadata

        return self._rpc('tasks/send', params)

    def get_task(self, task_id: str) -> Dict:
        """
        Get the current status and result of a task.

        Args:
            task_id: The task ID returned by send_task()

        Returns:
            Task object with id, status, artifacts
        """
        return self._rpc('tasks/get', {'id': task_id})

    def cancel_task(self, task_id: str) -> Dict:
        """
        Cancel a running task.

        Args:
            task_id: The task ID to cancel

        Returns:
            Updated task object with cancelled state
        """
        return self._rpc('tasks/cancel', {'id': task_id})

    # ── Convenience ──────────────────────────────────────────────

    def send_and_wait(self, text: str, timeout: int = 60,
                      poll_interval: float = 1.0) -> Dict:
        """
        Send a task and wait for completion.

        Args:
            text: Task instruction
            timeout: Maximum wait time in seconds
            poll_interval: Polling interval in seconds

        Returns:
            Completed task result

        Raises:
            SajhaA2AError: If task fails or times out
        """
        task = self.send_task(text)
        task_id = task['id']
        state = task.get('status', {}).get('state', '')

        if state in _DONE:
            return task

        start = time.time()
        while time.time() - start < timeout:
            time.sleep(poll_interval)
            task = self.get_task(task_id)
            state = task.get('status', {}).get('state', '')
            if state in _DONE:
                if state == 'failed':
                    msg = task.get('status', {}).get('message', {})
                    raise SajhaA2AError(f"Task failed: {msg}")
                return task

        raise SajhaA2AError(f"Task {task_id} timed out after {timeout}s (state: {state})")

    # ── A2A 0.3 messages, streaming and push notifications ───────

    @staticmethod
    def _message(text: Optional[str] = None, data: Optional[Dict] = None,
                 context_id: Optional[str] = None) -> Dict:
        import uuid
        parts: List[Dict] = []
        if text:
            parts.append({'kind': 'text', 'text': text})
        if data is not None:
            parts.append({'kind': 'data', 'data': data})
        msg = {'kind': 'message', 'role': 'user', 'messageId': uuid.uuid4().hex, 'parts': parts}
        if context_id:
            msg['contextId'] = context_id
        return msg

    def _message_params(self, text, data, skill, arguments, context_id, push_config) -> Dict:
        if skill:
            data = {'skill': skill, 'arguments': arguments or {}}
        params: Dict[str, Any] = {'message': self._message(text, data, context_id)}
        if push_config:
            params['configuration'] = {'pushNotificationConfig': push_config}
        return params

    def send_message(self, text: Optional[str] = None, *, data: Optional[Dict] = None,
                     skill: Optional[str] = None, arguments: Optional[Dict] = None,
                     context_id: Optional[str] = None, push_config: Optional[Dict] = None) -> Dict:
        """``message/send``: run a message and get the Task back.

        ``skill`` and ``arguments`` name a tool and its arguments exactly (a data part
        ``{"skill", "arguments"}``); otherwise the first tool named in ``text`` runs, with ``data`` as its
        arguments. ``push_config`` ({url, token?, authentication?}) registers a webhook for the task.
        """
        return self._rpc('message/send', self._message_params(text, data, skill, arguments, context_id,
                                                              push_config))

    def _stream(self, method: str, params: Dict, timeout: Optional[float] = None) -> Iterator[Dict]:
        """POST a JSON-RPC request answered with SSE; yield each event's ``result``."""
        self._auth.refresh_if_needed()
        body = json.dumps({'jsonrpc': '2.0', 'id': self._next_id(), 'method': method,
                           'params': params}).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'Accept': 'text/event-stream',
                   'User-Agent': f'sajhaclient-a2a/{__version__}', **self._auth.get_headers()}
        req = urllib.request.Request(self.config.a2a_url, data=body, headers=headers)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout or self.config.timeout)
        except urllib.error.HTTPError as e:
            raise SajhaA2AError(f"A2A request failed ({e.code}): {e.read().decode()}")
        except urllib.error.URLError as e:
            raise SajhaConnectionError(f"Cannot connect: {e.reason}")
        with resp:
            headers_in = getattr(resp, 'headers', None)
            ctype = (headers_in.get('Content-Type') or '') if headers_in is not None else ''
            if ctype.startswith('application/json'):       # refused before the stream started
                out = json.loads(resp.read().decode('utf-8'))
                err = out.get('error') or {}
                raise SajhaA2AError(f"A2A error {err.get('code')}: {err.get('message')}")
            for msg in parse_sse(resp):
                if 'error' in msg:
                    err = msg['error']
                    raise SajhaA2AError(f"A2A error {err.get('code')}: {err.get('message')}")
                yield msg.get('result')

    def stream_message(self, text: Optional[str] = None, *, data: Optional[Dict] = None,
                       skill: Optional[str] = None, arguments: Optional[Dict] = None,
                       context_id: Optional[str] = None, push_config: Optional[Dict] = None,
                       timeout: Optional[float] = None) -> Iterator[Dict]:
        """``message/stream``: yield the Task, then its ``status-update`` and ``artifact-update`` events;
        the iterator ends after the event with ``final: true`` (or when the server ends the stream)."""
        return self._stream('message/stream', self._message_params(text, data, skill, arguments, context_id,
                                                                   push_config), timeout)

    def resubscribe(self, task_id: str, timeout: Optional[float] = None) -> Iterator[Dict]:
        """``tasks/resubscribe``: yield the Task as it is now, then its events from then on."""
        return self._stream('tasks/resubscribe', {'id': task_id}, timeout)

    async def astream_message(self, text: Optional[str] = None, **kw) -> AsyncIterator[Dict]:
        """:meth:`stream_message` as an async iterator (the blocking reads run in a thread)."""
        async for item in _aiter(self.stream_message(text, **kw)):
            yield item

    async def aresubscribe(self, task_id: str, timeout: Optional[float] = None) -> AsyncIterator[Dict]:
        """:meth:`resubscribe` as an async iterator."""
        async for item in _aiter(self.resubscribe(task_id, timeout)):
            yield item

    def set_push_config(self, task_id: str, url: str, token: Optional[str] = None,
                        authentication: Optional[Dict] = None, config_id: Optional[str] = None) -> Dict:
        """``tasks/pushNotificationConfig/set``. Returns the TaskPushNotificationConfig; its token (made by
        the server when you give none) is what :func:`verify_push_notification` needs."""
        cfg: Dict[str, Any] = {'url': url}
        if token:
            cfg['token'] = token
        if authentication:
            cfg['authentication'] = authentication
        if config_id:
            cfg['id'] = config_id
        return self._rpc('tasks/pushNotificationConfig/set', {'taskId': task_id, 'pushNotificationConfig': cfg})

    def get_push_config(self, task_id: str, config_id: Optional[str] = None) -> Dict:
        """``tasks/pushNotificationConfig/get`` (the first of yours when ``config_id`` is not given)."""
        params: Dict[str, Any] = {'id': task_id}
        if config_id:
            params['pushNotificationConfigId'] = config_id
        return self._rpc('tasks/pushNotificationConfig/get', params)

    def list_push_configs(self, task_id: str) -> List[Dict]:
        """``tasks/pushNotificationConfig/list``: your configs for the task."""
        return self._rpc('tasks/pushNotificationConfig/list', {'id': task_id}) or []

    def delete_push_config(self, task_id: str, config_id: str) -> None:
        """``tasks/pushNotificationConfig/delete``."""
        self._rpc('tasks/pushNotificationConfig/delete', {'id': task_id, 'pushNotificationConfigId': config_id})


def parse_sse(lines) -> Iterator[Dict]:
    """JSON messages from an SSE byte stream (``data:`` lines; comments and other fields skipped)."""
    data: List[str] = []
    for raw in lines:
        line = raw.decode('utf-8') if isinstance(raw, bytes) else raw
        line = line.rstrip('\r\n')
        if not line:
            if data:
                yield json.loads('\n'.join(data))
                data = []
            continue
        if line.startswith(':'):
            continue
        if line.startswith('data:'):
            data.append(line[5:].lstrip(' '))
    if data:
        yield json.loads('\n'.join(data))


async def _aiter(it: Iterator[Dict]) -> AsyncIterator[Dict]:
    import asyncio
    done = object()
    while True:
        item = await asyncio.to_thread(next, it, done)
        if item is done:
            return
        yield item


def verify_push_notification(body: bytes, headers: Mapping[str, str], token: str,
                             tolerance_seconds: float = 300, now: Optional[float] = None) -> bool:
    """True when a push notification from SAJHA is genuine: its ``X-A2A-Notification-Token`` is
    ``token`` and its ``X-Sajha-Signature`` is ``sha256=HMAC-SHA256(token, X-Sajha-Timestamp + "." + body)``
    with the timestamp within ``tolerance_seconds``. ``body`` is the raw request body."""
    h = {str(k).lower(): str(v) for k, v in dict(headers).items()}
    if not token or not hmac.compare_digest(h.get('x-a2a-notification-token', ''), token):
        return False
    ts, sig = h.get('x-sajha-timestamp', ''), h.get('x-sajha-signature', '')
    try:
        if abs((time.time() if now is None else now) - float(ts)) > tolerance_seconds:
            return False
    except ValueError:
        return False
    if isinstance(body, str):
        body = body.encode('utf-8')
    mac = hmac.new(token.encode(), f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f'sha256={mac}', sig.strip())
