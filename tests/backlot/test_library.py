"""Saved in OwlCutVideos: listing, post text per network, path safety."""

from __future__ import annotations

import pytest

from backlot import exports, library


@pytest.fixture
def saved(tmp_path, monkeypatch):
    monkeypatch.setenv("OWLCUT_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(library, "POSTS_FILE", tmp_path / "posts.json")
    monkeypatch.setattr(library, "DEFAULTS_FILE", tmp_path / "post_defaults.json")
    monkeypatch.setattr(library, "THUMBS_DIR", tmp_path / "thumbs")
    src = tmp_path / "c.mp4"
    src.write_bytes(b"clip")
    folder = exports.publish("clips", "quick:q", "Quick clips — Grand Theft Auto VI_20261121114025", 1_790_000_000,
                             [(src, "01 - is finally gonna happen.mp4"), (src, "02 - What.mp4")])
    (folder / "Publishing kit" / "TikTok").mkdir(parents=True)
    (folder / "Publishing kit" / "TikTok" / "01-x.mp4").write_bytes(b"dup")
    return folder


def test_lists_productions_and_cleans_titles(saved):
    prods = library.list_saved()
    assert len(prods) == 1
    p = prods[0]
    assert p["kind"] == "clips" and p["title"] == "Grand Theft Auto VI" and p["date"] and p["has_kit"]
    assert [v["label"] for v in p["videos"]] == ["is finally gonna happen", "What"]   # kit duplicates left out


def test_post_text_is_saved_per_network(saved):
    rel = library.list_saved()[0]["videos"][0]["path"]
    st = library.post_state(rel)
    assert st["posts"]["tiktok"]["caption"] == "is finally gonna happen" and not st["posts"]["tiktok"]["posted"]
    library.save_post(rel, "tiktok", {"caption": "GTA 6 is coming", "hashtags": "gta6, #gaming", "posted": True})
    st = library.post_state(rel)
    assert st["posts"]["tiktok"]["hashtags"] == ["#gta6", "#gaming"] and st["posts"]["tiktok"]["posted"]
    assert not st["posts"]["reels"]["posted"]
    assert library.list_saved()[0]["videos"][0]["posted"] == ["tiktok"]
    with pytest.raises(ValueError):
        library.save_post(rel, "tiktok", {"caption": "x" * 2201})
    with pytest.raises(ValueError):
        library.save_post(rel, "myspace", {})


@pytest.mark.parametrize("bad", ["../secret.mp4", "/etc/passwd", "~/x.mp4", "Clips/../../x.mp4", "Clips/a.txt", ""])
def test_paths_stay_inside_the_folder(saved, bad):
    with pytest.raises((ValueError, KeyError)):
        library.resolve(bad)


def test_api(saved):
    from fastapi.testclient import TestClient
    from backlot import server
    c = TestClient(server.create_app(), base_url="http://127.0.0.1:4750")
    data = c.get("/api/saved").json()
    rel = data["productions"][0]["videos"][1]["path"]
    assert c.get("/api/saved/video", params={"path": rel}).content == b"clip"
    r = c.put("/api/saved/post", json={"path": rel, "platform": "shorts", "title": "What?!"},
              headers={"Origin": "http://127.0.0.1:4750"})
    assert r.status_code == 200 and r.json()["title"] == "What?!"
    assert c.get("/api/saved/video", params={"path": "../x.mp4"}).status_code == 400
    assert c.put("/api/saved/post", json={"path": rel, "platform": "shorts"}, headers={"Origin": "http://evil.example"}).status_code in (400, 403)


def test_library_productions_lists_clips_and_rankings(tmp_path, monkeypatch):
    import json
    from backlot import quickclips, ranking

    monkeypatch.setattr(quickclips, "QUICK_DIR", tmp_path / "quick")
    monkeypatch.setattr(ranking, "RANKINGS_DIR", tmp_path / "rankings")
    job_list = [
        {"id": "agent-1", "project_id": "agent-1", "kind": "clips", "title": "Clips — Podcast", "status": "done", "created_at": 30},
        {"id": "agent-2", "kind": "clips", "title": "Running", "status": "running", "created_at": 40},
        {"id": "vid", "kind": "video", "title": "Topic", "status": "done", "created_at": 50},
    ]
    monkeypatch.setattr(library, "_agent_clip_count", lambda pid: 4)

    def quick(qid, status, n, created):
        d = quickclips.QUICK_DIR / qid
        d.mkdir(parents=True)
        (d / "quick.json").write_text(json.dumps({
            "id": qid, "title": "Quick clips — Grand Theft Auto VI_20261121114025", "status": status,
            "created_at": created, "updated_at": created, "clips": [{"id": f"q{i:02d}"} for i in range(1, n + 1)]}))
    quick("gta-a", "done", 6, 10)
    quick("gta-b", "cancelled", 2, 20)                                    # cancelled: has its own section
    rd = ranking.RANKINGS_DIR / "top-6"
    rd.mkdir(parents=True)
    monkeypatch.setattr(ranking, "list_all", lambda: [
        {"id": "top-6", "title": "Top 6 gols", "status": "done", "entries": 6, "thumbnail": "https://i.ytimg.com/x.jpg",
         "has_video": True, "updated_at": 60},
        {"id": "draft", "title": "Draft", "status": None, "entries": 2, "thumbnail": "", "has_video": False, "updated_at": 70},
    ])
    monkeypatch.setattr(ranking, "get", lambda rid: {"id": rid, "created_at": 60})

    rows = library.productions(job_list)
    assert [(r["kind"], r["id"]) for r in rows] == [("ranking", "top-6"), ("clips", "agent-1"), ("quick", "gta-a")]
    q = rows[2]
    assert q["theme"] == "Grand Theft Auto VI" and q["count"] == 6 and q["unit"] == "clips" and q["engine"] == "Local"
    assert q["thumb"] == "/api/quickclips/gta-a/thumb/q01" and q["open"] == "/clips/quick/gta-a"
    assert rows[1]["theme"] == "Podcast" and rows[1]["count"] == 4 and rows[1]["open"] == "/clips/agent-1"
    assert rows[0]["unit"] == "entries" and rows[0]["count"] == 6 and rows[0]["open"] == "/ranking/top-6"


def test_hashtags_typed_without_spaces_are_split():
    from backlot.clipper import _clean_tags
    assert _clean_tags("#gta6#gta#gamming#gta6activities") == ["#gta6", "#gta", "#gamming", "#gta6activities"]
    assert _clean_tags("gta6, #gaming  #gta6") == ["#gta6", "#gaming"]
    assert _clean_tags(["#a#b", "c"]) == ["#a", "#b", "#c"]


def test_default_hashtags_fill_new_posts_only(saved):
    rel0, rel1 = [v["path"] for v in library.list_saved()[0]["videos"]]
    library.save_post(rel0, "tiktok", {"hashtags": "#mine"})
    assert library.post_defaults()["hashtags"] == [] and library.post_defaults()["questions"]
    library.save_post_defaults({"hashtags": "gta6 #gtavi,rockstar"})
    st = library.post_state(rel1)
    assert st["posts"]["tiktok"]["hashtags"] == ["#gta6", "#gtavi", "#rockstar"]
    assert st["defaults"]["hashtags"] == ["#gta6", "#gtavi", "#rockstar"]
    assert library.post_state(rel0)["posts"]["tiktok"]["hashtags"] == ["#mine"]     # edited posts keep theirs
    library.save_post(rel1, "tiktok", {"hashtags": ""})
    assert library.post_state(rel1)["posts"]["tiktok"]["hashtags"] == []           # cleared on purpose stays empty
    with pytest.raises(ValueError):
        library.save_post_defaults({"hashtags": " ".join(f"#t{i}" for i in range(31))})
