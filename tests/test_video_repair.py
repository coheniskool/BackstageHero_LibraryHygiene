import json
from pathlib import Path

import pytest

import video_repair as vr


class _FakeCompletedProcess:
    def __init__(self, stdout='', returncode=0):
        self.stdout = stdout
        self.returncode = returncode


def _ffprobe_rate_json(r_rate, avg_rate):
    return json.dumps({'streams': [{'r_frame_rate': r_rate, 'avg_frame_rate': avg_rate}]})


def _ffprobe_codec_json(codec_name):
    return json.dumps({'streams': [{'codec_name': codec_name}]})


# --- probe_frame_rate --------------------------------------------------

def test_probe_frame_rate_true_for_vfr(monkeypatch, tmp_path):
    monkeypatch.setattr(vr.subprocess, 'run',
                         lambda *a, **k: _FakeCompletedProcess(_ffprobe_rate_json('30/1', '29/1')))
    assert vr.probe_frame_rate(tmp_path / 'video.mp4') is True


def test_probe_frame_rate_false_for_cfr(monkeypatch, tmp_path):
    monkeypatch.setattr(vr.subprocess, 'run',
                         lambda *a, **k: _FakeCompletedProcess(_ffprobe_rate_json('30/1', '30/1')))
    assert vr.probe_frame_rate(tmp_path / 'video.mp4') is False


def test_probe_frame_rate_false_on_ffprobe_failure(monkeypatch, tmp_path):
    def _raise(*a, **k):
        raise OSError('ffprobe not found')
    monkeypatch.setattr(vr.subprocess, 'run', _raise)
    assert vr.probe_frame_rate(tmp_path / 'video.mp4') is False


# --- probe_video_codec --------------------------------------------------

def test_probe_video_codec_returns_codec_name(monkeypatch, tmp_path):
    monkeypatch.setattr(vr.subprocess, 'run', lambda *a, **k: _FakeCompletedProcess(_ffprobe_codec_json('vp9')))
    assert vr.probe_video_codec(tmp_path / 'video.webm') == 'vp9'


def test_probe_video_codec_none_on_failure(monkeypatch, tmp_path):
    def _raise(*a, **k):
        raise OSError('ffprobe not found')
    monkeypatch.setattr(vr.subprocess, 'run', _raise)
    assert vr.probe_video_codec(tmp_path / 'video.webm') is None


# --- reencode_to_cfr --------------------------------------------------

def test_reencode_to_cfr_success_replaces_file(monkeypatch, tmp_path):
    video = tmp_path / 'video.mp4'
    video.write_bytes(b'original bytes')

    def _fake_run(cmd, **kwargs):
        # simulate ffmpeg writing its output to the temp path it was given
        Path(cmd[-1]).write_bytes(b're-encoded bytes')
        return _FakeCompletedProcess()

    monkeypatch.setattr(vr.subprocess, 'run', _fake_run)

    ok = vr.reencode_to_cfr(video)

    assert ok is True
    assert video.read_bytes() == b're-encoded bytes'
    assert list(tmp_path.glob('*.mp4')) == [video]  # no leftover temp file


def test_reencode_to_cfr_failure_cleans_up_temp_and_leaves_original(monkeypatch, tmp_path):
    video = tmp_path / 'video.mp4'
    video.write_bytes(b'original bytes')

    def _raise(cmd, **kwargs):
        raise RuntimeError('ffmpeg crashed')

    monkeypatch.setattr(vr.subprocess, 'run', _raise)

    ok = vr.reencode_to_cfr(video)

    assert ok is False
    assert video.read_bytes() == b'original bytes'
    assert list(tmp_path.glob('*.mp4')) == [video]  # temp file cleaned up, not left behind


# --- ensure_playable --------------------------------------------------

def test_ensure_playable_no_file_returns_ok(tmp_path):
    result = vr.ensure_playable(tmp_path / 'missing.mp4')
    assert result == {'status': 'ok', 'detail': 'no video file'}


def test_ensure_playable_cfr_video_is_ok(monkeypatch, tmp_path):
    video = tmp_path / 'video.mp4'
    video.write_bytes(b'x')
    monkeypatch.setattr(vr, '_probe_video_info', lambda p: (None, False))

    result = vr.ensure_playable(video)

    assert result['status'] == 'ok'


def test_ensure_playable_vfr_video_gets_reencoded(monkeypatch, tmp_path):
    video = tmp_path / 'video.mp4'
    video.write_bytes(b'x')
    monkeypatch.setattr(vr, '_probe_video_info', lambda p: (None, True))
    monkeypatch.setattr(vr, 'reencode_to_cfr', lambda p: True)

    result = vr.ensure_playable(video)

    assert result['status'] == 'reencoded_cfr'


def test_ensure_playable_reencode_failure_is_reported(monkeypatch, tmp_path):
    video = tmp_path / 'video.mp4'
    video.write_bytes(b'x')
    monkeypatch.setattr(vr, '_probe_video_info', lambda p: (None, True))
    monkeypatch.setattr(vr, 'reencode_to_cfr', lambda p: False)

    result = vr.ensure_playable(video)

    assert result['status'] == 'reencode_failed'


def test_ensure_playable_dry_run_vfr_never_calls_reencode(monkeypatch, tmp_path):
    video = tmp_path / 'video.mp4'
    video.write_bytes(b'original bytes')
    monkeypatch.setattr(vr, '_probe_video_info', lambda p: (None, True))
    called = []
    monkeypatch.setattr(vr, 'reencode_to_cfr', lambda p: called.append(1) or True)

    result = vr.ensure_playable(video, dry_run=True)

    assert result['status'] == 'reencoded_cfr'
    assert '(dry-run, not applied)' in result['detail']
    assert called == []
    assert video.read_bytes() == b'original bytes'  # untouched


def test_ensure_playable_dry_run_never_removes_codec(monkeypatch, tmp_path):
    video = tmp_path / 'video.webm'
    video.write_bytes(b'x')
    monkeypatch.setattr(vr, '_probe_video_info', lambda p: ('vp9', False))

    result = vr.ensure_playable(video, allow_codec_removal=True, dry_run=True)

    assert result['status'] == 'removed_unsupported_codec'
    assert '(dry-run, not applied)' in result['detail']
    assert video.exists()  # never actually removed


def test_ensure_playable_inline_mode_never_removes_codec(monkeypatch, tmp_path):
    """allow_codec_removal defaults to False -- the inline post-download hook
    must never delete a video for its codec (BackstageHero's own downloads
    are always remuxed AVC .mp4; codec removal is standalone-scan-only).
    The merged probe still reports the codec it saw (one ffprobe call
    answers both the VFR and codec questions regardless of mode), but that
    information must never be acted on outside allow_codec_removal."""
    video = tmp_path / 'video.webm'
    video.write_bytes(b'x')
    monkeypatch.setattr(vr, '_probe_video_info', lambda p: ('vp9', False))

    result = vr.ensure_playable(video)  # allow_codec_removal defaults False

    assert video.exists()
    assert result['status'] == 'ok'


def test_ensure_playable_standalone_mode_removes_unsupported_webm_codec(monkeypatch, tmp_path):
    video = tmp_path / 'video.webm'
    video.write_bytes(b'x')
    monkeypatch.setattr(vr, '_probe_video_info', lambda p: ('vp9', False))

    result = vr.ensure_playable(video, allow_codec_removal=True)

    assert result['status'] == 'removed_unsupported_codec'
    assert not video.exists()


def test_ensure_playable_standalone_mode_keeps_vp8_webm(monkeypatch, tmp_path):
    video = tmp_path / 'video.webm'
    video.write_bytes(b'x')
    monkeypatch.setattr(vr, '_probe_video_info', lambda p: ('vp8', False))

    result = vr.ensure_playable(video, allow_codec_removal=True)

    assert result['status'] == 'ok'
    assert video.exists()


def test_ensure_playable_calls_the_combined_probe_only_once(monkeypatch, tmp_path):
    """Regression for the perf-simplification merge (finding B15): a webm
    being checked in standalone mode used to cost two separate ffprobe
    calls (codec, then frame rate). Must now be exactly one."""
    video = tmp_path / 'video.webm'
    video.write_bytes(b'x')
    calls = []

    def _counting(p):
        calls.append(p)
        return 'vp8', False

    monkeypatch.setattr(vr, '_probe_video_info', _counting)

    result = vr.ensure_playable(video, allow_codec_removal=True)

    assert result['status'] == 'ok'
    assert len(calls) == 1


# --- scan_and_repair_video_library --------------------------------------------------

def test_scan_and_repair_video_library_processes_all_folders(monkeypatch, tmp_path):
    (tmp_path / 'Song A').mkdir()
    (tmp_path / 'Song A' / 'video.mp4').write_bytes(b'x')
    (tmp_path / 'Song B').mkdir()
    (tmp_path / 'Song B' / 'video.webm').write_bytes(b'x')
    (tmp_path / 'Song C').mkdir()  # no video at all
    (tmp_path / '_needs_review').mkdir()  # leading-underscore folder, must be skipped
    (tmp_path / '_needs_review' / 'video.mp4').write_bytes(b'x')

    calls = []

    def _fake_ensure_playable(video_path, *, allow_codec_removal=False, dry_run=False):
        calls.append((Path(video_path).parent.name, allow_codec_removal))
        if 'Song B' in str(video_path):
            return {'status': 'removed_unsupported_codec', 'detail': 'video.webm (vp9) removed'}
        return {'status': 'ok', 'detail': ''}

    monkeypatch.setattr(vr, 'ensure_playable', _fake_ensure_playable)

    counts = vr.scan_and_repair_video_library(tmp_path)

    assert ('Song A', True) in calls
    assert ('Song B', True) in calls
    assert all(name != '_needs_review' for name, _ in calls)
    assert counts == {'ok': 1, 'removed_unsupported_codec': 1}
    assert len(calls) == 2  # Song C has no video, never calls ensure_playable


def test_scan_and_repair_survives_one_video_raising(monkeypatch, tmp_path):
    """Perf-simplification: per-video repair now runs on a thread pool. A
    single video's ensure_playable raising must not lose the rest of the
    batch, and every video must still be accounted for in the final counts
    regardless of which order the threads finish in."""
    for i in range(3):
        song = tmp_path / f'Song{i}'
        song.mkdir()
        (song / 'video.mp4').write_bytes(b'x')
    bad = tmp_path / 'Bad'
    bad.mkdir()
    (bad / 'video.mp4').write_bytes(b'x')

    def _fake_ensure_playable(video_path, *, allow_codec_removal=False, dry_run=False):
        if 'Bad' in str(video_path):
            raise OSError('simulated unlink failure')
        return {'status': 'ok', 'detail': ''}

    monkeypatch.setattr(vr, 'ensure_playable', _fake_ensure_playable)

    counts = vr.scan_and_repair_video_library(tmp_path)

    assert counts.get('ok', 0) == 3
    assert counts.get('reencode_failed', 0) == 1
    assert sum(counts.values()) == 4   # every video accounted for, none lost


def test_scan_and_repair_video_library_checks_every_video_in_a_folder(monkeypatch, tmp_path):
    """Regression: a folder with a good video.mp4 AND a stale video.webm must
    have BOTH inspected -- find_video_file() returns only the first match
    (mp4 shadows webm), which would leave a broken VP9 webm unexamined
    forever."""
    song = tmp_path / 'Song Both'
    song.mkdir()
    (song / 'video.mp4').write_bytes(b'x')
    (song / 'video.webm').write_bytes(b'x')

    seen = []
    monkeypatch.setattr(vr, 'ensure_playable',
                         lambda video_path, *, allow_codec_removal=False, dry_run=False:
                         seen.append(Path(video_path).name) or {'status': 'ok', 'detail': ''})

    vr.scan_and_repair_video_library(tmp_path)

    assert set(seen) == {'video.mp4', 'video.webm'}


@pytest.mark.parametrize('name, encoder', [('video.webm', 'libvpx'),
                                          ('video.mp4', 'libx264')])
def test_reencode_to_cfr_names_a_codec_clone_hero_can_play(
        monkeypatch, tmp_path, name, encoder):
    """ffmpeg's default encoder for .webm is VP9, which Clone Hero cannot
    decode and the library scan then deletes."""
    video = tmp_path / name
    video.write_bytes(b'original bytes')
    seen = {}

    def _run(cmd, **kwargs):
        seen['cmd'], seen['kwargs'] = cmd, kwargs
        return _FakeCompletedProcess()

    monkeypatch.setattr(vr.subprocess, 'run', _run)

    assert vr.reencode_to_cfr(video) is True
    assert seen['cmd'][seen['cmd'].index('-c:v') + 1] == encoder
    assert seen['kwargs']['timeout'] == vr.REENCODE_TIMEOUT_SECONDS
    assert Path(seen['cmd'][-1]).name.startswith('video.sync.')
