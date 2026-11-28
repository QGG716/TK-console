"""uv run python -m app.web [--port 8000] [--reload]

只监听本机（127.0.0.1）：操作台没有登录，不要暴露到局域网或公网。
"""

from __future__ import annotations

import argparse

import uvicorn

from app.config import ConfigError, load_config


def main() -> None:
    parser = argparse.ArgumentParser(description="启动操作台")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true", help="改代码后自动重启（开发用）")
    args = parser.parse_args()

    try:
        load_config()  # 先校验一遍，配置有问题时给出干净的报错
    except ConfigError as exc:
        raise SystemExit(f"配置错误：{exc}") from None

    uvicorn.run("app.web.main:create_app", factory=True, host="127.0.0.1", port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
