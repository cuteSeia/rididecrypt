# decryptor

받은 리디 책을 복호화해 EPUB과 PDF로 저장합니다.

macOS GUI는 Cocoa(PyObjC), Linux GUI는 Qt(PySide6)를 사용합니다. 복호화 결과는 `epub/<시리즈>/`와 `pdf/<시리즈>/`에 저장하며, `!000` 이미지는 표지로 사용합니다. 이미지 폴더 보존 여부는 앱에서 선택할 수 있습니다.

RIDI 클라우드에서 책을 골라 내려받고 바로 복호화합니다. 소스 실행 시 Chromium 설치가 필요하며, macOS 앱에는 포함됩니다.

```bash
uv run playwright install chromium
```

```bash
uv sync
cargo build --release --manifest-path rust/fastebook/Cargo.toml
uv run decryptor
```

macOS 앱을 패키징하려면 실행합니다.

```bash
./scripts/build_macos.sh
```

결과물은 `dist/RidiDecryptor.app`입니다.

Linux에서는 해당 시스템에서 실행합니다.

```bash
./build.sh
```

처음 실행할 때 sudo 권한으로 빌드 패키지와 uv, Rust, Chromium을 설치합니다.

결과물은 Chromium을 포함한 단일 실행 파일 `dist/RidiDecryptor`입니다.
