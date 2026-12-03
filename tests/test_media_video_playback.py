"""Ролик играет в чате (03.12): видео хранится целиком и отдаётся как video/mp4."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MEDIA = (ROOT / "app" / "api" / "media.py").read_text(encoding="utf-8")
CHAT = (ROOT / "sandbox" / "webchat.html").read_text(encoding="utf-8")


def test_video_original_kept_with_url():
    assert 'vkey = f"video/{media_id}/original{ext}"' in MEDIA
    assert '"url": video_url,' in MEDIA
    assert '".mp4": "video/mp4"' in MEDIA


def test_frame_serves_video_type_only_for_video_keys():
    # голосовые .webm остаются аудио: тип видео — только для ключей video/
    assert 'if key.startswith("video/") else None' in MEDIA


def test_chat_plays_video_inline():
    assert "info.kind==='video' && info.url" in CHAT
    assert '<video class="media-video" controls loop muted playsinline' in CHAT
