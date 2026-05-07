#!/usr/bin/env python3
"""启动 Story/Task Web 工作台。"""

from __future__ import annotations

import argparse
import errno
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Optional, Tuple

sys.path.insert(0, str(Path(__file__).parent))

from boss import config  # noqa: E402
from boss.board_view import DEFAULT_PAGE_SIZE, create_server  # noqa: E402


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8754
_FALLBACK_ERRNOS = {errno.EADDRINUSE, errno.EACCES}
_FALLBACK_WINERRORS = {10013, 10048}


def _is_bind_retriable(exc: OSError) -> bool:
    return exc.errno in _FALLBACK_ERRNOS or getattr(exc, "winerror", None) in _FALLBACK_WINERRORS


def create_server_with_default_fallback(
    db_path: Path,
    host: str,
    port: int,
    page_size: int,
    *,
    allow_fallback: bool,
) -> Tuple[ThreadingHTTPServer, Optional[OSError]]:
    try:
        return (
            create_server(
                db_path,
                host=host,
                port=port,
                page_size=page_size,
            ),
            None,
        )
    except OSError as exc:
        if not allow_fallback or not _is_bind_retriable(exc):
            raise
        return (
            create_server(
                db_path,
                host=host,
                port=0,
                page_size=page_size,
            ),
            exc,
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="启动本地 Web 工作台，查看看板并从页面执行主要脚本。",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="监听地址（默认 127.0.0.1，仅本机访问）。",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"监听端口（默认 {DEFAULT_PORT}；默认端口不可用时自动改用空闲端口）。",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help=f"页面默认每页 Story 数量（默认 {DEFAULT_PAGE_SIZE}）。",
    )
    parser.add_argument(
        "--target-root",
        type=Path,
        default=None,
        help="被开发的目标项目仓库根目录；默认使用 boss-simulator 的父级 Git 仓库。",
    )
    args = parser.parse_args()

    if args.target_root is not None:
        config.set_target_root(args.target_root)

    requested_port = DEFAULT_PORT if args.port is None else args.port
    try:
        server, fallback_error = create_server_with_default_fallback(
            config.DB_PATH,
            host=args.host,
            port=requested_port,
            page_size=args.page_size,
            allow_fallback=args.port is None,
        )
    except OSError as exc:
        print(f"[board-view] 无法监听 {args.host}:{requested_port}: {exc}", file=sys.stderr)
        print("[board-view] 请关闭占用该端口的程序，或使用 --port 指定其他端口。", file=sys.stderr)
        return 1

    host, port = server.server_address[:2]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"[board-view] SQLite: {config.DB_PATH}")
    try:
        print(f"[board-view] Target: {config.require_target_root()} ({config.target_root_source()})")
    except RuntimeError as exc:
        print(f"[board-view] Target: 未配置（{exc}）")
    if fallback_error is not None:
        print(f"[board-view] 默认端口 {requested_port} 不可用，已改用空闲端口 {port}。")
    print(f"[board-view] 打开 http://{display_host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[board-view] 已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
