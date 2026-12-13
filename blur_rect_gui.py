"""Window interface for blur_rect: draw rectangles on a video frame and render the result."""

import base64
import json
import os
import queue
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import install_deps
from blur_rect import build_command, build_graph, format_command, format_rect

install_deps.use_local_bin()


def load_tracking() -> str | None:
    """Import the OpenCV-based tracker; return an error text if OpenCV is unavailable."""
    global Cancelled, Region, render
    try:
        from track_blur import Cancelled, Region, render
    except ImportError as e:  # tracking needs opencv-python; the rest of the GUI works without it
        return str(e)
    return None


TRACKING_ERROR = load_tracking()

PREVIEW_MAX_W, PREVIEW_MAX_H = 960, 540
VIDEO_TYPES = [("Видео", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v"), ("Все файлы", "*.*")]
# Keep ffmpeg from flashing console windows when launched via pythonw.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

Rect = tuple[int, int, int, int]
HANDLE = 4  # half-size of corner resize handles, preview px
MIN_SIZE = 4  # smaller rects (e.g. a plain click) are discarded, video px


def probe(path: str) -> tuple[int, int, float]:
    """Return (width, height, duration in seconds) of the first video stream."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height:format=duration", "-of", "json", path],
        capture_output=True, text=True, check=True, creationflags=NO_WINDOW).stdout
    info = json.loads(out)
    stream = info["streams"][0]
    return int(stream["width"]), int(stream["height"]), float(info["format"].get("duration", 0))


def grab_frame(path: str, t: float, size: tuple[int, int], graph: str | None, out: str) -> bytes:
    """Return one PNG frame at time t scaled to size, optionally with the effect graph applied."""
    w, h = size
    if graph:
        filters = ["-filter_complex", f"{graph};[{out}]scale={w}:{h}[p]", "-map", "[p]"]
    else:
        filters = ["-vf", f"scale={w}:{h}"]
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", path, *filters,
           "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"]
    return subprocess.run(cmd, capture_output=True, check=True, creationflags=NO_WINDOW).stdout


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Размытие области на видео")
        self.resizable(False, False)

        self.video_path: str | None = None
        self.video_size = (0, 0)
        self.duration = 0.0
        self.scale = 1.0  # preview px / video px
        self.rects: list[Rect] = []
        self.output_path: str | None = None  # last chosen save path, shown in the command
        self.rect_times: list[float] = []  # frame time each rect was last placed on (for tracking)
        self.photo: tk.PhotoImage | None = None
        self.selected: int | None = None
        # Active drag: ("move", grab offset in video px) or ("resize", fixed anchor corner).
        self.drag: tuple[str, tuple[int, int]] | None = None
        self.events: queue.Queue = queue.Queue()
        self.process: subprocess.Popen | None = None
        self.cancel_requested = False

        self._build_ui()
        self.after(100, self._poll_events)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        top = ttk.Frame(self, padding=6)
        top.pack(fill="x")
        ttk.Button(top, text="Открыть видео…", command=self.open_video).pack(side="left")
        self.file_label = ttk.Label(top, text="Файл не выбран")
        self.file_label.pack(side="left", padx=8)

        body = ttk.Frame(self, padding=(6, 0))
        body.pack(fill="both")

        left = ttk.Frame(body)
        left.pack(side="left")
        self.canvas = tk.Canvas(left, width=PREVIEW_MAX_W, height=PREVIEW_MAX_H,
                                bg="#202020", highlightthickness=0, cursor="crosshair")
        self.canvas.pack()
        self.canvas.create_text(PREVIEW_MAX_W // 2, PREVIEW_MAX_H // 2, fill="#888",
                                text="Откройте видео. Мышью: рисуйте новые области, "
                                     "перетаскивайте их и тяните за углы, Delete — удалить")
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Motion>", self._on_hover)
        self.canvas.bind("<Delete>", lambda _: self.delete_rect())

        seek = ttk.Frame(left)
        seek.pack(fill="x", pady=4)
        ttk.Label(seek, text="Кадр:").pack(side="left")
        self.time_var = tk.DoubleVar(value=0)
        self.time_scale = ttk.Scale(seek, from_=0, to=1, variable=self.time_var,
                                    command=lambda _: self.time_label.config(
                                        text=fmt_time(self.time_var.get())))
        self.time_scale.bind("<ButtonRelease-1>", lambda _: self.refresh_frame())
        self.time_scale.pack(side="left", fill="x", expand=True, padx=4)
        self.time_label = ttk.Label(seek, text=fmt_time(0), width=9)
        self.time_label.pack(side="left")
        self.preview_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(seek, text="Показать эффект", variable=self.preview_var,
                        command=self.refresh_frame).pack(side="left", padx=6)

        right = ttk.Frame(body, padding=(8, 0))
        right.pack(side="left", fill="y")

        ttk.Label(right, text="Области (X:Y:W:H):").pack(anchor="w")
        self.rect_list = tk.Listbox(right, height=8, width=26, exportselection=False)
        self.rect_list.pack(fill="x")
        self.rect_list.bind("<<ListboxSelect>>", self._on_list_select)
        self.rect_list.bind("<Delete>", lambda _: self.delete_rect())
        btns = ttk.Frame(right)
        btns.pack(fill="x", pady=2)
        ttk.Button(btns, text="Удалить", command=self.delete_rect).pack(side="left")
        ttk.Button(btns, text="Очистить", command=self.clear_rects).pack(side="left", padx=4)

        ttk.Separator(right).pack(fill="x", pady=8)
        ttk.Label(right, text="Режим:").pack(anchor="w")
        self.mode_var = tk.StringVar(value="pixelate")
        ttk.Radiobutton(right, text="Мозаика", value="pixelate", variable=self.mode_var,
                        command=self._settings_changed).pack(anchor="w")
        ttk.Radiobutton(right, text="Размытие", value="blur", variable=self.mode_var,
                        command=self._settings_changed).pack(anchor="w")

        ttk.Label(right, text="Сила (блоков / радиус):").pack(anchor="w", pady=(6, 0))
        self.strength_var = tk.IntVar(value=20)
        ttk.Spinbox(right, from_=1, to=200, textvariable=self.strength_var, width=8,
                    command=self._settings_changed).pack(anchor="w")

        self.track_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(right, text="Следить за движением", variable=self.track_var,
                        command=self._update_rect_list,
                        state="disabled" if TRACKING_ERROR else "normal").pack(anchor="w", pady=(6, 0))
        ttk.Label(right, text="Область отслеживается с кадра, на котором\nона выделена (время в списке)",
                  foreground="#666").pack(anchor="w")

        ttk.Label(right, text="Интервал, сек (пусто = всё видео):").pack(anchor="w", pady=(6, 0))
        interval = ttk.Frame(right)
        interval.pack(anchor="w")
        self.start_var = tk.StringVar()
        self.end_var = tk.StringVar()
        ttk.Label(interval, text="с").pack(side="left")
        ttk.Entry(interval, textvariable=self.start_var, width=7).pack(side="left", padx=2)
        ttk.Label(interval, text="по").pack(side="left")
        ttk.Entry(interval, textvariable=self.end_var, width=7).pack(side="left", padx=2)

        ttk.Separator(right).pack(fill="x", pady=8)
        self.run_button = ttk.Button(right, text="Сохранить результат…", command=self.run)
        self.run_button.pack(fill="x")
        self.cancel_button = ttk.Button(right, text="Отмена", command=self.cancel,
                                        state="disabled")
        self.cancel_button.pack(fill="x", pady=4)
        self.progress = ttk.Progressbar(right, maximum=100)
        self.progress.pack(fill="x")
        self.status = ttk.Label(right, text="", wraplength=200)
        self.status.pack(anchor="w", pady=4)

        cmd_frame = ttk.LabelFrame(self, text="Командная строка", padding=6)
        cmd_frame.pack(fill="x", padx=6, pady=(4, 6))
        cmd_bar = ttk.Frame(cmd_frame)
        cmd_bar.pack(fill="x")
        self.cmd_kind_var = tk.StringVar(value="ffmpeg")
        ttk.Radiobutton(cmd_bar, text="ffmpeg", value="ffmpeg", variable=self.cmd_kind_var,
                        command=self._update_command).pack(side="left")
        ttk.Radiobutton(cmd_bar, text="blur_rect.py", value="python", variable=self.cmd_kind_var,
                        command=self._update_command).pack(side="left", padx=8)
        ttk.Button(cmd_bar, text="Копировать", command=self.copy_command).pack(side="right")
        # Read-only but selectable, so a part of the command can be copied too.
        self.cmd_text = tk.Text(cmd_frame, height=4, wrap="char", font=("Consolas", 9),
                                state="disabled", background="#f4f4f4")
        self.cmd_text.pack(fill="x", pady=(4, 0))

        for var in (self.mode_var, self.strength_var, self.start_var, self.end_var,
                    self.track_var):
            var.trace_add("write", lambda *_: self._update_command())
        self._update_command()

    # ---------- video / preview ----------
    def open_video(self) -> None:
        path = filedialog.askopenfilename(filetypes=VIDEO_TYPES)
        if not path:
            return
        try:
            w, h, duration = probe(path)
        except (subprocess.CalledProcessError, KeyError, IndexError, ValueError):
            messagebox.showerror("Ошибка", "Не удалось прочитать видео (ffprobe).")
            return
        except FileNotFoundError:
            messagebox.showerror("Ошибка", "ffprobe/ffmpeg не найден в PATH.")
            return
        self.video_path = path
        self.output_path = None
        self.video_size = (w, h)
        self.duration = duration
        self.scale = min(PREVIEW_MAX_W / w, PREVIEW_MAX_H / h, 1.0)
        self.time_scale.config(to=max(duration - 0.1, 0))
        self.time_var.set(0)
        self.time_label.config(text=fmt_time(0))
        self.rects.clear()
        self.rect_times.clear()
        self.selected = None
        self._update_rect_list()
        self.file_label.config(text=f"{os.path.basename(path)}  ({w}×{h}, {fmt_time(duration)})")
        self.refresh_frame()

    def refresh_frame(self) -> None:
        if not self.video_path:
            return
        w, h = self.video_size
        size = (max(2, round(w * self.scale)), max(2, round(h * self.scale)))
        graph = out = None
        if self.preview_var.get() and self.rects:
            graph, out = build_graph(self.rects, self.mode_var.get(), self._strength(), None, None)
        try:
            png = grab_frame(self.video_path, self.time_var.get(), size, graph, out)
        except subprocess.CalledProcessError as e:
            self.status.config(text="Не удалось получить кадр: " + e.stderr.decode(errors="replace")[-200:])
            return
        self.photo = tk.PhotoImage(data=base64.b64encode(png))
        self.canvas.config(width=size[0], height=size[1])
        self._redraw()

    def _redraw(self) -> None:
        self.canvas.delete("all")
        if self.photo:
            self.canvas.create_image(0, 0, image=self.photo, anchor="nw")
        s = self.scale
        for i, (x, y, w, h) in enumerate(self.rects):
            color = "#30ff30" if i == self.selected else "#ff3030"
            self.canvas.create_rectangle(x * s, y * s, (x + w) * s, (y + h) * s,
                                         outline=color, width=2)
            self.canvas.create_text(x * s + 4, y * s + 2, text=str(i + 1), anchor="nw",
                                    fill=color, font=("Segoe UI", 10, "bold"))
            if i == self.selected:
                for cx, cy in corners((x, y, w, h)):
                    self.canvas.create_rectangle(cx * s - HANDLE, cy * s - HANDLE,
                                                 cx * s + HANDLE, cy * s + HANDLE,
                                                 fill="#30ff30", outline="black")

    # ---------- mouse: select, move, resize, draw ----------
    def _to_video(self, e: tk.Event) -> tuple[int, int]:
        vw, vh = self.video_size
        return clamp(round(e.x / self.scale), 0, vw), clamp(round(e.y / self.scale), 0, vh)

    def _corner_at(self, e: tk.Event) -> tuple[int, int] | None:
        """Return the corner of the selected rect under the cursor, in video px."""
        if self.selected is None:
            return None
        for cx, cy in corners(self.rects[self.selected]):
            if abs(cx * self.scale - e.x) <= HANDLE + 2 and abs(cy * self.scale - e.y) <= HANDLE + 2:
                return cx, cy
        return None

    def _rect_at(self, e: tk.Event) -> int | None:
        """Return the index of the topmost rect under the cursor."""
        vx, vy = e.x / self.scale, e.y / self.scale
        for i in reversed(range(len(self.rects))):
            x, y, w, h = self.rects[i]
            if x <= vx <= x + w and y <= vy <= y + h:
                return i
        return None

    def _on_hover(self, e: tk.Event) -> None:
        if self.drag:
            return
        corner = self._corner_at(e)
        if corner:
            x, y, w, h = self.rects[self.selected]
            # Top-left/bottom-right corners resize along the main diagonal.
            main_diagonal = (corner[0] == x) == (corner[1] == y)
            cursor = "size_nw_se" if main_diagonal else "size_ne_sw"
        elif self._rect_at(e) is not None:
            cursor = "fleur"
        else:
            cursor = "crosshair"
        self.canvas.config(cursor=cursor)

    def _on_press(self, e: tk.Event) -> None:
        if not self.video_path:
            return
        self.canvas.focus_set()
        corner = self._corner_at(e)
        if corner:
            x, y, w, h = self.rects[self.selected]
            opposite = (x + w if corner[0] == x else x, y + h if corner[1] == y else y)
            self.drag = ("resize", opposite)
            self.rect_times[self.selected] = self.time_var.get()
        elif (hit := self._rect_at(e)) is not None:
            self.selected = hit
            vx, vy = self._to_video(e)
            x, y, _, _ = self.rects[hit]
            self.drag = ("move", (vx - x, vy - y))
            self.rect_times[hit] = self.time_var.get()
        else:
            # Start a new rect anchored at the click point.
            anchor = self._to_video(e)
            self.rects.append((*anchor, 0, 0))
            self.rect_times.append(self.time_var.get())
            self.selected = len(self.rects) - 1
            self.drag = ("resize", anchor)
        self._update_rect_list()
        self._redraw()

    def _on_drag(self, e: tk.Event) -> None:
        if not self.drag or self.selected is None:
            return
        kind, (ax, ay) = self.drag
        vx, vy = self._to_video(e)
        if kind == "move":
            vw, vh = self.video_size
            _, _, w, h = self.rects[self.selected]
            rect = (clamp(vx - ax, 0, vw - w), clamp(vy - ay, 0, vh - h), w, h)
        else:
            rect = (min(ax, vx), min(ay, vy), abs(vx - ax), abs(vy - ay))
        self.rects[self.selected] = rect
        self._update_rect_list()
        self._redraw()

    def _on_release(self, _: tk.Event) -> None:
        if not self.drag:
            return
        self.drag = None
        if self.selected is not None:
            _, _, w, h = self.rects[self.selected]
            if w < MIN_SIZE or h < MIN_SIZE:
                # A plain click on empty space (or a tiny rect) clears the selection.
                del self.rects[self.selected]
                del self.rect_times[self.selected]
                self.selected = None
        self._update_rect_list()
        self._settings_changed()

    def _update_rect_list(self) -> None:
        self.rect_list.delete(0, "end")
        for i, r in enumerate(self.rects):
            text = f"{i + 1}.  " + ":".join(map(str, r))
            if self.track_var.get():
                text += f"  @ {fmt_time(self.rect_times[i])}"
            self.rect_list.insert("end", text)
        if self.selected is not None:
            self.rect_list.selection_set(self.selected)
            self.rect_list.see(self.selected)
        self._update_command()

    # ---------- command line ----------
    def _interval(self) -> tuple[float | None, float | None]:
        """Parse the start/end fields; raises ValueError on a non-number."""
        start, end = self.start_var.get().strip(), self.end_var.get().strip()
        return (float(start) if start else None), (float(end) if end else None)

    def _default_output(self) -> str:
        base, ext = os.path.splitext(self.video_path)
        return base + "_blur" + (ext or ".mp4")

    def _command_text(self) -> str:
        if not self.video_path:
            return "# Откройте видео"
        regions = [(r, t) for r, t in zip(self.rects, self.rect_times)
                   if r[2] >= MIN_SIZE and r[3] >= MIN_SIZE]
        rects = [r for r, _ in regions]
        if not rects:
            return "# Выделите мышью хотя бы одну область"
        try:
            start, end = self._interval()
        except ValueError:
            return "# Интервал должен быть числом секунд"
        output = self.output_path or self._default_output()
        mode, strength = self.mode_var.get(), self._strength()
        tracking = self.track_var.get()
        if self.cmd_kind_var.get() == "python":
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "blur_rect.py")
            cmd = ["python", script, self.video_path, output]
            for r, t in regions:
                cmd += ["-r", format_rect(r, t if tracking else None)]
            if tracking:
                cmd.append("--track")
            cmd += ["-m", mode, "-s", str(strength)]
            if start is not None:
                cmd += ["--start", f"{start:g}"]
            if end is not None:
                cmd += ["--end", f"{end:g}"]
        else:
            cmd = build_command(self.video_path, output, rects, mode, strength, start, end)
        text = format_command(cmd)
        if tracking and self.cmd_kind_var.get() == "ffmpeg":
            # Tracking is done frame by frame in OpenCV and cannot be expressed as one ffmpeg command.
            text = ("# Внимание: ffmpeg не умеет следить за движением, команда ниже "
                    "размоет неподвижные области. Для слежения выберите blur_rect.py\n" + text)
        return text

    def _update_command(self) -> None:
        self.cmd_text.config(state="normal")
        self.cmd_text.delete("1.0", "end")
        self.cmd_text.insert("1.0", self._command_text())
        self.cmd_text.config(state="disabled")

    def copy_command(self) -> None:
        # Copy only the runnable line, without the explanatory comments.
        lines = [ln for ln in self._command_text().splitlines() if not ln.startswith("#")]
        if not lines:
            self.status.config(text="Копировать нечего")
            return
        self.clipboard_clear()
        self.clipboard_append("\n".join(lines))
        self.status.config(text="Команда скопирована")

    def _on_list_select(self, _: tk.Event) -> None:
        sel = self.rect_list.curselection()
        self.selected = sel[0] if sel else None
        self._redraw()

    def delete_rect(self) -> None:
        if self.selected is None:
            return
        del self.rects[self.selected]
        del self.rect_times[self.selected]
        self.selected = None
        self._update_rect_list()
        self._settings_changed()

    def clear_rects(self) -> None:
        self.rects.clear()
        self.rect_times.clear()
        self.selected = None
        self._update_rect_list()
        self._settings_changed()

    def _settings_changed(self) -> None:
        if self.preview_var.get():
            self.refresh_frame()
        else:
            self._redraw()

    def _strength(self) -> int:
        try:
            return max(1, int(self.strength_var.get()))
        except (tk.TclError, ValueError):
            return 20

    # ---------- rendering ----------
    def run(self) -> None:
        if not self.video_path:
            messagebox.showwarning("Нет видео", "Сначала откройте видео.")
            return
        if not self.rects:
            messagebox.showwarning("Нет областей", "Выделите мышью хотя бы одну область.")
            return
        try:
            start, end = self._interval()
        except ValueError:
            messagebox.showerror("Ошибка", "Интервал должен быть числом секунд.")
            return
        suggested = self.output_path or self._default_output()
        output = filedialog.asksaveasfilename(
            initialfile=os.path.basename(suggested),
            initialdir=os.path.dirname(suggested),
            defaultextension=os.path.splitext(suggested)[1], filetypes=VIDEO_TYPES)
        if not output:
            return
        if os.path.abspath(output) == os.path.abspath(self.video_path):
            messagebox.showerror("Ошибка", "Нельзя перезаписать исходный файл.")
            return
        self.output_path = output
        self._update_command()

        self.run_button.config(state="disabled")
        self.cancel_button.config(state="normal")
        self.progress["value"] = 0
        self.status.config(text="Обработка…")

        if self.track_var.get():
            regions = [Region(r, t) for r, t in zip(self.rects, self.rect_times)]
            self.cancel_requested = False
            threading.Thread(target=self._track_worker, daemon=True,
                             args=(output, regions, self.mode_var.get(), self._strength(),
                                   start, end)).start()
            return

        # The save dialog already confirmed overwriting, so pass -y.
        cmd = build_command(self.video_path, output, self.rects, self.mode_var.get(),
                            self._strength(), start, end, overwrite=True)
        cmd[1:1] = ["-v", "error", "-nostats", "-progress", "pipe:1"]
        threading.Thread(target=self._worker, args=(cmd, output), daemon=True).start()

    def _worker(self, cmd: list[str], output: str) -> None:
        try:
            self.process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            text=True, creationflags=NO_WINDOW)
        except FileNotFoundError:
            self.events.put(("done", 1, "ffmpeg не найден в PATH.", output))
            return
        # Drain stderr in parallel so a full pipe cannot block ffmpeg.
        errors: list[str] = []
        reader = threading.Thread(target=lambda: errors.extend(self.process.stderr), daemon=True)
        reader.start()
        for line in self.process.stdout:
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.isdigit() and self.duration > 0:
                self.events.put(("progress", int(value) / 1e6 / self.duration * 100))
        code = self.process.wait()
        reader.join()
        self.events.put(("done", code, "".join(errors[-10:]), output))

    def _track_worker(self, output: str, regions: list[Region], mode: str, strength: int,
                      start: float | None, end: float | None) -> None:
        try:
            render(self.video_path, output, regions, mode, strength, start, end,
                   on_progress=lambda p: self.events.put(("progress", p)),
                   is_cancelled=lambda: self.cancel_requested)
        except Cancelled:
            self.events.put(("done", 1, "", output))
        except FileNotFoundError:
            self.events.put(("done", 1, "ffmpeg не найден в PATH.", output))
        except Exception as e:  # cv2.error, RuntimeError from ffmpeg, etc.
            self.events.put(("done", 1, str(e)[-1500:], output))
        else:
            self.events.put(("done", 0, "", output))

    def cancel(self) -> None:
        self.cancel_requested = True
        if self.process and self.process.poll() is None:
            self.process.terminate()

    def _poll_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress":
                    self.progress["value"] = min(event[1], 100)
                else:
                    self._finish(*event[1:])
        except queue.Empty:
            pass
        self.after(100, self._poll_events)

    def _finish(self, code: int, errors: str, output: str) -> None:
        self.process = None
        self.run_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        if code == 0:
            self.progress["value"] = 100
            self.status.config(text="Готово: " + os.path.basename(output))
        else:
            self.progress["value"] = 0
            self.status.config(text="Ошибка или отмена.")
            if errors.strip():
                messagebox.showerror("Ошибка ffmpeg", errors)


def fmt_time(seconds: float) -> str:
    m, s = divmod(max(seconds, 0), 60)
    return f"{int(m):02d}:{s:05.2f}"


def corners(rect: Rect) -> list[tuple[int, int]]:
    x, y, w, h = rect
    return [(x, y), (x + w, y), (x, y + h), (x + w, y + h)]


def clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(v, hi))


class InstallerWindow(tk.Tk):
    """Downloads missing ffmpeg/OpenCV with a visible log before the main window opens."""

    def __init__(self, absent: list[str]) -> None:
        super().__init__()
        self.title("Установка зависимостей")
        self.ok = False
        self.lines: queue.Queue[str | None] = queue.Queue()
        ttk.Label(self, padding=8, text="Не найдено: " + ", ".join(absent) +
                  ".\nСейчас они будут скачаны и установлены автоматически.").pack(anchor="w")
        self.log = tk.Text(self, width=90, height=16, state="disabled")
        self.log.pack(padx=8)
        self.bar = ttk.Progressbar(self, mode="indeterminate")
        self.bar.pack(fill="x", padx=8, pady=8)
        self.bar.start(15)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        threading.Thread(target=self._work, daemon=True).start()
        self.after(100, self._poll)

    def _work(self) -> None:
        try:
            install_deps.install(self.lines.put)
            self.ok = True
        except Exception as e:  # report any failure in the window instead of dying silently
            self.lines.put(f"ОШИБКА: {e}")
        self.lines.put(None)

    def _poll(self) -> None:
        while not self.lines.empty():
            line = self.lines.get()
            if line is None:
                self._finished()
                return
            self.log.config(state="normal")
            self.log.insert("end", line + "\n")
            self.log.see("end")
            self.log.config(state="disabled")
        self.after(100, self._poll)

    def _finished(self) -> None:
        self.bar.stop()
        if self.ok:
            self.destroy()
        else:
            self.bar.config(mode="determinate", value=0)
            ttk.Button(self, text="Закрыть", command=self.destroy).pack(pady=(0, 8))


def main() -> None:
    global TRACKING_ERROR
    absent = install_deps.missing()
    if absent:
        installer = InstallerWindow(absent)
        installer.mainloop()
        if install_deps.missing_tools():
            return  # without ffmpeg the app cannot work; the installer window showed why
        TRACKING_ERROR = load_tracking()
    App().mainloop()


if __name__ == "__main__":
    main()
