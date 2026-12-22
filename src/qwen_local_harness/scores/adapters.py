"""Trusted local executables and fixed, bounded conversion jobs."""

import hashlib
import importlib.util
import itertools
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

from .. import procs
from . import compare
from .assembly import read_book
from .music import Problem, members, require


def safe(path):
    path = Path(path)
    require(
        path.is_absolute()
        and not str(path).startswith(("\\\\", "//"))
        and ":" not in str(path)[2:]
        and path.resolve() == path,
        "リンクや共有フォルダーは使用できません",
    )
    if os.name == "nt":
        import ctypes

        require(ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3, "ローカルディスクを指定してください")
    return path


def discover(tool):
    found = {}
    if os.name != "nt":
        return found
    import winreg

    exe = "Audiveris.exe" if tool == "audiveris" else "MuseScore*.exe"
    pattern = r"Audiveris\.exe" if tool == "audiveris" else r"MuseScore\d*\.exe"
    paths = []
    override = os.environ.get("QWEN_SCORE_" + tool.upper())
    if override:
        paths.append(Path(override))
    roots = [
        Path(os.environ[k]) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if k in os.environ
    ]
    dirs = [Path(p) for p in os.get_exec_path()]
    for root in roots:
        dirs += [root / "QwenLocal/Audiveris", root / "Audiveris", root / "Programs/Audiveris"]
        dirs.extend(root.glob("MuseScore*/bin"))
        dirs.extend(root.glob("Programs/MuseScore*/bin"))
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall") as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, i)) as sub:
                            if str(winreg.QueryValueEx(sub, "DisplayName")[0]).lower().startswith(tool):
                                location = Path(winreg.QueryValueEx(sub, "InstallLocation")[0])
                                dirs.extend([location, location / "bin"])
                    except OSError:
                        continue
        except OSError:
            continue
    for folder in dict.fromkeys(dirs):
        try:
            paths.extend(safe(folder).glob(exe))
        except (OSError, ValueError):
            continue
    for path in paths:
        try:
            if re.fullmatch(pattern, path.name, re.IGNORECASE) and safe(path).is_file():
                key = hashlib.sha256(str(path).encode()).hexdigest()[:16]
                found[key] = path
        except (OSError, ValueError):
            continue
    return found


def executable(tool, choices):
    options = discover(tool)
    key = choices.get(tool) or next(iter(options), None)
    require(key in options, tool + " が見つかりません。添付欄で再診断してください")
    return options[key]


def diagnose():
    result = {"pdf": importlib.util.find_spec("pypdfium2") is not None}
    for tool in ("audiveris", "musescore"):
        result[tool] = []
        for key, path in discover(tool).items():
            try:
                opt = "-" if tool == "audiveris" else "--"
                version = procs.check_output(
                    [str(path), opt + "version"], stderr=subprocess.STDOUT, timeout=15
                )
                number = re.search(rb"\d+\.\d+(?:\.\d+)?", version)[0].decode()
                label = f"{path.name} {number} · {key[:5]}"
            except (OSError, TypeError, subprocess.SubprocessError):
                label = path.name + " 版を確認できません"
            result[tool].append({"id": key, "label": label})
    return result


def run(argv, cwd, check, timeout=120):
    """Contain converters only. Suspend on Windows until the process tree belongs to our Job."""
    check()
    deadline = time.monotonic() + timeout
    if os.name == "nt":
        import win32event
        import win32job
        import win32process

        proc = thread = None
        job = win32job.CreateJobObject(None, "")
        try:
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] = (
                win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
            )
            info["JobMemoryLimit"] = 4 << 30
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
            proc, thread, *_ = win32process.CreateProcess(
                str(argv[0]),
                subprocess.list2cmdline(argv),
                None,
                None,
                False,
                procs.creationflags(4),
                None,
                str(cwd),
                win32process.STARTUPINFO(),
            )
            try:
                win32job.AssignProcessToJobObject(job, proc)
                win32process.ResumeThread(thread)
            except Exception:
                win32process.TerminateProcess(proc, 1)
                raise
            while win32event.WaitForSingleObject(proc, 150):
                check()
                require(time.monotonic() < deadline, "変換がタイムアウトしました")
            code = win32process.GetExitCodeProcess(proc)
        finally:
            job.Close()
            # KILL_ON_JOB_CLOSE is asynchronous. Do not return to temporary
            # directory cleanup while the converter still owns its cwd.
            if thread is not None:
                thread.Close()
            if proc is not None:
                try:
                    win32event.WaitForSingleObject(proc, 5000)
                finally:
                    proc.Close()
    else:
        proc = procs.popen(
            argv, cwd=cwd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            while proc.poll() is None:
                check()
                require(time.monotonic() < deadline, "変換がタイムアウトしました")
                time.sleep(0.1)
            code = proc.returncode
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
    check()
    return code


def decode(folder, kind, pages, check, source=None):
    if kind in ("pdf", "plan"):
        require(importlib.util.find_spec("pypdfium2"), "PDF には pypdfium2 が必要です")
    code = run(
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("raster.py")),
            kind,
            pages,
            str(safe(source or folder / "input")),
        ],
        folder,
        check,
        60,
    )
    require(code == 0, "形式・暗号化・寸法・ページ範囲を確認してください")
    return json.loads((folder / ("selection.json" if kind == "plan" else "mapping.json")).read_text())


def load(path):
    with Image.open(safe(path), formats=["PNG"]) as im:
        require(im.width * im.height <= 32_000_000)
        return im.convert("L")


def ruled_page(coords, page):
    # A thin staff need not be strengthened if black verticals are already
    # continuous. Count only systems with detected interior boundaries.
    systems = {}
    for item in coords:
        if item["page"] != page:
            continue
        left, top, right, bottom = item["box"]
        if bottom - top < 12 * 16 or right - left < (bottom - top) / 3:
            return 0
        systems.setdefault(top, []).append((left, right))
    if not all(len(row) >= 2 and all(a[1] == b[0] for a, b in itertools.pairwise(row))
               for row in systems.values()):
        return 0
    return len(systems)


def prepare_image(image, systems=0):
    """Thicken fine rules only. Dilating an already bold staff can merge symbols and barlines."""
    im = ImageOps.autocontrast(image)
    if im.width >= 2200:
        rows = im.resize((1, im.height), Image.Resampling.BOX).tobytes()
        widths = [len(g) for g in compare.groups(i for i, v in enumerate(rows) if v < 145)]
        if len(widths) >= 5 and statistics.median(widths) <= 2:
            # Short final staves can fall below the normal width threshold.
            # Keep the original fallback if a weaker pass sees other rules.
            bands = compare.groups(i for i, v in enumerate(rows) if v < 210)
            if len(bands) != 5 * systems:
                im = im.filter(ImageFilter.MinFilter(3))
    return im


class ReadOnlyBook(Problem):
    """Only the known JDK zipfs failure permits a second, isolated export."""


def export_page(folder, choices, check, coords, page):
    """Recover one movement only when an independent image segmentation agrees."""
    from . import layout, music

    check()
    require(coords and all(c["page"] == 1 for c in coords), "原譜の小節線を確認できません")
    out = folder / "export-only"
    out.mkdir()
    # Use the raster before line dilation. A thicker stroke can obscure a
    # barline and merge two measures, even when an export succeeds.
    image = load(folder / "p0.png")
    for box in page.get("omr_digits", []):
        image.paste(255, tuple(box))
    for top, bottom in page.get("blank_bands", []):
        image.paste(255, (0, top, image.width, bottom))
    uncooked = folder / "undilated"
    uncooked.mkdir()
    source = uncooked / "book.png"
    image.save(source)
    code = run([
        executable("audiveris", choices), "-batch", "-constant",
        "org.audiveris.omr.text.tesseract.TesseractOCR.useOCR=false",
        "-export", "-output", out, "--", source,
    ], folder, check, 1800)
    check()
    exports = [safe(p) for p in out.rglob("*") if p.suffix.lower() in (".musicxml", ".mxl", ".xml")]
    require(code == 0 and len(exports) == 1 and exports[0].stem == "book",
            "単一ページの再出力が不完全です。楽章とページを確認してください")
    raw = music.read_score(exports[0])
    root = music.parse(raw)
    bars = root.findall("part/measure")
    require(len(root.findall("part")) == 1 and len(bars) == len(coords)
            and all(m.find("note") is not None for m in bars)
            and not any(m.find("print[@new-page='yes']") is not None for m in bars[1:])
            and len(music.inspect(root)) == len(coords),
            "単一ページの再出力と原譜の小節数または構成が一致しません")
    systems = {i: "new-system" for i, m in enumerate(bars)
               if i and m.find("print[@new-system='yes']") is not None}
    require(layout.systems(coords) == systems, "単一ページの再出力と原譜の段ごとの小節数が一致しません")
    return raw


def recognize(folder, pages, choices, check):
    exe = executable("audiveris", choices)
    images = []
    for i in range(len(pages)):
        check()
        image = load(folder / f"p{i}.png")
        if isinstance(pages[i], dict):
            for box in pages[i].get("omr_digits", []):
                image.paste(255, tuple(box))
            for top, bottom in pages[i].get("blank_bands", []):
                image.paste(255, (0, top, image.width, bottom))
        systems = pages[i].get("ruled_systems", 0) if isinstance(pages[i], dict) else 0
        images.append(prepare_image(image, systems))
    source = folder / ("book.png" if len(images) == 1 else "book.tif")
    if len(images) == 1:
        images[0].save(source)
    else:
        images[0].save(source, save_all=True, append_images=images[1:], compression="tiff_lzw")
    output = folder / "omr"
    output.mkdir()
    code = run(
        [
            exe,
            "-batch",
            "-constant",
            "org.audiveris.omr.text.tesseract.TesseractOCR.useOCR=false",
            "-save",
            "-export",
            "-output",
            output,
            "--",
            source,
        ],
        folder,
        check,
        1800,
    )
    exports = [safe(p) for p in output.rglob("*") if p.suffix.lower() in (".musicxml", ".mxl", ".xml")]
    books = list(output.rglob("*.omr"))
    if code or not exports or len(books) != 1:
        # Read only a bounded prefix of this conversion's diagnostics. Do not
        # include paths, file names or log contents in the job result.
        for log in itertools.islice(output.rglob("*.log"), 8):
            try:
                with safe(log).open("rb") as stream:
                    diagnostic = stream.read(65536)
            except OSError:
                continue
            if b"ReadOnlyFileSystemException" in diagnostic and b"ZipFileSystem.checkWritable" in diagnostic:
                raise ReadOnlyBook("Audiveris が OMR を保存できません。Java が ZIP を読み取り専用と判定しました。"
                              "作業先と一時フォルダーの書き込み権限を確認してください")
    require(
        code == 0 and exports and len(books) == 1, "Audiveris の出力が不完全です。ページを確認してください"
    )
    raw, boundaries = read_book(safe(books[0]), exports, len(pages))
    (folder / "movements.json").write_text(json.dumps(boundaries))
    return raw


def print_positions(folder, choices, check):
    exe = executable("musescore", choices)
    return (
        run([exe, "-r", "180", "-o", folder / "print.mpos", folder / "score.mscz"], folder, check, 1800) == 0
    )


class ReadbackError(Problem):
    """A native file was produced, but failed the independent reopen."""

    def __init__(self, folder):
        super().__init__("MSCZ を読み直せません")
        self.folder = folder


def render(folder, choices, check):
    exe = executable("musescore", choices)
    mscz = folder / "score.mscz"
    require(
        run([exe, "-o", mscz, folder / "score.musicxml"], folder, check, 1800) == 0 and safe(mscz).is_file(),
        "MuseScore の編集譜生成に失敗しました",
    )
    with zipfile.ZipFile(mscz) as archive:
        require(any(x.endswith(".mscx") for x in members(archive)), "MSCZ の内容を確認できません")
    if (folder / "layout.json").is_file():
        from . import layout

        plan = json.loads(safe(folder / "layout.json").read_bytes())
        if layout.fit(folder, plan, lambda: print_positions(folder, choices, check)):
            (folder / "layout.ok").touch()
    if run([exe, "-r", "180", "-o", folder / "print.png", mscz], folder, check, 1800) != 0:
        raise ReadbackError(folder)
    numbered = {}
    for file in folder.glob("print*.png"):
        m = re.fullmatch(r"print(?:-(\d+))?\.png", file.name)
        require(m and int(m[1] or 1) not in numbered)
        numbered[int(m[1] or 1)] = file
    require(
        0 < len(numbered) <= 9999 and sorted(numbered) == list(range(1, len(numbered) + 1)),
        "描画ページが空または不連続です",
    )
    return (load(numbered[i]) for i in sorted(numbered))


def launch(folder, choices, check):
    exe = executable("musescore", choices)
    work = safe(folder.parents[2] / "edits")
    work.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix="Score-", suffix=".mscz", dir=work, delete=False) as copy:
        copy.write(safe(folder / "score.mscz").read_bytes())
    check()
    gui = procs.popen([exe, copy.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    threading.Thread(target=gui.wait, daemon=True).start()
