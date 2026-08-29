# Photo Sorter

A keyboard-driven tool for sorting photos into category folders. It scans an
input folder for images, shows them one at a time (with previews of the
previous and next image), and lets you file each one into a category by
pressing a number key (1-9).

## Usage

### Install

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

The tool also needs `tkinter`, which isn't a pip package — it comes from your
system's Python install.

### Run

```
python src/main.py --input /path/to/photos --output /path/to/sorted
```

Optionally, pre-define categories from a text file (one folder name per
line). Each line becomes a folder in the output folder, and up to the first 9
(sorted alphabetically) are bound to keys 1-9:

```
python src/main.py --input /path/to/photos --output /path/to/sorted --categories categories.txt
```

By default, images are moved out of the input folder. Pass `--copy` to copy
them into category folders instead, leaving the originals in place:

```
python src/main.py --input /path/to/photos --output /path/to/sorted --copy
```

### Controls

| Key | Action |
| --- | --- |
| `1`-`9` | Move the current image into the bound folder |
| `n` | Create a new folder |
| `b` | Re-bind a number to a folder |
| `Right` / `Space` | Skip to the next image |
| `Left` | Go back to the previous image |
| `q` / `Esc` | Quit |
