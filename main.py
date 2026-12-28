import os
import json
import asyncio
import subprocess
import urllib.parse
import requests
import edge_tts
from google import genai
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# --- Configuration & Secrets ---
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
POLLINATIONS_API_KEY = os.environ["POLLINATIONS_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
SHEET_ID = os.environ["SHEET_ID"]
DRIVE_EXPORT_FOLDER = os.environ["DRIVE_EXPORT_FOLDER"]
GOOGLE_CREDS_JSON = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]

# Initialize Google Clients
creds = service_account.Credentials.from_service_account_info(GOOGLE_CREDS_JSON, scopes=SCOPES)
sheets_service = build("sheets", "v4", credentials=creds)
drive_service = build("drive", "v3", credentials=creds)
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
    """Uses Gemini to generate a 4-scene vertical short script in JSON, retrying on 503/429 spikes."""
    import time
    from google.genai import errors as genai_errors

    prompt = f"""
    Create a 35 to 45 second YouTube Shorts / Reels script about: "{topic}".
    Split it into exactly 4 sequential scenes.
    Return ONLY valid JSON with this exact structure:
    {{
      "title": "Catchy short title",
      "scenes": [
        {{
          "narration": "Spoken text for this scene (15-25 words).",
          "image_prompt": "Detailed vertical 9:16 cinematic image prompt, no text in image."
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
                print(
                    f"Gemini attempt {attempt}/{max_attempts} failed ({e}). "
                    f"Retrying in {wait}s..."
                )
                time.sleep(wait)
            else:
                raise


def generate_image(prompt, output_path):
    """Generates a 1080x1920 vertical image via Pollinations AI."""
    encoded_prompt = urllib.parse.quote(prompt)
    url = f"https://gen.pollinations.ai/image/{encoded_prompt}?width=1080&height=1920&model=flux&nologo=true"
    headers = {"Authorization": f"Bearer {POLLINATIONS_API_KEY}"}
    resp = requests.get(url, headers=headers, timeout=120)
    resp.raise_for_status()
    with open(output_path, "wb") as f:
        f.write(resp.content)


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
            print(f"edge-tts attempt {attempt}/{len(candidate_voices)} failed ({current_voice}): {e}")
            if attempt < len(candidate_voices):
                await asyncio.sleep(4 * attempt)

    # Free fallback when edge-tts drops or throttles the GitHub Actions IP
    from gtts import gTTS
    print("All edge-tts attempts failed; falling back to gTTS (no captions for this scene).")
    tts = gTTS(text=text, lang="en")
    tts.save(audio_path)
    with open(srt_path, "w", encoding="utf-8") as srt_file:
        srt_file.write("")

def get_audio_duration(audio_path):
    """Returns duration of an audio file in seconds using ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        audio_path
    ]
    out = subprocess.check_output(cmd).decode().strip()
    return float(out)


def render_scene_clip(image_path, audio_path, output_path):
    """Creates a zoomed video clip matching the exact audio duration."""
    duration = get_audio_duration(audio_path)
    frames = int(duration * 30)

    vf = (
        f"scale=1080:1920:force_original_aspect_ratio=increase,"
        f"crop=1080:1920,"
        f"zoompan=z='min(zoom+0.001,1.15)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps=30"
    )
    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-i", image_path,
        "-i", audio_path,
        "-vf", vf,
        "-c:v", "libx264", "-t", str(duration), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest",
        output_path
    ]
    subprocess.run(cmd, check=True)


def merge_and_burn_subtitles(clip_paths, srt_paths, final_output):
    """Concatenates scene clips, merges SRT timestamps, and burns captions."""
    concat_file = os.path.join(WORK_DIR, "concat.txt")
    with open(concat_file, "w", encoding="utf-8") as f:
        for path in clip_paths:
            f.write(f"file '{os.path.abspath(path)}'\n")

    merged_video = os.path.join(WORK_DIR, "merged.mp4")
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", concat_file, "-c", "copy", merged_video
    ], check=True)

    # Combine SRT files with offset timestamps
    combined_srt = os.path.join(WORK_DIR, "combined.srt")
    offset = 0.0
    counter = 1

    def parse_srt_time(t):
        h, m, rest = t.split(":")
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
                blocks = in_f.read().strip().split("\n\n")
                for block in blocks:
                    lines = block.splitlines()
                    if len(lines) >= 3 and "-->" in lines[1]:
                        start_str, end_str = lines[1].split(" --> ")
                        new_start = format_srt_time(parse_srt_time(start_str) + offset)
                        new_end = format_srt_time(parse_srt_time(end_str) + offset)
                        text = "\n".join(lines[2:])
                        out_f.write(f"{counter}\n{new_start} --> {new_end}\n{text}\n\n")
                        counter += 1
            offset += get_audio_duration(clip_path)

    # Burn subtitles into final video only if cues exist
    if counter > 1:
        srt_escaped = combined_srt.replace("\\", "/").replace(":", "\\:")
        style = "FontName=Arial,FontSize=14,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=60"
        subprocess.run([
            "ffmpeg", "-y",
            "-i", merged_video,
            "-vf", f"subtitles='{srt_escaped}':force_style='{style}'",
            "-c:a", "copy",
            final_output
        ], check=True)
    else:
        import shutil
        print("Warning: No subtitle cues generated; skipping caption burn-in.")
        shutil.copyfile(merged_video, final_output)


def upload_to_drive(file_path, file_name):
    """Uploads the rendered video to Google Drive and returns its web link."""
    metadata = {
        "name": file_name,
        "parents": [DRIVE_EXPORT_FOLDER]
    }
    media = MediaFileUpload(file_path, mimetype="video/mp4", resumable=True)
    uploaded = drive_service.files().create(
        body=metadata,
        media_body=media,
        fields="id, webViewLink"
    ).execute()
    return uploaded.get("webViewLink")


def update_sheet_status(row_index, status, drive_link):
    """Updates Status (Col B) and Drive Link (Col C) in VideoTracking."""
    sheets_service.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=f"VideoTracking!B{row_index}:C{row_index}",
        valueInputOption="USER_ENTERED",
        body={"values": [[status, drive_link]]}
    ).execute()


def send_telegram_alert(title, topic, drive_link):
    """Sends a Telegram message notifying that the video is ready for approval."""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    message = (
        f"🎬 *New Video Ready for Approval*\n\n"
        f"*Topic:* {topic}\n"
        f"*Title:* {title}\n"
        f"*Drive Link:* {drive_link}"
    )
    requests.post(url, json={
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "Markdown"
    }, timeout=30).raise_for_status()

def send_telegram_video(video_path, file_name, title, topic):
    """Sends the rendered MP4 directly to Telegram for review and approval."""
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

    for i, scene in enumerate(scenes):
        img_path = os.path.join(WORK_DIR, f"scene_{i}.jpg")
        aud_path = os.path.join(WORK_DIR, f"scene_{i}.mp3")
        srt_path = os.path.join(WORK_DIR, f"scene_{i}.srt")
        clip_path = os.path.join(WORK_DIR, f"scene_{i}.mp4")

        print(f"Building scene {i + 1}/{len(scenes)}...")
        generate_image(scene["image_prompt"], img_path)
        await generate_voiceover_and_subs(scene["narration"], aud_path, srt_path)
        render_scene_clip(img_path, aud_path, clip_path)

        clip_paths.append(clip_path)
        srt_paths.append(srt_path)

    safe_title = "".join(c for c in title if c.isalnum() or c in (" ", "-", "_")).strip().replace(" ", "_")
    final_video = os.path.join(WORK_DIR, f"{safe_title}.mp4")

    print("Merging clips and burning subtitles...")
    merge_and_burn_subtitles(clip_paths, srt_paths, final_video)

    print("Merging clips and burning subtitles...")
    merge_and_burn_subtitles(clip_paths, srt_paths, final_video)

    print("Sending video to Telegram...")
    send_telegram_video(final_video, f"{safe_title}.mp4", title, topic)

    print("Updating Google Sheet...")
    update_sheet_status(row_index, "Awaiting Approval", f"Sent to Telegram ({safe_title}.mp4)")
    print("Pipeline completed successfully.")

if __name__ == "__main__":
    asyncio.run(main())
