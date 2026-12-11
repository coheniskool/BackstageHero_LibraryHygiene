# Keyboard-driven review grid: 16 videos per screen, four snapshots each, so a
# lyric video or gameplay capture can be spotted and dumped without opening it.

import io
import logging
import queue
import subprocess
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageTk

import static_art
from VideoDownload import NO_WINDOW, dump_video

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
    """Arrows move, Space dumps the highlighted video, Esc closes.

    Space acts immediately -- no confirmation, that is the point of the screen.
    The guard against accidents is that a box cannot be dumped until its
    snapshots have loaded, and the highlight never advances on its own, so a
    held key cannot walk through the library deleting it.
    """

    def __init__(self, parent, songs, on_dumped=None, on_close=None,
                 thumb_size=None):
        super().__init__(parent)
        self._songs = list(songs)
        self._on_dumped = on_dumped
        self._on_close = on_close
        self._index = 0
        self._sheets = {}      # index -> PIL image, or None if it would not decode
        self._futures = {}     # index -> Future
        self._dumped = set()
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
        self.bind('<space>', lambda _e: self.dump_current())
        self.bind('<Escape>', lambda _e: self.close())
        self.protocol('WM_DELETE_WINDOW', self.close)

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
        self._footer = tk.Label(
            self, bg=_BG, fg=_SUBTEXT, font=('Segoe UI', 10),
            text='Arrows: move    Space: delete wrong video    Esc: close')
        self._footer.pack(pady=(2, 6))

    # -- paging and loading

    @property
    def _page_start(self):
        return self._index // PAGE * PAGE

    def _show_page(self):
        start = self._page_start
        # this screen first, then the next one so paging forward is instant
        wanted = range(start, min(start + PAGE * 2, len(self._songs)))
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
        pages = (len(self._songs) - 1) // PAGE + 1
        self._header.configure(
            text=f'Screen {start // PAGE + 1} of {pages}  ·  '
                 f'{len(self._songs)} videos  ·  {len(self._dumped)} deleted')
        self._highlight()

    def _load(self, index, path):
        try:
            sheet = contact_sheet(path, *self._size)
        except Exception:
            log.exception('review snapshots failed: %s', path)
            sheet = None
        self._results.put((index, sheet))

    def _poll(self):
        while not self._results.empty():
            index, sheet = self._results.get()
            self._sheets[index] = sheet
            n = index - self._page_start
            if 0 <= n < PAGE:
                self._draw(n)
        self._poll_id = self.after(100, self._poll)

    def _draw(self, n):
        _box, image, caption = self._cells[n]
        i = self._page_start + n
        photo = None
        text = ''
        label = ''
        color = _SUBTEXT
        if i < len(self._songs):
            label = self._songs[i].label
            if i in self._dumped:
                text, color = 'DELETED', _RED
            elif i not in self._sheets:
                text = 'loading…'
            elif self._sheets[i] is None:
                text = 'no preview'
            else:
                photo = ImageTk.PhotoImage(self._sheets[i], master=self)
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
        self._go(move(self._index, event.keysym, len(self._songs)))

    def _select_cell(self, n):
        i = self._page_start + n
        if i < len(self._songs):
            self._go(i)

    def dump_current(self):
        i = self._index
        # unloaded means unseen -- and ffmpeg may still hold the file open
        if i in self._dumped or i not in self._sheets:
            return
        song = self._songs[i]
        result = dump_video(song.folder)
        if result['status'] != 'dumped':
            self._footer.configure(
                text=f'Could not delete {song.label}: {result["detail"]}', fg=_RED)
            return
        self._dumped.add(i)
        if self._on_dumped:
            self._on_dumped(song)
        self._show_page()
        self._footer.configure(text=f'{song.label}: {result["detail"]}', fg=_TEXT)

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
