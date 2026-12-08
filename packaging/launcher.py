import os
import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    if sys.platform == "darwin":
        browser_dir = Path(sys.executable).resolve().parents[1] / "Resources" / "ms-playwright"
    else:
        browser_dir = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent)) / "ms-playwright"
    if browser_dir.is_dir():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_dir)

from decryptor import main


if __name__ == "__main__":
    main()
