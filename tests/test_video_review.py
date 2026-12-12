import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest
from PIL import Image

import video_review

needs_ffmpeg = pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')


def test_frame_times():
    assert video_review.frame_times(200) == [10.0, 100.0, 150.0, 190.0]


def test_frame_times_short_video_stays_inside():
    assert all(0 <= t < 8 for t in video_review.frame_times(8))


def test_move_crosses_screens_and_clamps():
    assert video_review.move(15, 'Right', 40) == 16
    assert video_review.move(13, 'Down', 40) == 17
    assert video_review.move(0, 'Left', 40) == 0
    assert video_review.move(38, 'Down', 40) == 39


@needs_ffmpeg
def test_marked_videos_are_deleted_only_after_confirming(tmp_path):
    tk = pytest.importorskip('tkinter')
    songs = []
    for name in ('a', 'b'):
        folder = tmp_path / name
        folder.mkdir()
        (folder / 'song.ini').write_text(
            '[song]\nname = x\nbackstagehero_source = vid_' + name + '\n')
        subprocess.run(
            ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
             'testsrc=duration=25:size=320x180:rate=5', '-pix_fmt', 'yuv420p',
             str(folder / 'video.mp4')], check=True)
        songs.append(SimpleNamespace(folder=str(folder), label=name))
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip('no display')
    dumped, closed = [], []
    dialog = video_review.VideoReviewDialog(
        root, songs, on_dumped=dumped.append, on_close=closed.append,
        thumb_size=(160, 90))
    try:
        dialog.toggle_mark()                       # nothing loaded yet
        assert not dialog._marked

        deadline = time.time() + 30
        while len(dialog._sheets) < 2 and time.time() < deadline:
            root.update()
            time.sleep(0.05)
        assert all(dialog._sheets[i] is not None for i in (0, 1))

        dialog.toggle_mark()
        dialog._go(1)
        dialog.toggle_mark()
        dialog.confirm_delete()                    # Enter while browsing
        dialog.finish()                            # Esc -> check screen
        assert dialog._view == [0, 1]
        assert (tmp_path / 'a' / 'video.mp4').exists()

        dialog.back_to_browsing()
        assert dialog._index == 1 and dialog._marked == {0, 1}
        dialog.finish()
        dialog._go(1)
        dialog.toggle_mark()                       # keep b after all
        dialog.confirm_delete()

        assert not (tmp_path / 'a' / 'video.mp4').exists()
        assert (tmp_path / 'b' / 'video.mp4').exists()
        assert 'vid_a' in (tmp_path / 'a' / 'song.ini').read_text()
        assert dumped == [songs[0]] and closed == [1]
    finally:
        root.destroy()


@pytest.fixture
def open_dialog(tmp_path, monkeypatch):
    """A review dialog over fake videos, with the snapshots stubbed out so no
    ffmpeg is needed. Returns open(sources) -> (dialog, folders), one song per
    entry; a None entry gets no stored source ID."""
    tk = pytest.importorskip('tkinter')
    monkeypatch.setattr(video_review, 'contact_sheet',
                        lambda path, w, h: Image.new('RGB', (w, h)))
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip('no display')

    def _load_all(dialog, count):
        deadline = time.time() + 30
        while len(dialog._sheets) < count and time.time() < deadline:
            dialog._show_page()
            root.update()
            time.sleep(0.05)
        assert len(dialog._sheets) >= count

    def _open(sources):
        songs = []
        for n, source in enumerate(sources):
            folder = tmp_path / f's{n:02}'
            folder.mkdir()
            line = f'backstagehero_source = {source}\n' if source else ''
            (folder / 'song.ini').write_text('[song]\nname = x\n' + line)
            (folder / 'video.mp4').write_bytes(b'original')
            songs.append(SimpleNamespace(folder=str(folder), label=folder.name))
        dialog = video_review.VideoReviewDialog(root, songs, thumb_size=(160, 90))
        # a dialog only requests two screens ahead, so visit each one
        for start in range(0, len(songs), video_review.PAGE):
            dialog._go(start)
            _load_all(dialog, min(start + video_review.PAGE, len(songs)))
        dialog._go(0)
        return dialog, [tmp_path / s.label for s in songs]

    yield _open
    root.destroy()


def _mark_all(dialog, count):
    for i in range(count):
        dialog._go(i)
        dialog.toggle_mark()


def test_check_screen_flags_videos_with_no_stored_source(open_dialog):
    dialog, _ = open_dialog(['vid_a', None])
    _mark_all(dialog, 2)
    dialog.finish()

    assert 'NO SOURCE' not in dialog._cells[0][1].cget('text')
    assert 'NO SOURCE' in dialog._cells[1][1].cget('text')


def test_a_video_changed_since_review_is_not_deleted(open_dialog):
    dialog, (folder,) = open_dialog(['old'])
    _mark_all(dialog, 1)
    dialog.finish()
    (folder / 'video.mp4').write_bytes(b'a newer and different video')

    dialog.confirm_delete()
    dialog.confirm_delete()                        # a retry must not take it

    assert (folder / 'video.mp4').read_bytes() == b'a newer and different video'
    assert 'old' in (folder / 'song.ini').read_text()
    assert 'backstagehero_rejected' not in (folder / 'song.ini').read_text()


def test_nothing_is_deleted_until_every_check_screen_was_shown(open_dialog):
    count = video_review.PAGE + 1
    dialog, folders = open_dialog(['v'] * count)
    _mark_all(dialog, count)
    dialog.finish()

    dialog.confirm_delete()
    assert all((f / 'video.mp4').exists() for f in folders)

    dialog._go(video_review.PAGE)                  # look at screen 2
    dialog.confirm_delete()
    assert not any((f / 'video.mp4').exists() for f in folders)


def test_flagged_songs_keeps_listed_videos_likely_wrong_first(tmp_path):
    songs = [SimpleNamespace(folder=str(tmp_path / n), has_video=n != 'novideo')
             for n in ('suspect', 'wrong', 'unlisted', 'novideo')]
    listing = tmp_path / 'flags.csv'
    rows = [('suspect', 'suspect'), ('wrong', 'likely_wrong'),
            ('novideo', 'suspect'), ('gone', 'suspect')]
    listing.write_text(
        'folder,verdict\n' + ''.join(f'{tmp_path / n},{v}\n' for n, v in rows),
        encoding='utf-8-sig')

    found, unmatched = video_review.flagged_songs(listing, songs)

    assert found == [songs[1], songs[0]]
    assert unmatched == 2


def test_flagged_songs_rejects_a_list_without_folders(tmp_path):
    listing = tmp_path / 'flags.csv'
    listing.write_text('name\nx\n')
    with pytest.raises(ValueError):
        video_review.flagged_songs(listing, [])
