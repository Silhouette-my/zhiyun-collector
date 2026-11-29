"""Explicit acquisition-side CLI and protocol entrypoint for Zhiyun and ZJU LMS."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .collector import CollectorError, convert, inspect_export

_DIRECT_COMMANDS = {"auth", "courses", "lectures", "schedule", "plan", "collect", "lms"}
_ERROR_MESSAGE = "采集未完成；现有文件未修改，请检查登录状态、确认域名和路径后重试"


def _emit_json(payload: dict) -> None:
    """Print one JSON line; fall back to ASCII escapes on a narrow console code page.

    On Chinese Windows a piped stdout is usually GBK, which cannot encode every
    title or path. The ASCII form is the same JSON value, so callers still parse it.
    """
    try:
        print(json.dumps(payload, ensure_ascii=False))
    except UnicodeEncodeError:
        print(json.dumps(payload))


def _emit_error(code: str) -> int:
    _emit_json({"type": "error", "code": code, "message": _ERROR_MESSAGE})
    return 1


def _run_direct_cli(argv: list[str]) -> int:
    from .direct import Adapter, DirectError, State, login
    from .lms import LmsAdapter

    parser = argparse.ArgumentParser(
        prog="coursecompiler-zhiyun-collector",
        description="Structured JSON CLI for authorized Zhiyun Classroom and ZJU LMS collection",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    auth = sub.add_parser("auth", help="检查、登录或清除智云与学在浙大会话")
    auth_sub = auth.add_subparsers(dest="auth_action", required=True)
    auth_sub.add_parser("status", help="检查当前登录状态")
    auth_login = auth_sub.add_parser("login", help="打开独立登录窗口完成统一身份认证")
    auth_login.add_argument("--scope", choices=("all", "zhiyun", "lms"), default="all")
    auth_sub.add_parser("logout", help="清除钥匙串中的全部会话")

    courses = sub.add_parser("courses", help="按关键词搜索智云课堂课程")
    courses.add_argument("--query", default="")
    courses.add_argument("--cursor", default=None)

    lectures = sub.add_parser("lectures", help="列出指定智云课程的讲次")
    lectures.add_argument("--course-id", required=True, help="courses 返回的不透明课程 ID")
    lectures.add_argument("--query", default="")
    lectures.add_argument("--cursor", default=None)

    schedule = sub.add_parser("schedule", help="按日期或近 N 天查询智云课堂课表")
    schedule.add_argument("--date", default=None, help="截止或指定日期 YYYY-MM-DD，默认今天")
    schedule.add_argument("--days", type=int, default=None, help="向前查询天数（1-31）；指定 --date 时默认 1，否则默认 7")
    schedule.add_argument("--query", default="", help="可选课名/讲次/教师过滤词")

    plan = sub.add_parser("plan", help="预检智云讲次的精确媒体域名，不下载")
    plan.add_argument("--resource-id", required=True, help="lectures 或 schedule 返回的不透明讲次 ID")

    collect = sub.add_parser("collect", help="确认域名后下载智云回放和 PPT 并原子打包为标准 ZIP")
    collect.add_argument("--plan-id", required=True)
    collect.add_argument("--allowed-media-host", action="append", required=True, dest="allowed_media_hosts")
    collect.add_argument("--output", required=True, help="新的标准 ZIP 输出路径")

    lms = sub.add_parser("lms", help="学在浙大（courses.zju.edu.cn）课程与课件查询/下载")
    lms_sub = lms.add_subparsers(dest="lms_action", required=True)

    lms_courses = lms_sub.add_parser("courses", help="列出学在浙大课程")
    lms_courses.add_argument("--query", default="")
    lms_courses.add_argument("--all", action="store_true", dest="include_all", help="包含往年全部学期课程")

    lms_files = lms_sub.add_parser("files", help="列出指定学在浙大课程的课件/附件")
    lms_files.add_argument("--course-id", required=True, help="lms courses 返回的不透明课程 ID")
    lms_files.add_argument("--query", default="")
    lms_files.add_argument("--kind", choices=("slides", "all"), default="slides")

    lms_plan = lms_sub.add_parser("plan", help="预检学在浙大课件的精确下载域名，不下载")
    lms_plan.add_argument("--file-id", action="append", required=True, dest="file_ids")

    lms_download = lms_sub.add_parser("download", help="确认域名后下载学在浙大课件到本地目录")
    lms_download.add_argument("--plan-id", required=True)
    lms_download.add_argument("--allowed-media-host", action="append", required=True, dest="allowed_media_hosts")
    lms_download.add_argument("--output-dir", required=True, help="保存课件的目标目录（不覆写已有文件）")

    args = parser.parse_args(argv)
    try:
        state = State()
        zhiyun = Adapter(state)
        lms_adapter = LmsAdapter(state)
        if args.command == "auth":
            if args.auth_action == "status":
                zy = zhiyun.auth_status()["status"] == "signed_in"
                lm = lms_adapter.auth_status()["status"] == "signed_in"
                _emit_json({
                    "type": "auth",
                    "status": "signed_in" if (zy or lm) else "signed_out",
                    "zhiyun": zy,
                    "lms": lm,
                })
            elif args.auth_action == "login":
                login(state, scope=args.scope)
                zy = state.session() is not None
                lm = state.lms_session() is not None
                _emit_json({
                    "type": "auth",
                    "status": "signed_in",
                    "zhiyun": zy,
                    "lms": lm,
                })
            else:
                zhiyun.auth_logout()
                _emit_json({"type": "auth", "status": "signed_out", "zhiyun": False, "lms": False})
            return 0
        if args.command == "courses":
            _emit_json(zhiyun.catalog(None, args.cursor, args.query))
            return 0
        if args.command == "lectures":
            _emit_json(zhiyun.catalog(args.course_id, args.cursor, args.query))
            return 0
        if args.command == "schedule":
            days = args.days if args.days is not None else (1 if args.date else 7)
            _emit_json(zhiyun.schedule(day=args.date, days=days, query=args.query))
            return 0
        if args.command == "plan":
            _emit_json(zhiyun.plan(args.resource_id))
            return 0
        if args.command == "collect":
            result = zhiyun.collect(
                args.plan_id,
                args.allowed_media_hosts,
                args.output,
                progress=lambda _stage: None,
            )
            _emit_json(result)
            return 0
        if args.command == "lms":
            if args.lms_action == "courses":
                _emit_json(lms_adapter.courses(query=args.query, include_all=args.include_all))
            elif args.lms_action == "files":
                _emit_json(lms_adapter.files(args.course_id, query=args.query, kind=args.kind))
            elif args.lms_action == "plan":
                _emit_json(lms_adapter.plan(args.file_ids))
            else:
                _emit_json(lms_adapter.download(args.plan_id, args.allowed_media_hosts, args.output_dir))
            return 0
        return _emit_error("COLLECTOR_FAILED")
    except DirectError as exc:
        return _emit_error(exc.code)
    except (CollectorError, OSError, ValueError):
        return _emit_error("COLLECTOR_FAILED")
    except Exception:
        return _emit_error("COLLECTOR_FAILED")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["protocol"]:
        from .protocol import run
        return run()
    if argv and argv[0] in _DIRECT_COMMANDS:
        return _run_direct_cli(argv)
    if argv and argv[0] in {"inspect", "export-script"}:
        parser = argparse.ArgumentParser(description="Local helpers for CLI and TUI users")
        sub = parser.add_subparsers(dest="command", required=True)
        inspect = sub.add_parser("inspect", help="Show safe metadata and exact media domains; never download")
        inspect.add_argument("--browser-export", required=True)
        script = sub.add_parser("export-script", help="Copy the matching browser script to a new file")
        script.add_argument("--output", required=True)
        args = parser.parse_args(argv)
        try:
            if args.command == "inspect":
                result = inspect_export(args.browser_export, require_https=True)
            else:
                from importlib.resources import files
                output = Path(args.output).expanduser().absolute()
                if not output.parent.is_dir() or output.is_symlink():
                    raise CollectorError("Invalid script destination")
                with output.open("xb") as stream:
                    stream.write(files("coursecompiler_zhiyun_collector").joinpath("zhiyun_exporter.user.js").read_bytes())
                result = {"output_path": str(output)}
        except (CollectorError, OSError, ValueError):
            parser.exit(1, "Operation failed; existing files unchanged. Check input and output paths.\n")
        _emit_json(result)
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser-export", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--allowed-media-host", required=True,
                        help="Host shown in the browser export's authorized video link")
    args = parser.parse_args(argv)
    try:
        result = convert(args.browser_export, args.output, allowed_media_host=args.allowed_media_host)
    except (CollectorError, OSError, ValueError):
        parser.exit(1, "Collection failed; input unchanged. Check export, access and media host.\n")
    _emit_json(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
