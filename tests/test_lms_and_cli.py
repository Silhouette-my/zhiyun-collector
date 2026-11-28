"""Synthetic tests for Zhiyun schedule, 学在浙大 (LMS) adapter, and JSON CLI."""

from __future__ import annotations

import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from coursecompiler_zhiyun_collector import collector, direct, lms
from coursecompiler_zhiyun_collector.__main__ import main

SECRET_TOKEN = "PRIVATE_ZHIYUN_TOKEN"
SECRET_COOKIE = "PRIVATE_LMS_COOKIE_VALUE"
PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n"


class MemoryState:
    def __init__(self):
        self.current = {"token": SECRET_TOKEN, "id": "zy-session-1"}
        self.lms_current = {"cookies": {"session": SECRET_COOKIE}, "id": "lms-session-1"}
        self.values = {}

    def session(self):
        return copy.deepcopy(self.current)

    def set_session(self, token):
        self.current = {"token": token, "id": "zy-session-2"}
        return self.session()

    def lms_session(self):
        return copy.deepcopy(self.lms_current)

    def set_lms_cookies(self, cookies):
        self.lms_current = {"cookies": dict(cookies), "id": "lms-session-2"}
        return self.lms_session()

    def clear_lms_session(self):
        self.lms_current = None

    def logout(self):
        self.current = None
        self.lms_current = None

    def put(self, kind, value):
        identifier = f"{len(self.values) + 1:048x}"
        self.values[kind, identifier] = copy.deepcopy(value)
        return identifier

    def get(self, kind, identifier):
        if (kind, identifier) not in self.values:
            raise direct.DirectError("INVALID_RESOURCE")
        return copy.deepcopy(self.values[kind, identifier])


class ScheduleAndLmsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = MemoryState()
        self.adapter = direct.Adapter(self.state)
        self.lms = lms.LmsAdapter(self.state)

    def test_schedule_and_catalog_recent_date_queries(self):
        def fake_api(host, path, token, params=None):
            self.assertEqual(token, SECRET_TOKEN)
            if path.endswith("get-my-course-day"):
                if params["day"] == "2026-11-27":
                    return {
                        "code": 0,
                        "list": [{
                            "course": [
                                {"id": 101, "title": "操作系统", "sub_id": 5001, "sub_title": "第8讲 内存管理", "realname": "张老师"},
                                {"id": 102, "title": "编译原理", "sub_id": 5002, "sub_title": "语法分析", "realname": "李老师"},
                            ]
                        }],
                    }
                return {"code": 0, "list": []}
            raise AssertionError(path)

        with patch.object(direct, "_api", side_effect=fake_api):
            result = self.adapter.schedule(day="2026-11-27", days=2, query="操作")
            self.assertEqual(result["days"], ["2026-11-27", "2026-11-26"])
            self.assertEqual(len(result["items"]), 1)
            item = result["items"][0]
            self.assertEqual(item["course_title"], "操作系统")
            self.assertEqual(item["lecture_date"], "2026-11-27")
            self.assertEqual(item["kind"], "resource")

            catalog_page = self.adapter.catalog(None, None, "@date:2026-11-27 编译")
            self.assertEqual(catalog_page["type"], "catalog")
            self.assertEqual(len(catalog_page["items"]), 1)
            self.assertEqual(catalog_page["items"][0]["kind"], "resource")
            self.assertIn("编译原理", catalog_page["items"][0]["title"])

    def test_lms_courses_files_plan_and_download_without_cookie_leak(self):
        def fake_lms_api(method, path, cookies, *, params=None, body=None):
            self.assertEqual(cookies, {"session": SECRET_COOKIE})
            if path == "/api/todos":
                return {"todo_list": []}
            if path == "/api/my-courses":
                return {
                    "pages": 1,
                    "courses": [
                        {"id": 10, "name": "操作系统", "course_code": "CS201", "academic_year_id": 2026,
                         "instructors": [{"name": "张老师"}], "is_closed": False},
                        {"id": 9, "name": "旧学年课程", "course_code": "CS100", "academic_year_id": 2025,
                         "instructors": [], "is_closed": True},
                    ],
                }
            if path == "/api/courses/10/activities":
                return {
                    "activities": [
                        {
                            "id": 200, "title": "第八周课件", "type": "material",
                            "uploads": [
                                {"id": 3001, "reference_id": 4001, "name": "chap08.pdf", "size": len(PDF_BYTES)},
                                {"id": 3002, "reference_id": 4002, "name": "demo.mp4", "size": 1024},
                            ],
                        }
                    ]
                }
            if path == "/api/courses/10/homework-activities":
                return {"pages": 1, "homework_activities": []}
            raise AssertionError((method, path))

        probe_counter = {"n": 0}

        def fake_probe(url, *, cookies, send_cookies):
            self.assertIn("4001", url)
            probe_counter["n"] += 1
            n = probe_counter["n"]
            return "redirect", f"https://cdn.example.test/files/chap08.pdf?name=chap08.pdf&nonce=N{n}&timestamp={1000+n}&token=SECRET_SIG_{n}"

        download_calls = []

        def fake_stream(url, *, allowed_hosts, cookies, send_cookies, destination, max_bytes):
            download_calls.append((url, allowed_hosts, send_cookies, destination))
            self.assertFalse(send_cookies)  # Must never send LMS cookies to CDN host.
            destination.write_bytes(PDF_BYTES)
            return len(PDF_BYTES), "a" * 64

        with patch.object(lms, "_lms_api", side_effect=fake_lms_api), \
             patch.object(lms, "_probe_download_target", side_effect=fake_probe), \
             patch.object(lms, "_stream_download", side_effect=fake_stream):
            self.assertEqual(self.lms.auth_status()["status"], "signed_in")
            courses = self.lms.courses(query="操作")
            self.assertEqual(len(courses["items"]), 1)
            course_id = courses["items"][0]["id"]
            # Default filters to latest academic year.
            self.assertEqual(len(self.lms.courses()["items"]), 1)
            self.assertEqual(len(self.lms.courses(include_all=True)["items"]), 2)

            files = self.lms.files(course_id, kind="slides")
            self.assertEqual([f["filename"] for f in files["items"]], ["chap08.pdf"])
            file_id = files["items"][0]["id"]

            plan = self.lms.plan([file_id])
            wire = json.dumps(plan, ensure_ascii=False)
            self.assertEqual(plan["media_hosts"], ["cdn.example.test"])
            self.assertNotIn("SECRET_SIG", wire)
            self.assertNotIn(SECRET_COOKIE, wire)
            self.assertNotIn("https://", wire)
            self.assertEqual(download_calls, [])

            out_dir = self.root / "slides"
            with self.assertRaisesRegex(direct.DirectError, "HOST_NOT_ALLOWED"):
                self.lms.download(plan["plan_id"], ["wrong.example.test"], str(out_dir))

            result = self.lms.download(plan["plan_id"], ["cdn.example.test"], str(out_dir))
            self.assertEqual(len(result["files"]), 1)
            saved_path = Path(result["files"][0]["output_path"])
            self.assertEqual(saved_path.read_bytes(), PDF_BYTES)

            # Must refuse to overwrite an already downloaded file.
            with self.assertRaisesRegex(direct.DirectError, "INVALID_OUTPUT"):
                self.lms.download(plan["plan_id"], ["cdn.example.test"], str(out_dir))

    def test_json_cli_subcommands_and_sanitized_errors(self):
        def fake_api(host, path, token, params=None):
            if path.endswith("infosimple"):
                return {"params": {"id": 1, "tenant_id": 112, "phone": "123", "account": "u"}}
            if path.endswith("get-my-course-day"):
                return {"code": 0, "list": [{"course": [{"id": 1, "title": "微积分", "sub_id": 2, "sub_title": "导数"}]}]}
            raise AssertionError(path)

        with patch.object(direct, "State", return_value=self.state), \
             patch.object(direct, "_api", side_effect=fake_api), \
             patch.object(lms, "verify_lms_cookies", return_value=True):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(main(["auth", "status"]), 0)
            auth = json.loads(buf.getvalue())
            self.assertEqual(auth, {"type": "auth", "status": "signed_in", "zhiyun": True, "lms": True})

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(main(["schedule", "--date", "2026-11-27"]), 0)
            sched = json.loads(buf.getvalue())
            self.assertEqual(sched["type"], "schedule")
            self.assertEqual(sched["items"][0]["course_title"], "微积分")

        # Unexpected exception must never leak secrets to stdout.
        with patch.object(direct, "State", side_effect=RuntimeError(SECRET_TOKEN)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(main(["courses"]), 1)
            err = json.loads(buf.getvalue())
            self.assertEqual(err["type"], "error")
            self.assertEqual(err["code"], "COLLECTOR_FAILED")
            self.assertNotIn(SECRET_TOKEN, buf.getvalue())
