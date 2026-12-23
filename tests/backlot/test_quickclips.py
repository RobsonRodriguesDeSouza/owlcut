"""Local quick clips (backlot/quickclips.py): planning, captions, end-to-end."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from backlot import quickclips as qc
from backlot import uploads

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _segments(n=40, each=6.0, gap=0.3):
    """n sentences of `each` seconds; every 3rd one is a question."""
    segs, words, t = [], [], 0.0
    for i in range(n):
        text = f"Sentence number {i} goes here" + ("?" if i % 3 == 0 else ".")
        segs.append({"start": t, "end": t + each, "text": text})
        toks = text.split()
        step = each / len(toks)
        for k, tok in enumerate(toks):
            words.append({"start": t + k * step, "end": t + (k + 1) * step - 0.05, "w": tok})
        t += each + gap
    return segs, words


def _opts(**kw):
    return qc._clean_form({"length": "short", "mode": "best", "count": 3, **kw})


def test_best_mode_picks_n_non_overlapping_sentence_windows():
    segs, words = _segments()
    rms = [-20.0] * 300
    out = qc.plan_clips(segs, words, rms, 300.0, _opts())
    assert len(out) == 3
    spans = sorted((c["start"], c["end"]) for c in out)
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))          # no overlap
    for c in out:
        assert 15 <= c["end"] - c["start"] <= 31                         # within the range (+ pads)
        assert c["text"].endswith((".", "?"))                            # whole sentences
        assert 0 <= c["score"] <= 100 and c["title"]


def test_all_mode_covers_the_video_in_order():
    segs, words = _segments(n=30)
    out = qc.plan_clips(segs, words, [], 190.0, _opts(mode="all"))
    assert len(out) >= 6
    assert all(a["end"] <= b["start"] + 0.5 for a, b in zip(out, out[1:]))
    covered = sum(c["end"] - c["start"] for c in out)
    assert covered > 0.85 * (segs[-1]["end"] - segs[0]["start"])


def test_long_pause_starts_a_new_clip():
    segs, words = _segments(n=10)
    for s in segs[5:]:            # 20 s of silence before sentence 5
        s["start"] += 20
        s["end"] += 20
    out = qc.plan_clips(segs, words, [], 100.0, _opts(mode="all"))
    assert not any(c["start"] < segs[4]["end"] < segs[5]["start"] < c["end"] for c in out)


def test_no_speech_falls_back_to_even_parts():
    out = qc.plan_clips([], [], [], 120.0, _opts(length="short", mode="best", count=2))
    assert len(out) == 2 and all(c["title"].startswith("Part") for c in out)
    assert qc.plan_clips([], [], [], 0, _opts()) == []


def test_caption_chunks_and_ass():
    words = [{"start": i * 0.4, "end": i * 0.4 + 0.35, "w": w} for i, w in
             enumerate("Hello world, this is a {tricky} test of captions!".split())]
    chunks = qc.caption_chunks(words)
    assert [len(c) for c in chunks][0] == 2                              # breaks after the comma
    assert all(len(c) <= 3 for c in chunks)
    ass = qc.build_ass(words, "highlight", "#FFD400", 5.0)
    assert "PlayResY: 1920" in ass and "&H0000D4FF" in ass                # accent as &HBBGGRR
    assert "{tricky}" not in ass and "(TRICKY)" in ass                    # braces can't inject tags
    dialogue = [l for l in ass.splitlines() if l.startswith("Dialogue:")]
    assert len(dialogue) == len(words)                                    # one event per highlighted word
    clean = qc.build_ass(words, "clean", "#FFD400", 5.0)
    assert len([l for l in clean.splitlines() if l.startswith("Dialogue:")]) == len(chunks)


def test_clean_form_rejects_bad_values():
    o = qc._clean_form({"length": "x", "mode": "y", "count": "999", "framing": "z", "captions": "q", "accent": "red"})
    assert o == {"length": "medium", "mode": "best", "count": 20, "framing": "auto", "zoom": "medium",
                 "captions": "highlight", "accent": qc.ACCENTS[0], "focus_start": None, "focus_end": None,
                 "hook": "box", "tighten": True}
    assert qc._clean_form({"hook": "bold", "tighten": False})["hook"] == "bold"
    assert qc._clean_form({"tighten": False})["tighten"] is False


def test_ids_are_validated(tmp_path, monkeypatch):
    monkeypatch.setattr(qc, "QUICK_DIR", tmp_path)
    for bad in ("../x", "A", ""):
        with pytest.raises(KeyError):
            qc.get(bad)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_end_to_end_without_speech(tmp_path, monkeypatch):
    monkeypatch.setattr(qc, "QUICK_DIR", tmp_path / "quick")
    monkeypatch.setattr(uploads, "UPLOAD_DIR", tmp_path / "uploads")
    src = tmp_path / "wide.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=15:duration=40",
                    "-c:v", "libx264", "-y", str(src)], check=True)
    data = src.read_bytes()
    uid = uploads.start("wide.mp4", len(data))["id"]
    uploads.append(uid, 0, [data])
    uploads.finish(uid)

    from backlot import branding
    branding.save({"handle": "@owl"})                                    # watermark overlay in the graph
    doc = qc.create({"upload_id": uid, "length": "short", "mode": "all", "captions": "highlight"})
    qid = doc["id"]
    deadline = time.time() + 120
    while time.time() < deadline and qc.get(qid)["status"] == "running":
        time.sleep(0.3)
    doc = qc.get(qid)
    assert doc["status"] == "done", doc.get("error")
    assert len(doc["clips"]) == 1 and doc["clips"][0]["title"] == "Part 1"   # 40 s, no audio → one 22.5 s part
    out = qc.clip_path(qid, "q01")
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height",
                                       "-of", "json", str(out)], capture_output=True, text=True).stdout)
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)
    assert any(s["codec_type"] == "audio" for s in probe["streams"])     # silent track added
    first = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-frames:v", "1", "-vf", "scale=8:8,format=gray",
                            "-f", "rawvideo", "-"], capture_output=True).stdout
    assert sum(first) / len(first) < 20                                  # starts from black (fade in)
    assert qc.clip_path(qid, "q01", "thumb").is_file()
    z = qc.bundle_zip(qid)
    assert z.stat().st_size > 0 and qc.QUICK_DIR not in z.parents          # built outside the project
    # nothing but the clips is kept: the uploaded original and the audio are gone once it's done
    d = qc.QUICK_DIR / qid
    for _ in range(50):                                                # cleanup runs as the worker ends
        if qc.get(qid)["source"].get("discarded_at"):
            break
        time.sleep(0.1)
    assert not list(d.glob("source.*")) and not (d / "audio.wav").exists()
    assert (d / "clips" / "q01.mp4").is_file() and qc.get(qid)["source"].get("discarded_at")
    with pytest.raises(ValueError):                                      # upload can't be reused
        qc.create({"upload_id": uid})
    qc.delete(qid)
    with pytest.raises(KeyError):
        qc.get(qid)


def test_focus_range_limits_where_clips_come_from():
    segs, words = _segments(n=40)
    opts = qc._clean_form({"length": "short", "mode": "all", "focus_start": "1:00", "focus_end": "2:00"})
    assert opts["focus_start"] == 60 and opts["focus_end"] == 120
    out = qc.plan_clips(segs, words, [], 260.0, opts)
    assert out and all(59 <= c["start"] and c["end"] <= 121 for c in out)
    assert qc._clean_form({"focus_start": "2:00", "focus_end": "1:00"})["focus_end"] is None


def test_delete_reports_and_removes(tmp_path, monkeypatch):
    monkeypatch.setattr(qc, "QUICK_DIR", tmp_path / "quick")
    d = tmp_path / "quick" / "abc-123"
    (d / "clips").mkdir(parents=True)
    (d / "quick.json").write_text(json.dumps({"id": "abc-123", "title": "T", "status": "cancelled", "clips": []}))
    (d / "clips" / "q01.mp4").write_bytes(b"z" * 300)
    assert qc.delete("abc-123", dry_run=True)["bytes"] >= 300 and d.is_dir()
    qc.delete("abc-123")
    assert not d.exists()


def test_zip_download_recreates_the_owlcutvideos_folder(tmp_path, monkeypatch):
    """The folder in OwlCutVideos was removed by hand: downloading the zip saves the clips there again."""
    import json as _json
    import shutil as _sh
    from fastapi.testclient import TestClient
    from backlot import exports, quickclips, server

    monkeypatch.setattr(quickclips, "QUICK_DIR", tmp_path / "quick")
    qid = "demo-abc123"
    d = tmp_path / "quick" / qid
    (d / "clips").mkdir(parents=True)
    (d / "clips" / "q01.mp4").write_bytes(b"clip")
    (d / "quick.json").write_text(_json.dumps({"id": qid, "status": "done", "title": "Demo", "created_at": 1_700_000_000,
                                                "clips": [{"id": "q01", "title": "Hello", "start": 0, "end": 5}]}))
    first = quickclips.export(qid)
    _sh.rmtree(first)
    client = TestClient(server.create_app(), base_url="http://127.0.0.1:4750")
    assert client.get(f"/api/quickclips/{qid}/saved").json()["folder"] is None
    assert client.get(f"/api/quickclips/{qid}/zip").status_code == 200
    saved = client.get(f"/api/quickclips/{qid}/saved").json()["folder"]
    assert saved and (Path(saved) / "01 - Hello.mp4").read_bytes() == b"clip"
    assert Path(saved).parent == exports.root() / "Clips"


def test_zoom_makes_wide_videos_taller():
    # 16:9 whole frame: a 1080x608 band (about a third of the screen)
    assert qc.fit_box(1920, 1080)[2:] == (1080, 608)
    # zoom crops the sides first: 4:5 -> 1080x1350, 3:4 -> 1080x1440, 1:1 -> 1080x1080
    assert qc.zoom_crop(1920, 1080, "medium") == (864, 1080)
    assert qc.fit_box(1920, 1080, "medium")[2:] == (1080, 1350)
    assert qc.fit_box(1920, 1080, "strong")[2:] == (1080, 1440)
    assert qc.fit_box(1920, 1080, "light")[2:] == (1080, 1080)
    for zoom in (None, "light", "medium", "strong"):                    # always centred on the screen
        x, y, w, h = qc.fit_box(1920, 1080, zoom)
        assert x == 0 and y == qc.H - (y + h)
    # a source already narrower than the zoom keeps its whole frame
    assert qc.zoom_crop(1080, 1920, "medium") == (1080, 1920)
    # auto: vertical fills, wide zooms
    assert qc.resolve_framing("auto", 1080, 1920) == "fill"
    assert qc.resolve_framing("auto", 1920, 1080) == "zoom"
    assert qc.resolve_framing("fit", 1920, 1080) == "fit"
    assert [z["value"] for z in qc.options()["zooms"]] == ["light", "medium", "strong"]


def test_manual_scenes_are_validated():
    o = qc._clean_form({"mode": "manual", "scenes": [{"start": "0:05", "end": "0:20", "title": "  The   chase "}, {"start": 30, "end": 45}]})
    assert o["mode"] == "manual"
    assert o["scenes"] == [{"start": 5.0, "end": 20.0, "title": "The chase"}, {"start": 30.0, "end": 45.0, "title": ""}]
    for bad in ([], [{"start": 10, "end": 10.5}], [{"start": 0, "end": 120}], [{"start": "x", "end": 5}],
                [{"start": i, "end": i + 2} for i in range(0, 63, 3)]):
        with pytest.raises(ValueError):
            qc._clean_form({"mode": "manual", "scenes": bad})


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_manual_scenes_from_an_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(qc, "QUICK_DIR", tmp_path / "quick")
    monkeypatch.setattr(uploads, "UPLOAD_DIR", tmp_path / "uploads")
    src = tmp_path / "wide.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=15:duration=30",
                    "-c:v", "libx264", "-y", str(src)], check=True)
    data = src.read_bytes()
    uid = uploads.start("wide.mp4", len(data))["id"]
    uploads.append(uid, 0, [data])
    uploads.finish(uid)
    doc = qc.create({"upload_id": uid, "mode": "manual", "captions": "none",
                     "scenes": [{"start": 2, "end": 6, "title": "First"}, {"start": 20, "end": 23}]})
    qid = doc["id"]
    deadline = time.time() + 120
    while time.time() < deadline and qc.get(qid)["status"] == "running":
        time.sleep(0.3)
    doc = qc.get(qid)
    assert doc["status"] == "done", doc.get("error")
    assert [(c["title"], c["start"], c["duration"]) for c in doc["clips"]] == [("First", 2.0, 4.0), ("Scene 2", 20.0, 3.0)]
    # the scene title is kept as the hook, drawn on only when publishing: the clip itself is clean
    assert [(c["hook"], c["hook_burned"]) for c in doc["clips"]] == [("First", False), ("", False)]
    assert not list((qc.QUICK_DIR / qid / "clips").glob("*.ass"))
    for c in doc["clips"]:
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                str(qc.clip_path(qid, c["id"]))], capture_output=True, text=True).stdout
        assert abs(float(probe) - c["duration"]) < 0.3
    for _ in range(50):
        if qc.get(qid)["source"].get("discarded_at"):
            break
        time.sleep(0.1)
    assert not list((qc.QUICK_DIR / qid).glob("source.*"))


def test_silences_become_cuts():
    err = ("[silencedetect] silence_start: 0\n[silencedetect] silence_end: 1.5 | silence_duration: 1.5\n"
           "[silencedetect] silence_start: 4\n[silencedetect] silence_end: 6 | silence_duration: 2\n"
           "[silencedetect] silence_start: 9.2\n")
    sil = qc.parse_silences(err, 10.0)
    assert sil == [(0.0, 1.5), (4.0, 6.0), (9.2, 10.0)]
    keep = qc.keep_ranges(10.0, sil)
    # the opening silence goes completely, inner pauses keep 0.2 s each side, the tail keeps 0.2 s
    assert keep == [(1.3, 4.2), (5.8, 9.4)]
    assert qc.keep_ranges(10.0, [(3.0, 3.5)]) == [(0.0, 10.0)]            # short pause: untouched
    assert qc.keep_ranges(10.0, [(0.0, 9.6)]) == [(0.0, 10.0)]            # nearly all silent: untouched
    assert qc.remap_time(1.3, keep) == 0.0
    assert abs(qc.remap_time(6.0, keep) - (2.9 + 0.2)) < 1e-6
    assert qc.remap_time(5.0, keep) is None


def test_hook_text_wraps_and_is_placed_clear_of_the_watermark(tmp_path):
    lines = qc.wrap_hook("Nobody expected this plane crash at all", 66, False)
    assert 2 <= len(lines) <= 3 and all(len(l) <= 21 for l in lines)
    assert qc.wrap_hook("word " * 60, 66, False)[-1].endswith("…")
    # zoom 4:5 (picture from y=285): just inside the top of the picture, below TikTok's top bar
    box = qc.fit_box(1920, 1080, "medium")
    assert qc.hook_place(box, "Short hook", "box") == (8, 335)
    # watermark in that spot: the hook moves below it
    assert qc.hook_place(box, "Short hook", "box", [(60, 320, 300, 90), (40, 1500, 200, 100)]) == (8, 434)
    # whole frame (tall band above the picture): bottom-aligned just above the picture
    fit = qc.fit_box(1920, 1080)
    align, mv = qc.hook_place(fit, "Short hook", "box")
    assert align == 2 and mv == qc.H - (fit[1] - 40)
    from PIL import Image
    png = tmp_path / "mark.png"
    im = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    im.paste((255, 255, 255, 255), (60, 300, 360, 390))
    im.paste((255, 255, 255, 255), (40, 1500, 240, 1600))
    im.save(png)
    assert qc.mark_rects(png) == [(60, 300, 300, 90), (40, 1500, 200, 100)]
    ass = qc.build_ass([], "highlight", "#FFD400", 8.0,
                       {"text": "Wait for it", "kind": "accent", "until": 8.0, "align": 8, "margin_v": 335})
    hook = [l for l in ass.splitlines() if l.startswith("Dialogue:")]
    assert len(hook) == 1 and "Hook" in hook[0] and "\\an8" in hook[0] and "Wait for it" in hook[0]
    assert "Style: Hook" in ass and "&H0000D4FF" in ass          # colour box in the accent colour


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_long_pauses_are_cut_from_the_clip(tmp_path):
    src = tmp_path / "talk.mp4"
    # 2 s tone, 3 s silence, 2 s tone
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=7",
                    "-f", "lavfi", "-i", "sine=f=440:d=2", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=3",
                    "-f", "lavfi", "-i", "sine=f=440:d=2",
                    "-filter_complex", "[1][2][3]concat=n=3:v=0:a=1[a]", "-map", "0:v", "-map", "[a]",
                    "-c:v", "libx264", "-c:a", "aac", "-shortest", "-y", str(src)], check=True)
    media = qc._probe(src)
    opts = qc._clean_form({"captions": "clean", "framing": "fit"})
    words = [{"start": 0.2, "end": 0.8, "w": "Hello"}, {"start": 5.3, "end": 5.9, "w": "again"}]
    out = tmp_path / "out"
    out.mkdir()
    dur = qc._render_clip("t-silence", src, media, {"start": 0.0, "end": 7.0, "hook": "Watch this"},
                          words, opts, out, "c1")
    assert 4.0 < dur < 5.0                              # ~2.6 s of the pause was removed
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                            str(out / "c1.mp4")], capture_output=True, text=True).stdout
    assert abs(float(probe) - dur) < 0.3
    ass = (out / "c1.ass").read_text()
    assert "Watch this" in ass and "again" in ass
    again = next(l for l in ass.splitlines() if l.endswith("again"))
    assert again.split(",")[1] < "0:00:03.00"           # the second word moved earlier


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_captions_can_be_removed_from_a_finished_clip(tmp_path, monkeypatch):
    from backlot import library
    monkeypatch.setattr(qc, "QUICK_DIR", tmp_path / "quick")
    monkeypatch.setattr(uploads, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setenv("OWLCUT_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(library, "POSTS_FILE", tmp_path / "posts.json")
    monkeypatch.setattr(library, "DEFAULTS_FILE", tmp_path / "defaults.json")
    src = tmp_path / "mine.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=15:duration=20",
                    "-c:v", "libx264", "-y", str(src)], check=True)
    data = src.read_bytes()
    uid = uploads.start("mine.mp4", len(data))["id"]
    uploads.append(uid, 0, [data])
    uploads.finish(uid)
    doc = qc.create({"upload_id": uid, "mode": "manual", "captions": "highlight", "tighten": False,
                     "scenes": [{"start": 2, "end": 5, "title": "One"}, {"start": 8, "end": 12, "title": "Two"}]})
    qid = doc["id"]
    deadline = time.time() + 120
    while time.time() < deadline and qc.get(qid)["status"] == "running":
        time.sleep(0.3)
    assert qc.get(qid)["status"] == "done"
    rel = next(v["path"] for v in library.list_saved()[0]["videos"] if v["label"] == "Two")
    assert library.quick_clip_for(rel) == (qid, "q02")
    caps = library.post_state(rel)["captions"]
    assert {k: caps[k] for k in ("has_captions", "source", "hook", "hook_stays")} == \
        {"has_captions": True, "source": "upload", "hook": "Two", "hook_stays": False}
    # the original is found again (Spotlight in real life) because OwlCut deleted its own copy
    monkeypatch.setattr(qc, "find_original", lambda info: src)
    before = (tmp_path / "quick" / qid / "clips" / "q02.mp4").stat().st_mtime_ns
    st = library.remove_captions(rel)
    assert st["captions"]["has_captions"] is False
    clip = next(c for c in qc.get(qid)["clips"] if c["id"] == "q02")
    assert clip["captions"] == "none" and abs(clip["duration"] - 4.0) < 0.3
    assert (tmp_path / "quick" / qid / "clips" / "q02.mp4").stat().st_mtime_ns > before
    assert not list((tmp_path / "quick" / qid).glob("_redo_*"))           # nothing left behind
    with pytest.raises(ValueError):
        library.remove_captions(rel)                                         # already without captions


def test_original_file_must_match_the_length(tmp_path, monkeypatch):
    monkeypatch.setattr(qc.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(qc, "VOLUMES", tmp_path / "Volumes")
    monkeypatch.setattr(qc, "SOURCE_DIRS_FILE", tmp_path / "dirs.json")
    (tmp_path / "Volumes").mkdir()
    with pytest.raises(ValueError, match="wasn't found"):
        qc.find_original({"name": "gone.webm", "duration": 60})


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_original_on_an_external_drive_is_found_and_remembered(tmp_path, monkeypatch):
    monkeypatch.setattr(qc.subprocess, "run", subprocess.run)
    monkeypatch.setattr(qc, "VOLUMES", tmp_path / "Volumes")
    monkeypatch.setattr(qc, "SOURCE_DIRS_FILE", tmp_path / "dirs.json")
    folder = tmp_path / "Volumes" / "HD External" / "PS5" / "CREATE" / "Video Clips" / "Game"
    folder.mkdir(parents=True)
    vid = folder / "rec.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=3",
                    "-c:v", "libx264", "-y", str(vid)], check=True)
    monkeypatch.setattr(qc, "_scan_volumes", qc._scan_volumes)              # the real walk, on the fake drive
    assert qc.find_original({"name": "rec.mp4", "duration": 3}) == vid
    assert str(folder) in qc._remembered_dirs()                             # next time: checked first
    with pytest.raises(ValueError):
        qc.find_original({"name": "rec.mp4", "duration": 60})               # same name, different video


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_preview_is_a_phone_sized_still(tmp_path):
    import io
    from PIL import Image
    frame = io.BytesIO()
    Image.new("RGB", (1280, 720), (40, 90, 160)).save(frame, "JPEG")
    for form, image, hook in [({"framing": "zoom", "captions": "highlight", "hook": "box"}, frame.getvalue(), "Nobody saw this"),
                              ({"framing": "fill", "captions": "none", "hook": "none"}, None, ""),
                              ({"framing": "fit", "captions": "clean", "hook": "bold"}, b"not an image", "Wait")]:
        jpg = qc.preview_jpg(form, image, hook, width=360)
        im = Image.open(io.BytesIO(jpg))
        assert im.format == "JPEG" and im.size == (360, 640)
