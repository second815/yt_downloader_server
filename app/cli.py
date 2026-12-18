"""Telegram 없이 동일한 SQLite 대기열을 제어한다."""
from __future__ import annotations

import argparse
import json

from . import doctor
from .config import ConfigError, SITES, load_config
from .db import DB
from .scheduler import Scheduler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YouTube 요약 대기열")
    parser.add_argument("--env-file")
    commands = parser.add_subparsers(dest="command", required=True)
    enqueue = commands.add_parser("enqueue")
    enqueue.add_argument("url")
    enqueue.add_argument("--site", choices=SITES)
    enqueue.add_argument("--redo", action="store_true")
    commands.add_parser("status")
    commands.add_parser("doctor", help="대기열이 멈춘 원인 진단")
    commands.add_parser("pause")
    commands.add_parser("resume")
    commands.add_parser("cancel").add_argument("id")
    commands.add_parser("reupload", help="AFFiNE 업로드를 다시 시도").add_argument("id")
    commands.add_parser("recollect", help="요약 md 회수를 다시 시도 (실패했거나 다시 받고 싶을 때)").add_argument("id")
    args = parser.parse_args(argv)
    db = None
    try:
        config = load_config(args.env_file)
        config.ensure_dirs()
        db = DB(config.db_path)
        scheduler = Scheduler(config, db)
        if args.command == "enqueue":
            job, disposition = scheduler.enqueue(args.url, args.site, force=args.redo)
            print(json.dumps({"job_id": job.id, "status": job.status, "disposition": disposition,
                              "conversation_url": job.conversation_url}, ensure_ascii=False, indent=2))
        elif args.command == "status":
            state = scheduler.status()
            state["recent_jobs"] = [{"id": j.id, "site": j.site, "status": j.status,
                                     "title": j.title, "error": j.error, "conversation_url": j.conversation_url,
                                     "collect_status": j.collect_status, "collect_error": j.collect_error,
                                     "summary_md": j.result_path, "affine_doc_id": j.affine_doc_id,
                                     "affine_error": j.affine_error}
                                    for j in db.recent_jobs()]
            print(json.dumps(state, ensure_ascii=False, indent=2))
        elif args.command == "doctor":
            print(doctor.report(doctor.diagnose(config, db, scheduler.clock(), quiet=scheduler._quiet())))
        elif args.command == "pause":
            scheduler.pause()
            print("일시정지했습니다")
        elif args.command == "resume":
            scheduler.resume()
            print("재개했습니다")
        elif args.command == "reupload":
            job = scheduler.affine.reset(args.id)
            if not job:
                parser.error("md가 저장된 작업을 찾을 수 없습니다 (고유 ID 접두사 필요)")
            print(f"#{job.id} AFFiNE 업로드를 다시 예약했습니다.")
        elif args.command == "recollect":
            job = scheduler.collector.reset(args.id)
            if not job:
                parser.error("대화 URL이 있는 전달 완료 작업을 찾을 수 없습니다 (고유 ID 접두사 필요)")
            print(f"#{job.id} 회수를 다시 예약했습니다. 확장이 쉬는 동안 처리됩니다.")
        elif not scheduler.cancel(args.id):
            parser.error("취소할 진행 중 작업을 찾을 수 없습니다 (고유 ID 접두사 필요)")
        else:
            print("취소했습니다")
    except (ConfigError, ValueError) as exc:
        parser.error(str(exc))
    finally:
        if db:
            db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
