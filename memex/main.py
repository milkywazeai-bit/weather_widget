"""나날(Memex) 실행 진입점.

    python main.py

웹 서버(FastAPI)와 텔레그램 봇이 하나의 프로그램 안에서 함께 실행된다.
"""

from __future__ import annotations

import logging

import uvicorn

from app.config import get_settings
from app.server import create_app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # 외부 라이브러리의 요청 로그에 봇 토큰이 섞여 나오지 않도록 조용히
    logging.getLogger("httpx").setLevel(logging.WARNING)

    settings = get_settings()
    app = create_app(settings)
    print(f"\n📒 나날 실행 중 → http://{settings.host}:{settings.port}  (끄려면 Ctrl+C)\n")
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
