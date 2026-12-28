import os
import json
import shutil
import textwrap
import time
import asyncio
import subprocess
import requests
import edge_tts
from google import genai
from google.genai import errors as genai_errors
from google.oauth2 import service_account
from googleapiclient.discovery import build

# --- Configuration & Secrets ---
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
SHEET_ID = os.environ["SHEET_ID"]
GOOGLE_CREDS_JSON = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Initialize Clients
creds = service_account.Credentials.from_service_account_info(GOOGLE_CREDS_JSON, scopes=SCOPES)
sheets_service = build("sheets", "v4", credentials=creds)
gemini_client = genai.Client(api_key=GEMINI_API_KEY)

WORK_DIR = "build"
os.makedirs(WORK_DIR, exist_ok=True)


def get_next_pending_topic():
    """Fetches the first row in VideoTracking with Status == 'Pending'."""
    result = sheets_service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID,
        range="VideoTracking!A2:D"
    ).execute()
    rows = result.get("values", [])

    for idx, row in enumerate(rows, start=2):
        topic = row[0] if len(row) > 0 else ""
        status = row[1] if len(row) > 1 else ""
        if topic and status.strip().lower() == "pending":
            return {"row_index": idx, "topic": topic}
    return None


def generate_script_and_scenes(topic):
    """Uses Gemini to generate a 6-scene Short script with short stock-video search terms."""
    prompt = f"""
    Create a 35 to 45 second YouTube Shorts / Reels script about: "{topic}".
    Split it into exactly 6 fast-paced sequential scenes (about 5-7 seconds each).
    For each scene, provide:
    - "narration": crisp spoken English text (10-16 words, punchy hook in scene 1).
    - "search_query": 2 to 3 simple concrete keywords to search stock video footage (e.g., "friends laughing cafe", "shocked man phone", "couple talking"). Avoid abstract phrases.
    - "fallback_query": 1 to 2 broader keywords if the first search has no match (e.g., "friends talking", "happy man").

    Return ONLY valid JSON with this exact structure:
    {{
      "title": "Catchy short title",
      "scenes": [
        {{
          "narration": "Spoken line for this scene.",
          "search_query": "concrete video keywords",
          "fallback_query": "broader keywords"
        }}
      ]
    }}
    """
    wait_times = [15, 30, 60]
    max_attempts = len(wait_times) + 1

    for attempt in range(1, max_attempts + 1):
        try:
            response = gemini_client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            return json.loads(response.text)
        except Exception as e:
            is_transient = (
                isinstance(e, genai_errors.ServerError)
                or (isinstance(e, genai_errors.ClientError) and getattr(e, "code", None) == 429)
            )
            if is_transient and attempt < max_attempts:
                wait = wait_times[attempt - 1]
                print(f"Gemini attempt {attempt}/{max_attempts} failed ({e}). Retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise


def _pick_rendition(videos_dict):
    """Selects a good HD/SD clip URL while avoiding oversized 4K files."""
    for quality in ("medium", "large", "small"):
        item = videos_dict.get(quality)
        if not item or not item.get("url"):
            continue
        size = item.get("size", 0)
        width = item.get("width", 0)
        height = item.get("height", 0)
        if quality == "medium" and (width >= 720 or height >= 720) and (size == 0 or size <= 20_000_000):
            return item
        if quality == "large" and (size == 0 or size <= 25_000_000):
            return item
        if quality == "small":
            return item

    # Last-resort fallback to any available URL
    for quality in ("medium", "large", "small", "tiny"):
        item = videos_dict.get(quality)
        if item and item.get("url"):
            return item
    return None


def download_stock_video(queries, output_path, used_video_ids):
    """Searches Pixabay Videos and downloads a matching clip, preferring vertical footage."""
    headers = {"User-Agent": "ReelAutoStudio/1.0"}
    search_list = [q.strip() for q in queries if q and q.strip()]
    search_list.append("people lifestyle")

    for query in search_list:
        resp = requests.get(
            "https://pixabay.com/api/videos/",
            params={
                "key": PIXABAY_API_KEY,
                "q": query,
                "per_page": 10,
                "safesearch": "true",
            },
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        hits = resp.json().get("hits", [])

        vertical_candidates = []
        horizontal_candidates = []

        for hit in hits:
            vid_id = hit.get("id")
            if vid_id in used_video_ids or hit.get("duration", 0) < 2:
                continue
            chosen = _pick_rendition(hit.get("videos", {}))
            if not chosen:
                continue
            if chosen.get("height", 0) > chosen.get("width", 0):
                vertical_candidates.append((vid_id, chosen["url"]))
            else:
                horizontal_candidates.append((vid_id, chosen["url"]))

        pick = (vertical_candidates or horizontal_candidates)
        if pick:
            vid_id, video_url = pick[0]
            orientation = "vertical" if vertical_candidates else "landscape (will center-crop)"
            print(f"  Using Pixabay clip {vid_id} for '{query}' [{orientation}]")
            with requests.get(video_url, headers=headers, stream=True, timeout=120) as dl:
                dl.raise_for_status()
                with open(output_path, "wb") as f:
                    for chunk in dl.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
            used_video_ids.add(vid_id)
            return

    raise RuntimeError(f"No usable Pixabay stock videos found for queries: {search_list}")


async def generate_voiceover_and_subs(text, audio_path, srt_path, voice="en-US-AndrewNeural"):
    """Generates narration MP3 and SRT subtitles using edge-tts, with retries and a gTTS fallback."""
    candidate_voices = [voice, "en-US-GuyNeural", "en-US-AriaNeural"]

    for attempt, current_voice in enumerate(candidate_voices, start=1):
        try:
            communicate = edge_tts.Communicate(text, current_voice)
            submaker = edge_tts.SubMaker()
            audio_chunks = bytearray()

            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    audio_chunks.extend(chunk["data"])
                elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
                    submaker.feed(chunk)

            if not audio_chunks:
                raise ValueError("edge-tts returned empty audio data.")

            with open(audio_path, "wb") as audio_file:
                audio_file.write(audio_chunks)
            with open(srt_path, "w", encoding="utf-8") as srt_file:
                srt_file.write(submaker.get_srt())
            return

        except Exception as e:
            print(f"  edge-tts attempt {attempt}/{len(candidate_voices)} failed ({current_voice}): {e}")
            if attempt < len(candidate_voices):
                await asyncio.sleep(4 * attempt)

    from gtts import gTTS
    print("  All edge-tts attempts failed; falling back to gTTS (no captions for this scene).")
    tts = gTTS(text=text, lang="en")
    tts.save(audio_path)
    with open(srt_path, "w", encoding="utf-8") as srt_file:
        srt_file.write("")


def get_media_duration(media_path):
    """Returns duration of an audio or video file in seconds using ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        media_path
    ]
    out = subprocess.check_output(cmd).decode().strip()
    return float(out)


def render_scene_clip(video_path, audio_path, output_path):
    """Crops/loops a stock clip to 1080x1920 30fps and pairs it with the narration audio."""
    duration = get_media_duration(audio_path)
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,"
        "fps=30,"
        "format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y",
        "-stream_loop", "-1", "-i", video_path,
        "-i", audio_path,
        "-map", "0:v:0", "-map", "1:a:0",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
        "-pix_fmt", "yuv420p", "-r", "30", "-video_track_timescale", "15360",
        "-c:a", "aac", "-ar", "24000", "-ac", "1", "-b:a", "96k",
        "-t", f"{duration:.3f}",
        output_path
    ]
    subprocess.run(cmd, check=True)


def merge_and_burn_subtitles(clip_paths, srt_paths, final_output):
    """Concatenates scene clips, merges offset SRT subtitles, and burns bold captions."""
    concat_file = os.path.join(WORK_DIR, "concat.txt")
    with open(concat_file, "w", encoding="utf-8") as f:
        for path in clip_paths:
            f.write(f"file '{os.path.abspath(path)}'\n")

    merged_video = os.path.join(WORK_DIR, "merged.mp4")
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", concat_file, "-c", "copy", merged_video
    ], check=True)

    combined_srt = os.path.join(WORK_DIR, "combined.srt")
    offset = 0.0
    counter = 1

    def parse_srt_time(t):
        h, m, rest = t.strip().split(":")
        s, ms = rest.split(",")
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

    def format_srt_time(sec):
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = int(sec % 60)
        ms = int((sec - int(sec)) * 1000)
        return f"{h:02}:{m:02}:{s:02},{ms:03}"

    with open(combined_srt, "w", encoding="utf-8") as out_f:
        for clip_path, srt_path in zip(clip_paths, srt_paths):
            with open(srt_path, "r", encoding="utf-8") as in_f:
                content = in_f.read().replace("\r\n", "\n").strip()
                if content:
                    for block in content.split("\n\n"):
                        lines = block.splitlines()
                        if len(lines) >= 3 and "-->" in lines[1]:
                            start_str, end_str = lines[1].split(" --> ")
                            new_start = format_srt_time(parse_srt_time(start_str) + offset)
                            new_end = format_srt_time(parse_srt_time(end_str) + offset)
                            raw_text = " ".join(lines[2:]).strip()
                            wrapped = "\n".join(textwrap.wrap(raw_text, width=26))
                            if wrapped:
                                out_f.write(f"{counter}\n{new_start} --> {new_end}\n{wrapped}\n\n")
                                counter += 1
            offset += get_media_duration(clip_path)

    if counter > 1:
        srt_escaped = combined_srt.replace("\\", "/").replace(":", "\\:")
        style = (
            "FontName=DejaVu Sans,FontSize=15,Bold=1,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
            "BorderStyle=1,Outline=2,Shadow=1,Alignment=2,MarginV=65"
        )
        subprocess.run([
            "ffmpeg", "-y",
            "-i", merged_video,
            "-vf", f"subtitles='{srt_escaped}':force_style='{style}'",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            final_output
        ], check=True)
    else:
        print("Warning: No subtitle cues generated; skipping caption burn-in.")
        shutil.copyfile(merged_video, final_output)


def update_sheet_status(row_index, status, note):
    """Updates Status (Col B) and Link/Note (Col C) in VideoTracking."""
    sheets_service.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=f"VideoTracking!B{row_index}:C{row_index}",
        valueInputOption="USER_ENTERED",
        body={"values": [[status, note]]}
    ).execute()


def send_telegram_video(video_path, file_name, title, topic):
    """Sends the rendered MP4 directly to Telegram for review and approval."""
    size_mb = os.path.getsize(video_path) / (1024 * 1024)
    print(f"Uploading {file_name} ({size_mb:.1f} MB) to Telegram...")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendVideo"
    caption = (
        f"New Video Ready for Approval\n\n"
        f"Topic: {topic}\n"
        f"Title: {title}"
    )
    with open(video_path, "rb") as video_file:
        resp = requests.post(
            url,
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "caption": caption,
                "supports_streaming": True,
            },
            files={"video": (file_name, video_file, "video/mp4")},
            timeout=180,
        )
    resp.raise_for_status()


async def main():
    job = get_next_pending_topic()
    if not job:
        print("No pending topics found. Exiting.")
        return

    topic = job["topic"]
    row_index = job["row_index"]
    print(f"Processing topic: {topic} (Row {row_index})")

    script_data = generate_script_and_scenes(topic)
    title = script_data["title"]
    scenes = script_data["scenes"]

    clip_paths = []
    srt_paths = []
    used_video_ids = set()

    for i, scene in enumerate(scenes):
        raw_vid_path = os.path.join(WORK_DIR, f"raw_{i}.mp4")
        aud_path = os.path.join(WORK_DIR, f"scene_{i}.mp3")
        srt_path = os.path.join(WORK_DIR, f"scene_{i}.srt")
        clip_path = os.path.join(WORK_DIR, f"scene_{i}.mp4")

        print(f"Building scene {i + 1}/{len(scenes)}...")
        download_stock_video(
            [scene.get("search_query", ""), scene.get("fallback_query", "")],
            raw_vid_path,
            used_video_ids,
        )
        await generate_voiceover_and_subs(scene["narration"], aud_path, srt_path)
        render_scene_clip(raw_vid_path, aud_path, clip_path)

        clip_paths.append(clip_path)
        srt_paths.append(srt_path)
        if i < len(scenes) - 1:
            await asyncio.sleep(2)

    safe_title = "".join(c for c in title if c.isalnum() or c in (" ", "-", "_")).strip().replace(" ", "_") or "short_video"
    final_video = os.path.join(WORK_DIR, f"{safe_title}.mp4")

    print("Merging clips and burning subtitles...")
    merge_and_burn_subtitles(clip_paths, srt_paths, final_video)

    send_telegram_video(final_video, f"{safe_title}.mp4", title, topic)

    print("Updating Google Sheet...")
    update_sheet_status(row_index, "Awaiting Approval", f"Sent to Telegram ({safe_title}.mp4)")
    print("Pipeline completed successfully.")


if __name__ == "__main__":
    asyncio.run(main())
