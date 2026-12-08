"""Decrypt Ridibooks books into title-named folders."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from pathlib import PurePosixPath
from typing import Callable, Optional

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HEADER_SIZE = 256
SIGNATURE = 1684108385  # b"data"
VERSION_OFFSET = 4
STORE_NAME_OFFSET = 8
STORE_NAME_LEN_OFFSET = 72
CHECKSUM_OFFSET = 108
CHECKSUM_LEN = 40
MAX_VERSION = 4

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
Log = Callable[[str], None]
Progress = Callable[[int, int, str, int, int], None]


def content_key(book_id: str, user_idx: str) -> bytes:
    digest = hashlib.sha1(f"{book_id}-{user_idx}".encode("utf-8")).hexdigest()
    return digest[2:18].encode("ascii")


def decrypt_book_meta(data: bytes, user_idx: str) -> dict:
    if len(data) < HEADER_SIZE or (len(data) - HEADER_SIZE) % 16 != 0:
        raise ValueError(f"invalid BOOK_META size: {len(data)}")

    signature = int.from_bytes(data[0:4], "big")
    if signature != SIGNATURE:
        raise ValueError("invalid BOOK_META signature")

    version = int.from_bytes(data[VERSION_OFFSET:VERSION_OFFSET + 4], "big")
    if version == 0 or version > MAX_VERSION:
        raise ValueError(f"unsupported BOOK_META version: {version}")

    name_len = int.from_bytes(data[STORE_NAME_LEN_OFFSET:STORE_NAME_LEN_OFFSET + 2], "big")
    if name_len < 1 or STORE_NAME_OFFSET + name_len > STORE_NAME_LEN_OFFSET:
        raise ValueError(f"invalid store name length: {name_len}")

    payload = data[HEADER_SIZE:]
    checksum = data[CHECKSUM_OFFSET:CHECKSUM_OFFSET + CHECKSUM_LEN].decode("ascii")
    if checksum != hashlib.sha1(payload).hexdigest():
        raise ValueError("checksum mismatch")

    book_id = data[STORE_NAME_OFFSET:STORE_NAME_OFFSET + name_len].decode("utf-8")
    cipher = Cipher(algorithms.AES(content_key(book_id, user_idx)), modes.ECB())
    decryptor = cipher.decryptor()
    plain = decryptor.update(payload) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    plain = unpadder.update(plain) + unpadder.finalize()
    return json.loads(plain.decode("utf-8"))


def book_title(meta: dict) -> str:
    data = meta.get("data")
    title = data.get("title") if isinstance(data, dict) else None
    if isinstance(title, dict):
        main = title.get("main")
        if isinstance(main, str) and main.strip():
            return main.strip()
    if isinstance(title, str) and title.strip():
        return title.strip()
    raise ValueError("BOOK_META에 제목이 없습니다")


def book_author(meta: dict) -> str:
    data = meta.get("data")
    if not isinstance(data, dict):
        return ""
    value = next((data.get(key) for key in ("author", "authors", "writer", "creators") if data.get(key)), None)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, list):
        names = []
        for person in value:
            if isinstance(person, str):
                name = person.strip()
            elif isinstance(person, dict):
                name = next((person.get(key) for key in ("name", "main", "display_name", "label") if person.get(key)), "")
                if not isinstance(name, str):
                    name = ""
                name = name.strip()
            else:
                name = ""
            if name and name not in names:
                names.append(name)
        return ", ".join(names)
    return ""


def image_key(device_id: str) -> bytes:
    device_id = device_id.strip()
    if len(device_id) != 36:
        raise ValueError(f"Device ID는 36자여야 합니다 (현재 {len(device_id)}자)")
    key = device_id[2:18].encode("utf-8")
    if len(key) != 16:
        raise ValueError("이미지 키가 16바이트가 아닙니다")
    return key


def decrypt_image(data: bytes, key: bytes) -> bytes:
    if len(data) < 32:
        raise ValueError("데이터가 너무 작습니다")
    iv, ciphertext = data[:16], data[16:]
    if len(ciphertext) % 16 != 0:
        ciphertext = ciphertext[: len(ciphertext) - (len(ciphertext) % 16)]
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


def decrypt_encrypted_blob(data: bytes, key: bytes) -> bytes:
    if len(data) < 32 or len(data[16:]) % 16:
        raise ValueError("암호화된 데이터 형식이 올바르지 않습니다")
    cipher = Cipher(algorithms.AES(key), modes.CBC(data[:16]))
    decryptor = cipher.decryptor()
    plaintext = decryptor.update(data[16:]) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(plaintext) + unpadder.finalize()


def archive_book_key(dat: bytes, device_id: str) -> bytes:
    device_key = device_id.strip().encode("utf-8")[:16]
    if len(device_key) != 16:
        raise ValueError("Device ID를 확인해주세요")
    if len(dat) < 32 or len(dat[16:]) % 16:
        raise ValueError(".dat 파일 형식이 올바르지 않습니다")
    cipher = Cipher(algorithms.AES(device_key), modes.CBC(dat[:16]))
    decryptor = cipher.decryptor()
    plaintext = decryptor.update(dat[16:]) + decryptor.finalize()
    key = plaintext[2:18]
    if len(key) != 16:
        raise ValueError(".dat에서 책 키를 읽지 못했습니다")
    return key


def looks_like_image(data: bytes) -> bool:
    if data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM")):
        return True
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def library_dir(user_idx: str) -> Path:
    user_idx = user_idx.strip().lstrip("_")
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Ridibooks/library" / f"_{user_idx}"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        if not appdata:
            raise ValueError("APPDATA 환경변수를 찾을 수 없습니다")
        return Path(appdata) / "Ridibooks/library" / f"_{user_idx}"
    raise NotImplementedError("이 OS는 기본 라이브러리 경로를 지원하지 않습니다")


def book_meta_dir(user_idx: str) -> Path:
    user_idx = user_idx.strip().lstrip("_")
    if sys.platform == "darwin":
        base = Path.home() / "Library/Application Support/Ridibooks/datastores/user"
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        if not appdata:
            raise ValueError("APPDATA 환경변수를 찾을 수 없습니다")
        base = Path(appdata) / "Ridibooks/datastores/user"
    else:
        raise NotImplementedError("이 OS는 기본 BOOK_META 경로를 지원하지 않습니다")
    return base / f"_{user_idx}" / "BOOK_META"


def safe_folder_name(title: str) -> str:
    if sys.platform == "win32":
        name = INVALID_NAME.sub(" ", title)
    else:
        name = title.replace("/", " ").replace(":", " ")
        name = re.sub(r"[\x00-\x1f]", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:120] or "untitled"


def series_title(title: str) -> str:
    """Remove a trailing Korean volume marker to group books by series."""
    series = re.sub(r"\s*\d+\s*권(?:\s*[\[(（【].*?[\])）】])?\s*$", "", title).strip()
    return series or title


def book_folders(library: Path) -> list:
    if not library.is_dir():
        raise FileNotFoundError(f"라이브러리가 없습니다: {library}")
    folders = []
    for entry in sorted(library.iterdir()):
        if entry.is_dir() and not entry.name.startswith(".") and any(entry.glob("*.zip")):
            folders.append(entry)
    return folders


def book_zip(folder: Path) -> Path:
    exact = folder / f"{folder.name}.zip"
    if exact.is_file():
        return exact
    zips = sorted(path for path in folder.glob("*.zip") if path.is_file())
    if not zips:
        raise FileNotFoundError(f"ZIP 파일이 없습니다: {folder}")
    return zips[0]


def title_for_book(book_id: str, meta_dir: Path, user_idx: str) -> str:
    meta_path = meta_dir / book_id
    if not meta_path.is_file():
        raise FileNotFoundError(meta_path)
    return book_title(decrypt_book_meta(meta_path.read_bytes(), user_idx))


def list_books(
    user_idx: str,
    library: Optional[Path] = None,
    meta: Optional[Path] = None,
    include_author: bool = False,
) -> list:
    user_idx = user_idx.strip().lstrip("_")
    library = (library or library_dir(user_idx)).expanduser()
    meta = (meta or book_meta_dir(user_idx)).expanduser()
    rows = []
    for folder in book_folders(library):
        try:
            book_meta = decrypt_book_meta((meta / folder.name).read_bytes(), user_idx)
            title = book_title(book_meta)
            author = book_author(book_meta)
        except Exception:
            title = folder.name
            author = ""
        rows.append((folder.name, title, author) if include_author else (folder.name, title))
    return rows


def decrypt_book(
    folder: Path,
    key: bytes,
    dest: Path,
    log: Optional[Log] = None,
    on_page: Optional[Callable[[int, int], None]] = None,
    stop: Optional[threading.Event] = None,
    workers: Optional[int] = None,
) -> tuple:
    archive = book_zip(folder)
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zipped:
        images = [
            info for info in zipped.infolist()
            if not info.is_dir() and Path(info.filename).suffix.lower() in IMAGE_SUFFIXES
        ]
    images.sort(key=lambda info: Path(info.filename).name)
    total = len(images)
    worker_count = min(workers or 4, max(1, os.cpu_count() or 1), max(total, 1))
    reader_local = threading.local()
    readers = []
    readers_lock = threading.Lock()
    name_locks = {}
    for info in images:
        name = Path(info.filename).name
        name_locks.setdefault(name, threading.Lock())

    def init_reader() -> None:
        reader = zipfile.ZipFile(archive)
        reader_local.zip = reader
        with readers_lock:
            readers.append(reader)

    def decrypt_one(info: zipfile.ZipInfo) -> tuple[str, Optional[Exception]]:
        if stop is not None and stop.is_set():
            return Path(info.filename).name, None
        name = Path(info.filename).name
        try:
            plain = decrypt_image(reader_local.zip.read(info), key)
            if not looks_like_image(plain):
                raise ValueError("이미지 시그니처가 아닙니다")
            with name_locks[name]:
                (dest / name).write_bytes(plain)
            return name, None
        except Exception as exc:
            return name, exc

    success = fail = completed = 0
    try:
        with ThreadPoolExecutor(max_workers=worker_count, initializer=init_reader) as executor:
            futures = [executor.submit(decrypt_one, info) for info in images]
            for future in as_completed(futures):
                if stop is not None and stop.is_set():
                    break
                name, error = future.result()
                completed += 1
                if error is None:
                    success += 1
                else:
                    fail += 1
                    if log:
                        log(f"실패 {name}: {error}")
                if on_page:
                    on_page(completed, total)
    finally:
        for reader in readers:
            reader.close()
    return success, fail


def decrypt_library(
    device_id: str,
    user_idx: str,
    output: Path,
    library: Optional[Path] = None,
    meta: Optional[Path] = None,
    book_id: Optional[str] = None,
    log: Optional[Log] = None,
    on_progress: Optional[Progress] = None,
    on_status: Optional[Callable[[str], None]] = None,
    create_formats: bool = False,
    stop: Optional[threading.Event] = None,
    webp_direct: bool = False,
    book_ids: Optional[list[str]] = None,
    keep_images: bool = False,
    on_conversion_progress: Optional[Callable[[float], None]] = None,
) -> tuple:
    user_idx = user_idx.strip().lstrip("_")
    if not user_idx:
        raise ValueError("User Index를 입력해주세요")
    key = image_key(device_id)
    library = (library or library_dir(user_idx)).expanduser()
    meta = (meta or book_meta_dir(user_idx)).expanduser()
    output = output.expanduser()
    output.mkdir(parents=True, exist_ok=True)

    folders = book_folders(library)
    if book_ids is not None:
        selected_ids = set(book_ids)
        folders = [folder for folder in folders if folder.name in selected_ids]
    elif book_id:
        folders = [folder for folder in folders if folder.name == book_id]
    if not folders:
        raise FileNotFoundError("복호화할 책이 없습니다")

    if log:
        log(f"저장 폴더  {output}")

    total = len(folders)
    used = set()
    tasks = []
    for index, folder in enumerate(folders, 1):
        current_id = folder.name
        try:
            title = title_for_book(current_id, meta, user_idx)
        except Exception as exc:
            title = current_id
            if log:
                log(f"{current_id} 제목을 읽지 못했습니다. {exc}")
        name = safe_folder_name(title)
        if name.casefold() in used:
            name = safe_folder_name(f"{title} ({current_id})")
        used.add(name.casefold())
        dest = output / name

        tasks.append((index, folder, title, dest))

    book_workers = min(8, max(1, (os.cpu_count() or 1) // 2), len(tasks))
    page_workers = max(1, min(4, (os.cpu_count() or 1) // book_workers))

    def decrypt_task(task: tuple) -> tuple:
        index, folder, title, dest = task
        if stop is not None and stop.is_set():
            return index, folder, title, dest, "stopped", 0, 0
        if log:
            log(f"{index}/{total}  {title}")

        def on_page(page: int, pages: int) -> None:
            if not on_progress:
                return
            on_progress(index, total, title, page, pages)

        try:
            success, page_failures = decrypt_book(folder, key, dest, log, on_page, stop, page_workers)
        except Exception as exc:
            if log:
                log(f"실패  {title}: {exc}")
            return index, folder, title, dest, "failed", 0, 0

        if stop is not None and stop.is_set():
            if log:
                log(f"중지 요청으로 {title}의 EPUB/PDF 생성을 건너뜁니다")
            return index, folder, title, dest, "stopped", success, page_failures
        if log:
            log(f"      {dest.name}  ·  {success}장")
            if page_failures:
                log(f"      실패 {page_failures}장")

        return index, folder, title, dest, "ready", success, page_failures

    results = {}
    with ThreadPoolExecutor(max_workers=book_workers) as executor:
        futures = [executor.submit(decrypt_task, task) for task in tasks]
        for future in as_completed(futures):
            result = future.result()
            results[result[1].name] = result

    decryption_failures = sum(result[4] == "failed" for result in results.values())
    if not create_formats:
        done = sum(result[4] == "ready" for result in results.values())
        if stop is not None and stop.is_set() and log:
            log("중지했습니다")
        return done, decryption_failures

    ready = [result for result in results.values() if result[4] == "ready"]
    if not ready or (stop is not None and stop.is_set()):
        if stop is not None and stop.is_set() and log:
            log("중지했습니다")
        return 0, decryption_failures

    from .ebook import create_books_formats

    conversion_books = []
    for index, folder, title, dest, _status, _pages, _page_failures in ready:
        series_folder = safe_folder_name(series_title(title))
        conversion_books.append(
            {
                "id": folder.name,
                "title": title,
                "input": dest,
                "epub": output / "epub" / series_folder / f"{dest.name}.epub",
                "pdf": output / "pdf" / series_folder / f"{dest.name}.pdf",
            }
        )

    if on_status:
        on_status("EPUB/PDF 변환 중")
    if on_conversion_progress:
        on_conversion_progress(0.0)
    try:
        converted, conversion_failures, stopped = create_books_formats(
            conversion_books,
            workers=max(1, (os.cpu_count() or 1) + 2),
            webp_direct=webp_direct,
            log=log,
            progress=on_conversion_progress,
            stop=stop,
        )
    except Exception as exc:
        converted = set()
        conversion_failures = {str(book["id"]) for book in conversion_books}
        stopped = False
        if log:
            log(f"EPUB/PDF 변환 실행 실패: {exc}")

    done = len(converted)
    failed = decryption_failures + len(conversion_failures)
    if not keep_images:
        for book_id in converted:
            result = results[book_id]
            dest = result[3]
            try:
                shutil.rmtree(dest)
                if log:
                    log(f"      이미지 폴더 삭제됨  {dest.name}")
            except Exception as exc:
                done -= 1
                failed += 1
                if log:
                    log(f"      이미지 폴더 삭제 실패: {exc}")
    if (stopped or (stop is not None and stop.is_set())) and log:
        log("중지했습니다")
    return done, failed


def decrypt_archive_bundle(
    archive_path: Path,
    device_id: str,
    output: Path,
    create_formats: bool = True,
    stop: Optional[threading.Event] = None,
    webp_direct: bool = False,
    keep_images: bool = False,
    on_progress: Optional[Progress] = None,
    on_conversion_progress: Optional[Callable[[float], None]] = None,
    log: Optional[Log] = None,
    title_override: Optional[str] = None,
) -> tuple[int, int]:
    """Decrypt a standalone Ridi bundle containing matching <id>.dat and <id>.zip."""
    archive_path = Path(archive_path).expanduser()
    output = Path(output).expanduser()
    if not archive_path.is_file():
        raise FileNotFoundError(f"ZIP 파일이 없습니다: {archive_path}")
    output.mkdir(parents=True, exist_ok=True)

    try:
        with zipfile.ZipFile(archive_path) as outer:
            entries = [item for item in outer.infolist() if not item.is_dir()]
            by_name: dict[str, list[zipfile.ZipInfo]] = {}
            for item in entries:
                by_name.setdefault(PurePosixPath(item.filename).name, []).append(item)
            pairs = []
            for name, dat_entries in by_name.items():
                if not name.lower().endswith(".dat"):
                    continue
                book_id = name[:-4]
                zip_entries = by_name.get(f"{book_id}.zip", []) or by_name.get(f"{book_id}.ZIP", [])
                if len(dat_entries) == 1 and len(zip_entries) == 1:
                    pairs.append((book_id, dat_entries[0], zip_entries[0]))
            if len(pairs) != 1:
                raise ValueError("ZIP 안에서 같은 ID의 .dat 파일과 .zip 파일 한 쌍을 찾지 못했습니다")
            book_id, dat_entry, book_entry = pairs[0]
            if dat_entry.file_size > 16 * 1024 * 1024:
                raise ValueError(".dat 파일이 예상보다 큽니다")
            dat = outer.read(dat_entry)
            encrypted_book = outer.read(book_entry)
    except zipfile.BadZipFile as exc:
        raise ValueError("올바른 ZIP 파일이 아닙니다") from exc

    key = archive_book_key(dat, device_id)
    if encrypted_book.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        book_zip_bytes = encrypted_book
    else:
        book_zip_bytes = decrypt_encrypted_blob(encrypted_book, key)
    image_entries: list[zipfile.ZipInfo] = []
    with zipfile.ZipFile(io.BytesIO(book_zip_bytes)) as book_zip_file:
        for item in book_zip_file.infolist():
            path = PurePosixPath(item.filename)
            if item.is_dir() or path.name == "zzzzzzzzzz":
                continue
            if path.is_absolute() or ".." in path.parts:
                continue
            if path.suffix.lower() in IMAGE_SUFFIXES:
                image_entries.append(item)
        if not image_entries:
            raise ValueError("내부 ZIP에서 이미지 파일을 찾지 못했습니다")
        image_entries.sort(
            key=lambda item: [
                (0, int(part)) if part.isdigit() else (1, part.casefold())
                for part in re.split(r"(\d+)", PurePosixPath(item.filename).name)
            ]
        )

        title = title_override or archive_path.stem or book_id
        image_folder = None
        temporary = None
        if keep_images:
            image_folder = output / safe_folder_name(title)
            if image_folder.exists():
                if image_folder.is_dir() and not image_folder.is_symlink():
                    shutil.rmtree(image_folder)
                else:
                    image_folder.unlink()
            image_folder.mkdir(parents=True, exist_ok=False)
        else:
            temporary = tempfile.TemporaryDirectory(prefix="ridi-archive-", dir=output)
            image_folder = Path(temporary.name)

        try:
            total = len(image_entries)
            successful = 0
            failures = 0
            for page, item in enumerate(image_entries, 1):
                if stop is not None and stop.is_set():
                    break
                try:
                    image = decrypt_encrypted_blob(book_zip_file.read(item), key)
                    if not looks_like_image(image):
                        raise ValueError("이미지 파일 형식이 아닙니다")
                    filename = PurePosixPath(item.filename).name
                    (image_folder / filename).write_bytes(image)
                    successful += 1
                except Exception as exc:
                    failures += 1
                    if log:
                        log(f"실패 {PurePosixPath(item.filename).name}: {exc}")
                if on_progress:
                    on_progress(1, 1, title, page, total)

            if stop is not None and stop.is_set():
                return 0, failures
            if successful == 0:
                if keep_images:
                    image_folder.rmdir()
                raise ValueError("복호화된 이미지가 없습니다. Device ID를 확인해주세요")
            if failures and log:
                log(f"이미지 {successful}장 복호화, {failures}장 실패")

            if create_formats:
                from .ebook import create_books_formats

                series = safe_folder_name(series_title(title))
                converted, format_failures, stopped = create_books_formats(
                    [
                        {
                            "id": book_id,
                            "title": title,
                            "input": image_folder,
                            "epub": output / "epub" / series / f"{safe_folder_name(title)}.epub",
                            "pdf": output / "pdf" / series / f"{safe_folder_name(title)}.pdf",
                        }
                    ],
                    workers=max(1, os.cpu_count() or 1),
                    webp_direct=webp_direct,
                    log=log,
                    progress=on_conversion_progress,
                    stop=stop,
                )
                if stopped or (stop is not None and stop.is_set()):
                    return 0, failures + len(format_failures)
                if book_id not in converted:
                    return 0, failures + max(1, len(format_failures))
                return 1, failures
            return 1, failures
        finally:
            if temporary is not None:
                temporary.cleanup()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Decrypt a Ridibooks library into title-named folders")
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--user-idx", required=True)
    parser.add_argument("-o", "--output", required=True, type=Path)
    parser.add_argument("--book", help="Decrypt only this book id")
    args = parser.parse_args(argv)
    try:
        done, failed = decrypt_library(
            args.device_id,
            args.user_idx,
            args.output,
            book_id=args.book,
            log=print,
        )
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"완료  성공 {done}권  실패 {failed}권")
    return 1 if failed else 0
