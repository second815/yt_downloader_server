"""기동 시와 하루 한 번 yt-dlp 업데이트."""
from __future__ import annotations

import asyncio
import logging
import sys

from .scheduler import Scheduler
from .transcript import _child_env

log = logging.getLogger(__name__)


async def update_ytdlp(scheduler: Scheduler):
    while True:
        proc = None
        try:
            if scheduler.config.ytdlp_auto_update:
                # 기동 중 추출 프로세스와 패키지 교체가 겹치지 않게 기다린다.
                while scheduler._extract_task and not scheduler._extract_task.done():
                    await asyncio.sleep(1)
                scheduler.updating_ytdlp = True
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp[default]",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=_child_env(),
                )
                output, _ = await asyncio.wait_for(proc.communicate(), 180)
                if proc.returncode:
                    log.warning("yt-dlp update failed: %s", output.decode("utf-8", "replace")[-1500:])
                else:
                    log.info("yt-dlp updated")
                scheduler.db.set_state("ytdlp_last_update", scheduler.clock())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("yt-dlp update failed")
        finally:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.communicate()
            scheduler.updating_ytdlp = False
        await asyncio.sleep(24 * 3600)
