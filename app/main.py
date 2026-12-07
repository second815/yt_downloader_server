"""하나의 asyncio 루프에서 API, Telegram, scheduler를 실행한다."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import logging
from logging.handlers import RotatingFileHandler
import os
import signal

from .config import ConfigError, load_config
from .db import DB
from .maintenance import update_ytdlp
from .scheduler import Scheduler
from .worker_api import start_server

log = logging.getLogger(__name__)


async def serve(config, *, no_telegram: bool = False):
    config.ensure_dirs()
    # 중복 데몬이 transcribing 상태를 잘못 복구하거나 병렬 배정하지 않게 한다.
    with (config.data_dir / "daemon.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("같은 DATA_DIR에서 데몬이 이미 실행 중입니다") from None
        db = DB(config.db_path)
        scheduler = Scheduler(config, db)
        scheduler.migrate_handoff_workflow()
        runner = None
        bot = None
        tasks = []
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stopped.set)
        try:
            runner = await start_server(scheduler)
            if not no_telegram:
                from .bot import TelegramBot
                bot = TelegramBot(scheduler)
                await bot.start()
                tasks.append(asyncio.create_task(bot.poll_notifications(), name="notifications"))
            tasks.append(asyncio.create_task(scheduler.run(), name="scheduler"))
            tasks.append(asyncio.create_task(update_ytdlp(scheduler), name="yt-dlp-update"))
            log.info("ytsum started: http://127.0.0.1:%s (Telegram=%s)", config.worker_port, not no_telegram)
            stop_task = asyncio.create_task(stopped.wait(), name="shutdown")
            tasks.append(stop_task)
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is not stop_task:
                    task.result()
                    raise RuntimeError(f"백그라운드 작업 종료: {task.get_name()}")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if bot:
                await bot.stop()
            if runner:
                await runner.cleanup()
            db.close()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="Mac mini YouTube 요약 데몬")
    parser.add_argument("--env-file")
    parser.add_argument("--no-telegram", action="store_true", help="CLI/확장만으로 실행")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.env_file, require_telegram=not args.no_telegram)
        os.umask(0o077)
        config.ensure_dirs()
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                            handlers=[logging.StreamHandler(), RotatingFileHandler(
                                config.logs_dir / "daemon.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")])
        # HTTP 라이브러리의 INFO 로그에는 Telegram 봇 토큰을 포함한 URL이 기록될 수 있다.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        asyncio.run(serve(config, no_telegram=args.no_telegram))
    except (ConfigError, RuntimeError) as exc:
        parser.exit(1, f"오류: {exc}\n")


if __name__ == "__main__":
    main()
