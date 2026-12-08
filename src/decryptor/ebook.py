"""Batch EPUB and PDF conversion through the Rust fastebook engine."""

import json
import os
import platform
import subprocess
import tempfile
import threading
from collections import defaultdict
from pathlib import Path
from typing import Callable, Optional

Progress = Optional[Callable[[float], None]]
Log = Optional[Callable[[str], None]]
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def _fastebook_binary() -> Path:
    binary_name = "fastebook.exe" if platform.system() == "Windows" else "fastebook"
    packaged = Path(__file__).parent / "bin" / binary_name
    if packaged.is_file():
        return packaged

    project_root = Path(__file__).resolve().parents[2]
    for profile in ("release", "debug"):
        candidate = project_root / "rust" / "fastebook" / "target" / profile / binary_name
        if candidate.is_file():
            return candidate

    raise FileNotFoundError(
        "fastebook 실행 파일을 찾을 수 없습니다. "
        "앱을 다시 빌드하거나 `cargo build --release --manifest-path rust/fastebook/Cargo.toml`을 실행하세요."
    )


def _image_count(folder: Path) -> int:
    return sum(
        1 for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
    )


def create_books_formats(
    books: list[dict[str, str | Path]],
    workers: int,
    webp_direct: bool = False,
    log: Log = None,
    progress: Progress = None,
    stop: Optional[threading.Event] = None,
) -> tuple[set[str], set[str], bool]:
    """Convert many books in one shared Rayon pool and stream per-page progress."""
    if not books:
        return set(), set(), bool(stop and stop.is_set())
    if stop is not None and stop.is_set():
        return set(), set(), True

    binary = _fastebook_binary()
    manifest_books = []
    page_counts: dict[str, int] = {}
    failed: set[str] = set()
    for book in books:
        book_id = str(book["id"])
        folder = Path(book["input"])
        pages = _image_count(folder)
        if pages == 0:
            failed.add(book_id)
            if log:
                log(f"변환할 이미지가 없습니다: {folder.name}")
            continue
        page_counts[book_id] = pages
        manifest_books.append(
            {
                "id": book_id,
                "title": str(book["title"]),
                "input": str(folder),
                "epub": str(Path(book["epub"])),
                "pdf": str(Path(book["pdf"])),
            }
        )
        Path(book["epub"]).parent.mkdir(parents=True, exist_ok=True)
        Path(book["pdf"]).parent.mkdir(parents=True, exist_ok=True)

    if not manifest_books:
        return set(), failed, bool(stop and stop.is_set())

    total_work = sum(page_counts.values()) * 3
    progress_by_stage: dict[tuple[str, str], int] = defaultdict(int)
    completed: set[str] = set()
    process_stopped = False
    last_progress = -1

    with tempfile.TemporaryDirectory(prefix="fastebook-") as temp_dir:
        manifest_path = Path(temp_dir) / "books.json"
        manifest_path.write_text(json.dumps(manifest_books, ensure_ascii=False), encoding="utf-8")
        command = [
            str(binary),
            "--batch-manifest",
            str(manifest_path),
            "--threads",
            str(max(1, workers)),
        ]
        if webp_direct:
            command.append("--webp-direct")

        environment = os.environ.copy()
        environment["RAYON_NUM_THREADS"] = str(max(1, workers))
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=environment,
        )
        assert process.stdout is not None
        for line in process.stdout:
            if stop is not None and stop.is_set():
                process_stopped = True
                process.terminate()
                break
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                if log:
                    log(line)
                continue

            event_type = event.get("event")
            book_id = str(event.get("id", ""))
            if event_type == "progress":
                stage = str(event.get("stage", ""))
                if book_id not in page_counts or stage not in {"load", "epub", "pdf"}:
                    continue
                key = (book_id, stage)
                progress_by_stage[key] = max(
                    progress_by_stage[key],
                    min(int(event.get("current", 0)), page_counts[book_id]),
                )
                if progress and total_work:
                    value = min(1000, sum(progress_by_stage.values()) * 1000 // total_work)
                    if value > last_progress:
                        last_progress = value
                        progress(value / 1000)
            elif event_type == "book_done":
                completed.add(book_id)
            elif event_type == "book_error":
                failed.add(book_id)
                message = str(event.get("message", "변환 실패"))
                if log:
                    log(f"{book_id} 변환 실패: {message}")
            elif event_type == "log" and log:
                log(str(event.get("message", "")))

        process.stdout.close()
        try:
            return_code = process.wait(timeout=5 if process_stopped else None)
        except subprocess.TimeoutExpired:
            process.kill()
            return_code = process.wait()

    if process_stopped:
        for book in books:
            if str(book["id"]) in completed:
                continue
            for key in ("epub", "pdf"):
                destination = Path(book[key])
                if destination.parent.exists():
                    partial = destination.with_name(f"{destination.name}.{process.pid}.tmp")
                    partial.unlink(missing_ok=True)
        return completed, failed, True
    if return_code:
        raise RuntimeError(f"fastebook 프로세스 종료 코드: {return_code}")

    expected = set(page_counts)
    failed.update(expected - completed - failed)
    for book in books:
        book_id = str(book["id"])
        if book_id in completed and (
            not Path(book["epub"]).is_file() or not Path(book["pdf"]).is_file()
        ):
            completed.remove(book_id)
            failed.add(book_id)
            if log:
                log(f"{book_id} EPUB/PDF 출력 파일을 확인할 수 없습니다")
    if progress and completed == expected:
        progress(1.0)
    return completed, failed, False
