"""경로를 치환한 plist를 설치한다. 등록/실행은 하지 않는다."""
from __future__ import annotations

import argparse
from pathlib import Path
import plistlib


def substitute(value, project: str):
    if isinstance(value, str):
        return value.replace("__PROJECT_DIR__", project)
    if isinstance(value, dict):
        return {key: substitute(item, project) for key, item in value.items()}
    if isinstance(value, list):
        return [substitute(item, project) for item in value]
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=Path.home() / "Library/LaunchAgents")
    parser.add_argument("--no-telegram", action="store_true", help="Telegram 미설정 시 데몬을 CLI/확장 전용으로 실행")
    args = parser.parse_args()
    project = Path(__file__).resolve().parent.parent
    args.destination.mkdir(parents=True, exist_ok=True)
    (project / "data/logs").mkdir(parents=True, exist_ok=True)
    for template in sorted((project / "deploy").glob("*.plist")):
        data = plistlib.loads(template.read_bytes())
        if args.no_telegram and data["Label"] == "com.second815.ytsum.daemon":
            data["ProgramArguments"].append("--no-telegram")
        target = args.destination / template.name
        target.write_bytes(plistlib.dumps(substitute(data, str(project))))
        target.chmod(0o600)
        print(target)


if __name__ == "__main__":
    main()
