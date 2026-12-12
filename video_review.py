# Keyboard-driven review grid: 16 videos per screen, four snapshots each, so a
# lyric video or gameplay capture can be spotted and dumped without opening it.

import csv
import io
import logging
import os
import queue
import subprocess
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageTk

import static_art
from VideoDownload import NO_WINDOW, dump_video, get_stored_source

log = logging.getLogger('backstagehero')

COLS = ROWS = 4
PAGE = COLS * ROWS

_BG = '#1e1e2e'
_CELL = '#2a2a3c'
_TEXT = '#cdd6f4'
_SUBTEXT = '#8a8fa8'
_HILITE = '#f9e2af'
_RED = '#f38ba8'

_STEP = {'Left': -1, 'Right': 1, 'Up': -COLS, 'Down': COLS}


def frame_times(duration):
    """The four snapshot positions: 10s in, 50%, 75%, 10s before the end.

    Clamped so a video shorter than 20s still yields frames from inside it.
    """
    last = max(duration - 0.5, 0.0)
    return [min(max(t, 0.0), last)
            for t in (10.0, duration * 0.5, duration * 0.75, duration - 10.0)]


def move(index, key, total):
    """New highlight position after an arrow key. Walking off the edge of a
    screen lands on the neighbouring one, since screens are just slices of
    one long list."""
    return min(max(index + _STEP[key], 0), total - 1)


def flagged_songs(csv_path, songs):
    """Songs named by a flag list, likely_wrong ones first.

    The list is a CSV with a 'folder' column and an optional 'verdict' one.
    Returns (matching songs that have a video, how many listed folders matched
    none of them).
    """
    def key(folder):
        return os.path.normcase(os.path.normpath(folder))

    with open(csv_path, encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        if 'folder' not in (reader.fieldnames or []):
            raise ValueError("the file has no 'folder' column")
        ranks = {}
        for row in reader:
            if row['folder']:
                ranks[key(row['folder'])] = 0 if row.get('verdict') == 'likely_wrong' else 1
    found = [s for s in songs if s.has_video and key(s.folder) in ranks]
    found.sort(key=lambda s: ranks[key(s.folder)])
    return found, len(ranks) - len({key(s.folder) for s in found})


def _signature(video_path):
    """(size, mtime) identifying the file on disk, or None if it is gone."""
    try:
        st = Path(video_path).stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _frame(video_path, timestamp, width, height):
    """One letterboxed frame as a PIL image, or None."""
    vf = (f'scale={width}:{height}:force_original_aspect_ratio=decrease,'
          f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2')
    try:
        result = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-ss', f'{timestamp:.3f}',
             '-i', str(video_path), '-frames:v', '1', '-vf', vf,
             '-f', 'image2pipe', '-c:v', 'png', '-'],
            check=True, capture_output=True, stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW, timeout=30)
        return Image.open(io.BytesIO(result.stdout)).convert('RGB')
    except Exception as e:
        log.warning('review snapshot failed %s @ %.1fs: %s', video_path, timestamp, e)
        return None


def contact_sheet(video_path, width, height):
    """The video's four snapshots as one 2x2 image, or None if none decoded."""
    duration, _ = static_art._probe_duration_and_bitrate(video_path)
    if not duration:
        return None
    w, h = width // 2, height // 2
    sheet = Image.new('RGB', (w * 2, h * 2), 'black')
    got = False
    for i, t in enumerate(frame_times(duration)):
        frame = _frame(video_path, t, w - 1, h - 1)
        if frame is not None:
            sheet.paste(frame, ((i % 2) * w, (i // 2) * h))
            got = True
    return sheet if got else None


class VideoReviewDialog(tk.Toplevel):
    """Two screens: mark the wrong videos, then check them before deleting.

    Browsing: arrows move, Space marks or unmarks, Esc finishes -- straight
    out if nothing is marked, otherwise to the confirmation screen.
    Confirming: only the marked videos are shown. Space unmarks one to keep
    it, Enter deletes what is still marked, Backspace returns to browsing and
    Esc leaves without deleting. Nothing is deleted anywhere else.
    """

    def __init__(self, parent, songs, on_dumped=None, on_close=None,
                 thumb_size=None):
        super().__init__(parent)
        self._songs = list(songs)
        self._on_dumped = on_dumped
        self._on_close = on_close
        self._index = 0        # position within self._view
        self._view = range(len(self._songs))   # song indices on show
        self._confirming = False
        self._browse_index = 0
        self._marked = set()
        self._sheets = {}      # index -> PIL image, or None if it would not decode
        self._futures = {}     # index -> Future
        self._dumped = set()
        self._reviewed = {}    # index -> _signature of the file previewed
        self._no_source = set()    # marked, with no ID to re-fetch by
        self._screens_shown = set()    # check screens, by first position
        self._results = queue.Queue()
        self._pool = ThreadPoolExecutor(max_workers=4)
        self._photos = []
        self._closed = False

        self.title('Review videos')
        self.configure(bg=_BG)
        if thumb_size is None:
            thumb_size = self._fit_thumbnails()
        self._size = thumb_size

        self._build()
        for key in _STEP:
            self.bind(f'<{key}>', self._on_arrow)
        self.bind('<space>', lambda _e: self.toggle_mark())
        self.bind('<Return>', lambda _e: self.confirm_delete())
        self.bind('<BackSpace>', lambda _e: self.back_to_browsing())
        self.bind('<Escape>', lambda _e: self.finish())
        self.protocol('WM_DELETE_WINDOW', self.finish)

        self._show_page()
        self._poll_id = self.after(100, self._poll)
        self.after(50, self._take_focus)

    def _fit_thumbnails(self):
        """Thumbnail size that fills the maximised window.

        Measured from the window itself: under display scaling,
        winfo_screenwidth() can report a smaller screen than the pixels the
        window actually gets.
        """
        try:
            self.state('zoomed')
        except tk.TclError:
            self.geometry('1280x800')
        self.update()
        width = (self.winfo_width() - 80) // COLS
        height = (self.winfo_height() - 140) // ROWS - 34
        width = max(min(width, height * 16 // 9), 160)
        return width, width * 9 // 16

    def _take_focus(self):
        try:
            self.state('zoomed')
        except tk.TclError:
            pass
        self.grab_set()
        self.focus_force()

    def _build(self):
        self._header = tk.Label(self, bg=_BG, fg=_TEXT, font=('Segoe UI', 10))
        self._header.pack(pady=(6, 2))
        grid = tk.Frame(self, bg=_BG)
        grid.pack(expand=True)
        blank = tk.PhotoImage(master=self, width=1, height=1)
        self._blank = blank
        self._cells = []
        for n in range(PAGE):
            box = tk.Frame(grid, bg=_BG, highlightthickness=4,
                           highlightbackground=_BG, highlightcolor=_BG)
            box.grid(row=n // COLS, column=n % COLS, padx=2, pady=2)
            image = tk.Label(box, image=blank, bg=_CELL, fg=_SUBTEXT, bd=0,
                             compound='center', width=self._size[0],
                             height=self._size[1], font=('Segoe UI', 11, 'bold'))
            image.pack()
            caption = tk.Label(box, bg=_BG, fg=_SUBTEXT, font=('Segoe UI', 9),
                               width=1, anchor='w')
            caption.pack(fill='x')
            image.bind('<Button-1>', lambda _e, i=n: self._select_cell(i))
            self._cells.append((box, image, caption))
        self._footer = tk.Label(self, bg=_BG, fg=_SUBTEXT,
                                font=('Segoe UI', 10))
        self._footer.pack(pady=(2, 6))

    # -- paging and loading

    @property
    def _page_start(self):
        return self._index // PAGE * PAGE

    def _show_page(self):
        start = self._page_start
        if self._confirming:
            self._screens_shown.add(start)
        # this screen first, then the next one so paging forward is instant
        wanted = self._view[start:start + PAGE * 2]
        for i, future in list(self._futures.items()):
            if i not in wanted and future.cancel():
                del self._futures[i]
        for i in wanted:
            if i not in self._futures and i not in self._sheets:
                path = Path(self._songs[i].folder) / 'video.mp4'
                self._futures[i] = self._pool.submit(self._load, i, path)
        self._photos = [None] * PAGE
        for n in range(PAGE):
            self._draw(n)
        self._show_status()
        self._highlight()

    def _show_status(self, message=None, color=_SUBTEXT):
        screen = self._page_start // PAGE + 1
        pages = (len(self._view) - 1) // PAGE + 1
        count = len(self._marked)
        if self._confirming:
            header = (f'CHECK BEFORE DELETING  ·  {count} marked  ·  '
                      f'screen {screen} of {pages}')
            keys = (f'Enter: delete {count}    Space: keep / re-mark    '
                    'Backspace: back    Esc: close without deleting')
        else:
            header = (f'Screen {screen} of {pages}  ·  '
                      f'{len(self._songs)} videos  ·  {count} marked')
            keys = ('Arrows: move    Space: mark wrong video    '
                    'Esc: finish and check marked')
        self._header.configure(text=header,
                               fg=_HILITE if self._confirming else _TEXT)
        self._footer.configure(text=message or keys, fg=color)

    def _load(self, index, path):
        # taken first, so a swap while ffmpeg is reading still counts
        signature = _signature(path)
        try:
            sheet = contact_sheet(path, *self._size)
        except Exception:
            log.exception('review snapshots failed: %s', path)
            sheet = None
        self._results.put((index, sheet, signature))

    def _poll(self):
        while not self._results.empty():
            index, sheet, self._reviewed[index] = self._results.get()
            self._sheets[index] = sheet
            if index in self._view:
                n = self._view.index(index) - self._page_start
                if 0 <= n < PAGE:
                    self._draw(n)
        self._poll_id = self.after(100, self._poll)

    def _draw(self, n):
        _box, image, caption = self._cells[n]
        position = self._page_start + n
        photo = None
        text = ''
        label = ''
        color = _SUBTEXT
        if position < len(self._view):
            i = self._view[position]
            label = self._songs[i].label
            if i in self._dumped:
                text, color = 'DELETED', _RED
            elif i not in self._sheets:
                text = 'loading…'
            else:
                sheet = self._sheets[i]
                if sheet is None:
                    text = 'no preview'
                if i in self._marked:
                    text, color = 'WILL DELETE', 'white'
                    if self._confirming and i in self._no_source:
                        text += '\nNO SOURCE ID\ncannot re-download it'
                    if sheet is not None:
                        red = Image.new('RGB', sheet.size, (200, 30, 60))
                        sheet = Image.blend(sheet, red, 0.5)
                elif self._confirming:
                    text, color = 'KEEPING', _HILITE
                if sheet is not None:
                    photo = ImageTk.PhotoImage(sheet, master=self)
        self._photos[n] = photo
        image.configure(image=photo or self._blank, text=text, fg=color)
        caption.configure(text=label)

    def _highlight(self):
        current = self._index - self._page_start
        for n, (box, _image, caption) in enumerate(self._cells):
            on = n == current
            color = _HILITE if on else _BG
            box.configure(highlightbackground=color, highlightcolor=color)
            caption.configure(fg=_TEXT if on else _SUBTEXT)

    # -- input

    def _go(self, index):
        old_page = self._page_start
        self._index = index
        if self._page_start != old_page:
            self._show_page()
        else:
            self._highlight()

    def _on_arrow(self, event):
        self._go(move(self._index, event.keysym, len(self._view)))

    def _select_cell(self, n):
        position = self._page_start + n
        if position < len(self._view):
            self._go(position)

    def toggle_mark(self):
        i = self._view[self._index]
        # unloaded means unseen -- and ffmpeg may still hold the file open
        if i in self._dumped or i not in self._sheets:
            return
        self._marked ^= {i}
        self._draw(self._index - self._page_start)
        self._show_status()

    def finish(self):
        """Esc: out if there is nothing to lose, else check the marks first."""
        if self._confirming or not self._marked:
            self.close()
            return
        self._confirming = True
        self._browse_index = self._index
        self._view = sorted(self._marked)
        self._index = 0
        self._screens_shown = set()
        self._no_source = {i for i in self._view
                           if not get_stored_source(self._songs[i].folder)}
        self._show_page()

    def back_to_browsing(self):
        if not self._confirming:
            return
        self._confirming = False
        self._view = range(len(self._songs))
        self._index = self._browse_index
        self._show_page()

    def confirm_delete(self):
        """Delete what is still marked. Only reachable from the check screen."""
        if not self._confirming:
            return
        unseen = [start for start in range(0, len(self._view), PAGE)
                  if start not in self._screens_shown]
        if unseen:
            self._show_status(
                f'Nothing deleted yet: check screen {unseen[0] // PAGE + 1} '
                'first (arrow keys), then press Enter.', _HILITE)
            return
        failures = []
        for i in sorted(self._marked):
            song = self._songs[i]
            now = _signature(Path(song.folder) / 'video.mp4')
            if now is not None and now != self._reviewed.get(i):
                # not the file that was marked: unmark it and preview afresh
                self._marked.discard(i)
                del self._sheets[i]
                self._futures.pop(i, None)
                failures.append(f'{song.label}: the video changed since you '
                                'reviewed it, so it was kept')
                continue
            result = dump_video(song.folder)
            if result['status'] != 'dumped':
                failures.append(f'{song.label}: {result["detail"]}')
                continue
            self._marked.discard(i)
            self._dumped.add(i)
            if self._on_dumped:
                self._on_dumped(song)
        if not failures:
            self.close()
            return
        # stay put so the failures are seen; they remain marked for a retry
        self._show_page()
        self._show_status(
            f'Could not delete {len(failures)}. {failures[0]}    '
            '(Enter: retry    Esc: close)', _RED)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.after_cancel(self._poll_id)
        self._pool.shutdown(wait=False, cancel_futures=True)
        count = len(self._dumped)
        self.destroy()
        if self._on_close:
            self._on_close(count)
