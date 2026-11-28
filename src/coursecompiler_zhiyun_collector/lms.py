"""Authenticated 学在浙大 (courses.zju.edu.cn) courseware adapter.

API paths and upload fallback order adapted from 8eoyw/zju-learning-cli (MIT);
see THIRD_PARTY_NOTICES.txt in this distribution.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import certifi

from .collector import CollectorError, _normalized_host, _resolved_host, _safe_title
from .direct import DirectError, PLAN_SECONDS, State, _host

COURSES_HOST = "courses.zju.edu.cn"
COURSE_FIELDS = (
    "id,name,course_code,department(id,name),start_date,end_date,is_started,is_closed,"
    "academic_year_id,semester_id,credit,display_name,instructors(id,name)"
)
MAX_API_BYTES = 8 * 1024 * 1024
MAX_COURSEWARE_BYTES = 256 * 1024 * 1024
MAX_PLAN_FILES = 50
SLIDE_EXTENSIONS = {".pdf", ".ppt", ".pptx", ".key", ".doc", ".docx", ".md", ".txt"}
_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_TRANSIENT_QUERY = {
    "t", "ts", "timestamp", "nonce", "auth_key", "token", "signature", "sig", "sign",
    "expires", "expiration", "ossaccesskeyid", "access_token", "policy",
}


def _lms_ssl_context(host: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=certifi.where())
    # courses.zju.edu.cn uses legacy 1024-bit DHE rejected by OpenSSL 3 default level.
    # Keep full CA and hostname verification intact; lower cipher floor only for this host.
    if host == COURSES_HOST:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    return ctx


def _cookie_header(cookies: dict[str, str]) -> str:
    parts = []
    for name, value in cookies.items():
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if any(c in name or c in value for c in ("\r", "\n", "\x00")):
            continue
        parts.append(f"{name}={value}")
    return "; ".join(parts)


def _safe_filename(name: object, fallback_id: int) -> str:
    raw = str(name or "").strip()
    cleaned = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", raw).strip(" .")
    cleaned = cleaned[:150].rstrip(" .") or f"file_{fallback_id}"
    if cleaned.split(".")[0].upper() in _WIN_RESERVED:
        cleaned = "_" + cleaned
    if cleaned in {".", ".."}:
        cleaned = f"file_{fallback_id}"
    return cleaned


def _secure_zju_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme == "http" and parts.hostname and parts.hostname.endswith(".zju.edu.cn"):
        return "https:" + url[5:]
    return url


def _refer_params(activity: dict | None) -> dict[str, str] | None:
    if not isinstance(activity, dict) or not activity.get("id"):
        return None
    kind = activity.get("type")
    if kind == "exam":
        return None
    return {
        "refer_id": str(activity["id"]),
        "refer_type": "classroom_activity" if kind == "classroom" else "learning_activity",
    }


def _lms_request(
    method: str,
    path: str,
    cookies: dict[str, str],
    *,
    params: dict | None = None,
    body: dict | None = None,
    timeout: int = 30,
) -> tuple[int, dict[str, str], bytes]:
    target = path + ("?" + urlencode(params) if params else "")
    headers = {
        "Accept": "application/json",
        "User-Agent": "CourseCompiler-collector/2",
        "Cookie": _cookie_header(cookies),
    }
    payload = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    connection = http.client.HTTPSConnection(
        COURSES_HOST, timeout=timeout, context=_lms_ssl_context(COURSES_HOST)
    )
    try:
        connection.request(method, target, body=payload, headers=headers)
        response = connection.getresponse()
        resp_headers = {k.lower(): v for k, v in response.getheaders()}
        raw = response.read(MAX_API_BYTES + 1)
        if len(raw) > MAX_API_BYTES:
            raise DirectError("API_RESPONSE_INVALID")
        return response.status, resp_headers, raw
    finally:
        connection.close()


def _lms_api(
    method: str,
    path: str,
    cookies: dict[str, str],
    *,
    params: dict | None = None,
    body: dict | None = None,
) -> dict:
    status, _headers, raw = _lms_request(method, path, cookies, params=params, body=body)
    if status in {301, 302, 303, 307, 308, 401}:
        raise DirectError("AUTH_REQUIRED")
    if status == 403:
        raise DirectError("ACCESS_DENIED")
    if status != 200:
        raise DirectError("API_FAILED")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise DirectError("API_RESPONSE_INVALID") from exc
    if not isinstance(data, dict):
        raise DirectError("API_RESPONSE_INVALID")
    return data


def _probe_download_target(
    url: str,
    *,
    cookies: dict[str, str] | None,
    send_cookies: bool,
) -> tuple[str, str | None]:
    """Probe an LMS download URL without reading its body.

    Returns (status_kind, resolved_url) where status_kind is 'ok', 'redirect',
    or 'unavailable'. Never follows redirects automatically.
    """
    parts = urlsplit(url)
    host = _host(url)
    port = parts.port or 443
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    headers = {"User-Agent": "CourseCompiler-collector/2", "Accept-Encoding": "identity"}
    if send_cookies and cookies and host == COURSES_HOST:
        headers["Cookie"] = _cookie_header(cookies)
    connection = http.client.HTTPSConnection(host, port, timeout=30, context=_lms_ssl_context(host))
    try:
        # Use GET and close immediately after reading response headers because
        # TronClass/OSS endpoints sometimes reject HEAD with 403/405.
        connection.request("GET", target, headers=headers)
        response = connection.getresponse()
        status = response.status
        location = response.getheader("Location")
        response.close()
        if status == 200:
            return "ok", url
        if status in {301, 302, 303, 307, 308} and location:
            resolved = _secure_zju_url(urljoin(url, location))
            _host(resolved)
            return "redirect", resolved
        if status == 401:
            raise DirectError("AUTH_REQUIRED")
        return "unavailable", None
    finally:
        connection.close()


def _stream_download(
    url: str,
    *,
    allowed_hosts: set[str],
    cookies: dict[str, str] | None,
    send_cookies: bool,
    destination: Path,
    max_bytes: int,
) -> tuple[int, str]:
    """Download one file with pinned IP, TLS verification, and atomic publish."""
    host = _host(url)
    if host not in allowed_hosts:
        raise DirectError("HOST_NOT_ALLOWED")
    parts = urlsplit(url)
    port = parts.port or 443
    pinned_ip = _resolved_host(parts.hostname)
    connection = http.client.HTTPSConnection(host, port, timeout=60, context=_lms_ssl_context(host))
    connection._create_connection = lambda _address, timeout, source_address=None: socket.create_connection(
        (pinned_ip, port), timeout, source_address
    )
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    headers = {"Accept-Encoding": "identity", "User-Agent": "CourseCompiler-collector/2"}
    # Never forward courses.zju.edu.cn session cookies to external CDN/OSS redirect targets.
    if send_cookies and cookies and host == COURSES_HOST:
        headers["Cookie"] = _cookie_header(cookies)
    tmp_path: Path | None = None
    try:
        connection.request("GET", target, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            response.close()
            raise DirectError("ASSET_DOWNLOAD_FAILED")
        content_length = response.getheader("Content-Length")
        if content_length and content_length.isdigit() and int(content_length) > max_bytes:
            response.close()
            raise DirectError("ASSETS_TOO_LARGE")
        sha = hashlib.sha256()
        total = 0
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".lms-download-", dir=destination.parent, delete=False
        ) as stream:
            tmp_path = Path(stream.name)
            while chunk := response.read(256 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise DirectError("ASSETS_TOO_LARGE")
                sha.update(chunk)
                stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        response.close()
        if destination.exists() or destination.is_symlink():
            raise DirectError("INVALID_OUTPUT")
        os.link(tmp_path, destination)
        tmp_path.unlink(missing_ok=True)
        tmp_path = None
        return total, sha.hexdigest()
    finally:
        connection.close()
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _lms_revision(resolved_items: list[tuple[int, str]]) -> str:
    references = []
    for upload_id, url in resolved_items:
        parsed = urlsplit(url)
        query = [
            (k, v)
            for k, v in parse_qsl(parsed.query)
            if k.lower() not in _TRANSIENT_QUERY
            and not k.lower().startswith(("x-oss-", "x-amz-"))
        ]
        references.append([upload_id, parsed.scheme, parsed.netloc, parsed.path, sorted(query)])
    return hashlib.sha256(json.dumps(references, separators=(",", ":")).encode()).hexdigest()


def verify_lms_cookies(cookies: dict[str, str]) -> bool:
    if not cookies:
        return False
    try:
        data = _lms_api("GET", "/api/todos", cookies, params={"no-intercept": "true"})
    except (DirectError, OSError, CollectorError):
        return False
    return "todo_list" in data


class LmsAdapter:
    def __init__(self, state: State | None = None):
        self.state = state or State()

    def _session(self) -> dict:
        session = self.state.lms_session()
        if not session or not session.get("cookies"):
            raise DirectError("AUTH_REQUIRED")
        return session

    def auth_status(self) -> dict:
        session = self.state.lms_session()
        if not session or not session.get("cookies"):
            return {"type": "auth", "scope": "lms", "status": "signed_out"}
        if not verify_lms_cookies(session["cookies"]):
            self.state.clear_lms_session()
            return {"type": "auth", "scope": "lms", "status": "signed_out"}
        return {"type": "auth", "scope": "lms", "status": "signed_in"}

    def courses(self, *, query: str = "", include_all: bool = False) -> dict:
        session = self._session()
        cookies = session["cookies"]
        raw_courses = []
        page = 1
        while page <= 20:
            data = _lms_api(
                "POST",
                "/api/my-courses",
                cookies,
                body={
                    "fields": COURSE_FIELDS,
                    "page": page,
                    "page_size": 100,
                    "conditions": {
                        "status": ["ongoing", "notStarted", "closed"],
                        "keyword": "",
                        "classify_type": "recently_started",
                        "display_studio_list": False,
                    },
                    "showScorePassedStatus": False,
                },
            )
            batch = data.get("courses") or []
            if not isinstance(batch, list):
                raise DirectError("API_RESPONSE_INVALID")
            raw_courses.extend(batch)
            if page >= int(data.get("pages") or 1):
                break
            page += 1
        if not include_all and raw_courses:
            years = [int(c["academic_year_id"]) for c in raw_courses if c.get("academic_year_id")]
            if years:
                latest = max(years)
                raw_courses = [c for c in raw_courses if c.get("academic_year_id") == latest]
        needle = query.strip().casefold()
        items = []
        for row in raw_courses:
            title = _safe_title(row.get("name") or row.get("display_name"))
            code = str(row.get("course_code") or "").strip()[:80]
            instructors = [
                _safe_title(inst.get("name"))
                for inst in (row.get("instructors") or [])
                if isinstance(inst, dict) and inst.get("name")
            ]
            haystack = " ".join([title, code, *instructors]).casefold()
            if needle and needle not in haystack:
                continue
            handle = {
                "lms_course_id": int(row["id"]),
                "title": title,
                "course_code": code,
                "session": session["id"],
            }
            items.append({
                "id": self.state.put("lms_course", handle),
                "title": title,
                "course_code": code,
                "instructors": instructors,
                "start_date": row.get("start_date"),
                "end_date": row.get("end_date"),
                "is_closed": bool(row.get("is_closed")),
                "kind": "lms_course",
            })
        return {"type": "lms_courses", "items": items}

    def _course(self, identifier: str, session: dict) -> dict:
        item = self.state.get("lms_course", identifier)
        if item.get("session") != session["id"]:
            raise DirectError("AUTH_REQUIRED")
        return item

    def _file(self, identifier: str, session: dict) -> dict:
        item = self.state.get("lms_file", identifier)
        if item.get("session") != session["id"]:
            raise DirectError("AUTH_REQUIRED")
        return item

    def files(self, course_id: str, *, query: str = "", kind: str = "slides") -> dict:
        if kind not in {"slides", "all"}:
            raise DirectError("INVALID_RESOURCE")
        session = self._session()
        course = self._course(course_id, session)
        cookies = session["cookies"]
        cid = course["lms_course_id"]
        pairs: list[tuple[dict, dict]] = []
        acts = _lms_api("GET", f"/api/courses/{cid}/activities", cookies)
        for act in acts.get("activities") or []:
            if not isinstance(act, dict):
                continue
            for upload in act.get("uploads") or []:
                if isinstance(upload, dict) and upload.get("id") is not None:
                    pairs.append((act, upload))
        page = 1
        while page <= 20:
            hw = _lms_api(
                "GET",
                f"/api/courses/{cid}/homework-activities",
                cookies,
                params={
                    "conditions": '{"itemsSortBy":{"predicate":"module","reverse":false}}',
                    "page": page,
                    "page_size": 20,
                    "reloadPage": "false",
                },
            )
            for act in hw.get("homework_activities") or []:
                if not isinstance(act, dict):
                    continue
                for upload in act.get("uploads") or []:
                    if isinstance(upload, dict) and upload.get("id") is not None:
                        pairs.append((act, upload))
            if page >= int(hw.get("pages") or 1):
                break
            page += 1
        needle = query.strip().casefold()
        seen_uids: set[int] = set()
        items = []
        for act, upload in pairs:
            uid = int(upload["id"])
            if uid in seen_uids:
                continue
            seen_uids.add(uid)
            rid = int(upload.get("reference_id") or uid)
            filename = _safe_filename(upload.get("name"), uid)
            ext = Path(filename).suffix.lower()
            if kind == "slides" and ext not in SLIDE_EXTENSIONS:
                continue
            activity_title = _safe_title(act.get("title") or course["title"])
            if needle and needle not in f"{filename} {activity_title}".casefold():
                continue
            handle = {
                "lms_course_id": cid,
                "course_title": course["title"],
                "upload_id": uid,
                "reference_id": rid,
                "filename": filename,
                "activity_id": act.get("id"),
                "activity_type": act.get("type"),
                "activity_title": activity_title,
                "size": int(upload.get("size") or 0),
                "session": session["id"],
            }
            items.append({
                "id": self.state.put("lms_file", handle),
                "filename": filename,
                "activity_title": activity_title,
                "activity_type": str(act.get("type") or ""),
                "size": handle["size"],
                "updated_at": upload.get("updated_at") or act.get("updated_at"),
                "kind": "lms_file",
            })
        return {"type": "lms_files", "course_title": course["title"], "items": items}

    def _resolve_file_url(self, file_handle: dict, cookies: dict[str, str]) -> tuple[str, bool, str]:
        """Resolve an LMS file to (final_url, send_cookies, source_kind) without downloading."""
        uid = file_handle["upload_id"]
        rid = file_handle["reference_id"]
        base = f"https://{COURSES_HOST}/api/uploads"
        candidates = [
            (f"{base}/reference/{rid}/blob", "reference"),
            (f"{base}/{uid}/blob", "original"),
        ]
        refer = _refer_params({"id": file_handle.get("activity_id"), "type": file_handle.get("activity_type")})
        if refer:
            candidates.append((f"{base}/{uid}/blob?{urlencode(refer)}", "refer_original"))
        for candidate, source_kind in candidates:
            status, resolved = _probe_download_target(candidate, cookies=cookies, send_cookies=True)
            if status == "ok" and resolved:
                return resolved, True, source_kind
            if status == "redirect" and resolved:
                return resolved, _host(resolved) == COURSES_HOST, source_kind
        # Fallback: preview-converted PDF URL
        try:
            preview = _lms_api(
                "GET",
                f"/api/uploads/reference/document/{rid}/url",
                cookies,
                params={"preview": "true"},
            )
        except DirectError as exc:
            if exc.code == "AUTH_REQUIRED":
                raise
            preview = {}
        preview_url = preview.get("url")
        if isinstance(preview_url, str) and preview_url:
            resolved = _secure_zju_url(urljoin(f"https://{COURSES_HOST}/api/uploads/", preview_url))
            status, target = _probe_download_target(
                resolved, cookies=cookies, send_cookies=_host(resolved) == COURSES_HOST
            )
            if status == "ok" and target:
                return target, _host(target) == COURSES_HOST, "preview_pdf"
            if status == "redirect" and target:
                return target, _host(target) == COURSES_HOST, "preview_pdf"
        raise DirectError("RESOURCE_UNAVAILABLE")

    def plan(self, file_ids: list[str]) -> dict:
        if not file_ids or len(file_ids) > MAX_PLAN_FILES:
            raise DirectError("INVALID_RESOURCE")
        session = self._session()
        cookies = session["cookies"]
        handles = [self._file(fid, session) for fid in file_ids]
        hosts = set()
        resolved_pairs: list[tuple[int, str]] = []
        preview_files = []
        for handle in handles:
            url, _send_cookies, source_kind = self._resolve_file_url(handle, cookies)
            hosts.add(_host(url))
            resolved_pairs.append((handle["upload_id"], url))
            filename = handle["filename"]
            if source_kind == "preview_pdf" and not filename.lower().endswith(".pdf"):
                filename = f"{Path(filename).stem}.pdf"
            preview_files.append({
                "filename": filename,
                "activity_title": handle["activity_title"],
                "size": handle["size"],
                "source_kind": source_kind,
            })
        sorted_hosts = sorted(hosts)
        if not 1 <= len(sorted_hosts) <= 16:
            raise DirectError("HOST_NOT_ALLOWED")
        plan_data = {
            "files": handles,
            "media_hosts": sorted_hosts,
            "revision": _lms_revision(resolved_pairs),
            "expires_at": int(time.time()) + PLAN_SECONDS,
            "session": session["id"],
        }
        plan_id = self.state.put("lms_plan", plan_data)
        return {
            "type": "lms_plan",
            "plan_id": plan_id,
            "files": preview_files,
            "media_hosts": sorted_hosts,
            "expires_at": plan_data["expires_at"],
        }

    def download(
        self,
        plan_id: str,
        allowed_media_hosts: list[str],
        output_dir: str,
        *,
        max_file_bytes: int = MAX_COURSEWARE_BYTES,
    ) -> dict:
        session = self._session()
        plan = self.state.get("lms_plan", plan_id)
        if plan["expires_at"] <= int(time.time()):
            raise DirectError("PLAN_EXPIRED")
        if plan["session"] != session["id"]:
            raise DirectError("AUTH_REQUIRED")
        if set(plan["media_hosts"]) != set(allowed_media_hosts):
            raise DirectError("HOST_NOT_ALLOWED")
        target_dir = Path(output_dir).expanduser().absolute()
        if target_dir.is_symlink() or (target_dir.exists() and not target_dir.is_dir()):
            raise DirectError("INVALID_OUTPUT")
        target_dir.mkdir(parents=True, exist_ok=True)
        cookies = session["cookies"]
        resolved_jobs = []
        refreshed_hosts = set()
        resolved_pairs: list[tuple[int, str]] = []
        for handle in plan["files"]:
            url, send_cookies, source_kind = self._resolve_file_url(handle, cookies)
            host = _host(url)
            refreshed_hosts.add(host)
            resolved_pairs.append((handle["upload_id"], url))
            filename = handle["filename"]
            if source_kind == "preview_pdf" and not filename.lower().endswith(".pdf"):
                filename = f"{Path(filename).stem}.pdf"
            resolved_jobs.append((handle, url, send_cookies, source_kind, filename))
        if refreshed_hosts != set(allowed_media_hosts):
            raise DirectError("HOST_NOT_ALLOWED")
        if plan["revision"] != _lms_revision(resolved_pairs):
            raise DirectError("PLAN_EXPIRED")
        # Avoid name collisions within the same batch by appending upload_id.
        counts: dict[str, int] = {}
        for _handle, _url, _sc, _sk, filename in resolved_jobs:
            counts[filename.casefold()] = counts.get(filename.casefold(), 0) + 1
        destinations: list[tuple[dict, str, bool, str, Path]] = []
        for handle, url, send_cookies, source_kind, filename in resolved_jobs:
            final_name = filename
            if counts[filename.casefold()] > 1:
                stem, dot, ext = filename.rpartition(".")
                uid = handle["upload_id"]
                final_name = f"{stem} ({uid}).{ext}" if dot else f"{filename} ({uid})"
            dest = target_dir / final_name
            if dest.exists() or dest.is_symlink():
                raise DirectError("INVALID_OUTPUT")
            destinations.append((handle, url, send_cookies, source_kind, dest))
        allowed_set = set(allowed_media_hosts)
        saved = []
        for handle, url, send_cookies, source_kind, dest in destinations:
            size, digest = _stream_download(
                url,
                allowed_hosts=allowed_set,
                cookies=cookies,
                send_cookies=send_cookies,
                destination=dest,
                max_bytes=max_file_bytes,
            )
            saved.append({
                "output_path": os.fspath(dest),
                "filename": dest.name,
                "activity_title": handle["activity_title"],
                "source_kind": source_kind,
                "bytes": size,
                "sha256": digest,
            })
        return {"type": "lms_result", "output_dir": os.fspath(target_dir), "files": saved}
