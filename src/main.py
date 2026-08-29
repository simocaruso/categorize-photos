
#!/usr/bin/env python3
"""
photo_sorter.py — Keyboard-driven photo categorization tool.

Recursively scans an input folder for images, shows them one at a time in a
window (with small previews of the previous and next image on either side),
and lets you sort them into category folders (inside an output folder) using
number keys 1-9.

Controls:
  1-9        Move the current image into the folder bound to that number.
  n          Create a new folder inside the output folder.
  b          Re-bind a number (1-9) to a folder.
  Right/Space  Skip to the next image without moving it.
  Left       Go back to the previous (not-yet-moved) image.
  q / Esc    Quit.

Usage:
  pip install pillow
  python photo_sorter.py --input /path/to/photos --output /path/to/sorted

  # Optionally, pre-define categories from a text file (one folder name per
  # line). Each line becomes a folder in the output folder, and up to the
  # first 9 (sorted alphabetically) are bound to keys 1-9:
  python photo_sorter.py --input /path/to/photos --output /path/to/sorted \
      --categories categories.txt

  # Copy images into category folders instead of moving them, leaving the
  # originals in place:
  python photo_sorter.py --input /path/to/photos --output /path/to/sorted --copy
"""

import argparse
import os
import shutil
import sys
import time
import tkinter as tk
from tkinter import simpledialog, messagebox
from pathlib import Path
from collections import deque

try:
    from PIL import Image, ImageTk
except ImportError:
    print("This script requires Pillow. Install it with: pip install pillow")
    sys.exit(1)

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tiff", ".tif", ".heic"
}

RATE_WINDOW = 10  # number of recent moves used to compute the "recent rate"
FOLDER_QUEUE_MIN = 30  # keep at least this many images buffered ahead


def list_image_folders(input_folder: Path):
    """Cheaply walk the input folder, without opening any image files, and
    return one (folder_path, [image_paths]) entry per folder that contains
    images, in traversal order (subfolders visited alphabetically)."""
    folders = []
    for root, dirs, files in os.walk(input_folder):
        dirs.sort(key=str.lower)
        images = [
            Path(root) / f for f in files
            if Path(f).suffix.lower() in IMAGE_EXTENSIONS
        ]
        if images:
            folders.append((Path(root), images))
    return folders


def list_subfolders(folder: Path):
    """List immediate subfolders of a folder, sorted by name."""
    if not folder.exists():
        return []
    return sorted(
        [p for p in folder.iterdir() if p.is_dir()],
        key=lambda p: p.name.lower(),
    )


def format_hms(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


# EXIF tag ids for date fields, tried in order of preference.
_EXIF_DATE_TAGS = (36867, 36868, 306)  # DateTimeOriginal, DateTimeDigitized, DateTime


def get_image_date_text(path: Path) -> str:
    """Best-effort 'when was this photo created' string: EXIF date if present,
    otherwise the file's modification time on disk."""
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if exif:
                for tag_id in _EXIF_DATE_TAGS:
                    raw = exif.get(tag_id)
                    if raw:
                        try:
                            dt = time.strptime(raw, "%Y:%m:%d %H:%M:%S")
                            return time.strftime("%Y-%m-%d %H:%M", dt)
                        except ValueError:
                            return str(raw)
    except Exception:
        pass

    try:
        mtime = path.stat().st_mtime
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) + " (file date)"
    except Exception:
        return "unknown"


def get_image_sort_key(path: Path) -> float:
    """Best-effort creation timestamp for sorting: EXIF date if present,
    otherwise the file's modification time on disk."""
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if exif:
                for tag_id in _EXIF_DATE_TAGS:
                    raw = exif.get(tag_id)
                    if raw:
                        try:
                            return time.mktime(time.strptime(raw, "%Y:%m:%d %H:%M:%S"))
                        except ValueError:
                            pass
    except Exception:
        pass

    try:
        return path.stat().st_mtime
    except Exception:
        return 0.0


class PhotoSorter(tk.Tk):
    def __init__(self, input_folder: Path, output_folder: Path, categories_file: Path = None,
                 copy: bool = False):
        super().__init__()
        self.title("Photo Sorter")
        self.geometry("1100x800")
        self.configure(bg="#1e1e1e")

        self.input_folder = input_folder
        self.output_folder = output_folder
        self.output_folder.mkdir(parents=True, exist_ok=True)
        self.categories_file = categories_file
        self.copy = copy
        self._startup_message = None

        self._pending_folders = deque(list_image_folders(input_folder))
        self.total_images = sum(len(paths) for _, paths in self._pending_folders)
        self.images = []
        self.index = 0
        self.moved_count = 0
        self.current_photo_ref = None  # keep references so Tk doesn't GC them
        self.prev_photo_ref = None
        self.next_photo_ref = None

        self.session_start = time.time()
        self.move_timestamps = deque(maxlen=RATE_WINDOW)

        # bindings: {1: Path, 2: Path, ...}
        self.bindings = {}
        self._init_bindings()

        self._fill_queue()

        self._build_ui()
        self._bind_keys()
        self._show_current_image()
        self._tick()  # start periodic rate refresh
        if self._startup_message:
            self._log(self._startup_message)

    # ---------- setup ----------

    def _init_bindings(self):
        if self.categories_file is not None:
            names = sorted(self._load_categories_file(self.categories_file), key=str.lower)
            for name in names:
                folder = self.output_folder / name
                folder.mkdir(parents=True, exist_ok=True)
            for i, name in enumerate(names[:9], start=1):
                self.bindings[i] = self.output_folder / name
            if len(names) > 9:
                self._startup_message = (
                    f"Categories file had {len(names)} entries; only the first 9 "
                    f"were bound to keys (all folders were still created)."
                )
        else:
            existing = list_subfolders(self.output_folder)
            for i, folder in enumerate(existing[:9], start=1):
                self.bindings[i] = folder

    @staticmethod
    def _load_categories_file(path: Path):
        """Read a text file with one category (folder name) per line."""
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception as e:
            messagebox.showerror("Error reading categories file", f"Could not read {path}:\n{e}")
            return []
        return [line.strip() for line in lines if line.strip()]

    def _build_ui(self):
        # ---- Top info bar (permanent) ----
        self.info_label = tk.Label(
            self, text="", fg="white", bg="#1e1e1e",
            font=("Helvetica", 13, "bold"), justify="left", anchor="w"
        )
        self.info_label.pack(fill="x", padx=12, pady=(10, 0))

        self.folder_label = tk.Label(
            self, text="", fg="#9ad0ff", bg="#1e1e1e",
            font=("Helvetica", 11), justify="left", anchor="w"
        )
        self.folder_label.pack(fill="x", padx=12, pady=(0, 2))

        self.rate_label = tk.Label(
            self, text="", fg="#7fd97f", bg="#1e1e1e",
            font=("Helvetica", 11), justify="left", anchor="w"
        )
        self.rate_label.pack(fill="x", padx=12, pady=(0, 6))

        # ---- Bindings panel (always visible) ----
        bindings_title = tk.Label(
            self, text="Categories", fg="#888888", bg="#1e1e1e",
            font=("Helvetica", 9, "bold"), anchor="w"
        )
        bindings_title.pack(fill="x", padx=12)

        self.bindings_frame = tk.Frame(self, bg="#1e1e1e")
        self.bindings_frame.pack(fill="x", padx=12, pady=(2, 8))
        self.binding_labels = {}
        for i in range(1, 10):
            lbl = tk.Label(
                self.bindings_frame, text=f"[{i}] \u2014", fg="#cccccc", bg="#2a2a2a",
                font=("Helvetica", 10), padx=8, pady=4, relief="ridge", bd=1
            )
            lbl.grid(row=0, column=i - 1, padx=2, sticky="w")
            self.binding_labels[i] = lbl
        self._refresh_bindings_panel()

        # ---- Image area: previous (left, small) + current (center, large) + next (right, small) ----
        image_area = tk.Frame(self, bg="#1e1e1e")
        image_area.pack(fill="both", expand=True, padx=12, pady=4)

        prev_panel = tk.Frame(image_area, bg="#1e1e1e", width=260)
        prev_panel.pack(side="left", fill="y", padx=(0, 10))
        prev_panel.pack_propagate(False)

        self.prev_image_label = tk.Label(prev_panel, bg="#1e1e1e")
        self.prev_image_label.pack(fill="both", expand=True)

        current_panel = tk.Frame(image_area, bg="#1e1e1e")
        current_panel.pack(side="left", fill="both", expand=True, padx=(0, 10))

        self.image_label = tk.Label(current_panel, bg="#1e1e1e")
        self.image_label.pack(fill="both", expand=True)

        # ---- Date info for the current image (centered under the image) ----
        self.date_label = tk.Label(
            current_panel, text="", fg="#b39ad0", bg="#1e1e1e",
            font=("Helvetica", 11), justify="center", anchor="center"
        )
        self.date_label.pack(fill="x", pady=(4, 0))

        next_panel = tk.Frame(image_area, bg="#1e1e1e", width=260)
        next_panel.pack(side="left", fill="y")
        next_panel.pack_propagate(False)

        self.next_image_label = tk.Label(next_panel, bg="#1e1e1e")
        self.next_image_label.pack(fill="both", expand=True)

        # ---- Log line (transient messages, separate from static help) ----
        self.log_label = tk.Label(
            self, text=" ", fg="#e0c15a", bg="#1e1e1e",
            font=("Helvetica", 10), anchor="w"
        )
        self.log_label.pack(fill="x", padx=12, pady=(4, 0))

        # ---- Static help / instructions bar (never overwritten) ----
        self.status_label = tk.Label(
            self,
            text="1-9: move to folder   n: new folder   b: rebind number   "
                 "\u2190/\u2192: prev/skip   q: quit",
            fg="#888888", bg="#1e1e1e", font=("Helvetica", 10)
        )
        self.status_label.pack(fill="x", padx=12, pady=(0, 10))

        self.bind("<Configure>", lambda e: self._show_current_image())

    def _bind_keys(self):
        for i in range(1, 10):
            self.bind(str(i), self._make_move_handler(i))
        self.bind("n", lambda e: self._create_folder())
        self.bind("N", lambda e: self._create_folder())
        self.bind("b", lambda e: self._rebind())
        self.bind("B", lambda e: self._rebind())
        self.bind("<Right>", lambda e: self._skip(1))
        self.bind("<space>", lambda e: self._skip(1))
        self.bind("<Left>", lambda e: self._skip(-1))
        self.bind("q", lambda e: self.destroy())
        self.bind("<Escape>", lambda e: self.destroy())

    # ---------- core display ----------

    def _current_path(self):
        if 0 <= self.index < len(self.images):
            return self.images[self.index]
        return None

    def _previous_path(self):
        if self.index - 1 >= 0:
            return self.images[self.index - 1]
        return None

    def _next_path(self):
        if 0 <= self.index + 1 < len(self.images):
            return self.images[self.index + 1]
        return None

    def _log(self, message):
        self.log_label.configure(text=message)

    def _show_current_image(self):
        path = self._current_path()

        if path is None:
            self.image_label.configure(image="", text="\U0001F389 All images sorted!",
                                        fg="white", font=("Helvetica", 20))
            self.prev_image_label.configure(image="", text="")
            self.next_image_label.configure(image="", text="")
            self.info_label.configure(
                text=f"Done \u2014 {self.moved_count} moved out of {self.total_images} total."
            )
            self.folder_label.configure(text="")
            self.date_label.configure(text="")
            return

        try:
            img = Image.open(path)
            img = img.convert("RGB")
        except Exception as e:
            self._log(f"Could not open {path.name} ({e}) \u2014 skipping.")
            self._skip(1)
            return

        # Fit current image to available space (large panel)
        max_w = max(self.image_label.winfo_width(), 500)
        max_h = max(self.image_label.winfo_height(), 400)
        img.thumbnail((max_w - 20, max_h - 20), Image.LANCZOS)

        self.current_photo_ref = ImageTk.PhotoImage(img)
        self.image_label.configure(image=self.current_photo_ref, text="")

        rel_path = path.relative_to(self.input_folder)
        rel_folder = rel_path.parent if str(rel_path.parent) != "." else Path("(root)")

        self.info_label.configure(
            text=f"Remaining: {self.total_images - self.moved_count} images   "
                 f"({self.moved_count} moved so far)   \u2014 {path.name}"
        )
        self.folder_label.configure(text=f"Subfolder: {rel_folder}")
        self.date_label.configure(text=f"Created: {get_image_date_text(path)}")

        self._show_side_preview(self.prev_image_label, self._previous_path())
        self._show_side_preview(self.next_image_label, self._next_path())
        self._update_rate_label()

    def _show_side_preview(self, label_widget, path):
        """Render a small thumbnail preview into label_widget, or clear it
        entirely (no placeholder text) if there is no image."""
        if path is None:
            label_widget.configure(image="", text="")
            if label_widget is self.prev_image_label:
                self.prev_photo_ref = None
            else:
                self.next_photo_ref = None
            return

        try:
            img = Image.open(path)
            img = img.convert("RGB")
            img.thumbnail((220, 220), Image.LANCZOS)
            photo = ImageTk.PhotoImage(img)
            label_widget.configure(image=photo, text="")
            if label_widget is self.prev_image_label:
                self.prev_photo_ref = photo
            else:
                self.next_photo_ref = photo
        except Exception:
            label_widget.configure(image="", text="")
            if label_widget is self.prev_image_label:
                self.prev_photo_ref = None
            else:
                self.next_photo_ref = None

    def _refresh_bindings_panel(self):
        for i in range(1, 10):
            folder = self.bindings.get(i)
            text = f"[{i}] {folder.name}" if folder else f"[{i}] \u2014"
            self.binding_labels[i].configure(text=text)

    def _update_rate_label(self):
        elapsed = time.time() - self.session_start
        overall_rate = (self.moved_count / (elapsed / 60)) if elapsed > 0 else 0.0

        recent_rate = None
        if len(self.move_timestamps) >= 2:
            span = self.move_timestamps[-1] - self.move_timestamps[0]
            n = len(self.move_timestamps) - 1
            recent_rate = (n / (span / 60)) if span > 0 else overall_rate
            recent_text = f"{recent_rate:.1f}/min recent"
        else:
            recent_text = "\u2014/min recent"

        remaining = self.total_images - self.moved_count
        # Prefer the recent rate for the estimate (more responsive to how fast
        # you're going right now); fall back to the overall rate.
        effective_rate = recent_rate if recent_rate else overall_rate
        if remaining == 0:
            eta_text = "done"
        elif effective_rate and effective_rate > 0:
            eta_minutes = remaining / effective_rate
            eta_clock = time.strftime("%H:%M", time.localtime(time.time() + eta_minutes * 60))
            eta_text = f"~{format_hms(eta_minutes * 60)} left \u00b7 ETA {eta_clock}"
        else:
            eta_text = "estimating\u2026"

        self.rate_label.configure(
            text=f"Rate: {recent_text} \u00b7 {overall_rate:.1f}/min overall \u00b7 "
                 f"{self.moved_count} moved in {format_hms(elapsed)}   |   "
                 f"Estimated: {eta_text} ({remaining} remaining)"
        )

    def _tick(self):
        # Keep the "overall" rate and elapsed time moving even between moves.
        if self._current_path() is not None:
            self._update_rate_label()
        self.after(1000, self._tick)

    # ---------- actions ----------

    def _make_move_handler(self, number):
        def handler(event):
            self._move_current(number)
        return handler

    def _move_current(self, number):
        path = self._current_path()
        if path is None:
            return

        target_folder = self.bindings.get(number)
        if target_folder is None:
            messagebox.showinfo(
                "No folder bound",
                f"Number {number} isn't bound to a folder yet.\n"
                f"Press 'n' to create one, or 'b' to bind an existing folder to {number}."
            )
            return

        target_folder.mkdir(parents=True, exist_ok=True)
        dest = target_folder / path.name
        dest = self._unique_destination(dest)

        try:
            if self.copy:
                shutil.copy2(str(path), str(dest))
            else:
                shutil.move(str(path), str(dest))
        except Exception as e:
            action = "copy" if self.copy else "move"
            messagebox.showerror(f"{action.capitalize()} failed", f"Could not {action} {path.name}:\n{e}")
            return

        self.moved_count += 1
        self.move_timestamps.append(time.time())
        del self.images[self.index]
        self._fill_queue()
        verb = "Copied" if self.copy else "Moved"
        self._log(f"{verb} '{path.name}' \u2192 {target_folder.name}/")
        self._show_current_image()

    @staticmethod
    def _unique_destination(dest: Path) -> Path:
        """Avoid overwriting a file with the same name already in the target folder."""
        if not dest.exists():
            return dest
        stem, suffix = dest.stem, dest.suffix
        counter = 1
        while True:
            candidate = dest.with_name(f"{stem}_{counter}{suffix}")
            if not candidate.exists():
                return candidate
            counter += 1

    def _fill_queue(self):
        """Load more folders (each sorted by date within itself) into
        self.images until FOLDER_QUEUE_MIN images are buffered ahead of the
        current index, or there are no more folders left to load."""
        ahead = len(self.images) - self.index
        while ahead < FOLDER_QUEUE_MIN and self._pending_folders:
            _folder, paths = self._pending_folders.popleft()
            self.images.extend(sorted(paths, key=get_image_sort_key))
            ahead = len(self.images) - self.index

    def _skip(self, direction):
        new_index = self.index + direction
        if new_index > self.index:
            self._fill_queue()
        if 0 <= new_index <= len(self.images):
            self.index = new_index
            self._show_current_image()

    def _create_folder(self):
        name = simpledialog.askstring("New folder", "Name for the new folder:", parent=self)
        if not name:
            return
        name = name.strip()
        if not name:
            return
        new_folder = self.output_folder / name
        try:
            new_folder.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            self._log(f"A folder named '{name}' already exists \u2014 using it.")
            new_folder = self.output_folder / name  # still usable for binding
        except Exception as e:
            messagebox.showerror("Error", f"Could not create folder:\n{e}")
            return

        # Auto-bind to the first free number slot, if any
        free_number = next((i for i in range(1, 10) if i not in self.bindings), None)
        if free_number is not None:
            self.bindings[free_number] = new_folder
            self._refresh_bindings_panel()
            self._log(f"Created '{name}' and bound it to key {free_number}.")
        else:
            self._log(f"Created '{name}'. All 9 slots are bound \u2014 press 'b' to bind it to a key.")

    def _rebind(self):
        number_str = simpledialog.askstring(
            "Rebind", "Which number (1-9) do you want to rebind?", parent=self
        )
        if not number_str:
            return
        try:
            number = int(number_str.strip())
            if not (1 <= number <= 9):
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid input", "Please enter a number between 1 and 9.")
            return

        folder = self._choose_folder_dialog()
        if folder is None:
            return

        self.bindings[number] = folder
        self._refresh_bindings_panel()
        self._log(f"Key {number} is now bound to '{folder.name}'.")

    def _choose_folder_dialog(self):
        """Show a small dialog listing existing output subfolders to pick from."""
        folders = list_subfolders(self.output_folder)

        dialog = tk.Toplevel(self)
        dialog.title("Choose a folder")
        dialog.geometry("360x420")
        dialog.transient(self)
        dialog.grab_set()

        tk.Label(dialog, text="Select a folder to bind:").pack(pady=(10, 4))

        listbox = tk.Listbox(dialog, width=40, height=15)
        for f in folders:
            listbox.insert("end", f.name)
        listbox.pack(padx=10, pady=4, fill="both", expand=True)

        result = {"folder": None}

        def on_ok():
            selection = listbox.curselection()
            if selection:
                result["folder"] = folders[selection[0]]
            dialog.destroy()

        def on_new():
            name = simpledialog.askstring("New folder", "Name for the new folder:", parent=dialog)
            if name and name.strip():
                new_folder = self.output_folder / name.strip()
                new_folder.mkdir(parents=True, exist_ok=True)
                result["folder"] = new_folder
                dialog.destroy()

        btn_frame = tk.Frame(dialog)
        btn_frame.pack(pady=8)
        tk.Button(btn_frame, text="Select", command=on_ok).pack(side="left", padx=4)
        tk.Button(btn_frame, text="Create new...", command=on_new).pack(side="left", padx=4)
        tk.Button(btn_frame, text="Cancel", command=dialog.destroy).pack(side="left", padx=4)

        dialog.wait_window()
        return result["folder"]


def main():
    parser = argparse.ArgumentParser(description="Keyboard-driven photo categorization tool.")
    parser.add_argument("--input", "-i", required=True, help="Input folder to scan recursively for images.")
    parser.add_argument("--output", "-o", required=True, help="Output folder that will contain category subfolders.")
    parser.add_argument(
        "--categories", "-c", required=False, default=None,
        help="Optional text file listing categories, one per line. Each line becomes a "
             "folder inside the output folder, and the first 9 are bound to keys 1-9 "
             "in the order they appear in the file."
    )
    parser.add_argument(
        "--copy", action="store_true",
        help="Copy images into category folders instead of moving them, leaving the "
             "originals in place in the input folder."
    )
    args = parser.parse_args()

    input_folder = Path(args.input).expanduser().resolve()
    output_folder = Path(args.output).expanduser().resolve()
    categories_file = Path(args.categories).expanduser().resolve() if args.categories else None

    if not input_folder.is_dir():
        print(f"Input folder does not exist: {input_folder}")
        sys.exit(1)

    if categories_file is not None and not categories_file.is_file():
        print(f"Categories file does not exist: {categories_file}")
        sys.exit(1)

    app = PhotoSorter(input_folder, output_folder, categories_file, copy=args.copy)
    if app.total_images == 0:
        messagebox.showinfo("No images found", f"No images were found in {input_folder}")
    app.mainloop()


if __name__ == "__main__":
    main()
