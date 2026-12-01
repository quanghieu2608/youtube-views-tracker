from __future__ import annotations

import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_right
from datetime import datetime, timedelta, timezone

CHANNELS_FILE = "channels.txt"
GROUPS_FILE = "groups.json"
PUBLIC_DATA_FILE = "data.json"
STATE_FILE = "state.json.gz"
README_FILE = "README.md"

YT_API_BASE = "https://www.googleapis.com/youtube/v3"
CATALOG_SCAN_INTERVAL_SEC = 3 * 3600      # Quét toàn bộ catalog mỗi 3 giờ cho kênh >100 video
VIDEO_HISTORY_RETENTION_SEC = 50 * 3600   # Giữ 50 giờ lịch sử điểm (đủ phủ kín 48h + điểm neo)
REVIVED_AGE_DAYS = 14                     # Video xuất bản > 14 ngày bỗng tăng mạnh => Video cũ nổ lại
REVIVED_MIN_VIEWS_24H = 100               # Ngưỡng tối thiểu 24h để báo video cũ nổ lại


class YouTubeClient:
    """Client YouTube Data API v3 siêu nhẹ (không cần cài thư viện ngoài), hỗ trợ xoay vòng nhiều API Key."""

    def __init__(self, raw_keys: str):
        keys = []
        for part in (raw_keys or "").replace("\n", ",").split(","):
            k = part.strip()
            if k and k not in keys:
                keys.append(k)
        self.keys = keys
        self.key_idx = 0

    @property
    def has_keys(self) -> bool:
        return len(self.keys) > 0

    def get(self, endpoint: str, params: dict) -> dict:
        if not self.keys:
            raise RuntimeError("Missing YOUTUBE_API_KEY.")

        last_err = None
        tried_keys = 0

        while tried_keys < len(self.keys):
            current_key = self.keys[self.key_idx]
            query = dict(params)
            query["key"] = current_key
            url = f"{YT_API_BASE}/{endpoint}?{urllib.parse.urlencode(query)}"

            for attempt in range(3):
                try:
                    req = urllib.request.Request(url, headers={"Accept": "application/json"})
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    body = ""
                    try:
                        body = e.read().decode("utf-8", errors="ignore")
                    except Exception:
                        pass
                    last_err = RuntimeError(f"HTTP {e.code} on {endpoint}: {body[:300]}")

                    # Nếu hết quota hoặc key lỗi => xoay sang API key tiếp theo (nếu có)
                    if e.code in (403, 400, 401) and ("quota" in body.lower() or "keyinvalid" in body.lower()):
                        print(f"[WARN] API Key #{self.key_idx + 1} hết quota/lỗi, chuyển key tiếp theo...")
                        self.key_idx = (self.key_idx + 1) % len(self.keys)
                        tried_keys += 1
                        break

                    # Lỗi 404 (ví dụ kênh 0 video chưa có playlist uploads) trả lại cho caller tự xử lý
                    if e.code == 404:
                        raise FileNotFoundError(f"404 Not Found on {endpoint}")

                    if e.code >= 500 and attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    raise last_err
                except Exception as e:
                    last_err = e
                    if attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    raise last_err
            else:
                break

        raise last_err or RuntimeError("All YouTube API keys exhausted.")


def parse_iso_ts(iso_str: str) -> float:
    if not iso_str:
        return 0.0
    try:
        s = iso_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def load_state() -> dict:
    """Đọc trạng thái lịch sử từ state.json.gz; nếu chưa có thì tự động di trú từ data.json cũ."""
    if os.path.exists(STATE_FILE):
        try:
            with gzip.open(STATE_FILE, "rt", encoding="utf-8") as f:
                state = json.load(f)
                if isinstance(state, dict) and "channels" in state:
                    return state
        except Exception as e:
            print(f"[WARN] Lỗi đọc {STATE_FILE}: {e}")

    if os.path.exists(PUBLIC_DATA_FILE):
        try:
            with open(PUBLIC_DATA_FILE, "r", encoding="utf-8") as f:
                legacy = json.load(f)
            if isinstance(legacy, dict) and "channels" in legacy:
                print("[MIGRATE] Đang chuyển đổi dữ liệu lịch sử từ data.json cũ sang state.json.gz...")
                return migrate_legacy_db(legacy)
        except Exception as e:
            print(f"[WARN] Lỗi đọc {PUBLIC_DATA_FILE}: {e}")

    return {"updated_at": None, "prev_scan_ts": None, "channels": {}}


def migrate_legacy_db(legacy: dict) -> dict:
    """Chuyển đổi sạch toàn bộ lịch sử 66+ ngày từ data.json cũ sang cấu trúc state v2 gọn nhẹ."""
    now_ts = parse_iso_ts(legacy.get("updated_at")) or datetime.now(timezone.utc).timestamp()
    state = {
        "version": 2,
        "updated_at": legacy.get("updated_at"),
        "prev_scan_ts": now_ts,
        "channels": {},
    }

    all_last_ts = []
    for cid, ch in legacy.get("channels", {}).items():
        h_ch = ch.get("history_channel", [])
        daily_views = {}
        tracked_since = now_ts

        if h_ch:
            first_ts = parse_iso_ts(h_ch[0][0])
            if first_ts > 0:
                tracked_since = first_ts
            last_ts = parse_iso_ts(h_ch[-1][0])
            if last_ts > 0:
                all_last_ts.append(last_ts)
            for iso_s, v in h_ch:
                day_key = (iso_s or "")[:10]
                if len(day_key) == 10:
                    daily_views[day_key] = int(v)

        # Chuyển đổi video_histories và cắt gọn cửa sổ 50h quanh mốc cập nhật cuối của kênh
        ch_last_ts = parse_iso_ts(h_ch[-1][0]) if h_ch else now_ts
        v_hists_clean = {}
        for vid, pts in ch.get("video_histories", {}).items():
            cleaned = []
            for item in pts:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    ts_val = float(item[0])
                    v_val = int(item[1])
                    if cleaned and ts_val <= cleaned[-1][0]:
                        cleaned[-1] = [ts_val, max(cleaned[-1][1], v_val)]
                    else:
                        cleaned.append([round(ts_val, 2), v_val])
            if cleaned:
                v_hists_clean[vid] = prune_points(cleaned, ch_last_ts, VIDEO_HISTORY_RETENTION_SEC)

        # Di trú catalog_snapshots sang lịch sử catalog
        cat_snaps = ch.get("catalog_snapshots", {})
        h_cat = ch.get("history_full_catalog", [])
        cat_last_ts = parse_iso_ts(h_cat[-1][0]) if h_cat else ch_last_ts

        # Tính baseline 24h/48h từ h_catalog cũ nếu có (chỉ cho phần ngoài top 100)
        cat_totals = []
        for iso_s, tot_v in h_cat[-30:]:
            t_s = parse_iso_ts(iso_s)
            if t_s > 0:
                cat_totals.append([round(t_s, 2), int(tot_v)])

        state["channels"][cid] = {
            "id": cid,
            "title": ch.get("title", cid),
            "subs": int(ch.get("subs", 0)),
            "videos_count": int(ch.get("videos_count", 0)),
            "total_channel_views": int(ch.get("total_channel_views", 0)),
            "tracked_since": round(tracked_since, 2),
            "last_active_ts": round(ch_last_ts, 2),
            "status": "ok",
            "status_note": "",
            "daily_views": daily_views,
            "video_histories": v_hists_clean,
            "videos_meta": {
                v["id"]: {
                    "title": v.get("title", ""),
                    "published_at": v.get("published_at", ""),
                    "views": int(v.get("views", 0)),
                }
                for v in ch.get("videos", [])
                if v.get("id")
            },
            "latest_100_ids": [v["id"] for v in ch.get("videos", []) if v.get("id")],
            "catalog_history": [[round(cat_last_ts, 2), {k: int(val) for k, val in cat_snaps.items()}]]
            if cat_snaps
            else [],
            "legacy_catalog_totals": cat_totals,
            "last_catalog_scan_ts": round(cat_last_ts, 2) if cat_snaps else 0,
            "revived_videos": ch.get("revived_videos", []),
        }

    if all_last_ts:
        state["prev_scan_ts"] = max(all_last_ts)
    return state


def save_state(state: dict):
    with gzip.open(STATE_FILE, "wt", encoding="utf-8", compresslevel=6) as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))


def save_public_data(public_db: dict):
    with open(PUBLIC_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(public_db, f, ensure_ascii=False, separators=(",", ":"))


def prune_points(pts: list, ref_ts: float, window_sec: float) -> list:
    """Giữ các điểm trong khoảng [ref_ts - window_sec, ref_ts] cộng 1 điểm neo ngay trước cửa sổ."""
    if len(pts) <= 2:
        return pts
    cutoff = ref_ts - window_sec
    idx = 0
    for i, (t, _) in enumerate(pts):
        if t >= cutoff:
            idx = max(0, i - 1)
            return pts[idx:]
    return pts[-2:]


def interp_views(pts: list, target_ts: float, pub_ts: float = 0.0, tracked_since: float = 0.0) -> float:
    """
    Nội suy tuyến tính trên đường cong lượt xem tích lũy:
    - Mọi thời điểm trước lúc video xuất bản (target_ts <= pub_ts) chắc chắn có 0 view.
    - Nếu video đăng SAU khi kênh đã được theo dõi (pub_ts >= tracked_since - 1800), nội suy mượt từ [pub_ts, 0].
    - Nếu kênh MỚI ĐƯỢC THÊM vào hệ thống (pub_ts < tracked_since - 1800):
      + Với mốc trước lúc đăng (vd 24H/48H cho video vừa đăng hôm qua): trả về 0 => hiện đúng tổng view video đạt được từ lúc đăng!
      + Với mốc sau lúc đăng nhưng trước lần quét đầu tiên (vd 60P): giữ pts[0][1] để không bịa view 60P giả.
    """
    if not pts:
        return 0.0

    if pub_ts > 0 and target_ts <= pub_ts:
        return 0.0

    series = pts
    if pub_ts > 0 and tracked_since > 0 and pub_ts >= tracked_since - 1800 and pub_ts < pts[0][0]:
        series = [[pub_ts, 0]] + pts

    if target_ts <= series[0][0]:
        return float(series[0][1])
    if target_ts >= series[-1][0]:
        return float(series[-1][1])

    ts_list = [p[0] for p in series]
    pos = bisect_right(ts_list, target_ts)
    t0, v0 = series[pos - 1]
    t1, v1 = series[pos]
    if t1 <= t0:
        return float(v1)
    ratio = (target_ts - t0) / (t1 - t0)
    v1_eff = max(v0, v1)
    return v0 + ratio * (v1_eff - v0)


def split_channel_and_email(raw_line: str) -> tuple[str, str]:
    """Tách định dạng '[Link Kênh], [Mail]' (hoặc phân cách bằng | ; tab)."""
    s = raw_line.strip()
    if not s or s.startswith("#"):
        return "", ""
    for sep in (",", "\t", "|", ";"):
        if sep in s:
            left, right = s.split(sep, 1)
            return left.strip(), right.strip()
    return s, ""


def parse_channel_entry(raw_line: str):
    """Phân tách dòng trong channels.txt thành ('id', 'UC...') hoặc ('handle', '@...')."""
    s, _ = split_channel_and_email(raw_line)
    if not s:
        return None

    # URL dạng /channel/UC...
    if "/channel/" in s:
        ch_id = s.split("/channel/", 1)[1].split("/")[0].split("?")[0].strip()
        if ch_id.startswith("UC") and len(ch_id) == 24:
            return ("id", ch_id)

    # URL có @handle (vd: https://www.youtube.com/@TenKenh/videos)
    if "/@" in s:
        handle = "@" + s.split("/@", 1)[1].split("/")[0].split("?")[0].strip()
        if len(handle) > 1:
            return ("handle", urllib.parse.unquote(handle))

    if s.startswith("@") and len(s) > 1 and "/" not in s:
        return ("handle", urllib.parse.unquote(s))

    if s.startswith("UC") and len(s) == 24:
        return ("id", s)

    print(f"[WARN] Bỏ qua dòng kênh không hợp lệ: {raw_line}")
    return None


def load_and_resolve_channels(yt: YouTubeClient | None) -> list[str]:
    """Đọc channels.txt, tự động phân giải @handle sang UC... (nếu có API) và đồng bộ lại groups.json."""
    if not os.path.exists(CHANNELS_FILE):
        return []

    with open(CHANNELS_FILE, "r", encoding="utf-8") as f:
        raw_lines = [line.strip() for line in f if line.strip() and not line.startswith("#")]

    resolved_ids = []
    handle_to_id = {}
    inline_emails = {}
    rewritten = False

    for line in raw_lines:
        _, inline_mail = split_channel_and_email(line)
        parsed = parse_channel_entry(line)
        if not parsed:
            continue
        kind, val = parsed
        if kind == "id":
            if val not in resolved_ids:
                resolved_ids.append(val)
            if inline_mail:
                inline_emails[val] = inline_mail
            if line != val:
                rewritten = True
        elif kind == "handle":
            if yt and yt.has_keys:
                try:
                    res = yt.get("channels", {"part": "id", "forHandle": val})
                    items = res.get("items", [])
                    if items:
                        cid = items[0]["id"]
                        print(f"[RESOLVE] {val} -> {cid}")
                        handle_to_id[val] = cid
                        handle_to_id[line] = cid
                        if inline_mail:
                            inline_emails[cid] = inline_mail
                        rewritten = True
                        if cid not in resolved_ids:
                            resolved_ids.append(cid)
                    else:
                        print(f"[WARN] Không tìm thấy kênh cho handle: {val}")
                except Exception as e:
                    print(f"[WARN] Lỗi phân giải handle {val}: {e}")
            else:
                print(f"[INFO] Chưa có API key để phân giải handle {val}")

    if rewritten and resolved_ids:
        with open(CHANNELS_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(resolved_ids) + "\n")

    if (handle_to_id or inline_emails) and os.path.exists(GROUPS_FILE):
        try:
            with open(GROUPS_FILE, "r", encoding="utf-8") as f:
                gdata = json.load(f)
            cmap = gdata.setdefault("channel_map", {})
            emap = gdata.setdefault("channel_emails", {})
            changed_g = False
            for h_key, cid in handle_to_id.items():
                if h_key in cmap:
                    cmap[cid] = cmap.pop(h_key)
                    changed_g = True
                if h_key in emap:
                    emap[cid] = emap.pop(h_key)
                    changed_g = True
            for cid, mail_val in inline_emails.items():
                if mail_val and emap.get(cid) != mail_val:
                    emap[cid] = mail_val
                    changed_g = True
            if changed_g:
                with open(GROUPS_FILE, "w", encoding="utf-8") as f:
                    json.dump(gdata, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[WARN] Không thể cập nhật handle/email trong groups.json: {e}")

    return resolved_ids


def batch_get_channel_details(yt: YouTubeClient, channel_ids: list[str]) -> dict:
    details = {}
    for i in range(0, len(channel_ids), 50):
        chunk = channel_ids[i : i + 50]
        res = yt.get(
            "channels",
            {
                "part": "snippet,statistics,contentDetails",
                "id": ",".join(chunk),
                "maxResults": 50,
            },
        )
        for item in res.get("items", []):
            ch_id = item["id"]
            uploads_pl = (
                item.get("contentDetails", {})
                .get("relatedPlaylists", {})
                .get("uploads", "")
            )
            thumbs = item.get("snippet", {}).get("thumbnails", {})
            thumb_url = (
                thumbs.get("default", {}).get("url")
                or thumbs.get("medium", {}).get("url")
                or ""
            )
            details[ch_id] = {
                "id": ch_id,
                "title": item["snippet"]["title"],
                "custom_url": item["snippet"].get("customUrl", ""),
                "thumbnail": thumb_url,
                "subs": int(item.get("statistics", {}).get("subscriberCount", 0)),
                "video_count": int(item.get("statistics", {}).get("videoCount", 0)),
                "total_views": int(item.get("statistics", {}).get("viewCount", 0)),
                "uploads_playlist": uploads_pl,
            }
    return details


def fetch_playlist_video_ids(
    yt: YouTubeClient, playlist_id: str, max_pages: int, start_token: str | None = None
) -> tuple[list[str], str | None]:
    if not playlist_id:
        return [], None
    video_ids = []
    next_token = start_token
    for _ in range(max_pages):
        params = {
            "part": "contentDetails",
            "playlistId": playlist_id,
            "maxResults": 50,
        }
        if next_token:
            params["pageToken"] = next_token
        try:
            res = yt.get("playlistItems", params)
        except FileNotFoundError:
            # Kênh mới tinh chưa đăng video nào => playlist uploads trả 404
            return video_ids, None
        for item in res.get("items", []):
            vid = item.get("contentDetails", {}).get("videoId")
            if vid:
                video_ids.append(vid)
        next_token = res.get("nextPageToken")
        if not next_token:
            break
    return video_ids, next_token


def batch_get_video_stats(yt: YouTubeClient, video_ids: list[str]) -> dict:
    stats = {}
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i : i + 50]
        res = yt.get(
            "videos",
            {
                "part": "snippet,statistics",
                "id": ",".join(chunk),
                "maxResults": 50,
            },
        )
        for item in res.get("items", []):
            vid = item["id"]
            stats[vid] = {
                "id": vid,
                "title": item["snippet"]["title"],
                "views": int(item.get("statistics", {}).get("viewCount", 0)),
                "likes": int(item.get("statistics", {}).get("likeCount", 0)),
                "published_at": item["snippet"].get("publishedAt", ""),
            }
    return stats


def lookup_daily_delta(
    daily_views: dict, curr_total: int, now_dt: datetime, target_days: int, min_ratio: float = 0.75
):
    """Tìm tổng view cách đây target_days ngày (cho phép sai số hợp lý nhưng gắn nhãn số ngày thực)."""
    if not daily_views:
        return None, None

    best_val = None
    best_days_diff = None
    best_actual_days = None

    for day_str, val in daily_views.items():
        try:
            d_dt = datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        actual_days = (now_dt - d_dt).total_seconds() / 86400.0
        if actual_days < target_days * min_ratio:
            continue
        diff = abs(actual_days - target_days)
        if best_days_diff is None or diff < best_days_diff:
            best_days_diff = diff
            best_val = val
            best_actual_days = round(actual_days)

    max_diff = max(3.0, target_days * (1.0 - min_ratio + 0.05))
    if best_val is not None and best_days_diff <= max_diff:
        return max(0, curr_total - int(best_val)), best_actual_days
    return None, None


def compute_channel_public_metrics(
    ch_state: dict, now_dt: datetime, now_ts: float, scan_gap_mins: float
) -> dict:
    """Tính toán toàn bộ chỉ số hiển thị từ ch_state (đảm bảo tính nhất quán toán học 100%)."""
    cid = ch_state["id"]
    status = ch_state.get("status", "ok")
    tracked_since = float(ch_state.get("tracked_since", now_ts))

    # Nếu kênh chết/ẩn trên YouTube => toàn bộ chỉ số tăng trưởng ngắn hạn = 0, không gây nhiễu Top
    if status == "unavailable":
        return {
            "id": cid,
            "title": ch_state.get("title", cid),
            "custom_url": ch_state.get("custom_url", ""),
            "thumbnail": ch_state.get("thumbnail", ""),
            "status": "unavailable",
            "status_note": ch_state.get(
                "status_note", "Kênh không tồn tại, đã ẩn hoặc bị khóa trên YouTube"
            ),
            "last_active_at": datetime.fromtimestamp(
                ch_state.get("last_active_ts", now_ts), tz=timezone.utc
            ).isoformat(),
            "subs": int(ch_state.get("subs", 0)),
            "videos_count": int(ch_state.get("videos_count", 0)),
            "total_channel_views": int(ch_state.get("total_channel_views", 0)),
            "v_15m": 0,
            "v_30m": 0,
            "v_60m": 0,
            "slices_15m": [0, 0, 0, 0],
            "v_24h_recent": 0,
            "v_48h_recent": 0,
            "slices_48h": [0] * 48,
            "v_24h": 0,
            "v_48h": 0,
            "v_7d": None,
            "v_30d": None,
            "v_90d": None,
            "is_spike": False,
            "spike_reason": "",
            "velocity_ratio": 0.0,
            "has_revived_anomaly": False,
            "anomaly_diff_24h": 0,
            "revived_videos": [],
            "videos": [],
            "sparkline": " " * 12,
        }

    latest_ids = ch_state.get("latest_100_ids", [])
    v_meta = ch_state.get("videos_meta", {})
    v_hists = ch_state.get("video_histories", {})

    c1 = c2 = c3 = c4 = 0
    v_24h_recent = 0
    v_48h_recent = 0
    slices_48h = [0] * 48
    video_list = []
    revived_candidates = {}

    # 1. Tính toán Luồng 1 (Top 100 Video Mới) bằng nội suy tuyến tính liên tục
    uploads_7d_views = 0
    uploads_30d_views = 0
    uploads_90d_views = 0
    oldest_vid_age_days = 0.0

    for vid in latest_ids:
        meta = v_meta.get(vid)
        if not meta:
            continue
        curr_v = int(meta.get("views", 0))
        pub_at = meta.get("published_at", "")
        pub_ts = parse_iso_ts(pub_at)

        if pub_ts > 0:
            vid_age_days = (now_ts - pub_ts) / 86400.0
            if vid_age_days > oldest_vid_age_days:
                oldest_vid_age_days = vid_age_days
            if vid_age_days <= 7.0:
                uploads_7d_views += curr_v
            if vid_age_days <= 30.0:
                uploads_30d_views += curr_v
            if vid_age_days <= 90.0:
                uploads_90d_views += curr_v

        vh = v_hists.get(vid, [[now_ts, curr_v]])

        # Làm tròn tại các mốc biên để tổng từng lát cắt khớp tuyệt đối 100% với tổng khung giờ (telescoping sum)
        i_now = round(interp_views(vh, now_ts, pub_ts, tracked_since))
        i_15 = round(interp_views(vh, now_ts - 15 * 60, pub_ts, tracked_since))
        i_30 = round(interp_views(vh, now_ts - 30 * 60, pub_ts, tracked_since))
        i_45 = round(interp_views(vh, now_ts - 45 * 60, pub_ts, tracked_since))
        i_60 = round(interp_views(vh, now_ts - 60 * 60, pub_ts, tracked_since))
        i_24h_old = round(interp_views(vh, now_ts - 24 * 3600, pub_ts, tracked_since))
        i_48h_old = round(interp_views(vh, now_ts - 48 * 3600, pub_ts, tracked_since))

        d_c4 = max(0, i_now - i_15)
        d_c3 = max(0, i_15 - i_30)
        d_c2 = max(0, i_30 - i_45)
        d_c1 = max(0, i_45 - i_60)

        c1 += d_c1
        c2 += d_c2
        c3 += d_c3
        c4 += d_c4

        vid_60m = d_c1 + d_c2 + d_c3 + d_c4
        vid_24h = max(0, i_now - i_24h_old)
        vid_48h = max(0, i_now - i_48h_old)

        v_24h_recent += vid_24h
        v_48h_recent += vid_48h

        hourly_ints = [
            round(interp_views(vh, now_ts - h * 3600, pub_ts, tracked_since)) for h in range(48, -1, -1)
        ]
        for idx_h in range(48):
            slices_48h[idx_h] += max(0, hourly_ints[idx_h + 1] - hourly_ints[idx_h])

        video_item = {
            "id": vid,
            "title": meta.get("title", ""),
            "views": curr_v,
            "v_15m": d_c4,
            "v_60m": vid_60m,
            "slices_15m": [d_c1, d_c2, d_c3, d_c4],
            "v_24h": vid_24h,
            "v_48h": vid_48h,
            "published_at": pub_at,
        }
        video_list.append(video_item)

        # Kiểm tra nếu video trong rổ 100 nhưng đã đăng > 14 ngày bỗng nổ view trở lại
        if pub_ts > 0 and (now_ts - pub_ts) >= REVIVED_AGE_DAYS * 86400 and vid_24h >= REVIVED_MIN_VIEWS_24H:
            revived_candidates[vid] = {
                "id": vid,
                "title": meta.get("title", ""),
                "views": curr_v,
                "v_delta_24h": vid_24h,
                "v_60m": vid_60m,
                "slices_15m": [d_c1, d_c2, d_c3, d_c4],
                "published_at": pub_at,
            }

    v_15m = c4
    v_30m = c3 + c4
    v_60m = c1 + c2 + c3 + c4

    # 2. Tính toán Luồng 2 (Catalog Video Cũ ngoài Top 100)
    older_v24h = 0
    older_v48h = 0
    cat_hist = ch_state.get("catalog_history", [])
    latest_set = set(latest_ids)

    if len(cat_hist) >= 2:
        last_cat_ts, last_cat_map = cat_hist[-1]
        # Xây chuỗi thời gian gọn cho các video ngoài Top 100 có thay đổi lượt xem
        older_vids = [vid for vid in last_cat_map.keys() if vid not in latest_set]
        for vid in older_vids:
            pts = [[t_c, snap[vid]] for t_c, snap in cat_hist if vid in snap]
            if len(pts) >= 2 and pts[-1][1] > pts[0][1]:
                vc_now = pts[-1][1]
                vc_24 = interp_views(pts, last_cat_ts - 24 * 3600)
                vc_48 = interp_views(pts, last_cat_ts - 48 * 3600)
                d24 = max(0, round(vc_now - vc_24))
                d48 = max(0, round(vc_now - vc_48))
                older_v24h += d24
                older_v48h += d48
                if d24 >= REVIVED_MIN_VIEWS_24H:
                    old_meta = ch_state.get("older_videos_meta", {}).get(vid, {})
                    revived_candidates[vid] = {
                        "id": vid,
                        "title": old_meta.get("title", f"Video ({vid})"),
                        "views": vc_now,
                        "v_delta_24h": d24,
                        "published_at": old_meta.get("published_at", ""),
                    }
    elif ch_state.get("legacy_catalog_totals"):
        # Hỗ trợ mượt dữ liệu vừa di trú từ bản cũ trước lần quét API kế tiếp
        leg = ch_state["legacy_catalog_totals"]
        if len(leg) >= 2:
            leg_last_ts, leg_last_v = leg[-1]
            tot_24 = max(0, round(leg_last_v - interp_views(leg, leg_last_ts - 24 * 3600)))
            tot_48 = max(0, round(leg_last_v - interp_views(leg, leg_last_ts - 48 * 3600)))
            older_v24h = max(0, tot_24 - v_24h_recent)
            older_v48h = max(0, tot_48 - v_48h_recent)
        for rv in ch_state.get("revived_videos", []):
            if rv.get("id") and rv["id"] not in revived_candidates:
                revived_candidates[rv["id"]] = rv

    v_24h_total = v_24h_recent + older_v24h
    v_48h_total = max(v_24h_total, v_48h_recent + older_v48h)

    revived_list = sorted(
        revived_candidates.values(), key=lambda x: x.get("v_delta_24h", 0), reverse=True
    )[:20]

    anomaly_diff_24h = older_v24h
    has_revived_anomaly = (older_v24h >= 300) or (len(revived_list) > 0)

    # 3. Tính toán Luồng 3 (Dài hạn 7N / 30N / 90N theo lịch sử ngày chuẩn)
    # Kết hợp max(Channel API, tổng video đã biết) để giảm độ trễ cập nhật của Channel API
    cat_sum = 0
    if cat_hist:
        cat_sum = sum(cat_hist[-1][1].values())
    else:
        cat_sum = sum(int(v_meta[v]["views"]) for v in latest_ids if v in v_meta)

    api_total = int(ch_state.get("total_channel_views", 0))
    effective_total = max(api_total, cat_sum)

    daily_views = ch_state.get("daily_views", {})
    v_7d, d7_days = lookup_daily_delta(daily_views, effective_total, now_dt, 7, min_ratio=0.75)
    v_30d, d30_days = lookup_daily_delta(daily_views, effective_total, now_dt, 30, min_ratio=0.75)
    v_90d, d90_days = lookup_daily_delta(daily_views, effective_total, now_dt, 90, min_ratio=0.65)

    # Với kênh mới thêm chưa đủ lịch sử ngày: tính chính xác phần view từ các video xuất bản trong khung 7N/30N/90N
    all_vids_covered = len(latest_ids) >= int(ch_state.get("videos_count", 0))
    if v_7d is None and (uploads_7d_views > 0 or (all_vids_covered and oldest_vid_age_days <= 7.0)):
        v_7d = max(v_48h_total, uploads_7d_views)
        d7_days = 7
    if v_30d is None and (uploads_30d_views > 0 or (all_vids_covered and oldest_vid_age_days <= 30.0)):
        v_30d = max(v_7d or 0, uploads_30d_views)
        d30_days = 30
    if v_90d is None and (uploads_90d_views > 0 or (all_vids_covered and oldest_vid_age_days <= 90.0)):
        v_90d = max(v_30d or 0, uploads_90d_views)
        d90_days = 90

    # Kẹp đơn điệu để tránh trường hợp Channel API cập nhật chậm hơn tổng view thực tế của các video
    if v_7d is not None:
        v_7d = max(v_7d, v_48h_total, uploads_7d_views)
    if v_30d is not None and v_7d is not None:
        v_30d = max(v_30d, v_7d, uploads_30d_views)
    if v_90d is not None and v_30d is not None:
        v_90d = max(v_90d, v_30d, uploads_90d_views)

    tracked_hours = round(max(0.0, (now_ts - tracked_since) / 3600.0), 1)

    # 4. Hệ thống phát hiện Kênh Nổ View (Spike & Velocity Engine)
    avg_hourly_24h = v_24h_total / 24.0 if v_24h_total > 0 else 0.0
    velocity_ratio = round(v_60m / avg_hourly_24h, 1) if avg_hourly_24h >= 5 else 0.0

    avg_15m_in_hour = v_60m / 4.0 if v_60m > 0 else 0.0
    spike_15m = (
        scan_gap_mins <= 45
        and v_15m >= 50
        and v_15m >= max(avg_15m_in_hour * 1.8, (avg_hourly_24h / 4.0) * 2.2)
    )
    spike_60m = v_60m >= 100 and avg_hourly_24h > 0 and v_60m >= avg_hourly_24h * 2.0
    avg_daily_7d = (v_7d / 7.0) if (v_7d and v_7d > 0 and len(daily_views) >= 3) else 0.0
    spike_24h = v_24h_total >= 500 and avg_daily_7d > 0 and v_24h_total >= avg_daily_7d * 1.8

    is_spike = bool(spike_15m or spike_60m or spike_24h)
    spike_reason = ""
    if spike_15m:
        spike_reason = f"Tăng tốc 15P (+{v_15m:,})"
    elif spike_60m:
        spike_reason = f"Tốc độ 60P gấp {velocity_ratio}x trung bình 24H"
    elif spike_24h:
        ratio_7d = round(v_24h_total / avg_daily_7d, 1)
        spike_reason = f"View 24H gấp {ratio_7d}x trung bình tuần"

    # Sparkline 12 giờ gần nhất cho README.md
    chars = [" ", "▂", "▃", "▄", "▅", "▆", "▇", "█"]
    pts_12 = slices_48h[-12:] if len(slices_48h) >= 12 else slices_48h
    max_d = max(pts_12) if pts_12 and max(pts_12) > 0 else 1
    sparkline = "".join(chars[min(7, int((d / max_d) * 7))] for d in pts_12)

    return {
        "id": cid,
        "title": ch_state.get("title", cid),
        "custom_url": ch_state.get("custom_url", ""),
        "thumbnail": ch_state.get("thumbnail", ""),
        "status": status,
        "status_note": ch_state.get("status_note", ""),
        "tracked_hours": tracked_hours,
        "subs": int(ch_state.get("subs", 0)),
        "videos_count": int(ch_state.get("videos_count", 0)),
        "total_channel_views": effective_total,
        "v_15m": v_15m,
        "v_30m": v_30m,
        "v_60m": v_60m,
        "slices_15m": [c1, c2, c3, c4],
        "v_24h_recent": v_24h_recent,
        "v_48h_recent": v_48h_recent,
        "slices_48h": slices_48h,
        "v_24h": v_24h_total,
        "v_48h": v_48h_total,
        "v_7d": v_7d,
        "v_30d": v_30d,
        "v_90d": v_90d,
        "d7_days": d7_days,
        "d30_days": d30_days,
        "d90_days": d90_days,
        "is_spike": is_spike,
        "spike_reason": spike_reason,
        "velocity_ratio": velocity_ratio,
        "has_revived_anomaly": has_revived_anomaly,
        "anomaly_diff_24h": anomaly_diff_24h,
        "revived_videos": revived_list,
        "videos": video_list,
        "sparkline": sparkline,
    }


def build_public_payload(state: dict, now_dt: datetime, scan_gap_mins: float) -> dict:
    now_ts = now_dt.timestamp()
    public_channels = {}
    hot_videos = []

    for cid, ch_state in state.get("channels", {}).items():
        pub_ch = compute_channel_public_metrics(ch_state, now_dt, now_ts, scan_gap_mins)
        public_channels[cid] = pub_ch

        if pub_ch["status"] == "ok":
            for v in pub_ch["videos"]:
                if v["v_60m"] > 0 or v["v_24h"] >= 50:
                    hot_videos.append(
                        {
                            "id": v["id"],
                            "title": v["title"],
                            "views": v["views"],
                            "v_15m": v["v_15m"],
                            "v_60m": v["v_60m"],
                            "v_24h": v["v_24h"],
                            "v_48h": v["v_48h"],
                            "published_at": v["published_at"],
                            "channel_id": cid,
                            "channel_title": pub_ch["title"],
                            "is_revived": False,
                        }
                    )
            hot_ids = {hv["id"] for hv in hot_videos}
            for rv in pub_ch["revived_videos"]:
                if rv["id"] not in hot_ids:
                    hot_videos.append(
                        {
                            "id": rv["id"],
                            "title": rv["title"],
                            "views": rv["views"],
                            "v_15m": 0,
                            "v_60m": 0,
                            "v_24h": rv["v_delta_24h"],
                            "v_48h": rv["v_delta_24h"],
                            "published_at": rv.get("published_at", ""),
                            "channel_id": cid,
                            "channel_title": pub_ch["title"],
                            "is_revived": True,
                        }
                    )

    hot_videos.sort(key=lambda x: (x["v_60m"], x["v_24h"], x["views"]), reverse=True)

    return {
        "updated_at": state.get("updated_at") or now_dt.isoformat(),
        "scan_gap_minutes": round(scan_gap_mins, 1),
        "channels": public_channels,
        "hot_videos": hot_videos[:40],
    }


def update_readme(public_db: dict):
    """Cập nhật bảng tổng quan trực tiếp trên trang chủ GitHub repository."""
    updated_str = public_db.get("updated_at", "")[:19].replace("T", " ") + " UTC"
    ch_list = list(public_db.get("channels", {}).values())
    ch_list.sort(key=lambda c: (c.get("status") == "ok", c.get("v_24h", 0), c.get("v_60m", 0)), reverse=True)

    lines = [
        "# 📊 YouTube Public Views Radar (Multi-Channel Tracker)",
        f"*Cập nhật tự động: `{updated_str}`*",
        "",
        "| Top | Kênh | Trạng thái | View 60P | View 24H | View 48H | Xu hướng 12H | 7 Ngày | Tổng View | Subs |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for idx, ch in enumerate(ch_list, 1):
        title = ch.get("title", ch["id"]).replace("|", "-")
        cid = ch["id"]
        link_title = f"[**{title}**](https://www.youtube.com/channel/{cid})"
        if ch.get("status") == "unavailable":
            status_badge = "⚠️ Mất tín hiệu"
        elif ch.get("is_spike"):
            status_badge = "🔥 Nổ view"
        elif ch.get("has_revived_anomaly"):
            status_badge = "⚡ Video cũ nổ"
        else:
            status_badge = "✅ Hoạt động"

        v60 = f"+{ch.get('v_60m', 0):,}" if ch.get("v_60m", 0) > 0 else "0"
        v24 = f"**+{ch.get('v_24h', 0):,}**" if ch.get("v_24h", 0) > 0 else "0"
        v48 = f"+{ch.get('v_48h', 0):,}" if ch.get("v_48h", 0) > 0 else "0"
        v7d = f"+{ch['v_7d']:,}" if ch.get("v_7d") is not None else "-"
        tot = f"{ch.get('total_channel_views', 0):,}"
        subs = f"{ch.get('subs', 0):,}"
        spark = ch.get("sparkline", " " * 12)

        lines.append(
            f"| #{idx} | {link_title} | {status_badge} | `{v60}` | {v24} | `{v48}` | `{spark}` | {v7d} | {tot} | {subs} |"
        )

    with open(README_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def run_offline_recalc():
    """Chế độ di trú & tính lại toàn bộ số liệu sạch ngay lập tức từ dữ liệu sẵn có mà không cần gọi API."""
    state = load_state()
    channel_ids = load_and_resolve_channels(None)

    if channel_ids:
        # Dọn kênh đã xóa khỏi channels.txt
        valid_set = set(channel_ids)
        for dead_k in [k for k in state["channels"] if k not in valid_set]:
            del state["channels"][dead_k]

    ref_iso = state.get("updated_at")
    now_dt = datetime.fromtimestamp(parse_iso_ts(ref_iso), tz=timezone.utc) if ref_iso else datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()

    # Phát hiện các kênh đã ngưng phản hồi từ lâu trong lịch sử cũ (vd: chết từ tháng 10)
    for cid, ch_state in state["channels"].items():
        last_active = float(ch_state.get("last_active_ts", now_ts))
        if (now_ts - last_active) > 3 * 86400:
            ch_state["status"] = "unavailable"
            last_date = datetime.fromtimestamp(last_active, tz=timezone.utc).strftime("%d/%m/%Y")
            ch_state["status_note"] = f"Không còn phản hồi từ YouTube từ ngày {last_date} (kênh đã ẩn/tắt hoặc bị khóa)"

    # Ước tính khoảng cách giữa 2 lần quét gần nhất
    gaps = []
    for ch_state in state["channels"].values():
        if ch_state.get("status") == "ok":
            for vh in ch_state.get("video_histories", {}).values():
                if len(vh) >= 2:
                    gaps.append((vh[-1][0] - vh[-2][0]) / 60.0)
                    break
    scan_gap_mins = min(gaps) if gaps else 15.0

    save_state(state)
    public_db = build_public_payload(state, now_dt, scan_gap_mins)
    save_public_data(public_db)
    update_readme(public_db)
    print(f"[OK] Đã di trú state.json.gz và tính lại data.json sạch ({len(public_db['channels'])} kênh).")


def main():
    if "--recalc-offline" in sys.argv:
        run_offline_recalc()
        return

    yt = YouTubeClient(os.environ.get("YOUTUBE_API_KEY", ""))
    if not yt.has_keys:
        print("Missing YOUTUBE_API_KEY.")
        sys.exit(1)

    channel_ids = load_and_resolve_channels(yt)
    if not channel_ids:
        print("No channels found in channels.txt.")
        return

    state = load_state()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    now_ts = round(now_dt.timestamp(), 2)
    today_utc = now_dt.strftime("%Y-%m-%d")

    prev_scan_ts = float(state.get("prev_scan_ts") or (now_ts - 900))
    scan_gap_mins = max(1.0, (now_ts - prev_scan_ts) / 60.0)

    # 1. Xóa sạch các kênh đã gỡ khỏi channels.txt (chống Zombie Channel)
    active_id_set = set(channel_ids)
    removed_ids = [cid for cid in list(state["channels"].keys()) if cid not in active_id_set]
    for cid in removed_ids:
        print(f"[CLEAN] Xóa kênh đã gỡ khỏi danh sách: {cid}")
        del state["channels"][cid]

    # 2. Lấy metadata toàn bộ kênh trong 1 batch + gom chung danh sách video của mọi kênh để tiết kiệm tối đa Quota API
    print(f"[{now_iso}] Đang quét {len(channel_ids)} kênh (khoảng cách lần trước: {scan_gap_mins:.1f} phút)...")
    channel_meta = batch_get_channel_details(yt, channel_ids)

    playlist_results = {}
    pooled_video_ids = []
    for ch_id in channel_ids:
        if ch_id not in channel_meta:
            continue
        uploads_pl = channel_meta[ch_id]["uploads_playlist"]
        try:
            v_ids, tok_after = fetch_playlist_video_ids(yt, uploads_pl, max_pages=2)
            playlist_results[ch_id] = (v_ids, tok_after)
            pooled_video_ids.extend(v_ids)
        except Exception as e:
            print(f"[ERROR] Lỗi đọc playlist kênh {ch_id}: {e}")

    unique_pooled_ids = list(dict.fromkeys(pooled_video_ids))
    global_recent_stats = batch_get_video_stats(yt, unique_pooled_ids) if unique_pooled_ids else {}

    for ch_id in channel_ids:
        if ch_id not in channel_meta:
            print(f"[WARN] Kênh {ch_id} không phản hồi từ YouTube API (ẩn/khóa/xóa).")
            ch_state = state["channels"].setdefault(
                ch_id,
                {
                    "id": ch_id,
                    "title": f"Kênh không khả dụng ({ch_id[:10]}...)",
                    "subs": 0,
                    "videos_count": 0,
                    "total_channel_views": 0,
                    "tracked_since": now_ts,
                    "last_active_ts": now_ts,
                    "daily_views": {},
                    "video_histories": {},
                    "videos_meta": {},
                    "latest_100_ids": [],
                    "catalog_history": [],
                    "last_catalog_scan_ts": 0,
                },
            )
            ch_state["status"] = "unavailable"
            last_ts = float(ch_state.get("last_active_ts", now_ts))
            last_str = datetime.fromtimestamp(last_ts, tz=timezone.utc).strftime("%d/%m/%Y")
            ch_state["status_note"] = (
                f"Kênh không tồn tại, đã ẩn hoặc bị khóa trên YouTube (lần cuối hoạt động: {last_str})"
            )
            continue

        meta = channel_meta[ch_id]
        if ch_id not in playlist_results:
            continue

        try:
            ch_state = state["channels"].setdefault(
                ch_id,
                {
                    "id": ch_id,
                    "title": meta["title"],
                    "subs": meta["subs"],
                    "videos_count": meta["video_count"],
                    "total_channel_views": meta["total_views"],
                    "tracked_since": now_ts,
                    "last_active_ts": now_ts,
                    "status": "ok",
                    "status_note": "",
                    "daily_views": {},
                    "video_histories": {},
                    "videos_meta": {},
                    "older_videos_meta": {},
                    "latest_100_ids": [],
                    "catalog_history": [],
                    "last_catalog_scan_ts": 0,
                },
            )

            ch_state["title"] = meta["title"]
            ch_state["custom_url"] = meta.get("custom_url", "")
            ch_state["thumbnail"] = meta.get("thumbnail", "")
            ch_state["subs"] = meta["subs"]
            ch_state["videos_count"] = meta["video_count"]
            ch_state["total_channel_views"] = meta["total_views"]
            ch_state["last_active_ts"] = now_ts
            ch_state["status"] = "ok"
            ch_state["status_note"] = ""

            uploads_pl = meta["uploads_playlist"]
            latest_100_ids, token_after_100 = playlist_results[ch_id]
            recent_stats = {vid: global_recent_stats[vid] for vid in latest_100_ids if vid in global_recent_stats}

            ch_state["latest_100_ids"] = [vid for vid in latest_100_ids if vid in recent_stats]
            v_hists = ch_state.setdefault("video_histories", {})
            v_meta = {}

            # Xóa lịch sử chi tiết của video đã rớt khỏi Top 100
            keep_set = set(ch_state["latest_100_ids"])
            for old_k in [k for k in list(v_hists.keys()) if k not in keep_set]:
                del v_hists[old_k]

            for vid in ch_state["latest_100_ids"]:
                st = recent_stats[vid]
                v_meta[vid] = {
                    "title": st["title"],
                    "published_at": st["published_at"],
                    "views": st["views"],
                }
                vh = v_hists.setdefault(vid, [])
                vh.append([now_ts, st["views"]])
                v_hists[vid] = prune_points(vh, now_ts, VIDEO_HISTORY_RETENTION_SEC)

            ch_state["videos_meta"] = v_meta

            # LUỒNG 2: Quét Catalog các video cũ ngoài Top 100 định kỳ mỗi 3 giờ (không quét trùng 100 video đầu)
            last_cat_ts = float(ch_state.get("last_catalog_scan_ts", 0))
            need_cat_scan = (now_ts - last_cat_ts) >= CATALOG_SCAN_INTERVAL_SEC or not ch_state.get("catalog_history")

            if token_after_100 is None:
                # Kênh <= 100 video: Pool 100 chính là toàn bộ kênh, không tốn thêm bất kỳ API call nào!
                ch_state["catalog_history"] = []
                ch_state["older_videos_meta"] = {}
                ch_state["legacy_catalog_totals"] = []
                ch_state["last_catalog_scan_ts"] = now_ts
            elif need_cat_scan:
                print(f"  -> Quét mở rộng Catalog (>100 video) cho kênh: {meta['title']}")
                older_ids, _ = fetch_playlist_video_ids(
                    yt, uploads_pl, max_pages=24, start_token=token_after_100
                )
                older_stats = batch_get_video_stats(yt, older_ids) if older_ids else {}

                snap_map = {vid: st["views"] for vid, st in recent_stats.items()}
                older_meta_map = ch_state.setdefault("older_videos_meta", {})
                for vid, st in older_stats.items():
                    snap_map[vid] = st["views"]
                    older_meta_map[vid] = {
                        "title": st["title"],
                        "published_at": st["published_at"],
                    }

                # Giữ gọn metadata chỉ cho các video còn tồn tại
                for k in [k for k in list(older_meta_map.keys()) if k not in snap_map]:
                    del older_meta_map[k]

                cat_hist = ch_state.setdefault("catalog_history", [])
                cat_hist.append([now_ts, snap_map])
                ch_state["catalog_history"] = prune_points(cat_hist, now_ts, VIDEO_HISTORY_RETENTION_SEC)
                ch_state.pop("legacy_catalog_totals", None)
                ch_state["last_catalog_scan_ts"] = now_ts

            # LUỒNG 3: Lưu mốc tổng view theo từng ngày UTC (giữ 400 ngày, cực nhẹ, chuẩn hóa 7N/30N/90N)
            daily = ch_state.setdefault("daily_views", {})
            daily[today_utc] = meta["total_views"]
            if len(daily) > 400:
                for old_day in sorted(daily.keys())[:-400]:
                    del daily[old_day]

        except Exception as e:
            print(f"[ERROR] Lỗi khi xử lý kênh {meta['title']} ({ch_id}): {e}")
            if ch_id in state["channels"]:
                state["channels"][ch_id]["status"] = "error"
                state["channels"][ch_id]["status_note"] = f"Lỗi tạm thời khi quét API: {e}"

    state["prev_scan_ts"] = now_ts
    state["updated_at"] = now_iso

    save_state(state)
    public_db = build_public_payload(state, now_dt, scan_gap_mins)
    save_public_data(public_db)
    update_readme(public_db)
    print(f"[DONE] Hoàn tất cập nhật {len(public_db['channels'])} kênh.")


if __name__ == "__main__":
    main()
