""".env의 연결 설정을 Git에서 제외되는 확장 로컬 설정에 복사한다."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_config


def main():
    config = load_config()
    target = ROOT / "extension_worker/config.local.json"
    os.umask(0o077)
    target.write_text(json.dumps({"daemonUrl": f"http://127.0.0.1:{config.worker_port}",
                                 "workerToken": config.worker_token}, indent=2) + "\n", encoding="utf-8")
    target.chmod(0o600)
    print("확장 로컬 연결 설정을 저장했습니다 (토큰은 출력하지 않습니다).")


if __name__ == "__main__":
    main()
