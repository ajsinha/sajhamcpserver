#!/usr/bin/env python3
"""
SAJHA MCP Server v3 — Main Entry Point
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

Run this file directly in PyCharm (Right-click → Run/Debug)
or from the command line:

    python run_sajha_web.py
    python run_sajha_web.py --host 0.0.0.0 --port 3002
    python run_sajha_web.py --reload
    python run_sajha_web.py --stdio [--user admin | --api-key sja_...]   # MCP over stdin/stdout
"""

import os
import sys
import signal
import logging
import argparse
from pathlib import Path

# Numerical libraries (numpy, scipy: OpenBLAS / OpenMP) start a thread per core each; a server needs few.
# Set before anything imports numpy; an operator's own value wins.
for _var in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ.setdefault(_var, '2')

# ── Ensure project root on path (PyCharm + CLI compatible) ───────
project_root = Path(__file__).parent.absolute()
sys.path.insert(0, str(project_root))
os.chdir(project_root)


def log_file_path(log_dir: str = './logs', log_file: str = '') -> str:
    """The log file of ``logging.dir`` and ``logging.file`` ('' when ``logging.file`` is empty: stdout only).
    An absolute ``logging.file`` is used as it is."""
    name = str(log_file or '').strip()
    if not name:
        return ''
    return name if os.path.isabs(name) else os.path.join(str(log_dir or '.').strip() or '.', name)


def setup_logging(level: str = 'INFO', log_dir: str = './logs', log_file: str = ''):
    handlers = [logging.StreamHandler(sys.stdout)]
    path = log_file_path(log_dir, log_file)
    if path:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        handlers.append(logging.FileHandler(path, encoding='utf-8'))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format='%(asctime)s | %(levelname)-8s | %(name)-30s | %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        handlers=handlers,
    )
    logging.getLogger('uvicorn.access').setLevel(logging.WARNING)


def print_banner(settings):
    """The banner. The version is app.version from the configuration (the only authority); the
    MCP protocol versions are the ones the protocol code negotiates (sajha/core/mcp_modern.py and
    sajha/core/mcp_2025_11_25.py), so the banner can never claim a version SAJHA does not speak."""
    from sajha.core.mcp_modern import MODERN_PROTOCOL_VERSIONS
    from sajha.core.mcp_2025_11_25 import SUPPORTED_PROTOCOL_VERSIONS
    title = f'{settings.app_description}  v{settings.app_version}'
    protocols = 'MCP ' + ' + '.join([MODERN_PROTOCOL_VERSIONS[0] + ' (stateless)',
                                     SUPPORTED_PROTOCOL_VERSIONS[0] + ' (sessions)'])
    print(r"""
================================================================================
   ███████╗ █████╗      ██╗██╗  ██╗ █████╗     ███╗   ███╗ ██████╗██████╗
   ██╔════╝██╔══██╗     ██║██║  ██║██╔══██╗    ████╗ ████║██╔════╝██╔══██╗
   ███████╗███████║     ██║███████║███████║    ██╔████╔██║██║     ██████╔╝
   ╚════██║██╔══██║██   ██║██╔══██║██╔══██║    ██║╚██╔╝██║██║     ██╔═══╝
   ███████║██║  ██║╚█████╔╝██║  ██║██║  ██║    ██║ ╚═╝ ██║╚██████╗██║
   ╚══════╝╚═╝  ╚═╝ ╚════╝ ╚═╝  ╚═╝╚═╝  ╚═╝    ╚═╝     ╚═╝ ╚═════╝╚═╝

""" + title.center(80).rstrip() + "\n"
          + protocols.center(80).rstrip() + "\n"
          + "Streamable HTTP · SSE · WebSocket · REST · stdio · A2A".center(80).rstrip() + "\n"
          + "SAJHA Net · Proxied MCP servers · Policy and audit · Workflows".center(80).rstrip() + "\n"
          + "Ask SAJHA · Planners · LLM tools · RAG · OpenAI-compatible API".center(80).rstrip() + "\n"
          + "=" * 80 + "\n")


def signal_handler(signum, frame):
    logging.getLogger(__name__).info(f'Shutdown signal ({signal.Signals(signum).name})')
    sys.exit(0)


def main():
    # MCP over stdin/stdout for desktop clients: nothing may reach stdout but protocol
    # messages, so this path skips the banner, uvicorn and stdout logging entirely.
    if '--stdio' in sys.argv[1:]:
        from sajha.cli.stdio import main as stdio_main
        sys.exit(stdio_main([a for a in sys.argv[1:] if a != '--stdio']))

    parser = argparse.ArgumentParser(description='SAJHA MCP Server (version: app.version in the configuration)')
    parser.add_argument('--config', default=None, help='Path to YAML config file (default: config/application.yml)')
    parser.add_argument('--host', default=None, help='Host to bind to')
    parser.add_argument('--port', type=int, default=None, help='Port to listen on')
    parser.add_argument('--reload', action='store_true', help='Enable auto-reload (dev mode)')
    parser.add_argument('--workers', type=int, default=1, help='Number of workers')
    parser.add_argument('--log-level', default=None, help='Log level')
    parser.add_argument('--stdio', action='store_true',
                        help='Serve MCP over stdin/stdout instead of HTTP (see sajha/cli/stdio.py)')
    args = parser.parse_args()

    # Set config file path BEFORE importing settings
    if args.config:
        os.environ['SAJHA_CONFIG_FILE'] = args.config

    # Ensure directories exist
    for d in ['logs', 'config', 'config/tools', 'config/prompts', 'data', 'temp']:
        os.makedirs(d, exist_ok=True)

    # --host / --port are what the server listens on: make server.host / server.port say so before the
    # settings load, so links built without a request (connect-your-account URLs, SAJHA Net) use them
    # (workers inherit the environment)
    if args.host:
        os.environ['SAJHA_SERVER_HOST'] = args.host
    if args.port:
        os.environ['SAJHA_SERVER_PORT'] = str(args.port)

    # Load settings
    from sajha.core.config import get_settings
    settings = get_settings()

    host = args.host or settings.server_host
    port = args.port or settings.server_port
    log_level = args.log_level or settings.logging_level

    setup_logging(log_level, settings.log_dir, settings.log_file)      # logging.dir, logging.file
    logger = logging.getLogger(__name__)

    print_banner(settings)
    logger.info(f'  Python:  {sys.version.split()[0]}')
    logger.info(f'  CWD:     {os.getcwd()}')
    logger.info(f'  Config:  {settings.config_source}')
    where = settings.db_path if settings.db_type == 'sqlite' else \
        ('db.url' if settings.db_url else f'{settings.db_host}:{settings.db_port}/{settings.db_name}')
    logger.info(f'  DB:      {settings.db_type} → {where}')
    logger.info(f'  Server:  http://{host}:{port}')
    logger.info('')

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # ── Start via SajhaMCPServerWebApp ───────────────────────────
    # In --reload mode, uvicorn needs a factory string.
    # Without --reload, we can pass the app object directly.

    import uvicorn
    # server.trusted_proxies and server.tls.* (sajha/core/transport.py)
    from sajha.core.transport import uvicorn_kwargs, harden_ssl_context, tls_min_version
    import ssl
    extra = uvicorn_kwargs()
    if extra.get('ssl_certfile') and (args.workers > 1 or args.reload) and tls_min_version() != ssl.TLSVersion.TLSv1_2:
        logger.warning('server.tls.min_version above TLSv1.2 is applied in single-process mode only; '
                       'with --workers or --reload the floor is TLS 1.2')

    if args.workers and args.workers > 1:
        # Each worker is its own process: uvicorn needs an import string, and the
        # workers learn the count (state store check: memory backend + N workers warns).
        os.environ['WEB_CONCURRENCY'] = str(args.workers)
        uvicorn.run(
            'sajha.app:create_app',
            host=host, port=port,
            workers=args.workers,
            log_level=log_level.lower(),
            factory=True,
            **extra,
        )
    elif args.reload:
        # Factory mode: uvicorn imports and calls create_app()
        uvicorn.run(
            'sajha.app:create_app',
            host=host, port=port,
            reload=True,
            log_level=log_level.lower(),
            factory=True,
            **extra,
        )
    else:
        # Direct mode: instantiate SajhaMCPServerWebApp here
        from sajha.app import SajhaMCPServerWebApp
        webapp = SajhaMCPServerWebApp()
        config = uvicorn.Config(webapp.app, host=host, port=port, workers=args.workers,
                                log_level=log_level.lower(), **extra)
        config.load()
        harden_ssl_context(config.ssl)       # server.tls.min_version
        server = uvicorn.Server(config)
        server.run()
        if not server.started:
            # start-up failed (e.g. a shared state store that does not answer): exit non-zero, as
            # uvicorn.run does, so a supervisor or orchestrator sees a failed deployment
            sys.exit(3)


if __name__ == '__main__':
    main()
