import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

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
def test_space_dumps_only_the_highlighted_video_once_loaded(tmp_path):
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
        dialog.dump_current()                      # nothing loaded yet
        assert (tmp_path / 'a' / 'video.mp4').exists()

        deadline = time.time() + 30
        while len(dialog._sheets) < 2 and time.time() < deadline:
            root.update()
            time.sleep(0.05)
        assert all(dialog._sheets[i] is not None for i in (0, 1))

        dialog.dump_current()
        dialog.dump_current()                      # repeat press is a no-op
        assert not (tmp_path / 'a' / 'video.mp4').exists()
        assert (tmp_path / 'b' / 'video.mp4').exists()
        assert 'vid_a' in (tmp_path / 'a' / 'song.ini').read_text()
        assert dumped == [songs[0]]
        dialog.close()
        assert closed == [1]
    finally:
        root.destroy()
