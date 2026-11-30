"""
SAJHA MCP Server — streaming tools (docs/architecture/Streaming Tools.md).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Realtime feeds offered as ordinary, governed MCP tools: a stream is server-side state (a
bounded event log per topic in the state store) read with signed cursors through bounded
tool calls. Everything is switched by ``streams.*`` configuration and is off by default.

This package's ``__init__`` imports nothing: the tool registry reads only
:mod:`sajha.streams.settings` and :mod:`sajha.streams.gate` while streams are off, and the
service, sources and tools are imported only when a streaming tool is admitted.
"""
