"""RIDI browser login and encrypted archive download helpers."""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import PurePosixPath
from typing import Any, Callable

from .core import decrypt_archive_bundle, safe_folder_name, series_title

APP_VERSION = "0.11.7"
USER_AGENT = f"Ridibooks/{APP_VERSION}"
LOGIN_URL = "https://ridibooks.com/account/login"
ACCOUNT = "https://account.ridibooks.com"
DOWNLOAD = "https://download.ridibooks.com"
LIBRARY = "https://library-api.ridibooks.com"
BOOK_API = "https://book-api.ridibooks.com"
CONFIG = pathlib.Path.home() / ".config" / "ridi-python"
SESSION = CONFIG / "session.json"


class RidiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _has_archive_pair(path: pathlib.Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            names = {}
            for entry in archive.infolist():
                if not entry.is_dir():
                    names.setdefault(PurePosixPath(entry.filename).name.casefold(), 0)
                    names[PurePosixPath(entry.filename).name.casefold()] += 1
            return any(
                name.endswith(".dat") and count == 1
                and names.get(f"{name[:-4]}.zip", 0) == 1
                for name, count in names.items()
            )
    except (OSError, zipfile.BadZipFile):
        return False


def _is_expired_or_unavailable(error: Exception) -> bool:
    """Return true for per-book responses that mean the rental is no longer usable."""
    if not isinstance(error, RidiError):
        return False
    if error.status in {403, 404, 410}:
        return True
    message = str(error).casefold()
    return any(term in message for term in (
        "대여 만료", "대여가 만료", "대여 기간 만료", "대여기간 만료",
        "대여가 종료", "이용 기간 만료", "이용기간 만료", "만료된 대여",
        "rental expired", "rental period expired", "borrow expired",
    ))


def _rental_expired(item: dict, now: datetime | None = None) -> bool:
    """Check the library API's expiry timestamp without hiding unknown entries."""
    expires = item.get("expireDate")
    if not isinstance(expires, str) or not expires:
        return False
    try:
        expiry = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    except ValueError:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry <= (now or datetime.now(timezone.utc))


def _camelize(value):
    if isinstance(value, dict):
        return {
            (key.split("_")[0] + "".join(part[:1].upper() + part[1:] for part in key.split("_")[1:])) if isinstance(key, str) else key:
            _camelize(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_camelize(item) for item in value]
    return value


def _cookies(context: Any) -> dict[str, str]:
    return {
        item["name"]: item.get("value", "")
        for item in context.cookies()
        if item.get("name") in {"ridi-at", "ridi-rt"}
        and (item.get("domain", "").lstrip(".").lower() == "ridibooks.com"
             or item.get("domain", "").lstrip(".").lower().endswith(".ridibooks.com"))
    }


def browser_login(force: bool = False, stop=None) -> dict[str, str]:
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        raise RidiError("Playwright가 없습니다. `uv sync` 후 `uv run playwright install chromium`을 실행하세요.") from None
    try:
        CONFIG.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(CONFIG, 0o700)
        with sync_playwright() as playwright:
            if not force and SESSION.exists():
                try:
                    state = json.loads(SESSION.read_text(encoding="utf-8"))
                    saved = {
                        item["name"]: item.get("value", "")
                        for item in state.get("cookies", [])
                        if item.get("name") in {"ridi-at", "ridi-rt"}
                        and "ridibooks.com" in item.get("domain", "")
                    }
                    if saved.get("ridi-at") and saved.get("ridi-rt"):
                        return saved
                except (OSError, ValueError, AttributeError):
                    pass
            browser = playwright.chromium.launch(headless=False)
            context = browser.new_context()
            try:
                page = context.new_page()
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45_000)
                deadline = time.monotonic() + 600
                while time.monotonic() < deadline:
                    if stop is not None and stop.is_set():
                        raise RidiError("로그인을 취소했습니다.")
                    found = _cookies(context)
                    if found.get("ridi-at") and found.get("ridi-rt"):
                        context.storage_state(path=str(SESSION))
                        os.chmod(SESSION, 0o600)
                        return found
                    if page.is_closed():
                        raise RidiError("로그인 창이 닫혔습니다.")
                    time.sleep(0.5)
                raise RidiError("로그인 시간이 초과됐습니다.")
            finally:
                context.close()
                browser.close()
    except PlaywrightError as exc:
        if "Executable doesn't exist" in str(exc):
            raise RidiError("Chromium이 없습니다. `uv run playwright install chromium`을 실행하세요.") from None
        raise RidiError(f"로그인 브라우저 오류: {exc}") from None


def _request(url: str, cookies: dict[str, str], method: str = "GET", body: dict | None = None):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json",
               "Cookie": "; ".join(f"{key}={value}" for key, value in cookies.items())}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            try:
                return _camelize(json.loads(response.read().decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise RidiError("RIDI 응답을 읽지 못했습니다.") from None
    except urllib.error.HTTPError as exc:
        raise RidiError(f"RIDI 요청 실패 (HTTP {exc.code}).", exc.code) from None
    except urllib.error.URLError as exc:
        raise RidiError(f"네트워크 연결 실패: {exc.reason}") from None


def _download(book_id: str, device_id: str, cookies: dict[str, str], folder: pathlib.Path, stop=None) -> pathlib.Path:
    query = urllib.parse.urlencode({"device_id": device_id, "platform": "desktop"})
    url = f"{DOWNLOAD}/books/{urllib.parse.quote(book_id, safe='')}?{query}"
    headers = {"User-Agent": USER_AGENT, "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{book_id}.zip"
    partial = folder / f"{book_id}.zip.part"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as response, partial.open("wb") as out:
            while chunk := response.read(1024 * 1024):
                if stop is not None and stop.is_set():
                    raise RidiError("다운로드를 취소했습니다.")
                out.write(chunk)
        partial.replace(target)
        return target
    except urllib.error.HTTPError as exc:
        partial.unlink(missing_ok=True)
        raise RidiError(f"다운로드 실패 (HTTP {exc.code}).", exc.code) from None
    except RidiError:
        partial.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, OSError) as exc:
        partial.unlink(missing_ok=True)
        raise RidiError(f"다운로드 실패: {exc}") from None


def fetch_library(cookies: dict[str, str]) -> list[tuple[str, str, str]]:
    items, offset, page_size = [], 0, 72
    params = {"limit": page_size, "offset": offset,
              "orderBy": "desc", "orderType": "purchase_date", "category": 0}
    while True:
        params["offset"] = offset
        query = urllib.parse.urlencode({
            "limit": page_size, "offset": offset, "order_by": "desc",
            "order_type": "purchase_date", "category": 0,
        })
        data = _request(f"{LIBRARY}/items/main?{query}", cookies)
        page = data.get("items") if isinstance(data, dict) else None
        if not isinstance(page, list):
            raise RidiError("RIDI 서재 목록을 읽지 못했습니다.")
        if page and not any(isinstance(item, dict) and item.get("bId") for item in page):
            raise RidiError("RIDI 서재 항목에서 책 ID를 찾지 못했습니다.")
        items.extend(item for item in page if isinstance(item, dict) and item.get("bId"))
        if len(page) < page_size:
            break
        offset += page_size
    if not items:
        count_data = _request(
            f"{LIBRARY}/items/main/count?{urllib.parse.urlencode({k: v for k, v in params.items() if k != 'offset'})}",
            cookies,
        )
        if isinstance(count_data, dict):
            count = count_data.get("itemTotalCount", count_data.get("unitTotalCount"))
            if count not in (None, 0):
                raise RidiError(
                    f"RIDI는 서재에 {count}권이 있다고 응답했지만 목록이 비었습니다. "
                    "로그인 상태나 기기 등록을 확인해 주세요."
                )
        raise RidiError("RIDI 서재에 다운로드할 책이 없습니다.")

    now = datetime.now(timezone.utc)
    expanded_items = []
    for item in items:
        try:
            unit_id = int(item.get("unitId", 0))
            unit_count = int(item.get("unitCount", 1))
        except (TypeError, ValueError):
            unit_id, unit_count = 0, 1
        if unit_id <= 0 or unit_count <= 1:
            if not _rental_expired(item, now):
                expanded_items.append(item)
            continue

        unit_items, offset, unit_item_count = [], 0, 0
        while True:
            query = urllib.parse.urlencode({
                "offset": offset, "limit": page_size,
                "order_type": "unit_order", "order_by": "asc",
            })
            result = _request(f"{LIBRARY}/items/main/{unit_id}?{query}", cookies)
            page = result.get("items") if isinstance(result, dict) else None
            if not isinstance(page, list):
                raise RidiError(f"시리즈 권 목록 응답이 올바르지 않습니다 (unit_id={unit_id}).")
            unit_item_count += sum(
                1 for volume in page
                if isinstance(volume, dict) and volume.get("bId")
            )
            unit_items.extend(
                volume for volume in page
                if isinstance(volume, dict) and volume.get("bId")
                and not _rental_expired(volume, now)
            )
            if len(page) < page_size:
                break
            offset += page_size
        if unit_item_count < unit_count:
            raise RidiError(
                f"시리즈 권 목록이 일부만 반환됐습니다 (unit_id={unit_id}, "
                f"{unit_item_count}/{unit_count}권)."
            )
        for volume in unit_items:
            volume["_unitTitle"] = item.get("unitTitle", "")
        expanded_items.extend(unit_items)

    items = expanded_items
    if not items:
        return []
    ids = [str(item["bId"]) for item in items]
    metadata = {}
    for start in range(0, len(ids), 100):
        query = urllib.parse.urlencode({"b_ids": ",".join(ids[start:start + 100])})
        books = _request(f"{BOOK_API}/books?{query}", cookies)
        for book in books if isinstance(books, list) else []:
            if isinstance(book, dict) and book.get("id"):
                metadata[str(book["id"])] = book
    result = []
    for item in items:
        book_id = str(item["bId"])
        book = metadata.get(book_id, {})
        title = book.get("title", {})
        title = title.get("main", "") if isinstance(title, dict) else title
        title = str(title or item.get("_unitTitle") or book_id)
        authors = book.get("authors") or book.get("author") or book.get("creators") or []
        if isinstance(authors, dict):
            authors = [authors]
        if isinstance(authors, str):
            author = authors
        elif isinstance(authors, list):
            author = ", ".join(str(person.get("name") or person.get("main") or "") if isinstance(person, dict) else str(person) for person in authors if person)
        else:
            author = ""
        result.append((book_id, title, author))
    return result


def load_library_session(stop=None) -> tuple[list[tuple[str, str, str]], dict[str, str]]:
    cookies = browser_login(stop=stop)
    try:
        rows = fetch_library(cookies)
    except RidiError as exc:
        if exc.status not in {401, 403}:
            raise
        cookies = browser_login(force=True, stop=stop)
        rows = fetch_library(cookies)
    return rows, cookies


def load_library(stop=None) -> list[tuple[str, str, str]]:
    rows, _cookies = load_library_session(stop=stop)
    return rows


def _device_list(cookies: dict[str, str]) -> list[dict]:
    result = _request(f"{ACCOUNT}/api/user-devices/app", cookies)
    devices = result.get("userDevices", []) if isinstance(result, dict) else []
    return [item for item in devices if isinstance(item, dict) and item.get("id")]


def _authorize(device_id: str, cookies: dict[str, str], prompt: Callable[[str, list[str]], int | None]) -> None:
    answer = prompt("RIDI에 이 기기를 등록할까요? 계정 기기 한도에 포함될 수 있습니다.", ["취소", "등록"])
    if answer != 1:
        raise RidiError("기기 등록을 취소했습니다.")
    body = {"device_code": "PC", "device_id": device_id, "device_nick": "PC"}
    try:
        _request(f"{ACCOUNT}/api/user-devices", cookies, "POST", body)
        return
    except RidiError as exc:
        if exc.status != 406:
            raise
    devices = _device_list(cookies)
    if not devices:
        raise RidiError("RIDI에서 교체할 기기 목록을 가져오지 못했습니다.")
    labels = [f"{d.get('deviceNick') or '기기'} ({d.get('deviceCode') or 'PC'})" for d in devices]
    selected = prompt("교체할 기존 기기를 선택하세요. 해당 기기의 접근 권한이 이 PC로 옮겨집니다.", ["취소", *labels])
    if selected is None or selected <= 0 or selected > len(devices):
        raise RidiError("기기 교체를 취소했습니다.")
    device = devices[selected - 1]
    confirm = prompt(f"'{labels[selected - 1]}' 기기를 교체할까요?", ["취소", "교체"])
    if confirm != 1:
        raise RidiError("기기 교체를 취소했습니다.")
    _request(f"{ACCOUNT}/api/user-devices/{device['id']}/replace", cookies, "PUT", body)


def download_and_decrypt(
    preferred_rows: list[tuple[str, str, str]], device_id: str, output: pathlib.Path,
    *, webp_direct: bool, keep_images: bool, stop,
    on_progress, on_conversion_progress,
    prompt: Callable[[str, list[str]], int | None],
) -> tuple[int, int]:
    """Download, decrypt, then batch-convert the selected library items."""
    remote_rows, cookies = load_library_session(stop=stop)
    if preferred_rows:
        wanted = {row[0] for row in preferred_rows}
        rows = [row for row in remote_rows if row[0] in wanted]
    else:
        if not remote_rows:
            raise RidiError("RIDI 서재에서 책을 찾지 못했습니다.")
        rows = remote_rows
    if preferred_rows and not rows:
        raise RidiError("선택한 책을 RIDI 서재에서 찾지 못했습니다. 서재를 새로고침해 주세요.")

    if not rows:
        return 0, 0
    output.mkdir(parents=True, exist_ok=True)
    encrypted_dir = pathlib.Path.home() / "Downloads" / "ridi-encrypted"
    archive_by_id: dict[str, pathlib.Path] = {}
    errors: dict[str, Exception] = {}
    reused = 0
    for book_id, _title, _author in rows:
        cached = encrypted_dir / f"{book_id}.zip"
        if _has_archive_pair(cached):
            archive_by_id[book_id] = cached
            reused += 1
    on_progress(0.30 * reused / len(rows))

    missing = [row for row in rows if row[0] not in archive_by_id]
    completed_downloads = reused
    if missing and not stop.is_set():
        # Make the first request on its own so RIDI's device authorization
        # prompt is resolved before the remaining downloads run concurrently.
        first = missing.pop(0)
        book_id, title, _author = first
        try:
            try:
                archive_by_id[book_id] = _download(book_id, device_id, cookies, encrypted_dir, stop)
            except RidiError as exc:
                if exc.status != 401:
                    raise
                _authorize(device_id, cookies, prompt)
                archive_by_id[book_id] = _download(book_id, device_id, cookies, encrypted_dir, stop)
        except Exception as exc:
            errors[book_id] = exc
        completed_downloads += 1
        on_progress(0.30 * completed_downloads / len(rows))

    if missing and not stop.is_set():
        workers = min(4, len(missing), max(1, os.cpu_count() or 1))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ridi-download") as pool:
            future_rows = {
                pool.submit(_download, book_id, device_id, cookies, encrypted_dir, stop): (book_id, title)
                for book_id, title, _author in missing
            }
            for future in as_completed(future_rows):
                book_id, _title = future_rows[future]
                try:
                    archive_by_id[book_id] = future.result()
                except Exception as exc:
                    errors[book_id] = exc
                completed_downloads += 1
                on_progress(0.30 * completed_downloads / len(rows))

    if stop.is_set():
        return 0, len(errors)

    failures = 0
    aborted = False
    for book_id, title, _author in rows:
        if book_id not in errors:
            continue
        failures += 1
        if _is_expired_or_unavailable(errors[book_id]):
            continue
        decision = prompt(
            f"{title} 다운로드 중 오류가 발생했습니다.\n{errors[book_id]}",
            ["건너뛰기", "중단"],
        )
        if decision == 1:
            aborted = True
            break
    if aborted or stop.is_set():
        return 0, failures

    available = [row for row in rows if row[0] in archive_by_id]
    if not available:
        return 0, failures

    # Avoid title collisions between different RIDI IDs while keeping the
    # familiar series and volume names for the normal case.
    titles: dict[str, str] = {}
    used_titles: set[str] = set()
    for book_id, title, _author in available:
        chosen = title
        key = safe_folder_name(chosen).casefold()
        if key in used_titles:
            chosen = f"{title} ({book_id})"
            key = safe_folder_name(chosen).casefold()
        used_titles.add(key)
        titles[book_id] = chosen

    temporary = None
    if keep_images:
        image_root = output
    else:
        temporary = tempfile.TemporaryDirectory(prefix="ridi-images-", dir=output)
        image_root = pathlib.Path(temporary.name)

    try:
        extraction_progress = {book_id: 0.0 for book_id, _title, _author in available}
        progress_lock = threading.Lock()

        def extract_one(index, row):
            book_id, _title, _author = row
            final_title = titles[book_id]

            def on_page(_book_index, _book_total, _book_title, page, pages):
                with progress_lock:
                    extraction_progress[book_id] = max(
                        extraction_progress[book_id], page / max(pages, 1)
                    )
                    fraction = sum(extraction_progress.values()) / len(extraction_progress)
                on_progress(0.30 + 0.30 * fraction)

            done, failed = decrypt_archive_bundle(
                archive_by_id[book_id], device_id, image_root,
                create_formats=False, stop=stop, webp_direct=webp_direct,
                keep_images=True, on_progress=on_page, title_override=final_title,
            )
            with progress_lock:
                extraction_progress[book_id] = 1.0
                fraction = sum(extraction_progress.values()) / len(extraction_progress)
            on_progress(0.30 + 0.30 * fraction)
            return index, row, done, failed, image_root / safe_folder_name(final_title), None

        extracted = {}
        extraction_errors = {}
        workers = min(4, len(available), max(1, os.cpu_count() or 1))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ridi-decrypt") as pool:
            futures = {
                pool.submit(extract_one, index, row): row[0]
                for index, row in enumerate(available, 1)
            }
            for future in as_completed(futures):
                book_id = futures[future]
                try:
                    result = future.result()
                    extracted[book_id] = result
                except Exception as exc:
                    extraction_errors[book_id] = exc
                    with progress_lock:
                        extraction_progress[book_id] = 1.0
                        fraction = sum(extraction_progress.values()) / len(extraction_progress)
                    on_progress(0.30 + 0.30 * fraction)

        if stop.is_set():
            return 0, failures + len(extraction_errors)

        conversion_books = []
        row_by_id = {row[0]: row for row in available}
        for book_id, _title, _author in available:
            result = extracted.get(book_id)
            issue = extraction_errors.get(book_id)
            if result is not None:
                _index, _row, done, page_failures, _image_path, _unused = result
                if done:
                    issue = issue or (RuntimeError(f"이미지 {page_failures}장 복호화 실패") if page_failures else None)
                else:
                    issue = issue or RuntimeError("복호화된 이미지가 없습니다.")
            if issue is not None:
                failures += 1
                decision = prompt(
                    f"{row_by_id[book_id][1]} 복호화 중 오류가 발생했습니다.\n{issue}",
                    ["건너뛰기", "중단"],
                )
                if decision == 1:
                    aborted = True
                    break
                if result is None or not result[2] or (result and result[3]):
                    continue
            if result is None or not result[2]:
                continue
            final_title = titles[book_id]
            series = safe_folder_name(series_title(final_title))
            conversion_books.append({
                "id": book_id,
                "title": final_title,
                "input": result[4],
                "epub": output / "epub" / series / f"{safe_folder_name(final_title)}.epub",
                "pdf": output / "pdf" / series / f"{safe_folder_name(final_title)}.pdf",
            })

        if aborted or stop.is_set() or not conversion_books:
            return 0, failures

        from .ebook import create_books_formats

        try:
            converted, conversion_failures, stopped = create_books_formats(
                conversion_books,
                workers=min(8, len(conversion_books), max(1, os.cpu_count() or 1)),
                webp_direct=webp_direct,
                progress=on_conversion_progress,
                stop=stop,
            )
        except Exception as exc:
            prompt(f"EPUB/PDF 변환 오류가 발생했습니다.\n{exc}", ["건너뛰기", "중단"])
            return 0, failures + len(conversion_books)
        failures += len(conversion_failures)
        if conversion_failures and not stopped:
            titles_by_id = {book["id"]: book["title"] for book in conversion_books}
            for book_id in sorted(conversion_failures):
                decision = prompt(
                    f"{titles_by_id.get(book_id, book_id)} EPUB/PDF 변환에 실패했습니다.",
                    ["건너뛰기", "중단"],
                )
                if decision == 1:
                    break
        return len(converted), failures
    finally:
        if temporary is not None:
            temporary.cleanup()
