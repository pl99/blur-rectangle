"""Check and install the utility's dependencies: ffmpeg/ffprobe and OpenCV.

ffmpeg is downloaded as a static build into ./bin next to this file (no admin rights,
system PATH is not modified); OpenCV is installed with pip into the current interpreter.

    python install_deps.py          # install whatever is missing
    python install_deps.py --check  # only report
"""

import argparse
import importlib
import io
import os
import platform
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable

BIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
TOOLS = ("ffmpeg", "ffprobe")
OPENCV_PACKAGE = "opencv-python"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Static builds that contain both ffmpeg and ffprobe.
WINDOWS_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
LINUX_URLS = {
    "x86_64": "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz",
    "aarch64": "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz",
}
MAC_URL = "https://evermeet.cx/ffmpeg/getrelease/{tool}/zip"  # one zip per tool, Intel build

Log = Callable[[str], None]


def use_local_bin() -> None:
    """Put ./bin first on PATH so `ffmpeg` resolves to the bundled build in this process
    and in every subprocess it starts. Safe to call repeatedly."""
    paths = os.environ.get("PATH", "").split(os.pathsep)
    if BIN_DIR not in paths:
        os.environ["PATH"] = os.pathsep.join([BIN_DIR, *paths])


def missing_tools() -> list[str]:
    use_local_bin()
    return [tool for tool in TOOLS if shutil.which(tool) is None]


def opencv_missing() -> bool:
    importlib.invalidate_caches()
    try:
        importlib.import_module("cv2")
    except ImportError:
        return True
    return False


def missing() -> list[str]:
    """Names of missing components, e.g. ['ffmpeg', 'ffprobe', 'opencv']."""
    return missing_tools() + (["opencv"] if opencv_missing() else [])


def install(log: Log = print) -> None:
    """Install every missing component. Raises RuntimeError with a readable message on failure."""
    tools = missing_tools()
    if tools:
        install_ffmpeg(tools, log)
    else:
        log("ffmpeg и ffprobe уже есть.")
    if opencv_missing():
        install_opencv(log)
    else:
        log("OpenCV уже установлен.")
    still = missing()
    if still:
        raise RuntimeError("После установки всё ещё не найдено: " + ", ".join(still))
    log("Все зависимости установлены.")


# ---------- ffmpeg ----------
def install_ffmpeg(tools: list[str], log: Log) -> None:
    system = platform.system()
    os.makedirs(BIN_DIR, exist_ok=True)
    if system == "Windows":
        extract_tools(download(WINDOWS_URL, log), tools, log)
    elif system == "Linux":
        url = LINUX_URLS.get(platform.machine().lower().replace("amd64", "x86_64")
                             .replace("arm64", "aarch64"))
        if not url:
            raise RuntimeError(f"Нет готовой сборки ffmpeg для {platform.machine()}. "
                               "Установите ffmpeg пакетным менеджером.")
        extract_tools(download(url, log), tools, log)
    elif system == "Darwin":
        for tool in tools:
            extract_tools(download(MAC_URL.format(tool=tool), log), [tool], log)
    else:
        raise RuntimeError(f"Автоустановка ffmpeg для {system} не поддерживается.")


def ssl_context() -> ssl.SSLContext:
    # The Windows certificate store Python uses can hold stale roots that fail current
    # Let's Encrypt chains; prefer the Mozilla bundle (certifi, or the copy vendored in pip).
    for module in ("certifi", "pip._vendor.certifi"):
        try:
            return ssl.create_default_context(cafile=importlib.import_module(module).where())
        except (ImportError, OSError):
            continue
    return ssl.create_default_context()


def download(url: str, log: Log) -> bytes:
    log(f"Скачивание {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(request, timeout=60, context=ssl_context()) as response:
            total = int(response.headers.get("Content-Length") or 0)
            buf = io.BytesIO()
            last_shown = -1
            while chunk := response.read(1 << 16):
                buf.write(chunk)
                if total:
                    percent = buf.tell() * 100 // total
                    if percent // 10 != last_shown // 10:  # report every 10%
                        last_shown = percent
                        log(f"  {percent}% ({buf.tell() >> 20} из {total >> 20} МБ)")
    except OSError as e:
        raise RuntimeError(f"Не удалось скачать {url}: {e}") from e
    return buf.getvalue()


def extract_tools(archive: bytes, tools: list[str], log: Log) -> None:
    """Copy the requested executables from a zip/tar archive into BIN_DIR."""
    suffix = ".exe" if os.name == "nt" else ""
    wanted = {tool + suffix: tool for tool in tools}
    found: set[str] = set()

    def save(name: str, data: bytes) -> None:
        target = os.path.join(BIN_DIR, name)
        # Write next to the target first so an interrupted copy never leaves a broken binary.
        fd, tmp = tempfile.mkstemp(dir=BIN_DIR)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o755)
        os.replace(tmp, target)
        found.add(name)
        log(f"Установлен {target}")

    if zipfile.is_zipfile(io.BytesIO(archive)):
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            for info in zf.infolist():
                name = os.path.basename(info.filename)
                if name in wanted and name not in found:
                    save(name, zf.read(info))
    else:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
            for member in tf.getmembers():
                name = os.path.basename(member.name)
                if member.isfile() and name in wanted and name not in found:
                    save(name, tf.extractfile(member).read())

    absent = set(wanted) - found
    if absent:
        raise RuntimeError("В архиве не найдено: " + ", ".join(sorted(absent)))


# ---------- OpenCV ----------
def install_opencv(log: Log) -> None:
    log(f"Установка {OPENCV_PACKAGE} через pip…")
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", OPENCV_PACKAGE]
    if sys.prefix == sys.base_prefix:
        # Outside a virtualenv install for the current user so admin rights are not needed.
        cmd.insert(4, "--user")
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               creationflags=NO_WINDOW)
    output = []
    for line in process.stdout:
        output.append(line)
        log("  " + line.rstrip())
    if process.wait() != 0:
        raise RuntimeError("pip не смог установить OpenCV:\n" + "".join(output[-15:]))
    # A fresh --user install may live in a site dir that did not exist at startup.
    import site
    user_site = site.getusersitepackages()
    if os.path.isdir(user_site) and user_site not in sys.path:
        sys.path.append(user_site)


def main() -> int:
    parser = argparse.ArgumentParser(description="Установка ffmpeg и OpenCV для утилиты.")
    parser.add_argument("--check", action="store_true", help="только проверить, ничего не ставить")
    args = parser.parse_args()

    absent = missing()
    if args.check:
        print("Не хватает: " + ", ".join(absent) if absent else "Все зависимости на месте.")
        return 1 if absent else 0
    try:
        install()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
