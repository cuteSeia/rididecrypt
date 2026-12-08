use anyhow::{Context, Result, bail};
use fast_image_resize::{
    FilterType, PixelType, ResizeAlg, ResizeOptions, Resizer, images::Image as FirImage,
};
use image::{DynamicImage, GenericImageView};
use rayon::prelude::*;
use serde::Deserialize;
use serde_json::{Value, json};
use std::borrow::Cow;
use std::fmt::Write as FmtWrite;
use std::fs::{self, File};
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::{BufWriter, Cursor, Write};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::time::{Duration, Instant};
use turbojpeg::{Image as TjImage, PixelFormat, Subsamp, compress};
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipWriter};

static MAX_WIDTH: OnceLock<Option<u32>> = OnceLock::new();
static RESIZE_FILTER: OnceLock<FilterType> = OnceLock::new();
fn max_width() -> Option<u32> {
    *MAX_WIDTH.get_or_init(|| {
        std::env::var("FASTEBOOK_MAX_WIDTH")
            .ok()
            .and_then(|v| v.parse().ok())
            .filter(|v| *v > 0)
    })
}
fn book_identifier(title: &str) -> String {
    let mut hasher = DefaultHasher::new();
    title.hash(&mut hasher);
    format!("urn:fastebook:{:016x}", hasher.finish())
}
fn resize_filter() -> FilterType {
    *RESIZE_FILTER.get_or_init(|| {
        if std::env::var("FASTEBOOK_RESIZE_FILTER")
            .is_ok_and(|v| v.eq_ignore_ascii_case("lanczos3"))
        {
            FilterType::Lanczos3
        } else {
            FilterType::CatmullRom
        }
    })
}
const PDF_JPEG_QUALITY: i32 = 88;
static BUF_CAPACITY: OnceLock<usize> = OnceLock::new();
fn buffer_capacity() -> usize {
    *BUF_CAPACITY.get_or_init(|| {
        std::env::var("FASTEBOOK_IO_BUFFER")
            .ok()
            .and_then(|v| v.parse().ok())
            .map(|v: usize| v.clamp(8 * 1024, 32 * 1024 * 1024))
            .unwrap_or(4 * 1024 * 1024)
    })
}
const PDF_CHUNK_PAGES: usize = 8;

#[derive(Deserialize)]
struct BatchBook {
    id: String,
    title: String,
    input: PathBuf,
    epub: PathBuf,
    pdf: PathBuf,
}

fn emit_event(event: Value) {
    let stdout = std::io::stdout();
    let mut output = stdout.lock();
    let _ = writeln!(output, "{event}");
    let _ = output.flush();
}

fn emit_progress(id: &str, title: &str, stage: &str, current: usize, total: usize) {
    // Progress is streamed to the UI through a flushed pipe. Emitting once per
    // page makes small books spend a surprising amount of time synchronizing
    // stdout. Keep updates smooth while limiting the pipe traffic to ~24 ticks
    // per stage and still reporting the exact completion point.
    let interval = total.saturating_add(23) / 24;
    if current != total && (interval == 0 || current % interval != 0) {
        return;
    }
    emit_event(json!({
        "event": "progress",
        "id": id,
        "title": title,
        "stage": stage,
        "current": current,
        "total": total,
    }));
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum ImgFormat {
    Jpeg,
    Png,
    Webp,
    Gif,
    Bmp,
}
impl ImgFormat {
    fn from_ext(s: &str) -> Option<Self> {
        match s.to_ascii_lowercase().as_str() {
            "jpg" | "jpeg" => Some(Self::Jpeg),
            "png" => Some(Self::Png),
            "webp" => Some(Self::Webp),
            "gif" => Some(Self::Gif),
            "bmp" => Some(Self::Bmp),
            _ => None,
        }
    }
    fn ext(self) -> &'static str {
        match self {
            Self::Jpeg => "jpg",
            Self::Png => "png",
            Self::Webp => "webp",
            Self::Gif => "gif",
            Self::Bmp => "bmp",
        }
    }
    fn mime(self) -> &'static str {
        match self {
            Self::Jpeg => "image/jpeg",
            Self::Png => "image/png",
            Self::Webp => "image/webp",
            Self::Gif => "image/gif",
            Self::Bmp => "image/bmp",
        }
    }
}
struct PageImage {
    path: PathBuf,
    is_cover: bool,
    format: ImgFormat,
    width: u32,
    height: u32,
    payload: Vec<u8>,
}
impl PageImage {
    fn bytes(&self) -> &[u8] {
        &self.payload
    }
}

#[derive(Default)]
struct Timings {
    load: Duration,
    decode: AtomicU64,
    resize: AtomicU64,
    encode: AtomicU64,
}
fn add_duration(dst: &AtomicU64, d: Duration) {
    dst.fetch_add(d.as_nanos().min(u64::MAX as u128) as u64, Ordering::Relaxed);
}
fn nanos(n: u64) -> Duration {
    Duration::from_nanos(n)
}

fn escape_xml(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&apos;")
}
fn jpeg_from_rgb(rgb: &image::RgbImage, quality: i32) -> Result<Vec<u8>> {
    let tj = TjImage {
        pixels: rgb.as_raw().as_slice(),
        width: rgb.width() as usize,
        pitch: rgb.width() as usize * 3,
        height: rgb.height() as usize,
        format: PixelFormat::RGB,
    };
    Ok(compress(tj, quality, Subsamp::Sub2x2)?.to_vec())
}

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().is_some_and(|arg| arg == "--batch-manifest") {
        if args.len() < 2 {
            bail!(
                "사용법: fastebook --batch-manifest <manifest.json> [--webp-direct] [--threads N]"
            );
        }
        let manifest = File::open(&args[1]).context("변환 목록을 열 수 없습니다")?;
        let books: Vec<BatchBook> =
            serde_json::from_reader(manifest).context("변환 목록 JSON이 올바르지 않습니다")?;
        let mut webp_direct = false;
        let mut requested_threads = None;
        let mut index = 2;
        while index < args.len() {
            match args[index].as_str() {
                "--webp-direct" => webp_direct = true,
                "--threads" if index + 1 < args.len() => {
                    requested_threads = args[index + 1].parse::<usize>().ok().filter(|n| *n > 0);
                    if requested_threads.is_none() {
                        bail!("--threads 값은 양의 정수여야 합니다");
                    }
                    index += 1;
                }
                option => bail!("알 수 없는 옵션: {option}"),
            }
            index += 1;
        }
        let threads = initialize_rayon(requested_threads)?;
        let failed = AtomicUsize::new(0);
        books.par_iter().for_each(|book| {
            let result = process_book(
                &book.input,
                &book.epub,
                &book.pdf,
                &book.title,
                webp_direct,
                Some(&book.id),
            );
            match result {
                Ok(()) => emit_event(json!({"event": "book_done", "id": book.id})),
                Err(error) => {
                    failed.fetch_add(1, Ordering::Relaxed);
                    emit_event(json!({
                        "event": "book_error",
                        "id": book.id,
                        "message": format!("{error:#}"),
                    }));
                }
            }
        });
        emit_event(json!({
            "event": "batch_done",
            "books": books.len(),
            "failed": failed.load(Ordering::Relaxed),
            "threads": threads,
        }));
        return Ok(());
    }
    if args.first().is_some_and(|arg| arg == "--single") {
        if args.len() < 4 {
            bail!(
                "사용법: fastebook --single <이미지 폴더> <EPUB 경로> <PDF 경로> [--webp-direct] [--threads N]"
            );
        }
        let book_dir = Path::new(&args[1]);
        let epub_path = Path::new(&args[2]);
        let pdf_path = Path::new(&args[3]);
        let mut webp_direct = false;
        let mut requested_threads = None;
        let mut index = 4;
        while index < args.len() {
            match args[index].as_str() {
                "--webp-direct" => webp_direct = true,
                "--threads" if index + 1 < args.len() => {
                    requested_threads = args[index + 1].parse::<usize>().ok().filter(|n| *n > 0);
                    if requested_threads.is_none() {
                        bail!("--threads 값은 양의 정수여야 합니다");
                    }
                    index += 1;
                }
                option => bail!("알 수 없는 옵션: {option}"),
            }
            index += 1;
        }
        let rayon_threads = initialize_rayon(requested_threads)?;
        let title = book_dir.file_name().unwrap_or_default().to_string_lossy();
        process_book(book_dir, epub_path, pdf_path, &title, webp_direct, None)?;
        println!("[완료] {title} (Rayon {rayon_threads}개 스레드)");
        return Ok(());
    }
    if !args.is_empty() {
        bail!("단일 변환은 --single 옵션을 사용하세요");
    }
    let rayon_threads = initialize_rayon(None)?;
    let root = Path::new("./books");
    let out = Path::new("./output");
    fs::create_dir_all(root)?;
    fs::create_dir_all(out)?;
    let mut books: Vec<PathBuf> = fs::read_dir(root)?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| p.is_dir())
        .collect();
    books.sort();
    if books.is_empty() {
        println!("./books 폴더 안에 책 이미지가 담긴 하위 폴더를 넣어주세요.");
        return Ok(());
    }
    let resize_setting = max_width()
        .map(|width| format!("{}px", width))
        .unwrap_or_else(|| "원본 크기 유지".to_owned());
    println!(
        "총 {}권 변환 시작... (Rayon {}개 스레드, I/O 버퍼 {}KiB, 리사이즈 {}, 필터 {:?})",
        books.len(),
        rayon_threads,
        buffer_capacity() / 1024,
        resize_setting,
        resize_filter()
    );
    let started = Instant::now();
    let failures = AtomicUsize::new(0);
    books.par_iter().for_each(|dir| {
        let title = dir
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
            .into_owned();
        let epub_path = out.join(format!("{title}.epub"));
        let pdf_path = out.join(format!("{title}.pdf"));
        match process_book(dir, &epub_path, &pdf_path, &title, false, None) {
            Ok(()) => println!("[완료] {title}"),
            Err(e) => {
                failures.fetch_add(1, Ordering::Relaxed);
                eprintln!("[실패] {title}: {e:#}");
            }
        }
    });
    let failed = failures.load(Ordering::Relaxed);
    println!(
        "전체 작업: {:.2?}, 성공 {}권, 실패 {}권",
        started.elapsed(),
        books.len() - failed,
        failed
    );
    Ok(())
}

fn initialize_rayon(requested: Option<usize>) -> Result<usize> {
    let rayon_threads = requested.unwrap_or_else(|| {
        std::env::var("RAYON_NUM_THREADS")
            .ok()
            .and_then(|v| v.parse::<usize>().ok())
            .filter(|v| *v > 0)
            .unwrap_or_else(|| {
                std::thread::available_parallelism()
                    .map(|n| n.get().saturating_add(2))
                    .unwrap_or(12)
            })
    });
    rayon::ThreadPoolBuilder::new()
        .num_threads(rayon_threads)
        .build_global()?;
    Ok(rayon_threads)
}

fn process_book(
    book_dir: &Path,
    epub_path: &Path,
    pdf_path: &Path,
    title: &str,
    webp_direct: bool,
    progress_id: Option<&str>,
) -> Result<()> {
    let mut files: Vec<PathBuf> = fs::read_dir(book_dir)?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| {
            p.is_file()
                && p.extension()
                    .and_then(|e| e.to_str())
                    .and_then(ImgFormat::from_ext)
                    .is_some()
        })
        .collect();
    files.sort_by(|a, b| {
        let sa = a.file_stem().unwrap_or_default().to_string_lossy();
        let sb = b.file_stem().unwrap_or_default().to_string_lossy();
        let ca = sa == "!000";
        let cb = sb == "!000";
        if ca != cb {
            cb.cmp(&ca)
        } else {
            natord::compare(&sa, &sb)
        }
    });
    if files.is_empty() {
        if progress_id.is_some() {
            bail!(
                "책 폴더에 지원되는 이미지가 없습니다: {}",
                book_dir.display()
            );
        }
        return Ok(());
    }
    let mut timings = Timings::default();
    let load_start = Instant::now();
    let load_completed = AtomicUsize::new(0);
    let loaded: Vec<Result<PageImage>> = files
        .par_iter()
        .map(|path| {
            let page = load_page(path, webp_direct);
            if let Some(id) = progress_id {
                let current = load_completed.fetch_add(1, Ordering::Relaxed) + 1;
                emit_progress(id, title, "load", current, files.len());
            }
            page
        })
        .collect();
    let mut pages = Vec::with_capacity(loaded.len());
    for result in loaded {
        pages.push(result.with_context(|| format!("{} 페이지 로딩 실패", book_dir.display()))?);
    }
    timings.load = load_start.elapsed();
    let bytes_in: u64 = pages.iter().map(|p| p.payload.len() as u64).sum();
    if pages.is_empty() {
        return Ok(());
    }
    if let Some(parent) = epub_path.parent() {
        fs::create_dir_all(parent)?;
    }
    if let Some(parent) = pdf_path.parent() {
        fs::create_dir_all(parent)?;
    }
    let (epub_result, pdf_result) = rayon::join(
        || {
            let start = Instant::now();
            let result = build_epub_atomic(&epub_path, title, &pages, progress_id);
            (result, start.elapsed())
        },
        || {
            let start = Instant::now();
            let result = build_pdf_atomic(&pdf_path, &pages, &timings, title, progress_id);
            (result, start.elapsed())
        },
    );
    let (epub_result, epub_time) = epub_result;
    let (pdf_result, pdf_time) = pdf_result;
    epub_result?;
    pdf_result?;
    let bytes_out = fs::metadata(&epub_path)?.len() + fs::metadata(&pdf_path)?.len();
    let report = format!(
        "[측정] {title}: {}p | 로딩/헤더 {:.2?} | 디코딩 {:.2?} | 리사이즈 {:.2?} | JPEG 인코딩 {:.2?} | EPUB {:.2?} | PDF {:.2?} | 입력 {:.1}MiB | 출력 {:.1}MiB",
        pages.len(),
        timings.load,
        nanos(timings.decode.load(Ordering::Relaxed)),
        nanos(timings.resize.load(Ordering::Relaxed)),
        nanos(timings.encode.load(Ordering::Relaxed)),
        epub_time,
        pdf_time,
        bytes_in as f64 / 1048576.0,
        bytes_out as f64 / 1048576.0
    );
    if progress_id.is_some() {
        emit_event(json!({"event": "log", "message": report}));
    } else {
        println!("{report}");
    }
    Ok(())
}
fn load_page(path: &Path, webp_direct: bool) -> Result<PageImage> {
    let format = ImgFormat::from_ext(
        path.extension()
            .and_then(|e| e.to_str())
            .unwrap_or_default(),
    )
    .context("지원하지 않는 이미지 확장자")?;
    let payload = fs::read(path).with_context(|| format!("{} 읽기 실패", path.display()))?;
    let d = imagesize::blob_size(&payload)
        .with_context(|| format!("{} 이미지 헤더 오류", path.display()))?;
    let mut width = u32::try_from(d.width)?;
    let mut height = u32::try_from(d.height)?;
    if width == 0 || height == 0 {
        bail!("0 크기 이미지: {}", path.display());
    }
    let mut output_format = format;
    let mut output_payload = payload;
    if (format == ImgFormat::Webp && !webp_direct)
        || matches!(format, ImgFormat::Gif | ImgFormat::Bmp)
    {
        let decoded = image::load_from_memory(&output_payload)
            .with_context(|| format!("{} WebP 디코딩 실패", path.display()))?;
        width = decoded.width();
        height = decoded.height();
        if decoded.color().has_alpha() {
            let mut encoded = Cursor::new(Vec::new());
            decoded.write_to(&mut encoded, image::ImageFormat::Png)?;
            output_payload = encoded.into_inner();
            output_format = ImgFormat::Png;
        } else {
            output_payload = jpeg_from_rgb(&rgb_on_white(&decoded), 90)?;
            output_format = ImgFormat::Jpeg;
        }
    }
    Ok(PageImage {
        path: path.to_owned(),
        is_cover: path.file_stem().is_some_and(|s| s == "!000"),
        format: output_format,
        width,
        height,
        payload: output_payload,
    })
}
fn temp_path(path: &Path) -> PathBuf {
    let mut n = path.as_os_str().to_owned();
    n.push(format!(".{}.tmp", std::process::id()));
    PathBuf::from(n)
}
fn atomic_write<F>(path: &Path, write: F) -> Result<()>
where
    F: FnOnce(&Path) -> Result<()>,
{
    let tmp = temp_path(path);
    let _ = fs::remove_file(&tmp);
    let result = write(&tmp).and_then(|_| {
        fs::rename(&tmp, path).with_context(|| format!("{} 교체 실패", path.display()))
    });
    if result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    result
}

fn build_epub_atomic(
    path: &Path,
    title: &str,
    pages: &[PageImage],
    progress_id: Option<&str>,
) -> Result<()> {
    atomic_write(path, |tmp| build_epub(tmp, title, pages, progress_id))
}
fn build_epub(
    path: &Path,
    title: &str,
    pages: &[PageImage],
    progress_id: Option<&str>,
) -> Result<()> {
    let file = File::create(path)?;
    let mut zip = ZipWriter::new(BufWriter::with_capacity(buffer_capacity(), file));
    let stored = SimpleFileOptions::default().compression_method(CompressionMethod::Stored);
    zip.start_file("mimetype", stored)?;
    zip.write_all(b"application/epub+zip")?;
    zip.start_file("META-INF/container.xml", stored)?;
    zip.write_all(br#"<?xml version="1.0" encoding="UTF-8"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>"#)?;
    let mut manifest = String::with_capacity(pages.len() * 180);
    let mut spine = String::with_capacity(pages.len() * 32);
    let mut nav = String::with_capacity(pages.len() * 56);
    for (i, p) in pages.iter().enumerate() {
        let n = i + 1;
        let img = format!("img_{n:04}.{}", p.format.ext());
        let xhtml_name = format!("page_{n:04}.xhtml");
        zip.start_file(format!("OEBPS/images/{img}"), stored)?;
        zip.write_all(p.bytes())
            .with_context(|| format!("{} EPUB 이미지 쓰기 실패", p.path.display()))?;
        let xhtml = format!(
            r#"<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml"><head><title>Page {n}</title><meta name="viewport" content="width=device-width, initial-scale=1.0"/><style>html,body{{margin:0;padding:0;text-align:center}}img{{max-width:100%;max-height:100vh;object-fit:contain}}</style></head><body><img src="images/{img}" alt=""/></body></html>"#
        );
        zip.start_file(format!("OEBPS/{xhtml_name}"), stored)?;
        zip.write_all(xhtml.as_bytes())?;
        let cover = if p.is_cover {
            " properties=\"cover-image\""
        } else {
            ""
        };
        writeln!(
            manifest,
            "<item id=\"img_{n}\" href=\"images/{img}\" media-type=\"{}\"{cover}/>",
            p.format.mime()
        )?;
        writeln!(
            manifest,
            "<item id=\"page_{n}\" href=\"{xhtml_name}\" media-type=\"application/xhtml+xml\"/>"
        )?;
        writeln!(spine, "<itemref idref=\"page_{n}\"/>")?;
        writeln!(nav, "<li><a href=\"{xhtml_name}\">{n}</a></li>")?;
        if let Some(id) = progress_id {
            emit_progress(id, title, "epub", n, pages.len());
        }
    }
    let safe = escape_xml(title);
    let identifier = book_identifier(title);
    let opf = format!(
        r#"<?xml version="1.0" encoding="UTF-8"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{safe}</dc:title><dc:language>ko</dc:language><dc:identifier id="uid">{identifier}</dc:identifier></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>{manifest}</manifest><spine>{spine}</spine></package>"#
    );
    zip.start_file("OEBPS/nav.xhtml", stored)?;
    write!(
        zip,
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?><html xmlns=\"http://www.w3.org/1999/xhtml\" xmlns:epub=\"http://www.idpf.org/2007/ops\"><head><title>{safe}</title></head><body><nav epub:type=\"toc\"><h1>{safe}</h1><ol>{nav}</ol></nav></body></html>"
    )?;
    zip.start_file("OEBPS/content.opf", stored)?;
    zip.write_all(opf.as_bytes())?;
    zip.finish()?;
    Ok(())
}

struct OffsetWriter<W: Write> {
    inner: W,
    offset: u64,
}
impl<W: Write> Write for OffsetWriter<W> {
    fn write(&mut self, b: &[u8]) -> std::io::Result<usize> {
        let n = self.inner.write(b)?;
        self.offset += n as u64;
        Ok(n)
    }
    fn flush(&mut self) -> std::io::Result<()> {
        self.inner.flush()
    }
}
fn pdf_obj<W: Write>(
    w: &mut OffsetWriter<W>,
    id: usize,
    body: &[u8],
    offsets: &mut [u64],
) -> Result<()> {
    offsets[id] = w.offset;
    write!(w, "{id} 0 obj\n")?;
    w.write_all(body)?;
    w.write_all(b"\nendobj\n")?;
    Ok(())
}
fn pdf_stream<W: Write>(
    w: &mut OffsetWriter<W>,
    id: usize,
    dict: &str,
    data: &[u8],
    offsets: &mut [u64],
) -> Result<()> {
    offsets[id] = w.offset;
    write!(w, "{id} 0 obj\n{dict}\nstream\n")?;
    w.write_all(data)?;
    w.write_all(b"\nendstream\nendobj\n")?;
    Ok(())
}
fn build_pdf_atomic(
    path: &Path,
    pages: &[PageImage],
    t: &Timings,
    title: &str,
    progress_id: Option<&str>,
) -> Result<()> {
    atomic_write(path, |tmp| build_pdf(tmp, pages, t, title, progress_id))
}
fn build_pdf(
    path: &Path,
    pages: &[PageImage],
    t: &Timings,
    title: &str,
    progress_id: Option<&str>,
) -> Result<()> {
    let file = File::create(path)?;
    let buf = BufWriter::with_capacity(buffer_capacity(), file);
    let mut w = OffsetWriter {
        inner: buf,
        offset: 0,
    };
    w.write_all(b"%PDF-1.5\n%\xE2\xE3\xCF\xD3\n")?;
    let count = 2 + pages.len() * 3;
    let mut offsets = vec![0u64; count + 1];
    let kids = pages
        .iter()
        .enumerate()
        .map(|(i, _)| format!("{} 0 R", 5 + i * 3))
        .collect::<Vec<_>>()
        .join(" ");
    pdf_obj(
        &mut w,
        1,
        b"<< /Type /Catalog /Pages 2 0 R >>",
        &mut offsets,
    )?;
    pdf_obj(
        &mut w,
        2,
        format!("<< /Type /Pages /Kids [{kids}] /Count {} >>", pages.len()).as_bytes(),
        &mut offsets,
    )?;
    for (chunk_idx, chunk) in pages.chunks(PDF_CHUNK_PAGES).enumerate() {
        let prepared: Vec<Result<PreparedImage>> =
            chunk.par_iter().map(|p| prepare_pdf_image(p, t)).collect();
        for (local, result) in prepared.into_iter().enumerate() {
            let idx = chunk_idx * PDF_CHUNK_PAGES + local;
            let p = &pages[idx];
            let image = result.with_context(|| {
                format!(
                    "{} PDF 페이지 {} 이미지 처리 실패",
                    p.path.display(),
                    idx + 1
                )
            })?;
            let image_id = 3 + idx * 3;
            let content_id = image_id + 1;
            let page_id = image_id + 2;
            let image_dict = format!(
                "<< /Type /XObject /Subtype /Image /Width {} /Height {} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {} >>",
                image.width,
                image.height,
                image.bytes.len()
            );
            pdf_stream(&mut w, image_id, &image_dict, &image.bytes, &mut offsets)?;
            let content = format!(
                "q\n{} 0 0 {} 0 0 cm\n/Im1 Do\nQ\n",
                image.width, image.height
            );
            let content_dict = format!("<< /Length {} >>", content.len());
            pdf_stream(
                &mut w,
                content_id,
                &content_dict,
                content.as_bytes(),
                &mut offsets,
            )?;
            let page = format!(
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {} {}] /Resources << /XObject << /Im1 {image_id} 0 R >> >> /Contents {content_id} 0 R >>",
                image.width, image.height
            );
            pdf_obj(&mut w, page_id, page.as_bytes(), &mut offsets)?;
            if let Some(id) = progress_id {
                emit_progress(id, title, "pdf", idx + 1, pages.len());
            }
        }
    }
    let xref = w.offset;
    write!(w, "xref\n0 {}\n0000000000 65535 f \n", count + 1)?;
    for off in offsets.iter().skip(1) {
        write!(w, "{off:010} 00000 n \n")?;
    }
    write!(
        w,
        "trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n",
        count + 1
    )?;
    w.flush()?;
    Ok(())
}
struct PreparedImage<'a> {
    width: u32,
    height: u32,
    bytes: Cow<'a, [u8]>,
}
fn prepare_pdf_image<'a>(p: &'a PageImage, t: &Timings) -> Result<PreparedImage<'a>> {
    if p.format == ImgFormat::Jpeg && max_width().is_none_or(|limit| p.width <= limit) {
        return Ok(PreparedImage {
            width: p.width,
            height: p.height,
            bytes: Cow::Borrowed(p.bytes()),
        });
    }
    let start = Instant::now();
    let decoded = image::load_from_memory(p.bytes())
        .with_context(|| format!("{} 디코딩 실패", p.path.display()))?;
    add_duration(&t.decode, start.elapsed());
    let (width, height) = decoded.dimensions();
    let (rgb, out_w, out_h) = if let Some(limit) = max_width().filter(|limit| width > *limit) {
        let start = Instant::now();
        let rgb = resize_rgb(decoded, limit, resize_filter());
        add_duration(&t.resize, start.elapsed());
        (
            rgb,
            limit,
            ((height as u64 * limit as u64 / width as u64).max(1)) as u32,
        )
    } else {
        (rgb_on_white(&decoded), width, height)
    };
    let start = Instant::now();
    let bytes = jpeg_from_rgb(&rgb, PDF_JPEG_QUALITY)?;
    add_duration(&t.encode, start.elapsed());
    Ok(PreparedImage {
        width: out_w,
        height: out_h,
        bytes: Cow::Owned(bytes),
    })
}
fn resize_rgb(decoded: DynamicImage, width: u32, filter: FilterType) -> image::RgbImage {
    let (src_w, src_h) = decoded.dimensions();
    let dst_h = ((src_h as u64 * width as u64 / src_w as u64).max(1)) as u32;
    let src = rgb_on_white(&decoded);
    let src_fir = FirImage::from_vec_u8(src_w, src_h, src.into_raw(), PixelType::U8x3)
        .expect("valid RGB image");
    let mut dst = FirImage::new(width, dst_h, PixelType::U8x3);
    let mut resizer = Resizer::new();
    // Catmull-Rom is the default speed/quality balance; Lanczos3 is available for comparison.
    resizer
        .resize(
            &src_fir,
            &mut dst,
            Some(&ResizeOptions::new().resize_alg(ResizeAlg::Convolution(filter))),
        )
        .expect("valid resize");
    image::RgbImage::from_raw(width, dst_h, dst.into_vec()).expect("valid resized RGB image")
}

fn rgb_on_white(image: &DynamicImage) -> image::RgbImage {
    if !image.color().has_alpha() {
        return image.to_rgb8();
    }
    let rgba = image.to_rgba8();
    image::RgbImage::from_fn(rgba.width(), rgba.height(), |x, y| {
        let pixel = rgba.get_pixel(x, y).0;
        let alpha = u16::from(pixel[3]);
        let blend =
            |channel: u8| ((u16::from(channel) * alpha + 255 * (255 - alpha) + 127) / 255) as u8;
        image::Rgb([blend(pixel[0]), blend(pixel[1]), blend(pixel[2])])
    })
}
