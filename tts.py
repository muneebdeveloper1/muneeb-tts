import streamlit as st
import asyncio
import edge_tts
import pdfplumber
from docx import Document
from pathlib import Path
import time
import io
import re
from pydub import AudioSegment
from langdetect import detect, LangDetectException

# ===========================================================
# PAGE CONFIGURATION
# ===========================================================
st.set_page_config(
    page_title="WordWave Studio",
    page_icon="logo.png",
    layout="wide"
)

# ===========================================================
# HEADER
# ===========================================================
col1, col2 = st.columns([1, 8])
with col1:
    logo_path = Path("logo.png")
    if logo_path.exists():
        st.image(str(logo_path), width=120)
    else:
        st.write("🎙️")
with col2:
    st.title("WordWave Studio")
    st.caption("Professional Full-Text Audiobook & Text-to-Speech Pipeline")

# ===========================================================
# CONFIGURATION
# ===========================================================
MAX_CHARS_PER_REQUEST = 1200
MAX_RETRIES = 3
RETRY_BASE_SECONDS = 2
REQUEST_PAUSE_SECONDS = 0.25

LANGUAGE_MAP = {
    "en-US": "English (United States)", "en-GB": "English (United Kingdom)",
    "en-AU": "English (Australia)", "en-CA": "English (Canada)", "en-IN": "English (India)",
    "ur-PK": "Urdu (Pakistan)", "ur-IN": "Urdu (India)",
    "hi-IN": "Hindi (India)", "ar-SA": "Arabic (Saudi Arabia)",
    "tr-TR": "Turkish (Turkey)", "fr-FR": "French (France)", "de-DE": "German (Germany)",
    "es-ES": "Spanish (Spain)", "it-IT": "Italian (Italy)", "pt-BR": "Portuguese (Brazil)",
    "ru-RU": "Russian (Russia)", "ja-JP": "Japanese (Japan)", "ko-KR": "Korean (South Korea)",
    "zh-CN": "Chinese (China)", "bn-BD": "Bengali (Bangladesh)", "fa-IR": "Persian (Iran)",
    "id-ID": "Indonesian (Indonesia)", "ms-MY": "Malay (Malaysia)", "nl-NL": "Dutch (Netherlands)",
    "pl-PL": "Polish (Poland)", "sv-SE": "Swedish (Sweden)", "ta-IN": "Tamil (India)",
    "te-IN": "Telugu (India)", "th-TH": "Thai (Thailand)", "uk-UA": "Ukrainian (Ukraine)",
    "vi-VN": "Vietnamese (Vietnam)"
}

# ===========================================================
# EXACT, SEQUENTIAL PROGRESS DISPLAY
# ===========================================================
def advance_progress(progress_bar, target_percent, last_percent, label, delay=0.015):
    """Display every integer percentage in order instead of jumping over values."""
    target_percent = max(last_percent, min(100, int(target_percent)))
    for value in range(last_percent + 1, target_percent + 1):
        progress_bar.progress(value, text=f"{label}: {value}%")
        # Brief pause gives Streamlit's frontend time to paint each integer update.
        time.sleep(delay)
    return target_percent


# ===========================================================
# TEXT EXTRACTION
# ===========================================================
def extract_text(uploaded_file, progress_callback=None):
    extension = uploaded_file.name.rsplit(".", 1)[-1].lower()
    if extension == "txt":
        raw_bytes = uploaded_file.getvalue()
        text_value = raw_bytes.decode("utf-8-sig", errors="replace")
        if progress_callback:
            progress_callback(100)
        return text_value
    if extension == "pdf":
        pages = []
        with pdfplumber.open(uploaded_file) as pdf:
            total_pages = max(1, len(pdf.pages))
            for page_number, page in enumerate(pdf.pages, start=1):
                page_text = page.extract_text()
                if page_text:
                    pages.append(page_text)
                if progress_callback:
                    progress_callback(int(page_number * 100 / total_pages))
        return "\n\n".join(pages)
    if extension == "docx":
        document = Document(uploaded_file)
        paragraphs = document.paragraphs
        total_paragraphs = max(1, len(paragraphs))
        extracted = []
        for index, paragraph in enumerate(paragraphs, start=1):
            extracted.append(paragraph.text)
            if progress_callback:
                progress_callback(int(index * 100 / total_paragraphs))
        if not paragraphs and progress_callback:
            progress_callback(100)
        return "\n".join(extracted)
    if progress_callback:
        progress_callback(100)
    return ""


# ===========================================================
# EDGE TTS ENGINE — ONE FULL-TEXT REQUEST PER VOICE
# ===========================================================
async def synthesize_single_request(
    text, voice, rate="+0%", pitch="+0Hz", progress_callback=None
):
    """
    Send the complete text through one Edge TTS Communicate session.

    edge-tts 7.4.1+ retries premature Microsoft WebSocket closures
    automatically when no audio has yet been received. WordBoundary
    metadata is explicitly enabled and collected for the Audiobook SRT.
    The package handles its own internal protocol text chunks; this app
    does not manually split the user's text into separate synthesis jobs.
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("There is no readable text to synthesize.")

    communicate = edge_tts.Communicate(
        text=text,
        voice=voice,
        rate=rate,
        pitch=pitch,
        boundary="WordBoundary",
        max_retries=4,
        retry_delay=2.0
    )

    audio_buffer = bytearray()
    word_timings = []
    total_words = max(1, len(re.findall(r"\S+", text)))
    completed_words = 0
    last_percent = 0

    async for message in communicate.stream():
        message_type = message.get("type")

        if message_type == "audio":
            audio_data = message.get("data", b"")
            if audio_data:
                audio_buffer.extend(audio_data)

        elif message_type == "WordBoundary":
            offset_ms = int(message.get("offset", 0) / 10000)
            duration_ms = int(message.get("duration", 0) / 10000)
            word_timings.append({
                "text": message.get("text", ""),
                "offset_ms": offset_ms,
                "duration_ms": duration_ms
            })

            completed_words += 1
            percent = min(99, int(completed_words * 100 / total_words))
            if progress_callback and percent > last_percent:
                last_percent = percent
                progress_callback(percent)

    if not audio_buffer:
        raise RuntimeError(
            "Microsoft Edge TTS finished the request but returned no audio. "
            "Try another voice or a shorter text sample. If the problem "
            "continues, the selected voice or hosting IP may be temporarily "
            "unavailable on Microsoft's service."
        )

    if progress_callback:
        # Keep the final 5% for decoding, exporting, and optional mixing.
        progress_callback(95)

    return bytes(audio_buffer), word_timings


def show_generation_error(title, error):
    """Display the actual failure only when generation fails."""
    st.error(f"{title}\n\n{type(error).__name__}: {error}")


def voice_label(voice):
    name = voice.get("ShortName", "Unknown")
    locale = voice.get("Locale", "Unknown")
    gender = voice.get("Gender", "Unknown")
    display_name = name.split("-")[-1].replace("Neural", "")
    country = locale.split("-")[-1] if "-" in locale else locale
    return f"{display_name} ({gender}, {country})"


def render_text_stats(text):
    """Render live text statistics; Streamlit reruns after every text edit."""
    text = text or ""
    words = len(re.findall(r"\S+", text))
    sentences = len([
        part for part in re.split(r"[.!?؟。！？]+", text)
        if part.strip()
    ])
    if text.strip() and sentences == 0:
        sentences = 1
    read_minutes = words / 150 if words else 0

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Characters", f"{len(text):,}")
    c2.metric("Words", f"{words:,}")
    c3.metric("Sentences", f"{sentences:,}")
    c4.metric("Est. Read Time", f"{read_minutes:.1f} min")


# ===========================================================
# LOAD VOICES
# ===========================================================
@st.cache_data(ttl=1800, show_spinner=False)
def load_voices():
    return asyncio.run(edge_tts.list_voices())

try:
    with st.spinner("Initializing Voice Engine..."):
        voices = load_voices()
    if not voices:
        st.error("The voice service returned an empty voice list. Check your connection and try refreshing.")
        st.stop()
except Exception as error:
    show_generation_error("Could not load Microsoft Edge TTS voices.", error)
    st.stop()

base_lang_map = {}
for voice_item in voices:
    locale = voice_item.get("Locale")
    if not locale:
        continue
    display_name = LANGUAGE_MAP.get(locale, locale)
    base_name = display_name.split(" (")[0] if " (" in display_name else display_name
    base_lang_map.setdefault(base_name, []).append(locale)

base_languages = sorted(base_lang_map)
if not base_languages:
    st.error("No supported voice languages were returned by the TTS service.")
    st.stop()

# ===========================================================
# MAIN APP TABS
# ===========================================================
tab1, tab2, tab3 = st.tabs(["🎙️ Quick Voice", "🎭 Multi-Voice Dialogue", "📚 Audiobook Studio"])

# ===========================================================
# TAB 1: QUICK VOICE
# ===========================================================
with tab1:
    st.markdown("### 📄 Text Input")
    uploaded_file = st.file_uploader(
        "Upload PDF, DOCX, or TXT", type=["pdf", "docx", "txt"], key="tab1_upload"
    )
    # Populate the editor once when a new file is uploaded.
    if uploaded_file:
        try:
            upload_signature = (uploaded_file.name, uploaded_file.size)
            if st.session_state.get("tab1_upload_signature") != upload_signature:
                extraction_status = st.empty()
                extraction_progress = st.progress(0)
                extraction_last = [0]

                def update_extraction_progress(percent):
                    extraction_last[0] = advance_progress(
                        extraction_progress, percent, extraction_last[0], "Reading file"
                    )

                extraction_status.info(
                    "File upload is complete. Extracting text and updating progress..."
                )
                st.session_state["tab1_text"] = extract_text(
                    uploaded_file, progress_callback=update_extraction_progress
                )
                extraction_last[0] = advance_progress(
                    extraction_progress, 100, extraction_last[0], "Reading file"
                )
                extraction_status.success("Text extracted successfully.")
                time.sleep(0.25)
                extraction_status.empty()
                extraction_progress.empty()
                st.session_state["tab1_upload_signature"] = upload_signature
        except Exception as error:
            st.error(f"Could not read the uploaded file: {type(error).__name__}: {error}")

    text_to_speak = st.text_area(
        "Edit or type your text here:",
        height=250,
        key="tab1_text"
    )
    render_text_stats(text_to_speak)

    st.divider()
    if "selected_base_lang_t1" not in st.session_state or st.session_state.selected_base_lang_t1 not in base_languages:
        st.session_state.selected_base_lang_t1 = "English" if "English" in base_languages else base_languages[0]
    if "detect_msg_t1" not in st.session_state:
        st.session_state.detect_msg_t1 = None

    def detect_lang_t1():
        source_text = st.session_state.get("tab1_text", "")
        if not source_text.strip():
            st.session_state.detect_msg_t1 = "warning|Please enter text first."
            return
        try:
            detected_code = detect(source_text[:1500])
            match = next(
                (base for base, locales in base_lang_map.items()
                 if any(locale.split("-")[0] == detected_code for locale in locales)),
                None
            )
            if match:
                st.session_state.selected_base_lang_t1 = match
                st.session_state.detect_msg_t1 = f"success|Detected language: {match}"
            else:
                st.session_state.detect_msg_t1 = f"warning|Detected '{detected_code}', but no matching voice is available."
        except LangDetectException:
            st.session_state.detect_msg_t1 = "error|Language detection failed. Enter a longer text sample."
        except Exception as error:
            st.session_state.detect_msg_t1 = f"error|{type(error).__name__}: {error}"

    col_lang, col_btn = st.columns([3, 1])
    with col_lang:
        selected_base_lang = st.selectbox(
            "🌍 Main Language", base_languages, key="selected_base_lang_t1"
        )
    with col_btn:
        st.write("")
        st.write("")
        st.button("🔍 Auto-Detect", use_container_width=True, on_click=detect_lang_t1)

    if st.session_state.detect_msg_t1:
        msg_type, msg_text = st.session_state.detect_msg_t1.split("|", 1)
        if msg_type == "success":
            st.success(msg_text)
        elif msg_type == "warning":
            st.warning(msg_text)
        else:
            st.error(msg_text)

    valid_locales = base_lang_map[selected_base_lang]
    filtered_voices = [v for v in voices if v.get("Locale") in valid_locales]
    if not filtered_voices:
        st.warning("No voices are available for this language right now.")
    else:
        if "gender_filter_t1" not in st.session_state:
            st.session_state.gender_filter_t1 = "All"

        g1, g2, g3 = st.columns(3)
        if g1.button("All Voices", use_container_width=True, key="btn_g1"):
            st.session_state.gender_filter_t1 = "All"
        if g2.button("Male Voices", use_container_width=True, key="btn_g2"):
            st.session_state.gender_filter_t1 = "Male"
        if g3.button("Female Voices", use_container_width=True, key="btn_g3"):
            st.session_state.gender_filter_t1 = "Female"

        visible_voices = filtered_voices
        if st.session_state.gender_filter_t1 != "All":
            visible_voices = [v for v in filtered_voices if v.get("Gender") == st.session_state.gender_filter_t1]
        if not visible_voices:
            st.warning("No voices match this gender filter. Select All Voices.")
        else:
            voice_names = [voice_label(v) for v in visible_voices]
            voice_choice = st.selectbox("🎤 Select Voice", voice_names, key="quick_voice_choice")
            selected_voice_t1 = visible_voices[voice_names.index(voice_choice)]["ShortName"]

            with st.expander("⚙️ Voice Settings"):
                c_speed, c_pitch = st.columns(2)
                speed_t1 = c_speed.slider("⚡ Speed", -50, 50, 0, key="quick_speed")
                pitch_t1 = c_pitch.slider("🎵 Pitch", -50, 50, 0, key="quick_pitch")

            if st.button("🎙️ Generate Full Audio File", use_container_width=True, type="primary"):
                if not text_to_speak.strip():
                    st.warning("Please provide text before generating.")
                else:
                    status = st.empty()
                    progress = st.progress(0, text="Starting audio generation: 0%")
                    start_time = time.time()
                    status.info(
                        "⏳ Generation started. Preparing your text and connecting to Microsoft Edge TTS..."
                    )
                    st.caption("The request is running. Please keep this page open until the audio is ready.")
                    try:
                        quick_last_percent = [0]

                        def update_quick_progress(percent):
                            status.info("🔊 Microsoft Edge TTS is generating your audio. Audio data is being received...")
                            quick_last_percent[0] = advance_progress(
                                progress, percent, quick_last_percent[0], "Generating audio"
                            )

                        audio_bytes, _word_timings = asyncio.run(
                            synthesize_single_request(
                                text_to_speak,
                                selected_voice_t1,
                                f"{speed_t1:+d}%",
                                f"{pitch_t1:+d}Hz",
                                progress_callback=update_quick_progress
                            )
                        )
                        quick_last_percent[0] = advance_progress(
                            progress, 100, quick_last_percent[0], "Audio ready"
                        )
                        status.success("Audio created successfully.")
                        st.caption(f"⏱️ Generated in {time.time() - start_time:.1f} seconds")
                        st.audio(audio_bytes, format="audio/mp3")
                        st.download_button(
                            "⬇️ Download MP3", audio_bytes,
                            "WordWave_Quick.mp3", "audio/mpeg", use_container_width=True
                        )
                    except Exception as error:
                        progress.empty()
                        status.empty()
                        show_generation_error("Quick Voice generation failed.", error)

# ===========================================================
# TAB 2: MULTI-VOICE DIALOGUE
# ===========================================================
with tab2:
    st.markdown("### 🎭 Multi-Voice Dialogue Generator")
    st.info("Format your script with names in brackets: `[Alex]: Hello there!` and `[Sarah]: Hi Alex!`")
    dialogue_text = st.text_area(
        "Script:", height=200,
        placeholder="[Alex]: Hello there!\n[Sarah]: Hi Alex, how are you?",
        key="tab2_script"
    )

    render_text_stats(dialogue_text)

    st.divider()
    st.markdown("#### 👥 Character Setup")
    if "num_chars" not in st.session_state:
        st.session_state.num_chars = 2

    col_add, col_rem, _ = st.columns([1, 1, 4])
    if col_add.button("➕ Add Character"):
        st.session_state.num_chars += 1
    if col_rem.button("➖ Remove Character") and st.session_state.num_chars > 1:
        st.session_state.num_chars -= 1

    char_configs = {}
    for i in range(st.session_state.num_chars):
        st.markdown(f"**Character {i + 1}**")
        c_name, c_lang, c_voice = st.columns([2, 2, 4])
        default_name = "Alex" if i == 0 else ("Sarah" if i == 1 else f"Character {i + 1}")
        char_name = c_name.text_input("Name", value=default_name, key=f"c_name_{i}").strip()
        char_language = c_lang.selectbox("Main Language", base_languages, key=f"c_lang_{i}")
        locales = base_lang_map[char_language]
        available = [v for v in voices if v.get("Locale") in locales]
        labels = [voice_label(v) for v in available]
        if available:
            selected_label = c_voice.selectbox("Voice", labels, key=f"c_voice_{i}")
            if char_name:
                char_configs[char_name.lower()] = available[labels.index(selected_label)]["ShortName"]
        else:
            c_voice.warning("No voices available for this language.")

    if st.button("🎬 Generate Dialogue Audio", use_container_width=True, type="primary"):
        if not dialogue_text.strip():
            st.warning("Please enter a script.")
        elif not char_configs:
            st.warning("Configure at least one character and voice.")
        else:
            lines = [line.strip() for line in dialogue_text.splitlines() if line.strip()]
            default_voice = next(iter(char_configs.values()))
            dialogue_segments = []
            status = st.empty()
            progress = st.progress(0, text="Starting dialogue generation: 0%")
            dialogue_last_percent = [0]
            start_time = time.time()
            status.info(
                f"⏳ Dialogue generation started. Preparing {len(lines)} dialogue line(s) and connecting to Microsoft Edge TTS..."
            )
            st.caption("The request is running. Keep this page open while each character's line is generated.")
            try:
                async def build_dialogue():
                    final_audio = AudioSegment.empty()
                    total_lines = len(lines)
                    total_words = max(1, len(re.findall(r"\S+", dialogue_text)))
                    words_before_line = 0
                    last_dialogue_percent = 0
                    for line_index, line in enumerate(lines, start=1):
                        match = re.match(r"^\[(.*?)\]:\s*(.*)$", line)
                        if match:
                            speaker = match.group(1).strip().lower()
                            spoken_text = match.group(2).strip()
                            voice = char_configs.get(speaker, default_voice)
                        else:
                            spoken_text = line
                            voice = default_voice

                        if not spoken_text:
                            continue

                        line_word_count = max(1, len(re.findall(r"\S+", spoken_text)))

                        def on_dialogue_percent(line_percent):
                            nonlocal last_dialogue_percent
                            status.info(
                                f"🔊 Generating dialogue: receiving audio for line {line_index}/{total_lines}..."
                            )
                            estimated_done = words_before_line + (line_word_count * line_percent / 100)
                            overall_percent = min(99, int(estimated_done * 100 / total_words))
                            if overall_percent > last_dialogue_percent:
                                last_dialogue_percent = overall_percent
                                dialogue_last_percent[0] = advance_progress(
                                    progress, overall_percent, dialogue_last_percent[0],
                                    f"Generating dialogue (line {line_index}/{total_lines})"
                                )

                        line_audio_bytes, _line_word_timings = await synthesize_single_request(
                            spoken_text,
                            voice,
                            progress_callback=on_dialogue_percent
                        )
                        words_before_line += line_word_count
                        line_segment = AudioSegment.from_file(
                            io.BytesIO(line_audio_bytes), format="mp3"
                        )
                        final_audio += line_segment
                        # A short pause makes speaker turns easier to distinguish.
                        if line_index < total_lines:
                            final_audio += AudioSegment.silent(duration=250)
                    if len(final_audio) == 0:
                        raise RuntimeError("No spoken dialogue was generated. Check speaker labels and text.")
                    output = io.BytesIO()
                    final_audio.export(output, format="mp3", bitrate="192k")
                    return output.getvalue()

                combined_audio = asyncio.run(build_dialogue())
                dialogue_last_percent[0] = advance_progress(
                    progress, 100, dialogue_last_percent[0], "Dialogue audio ready"
                )
                status.success("Dialogue audio created successfully.")
                st.caption(f"⏱️ Generated in {time.time() - start_time:.1f} seconds")
                st.audio(combined_audio, format="audio/mp3")
                st.download_button(
                    "⬇️ Download Dialogue MP3", combined_audio,
                    "WordWave_Dialogue.mp3", "audio/mpeg", use_container_width=True
                )
            except Exception as error:
                progress.empty()
                status.empty()
                show_generation_error("Dialogue generation failed.", error)

# ===========================================================
# TAB 3: AUDIOBOOK STUDIO
# ===========================================================
with tab3:
    st.markdown("### 📚 Audiobook & Subtitle Studio")
    studio_text = st.text_area("Paste long text here:", height=250, key="tab3_text")
    render_text_stats(studio_text)

    with st.expander("🛠️ Studio Settings", expanded=True):
        default_lang_index = base_languages.index("English") if "English" in base_languages else 0
        audiobook_lang = st.selectbox(
            "Main Language", base_languages, index=default_lang_index, key="ab_lang"
        )
        ab_locales = base_lang_map[audiobook_lang]
        audiobook_voices = [v for v in voices if v.get("Locale") in ab_locales]
        ab_voice_labels = [voice_label(v) for v in audiobook_voices]
        ab_voice_label = st.selectbox("Select Voice", ab_voice_labels, key="ab_voice") if ab_voice_labels else None
        audiobook_voice = audiobook_voices[ab_voice_labels.index(ab_voice_label)]["ShortName"] if ab_voice_label else None

        st.divider()
        music_file = st.file_uploader("Upload Background Music (Optional MP3)", type=["mp3"], key="ab_music")
        music_volume = st.slider("Music Volume Reduction (dB)", -30, -5, -15)
        clean_pdf = st.checkbox("Remove PDF line breaks (fixes weird pausing)", value=True)
        st.caption("The complete audiobook is sent in one Edge TTS request. Word timings are retained for optional SRT creation.")

    if st.button("🏭 Start Audiobook Production", use_container_width=True, type="primary"):
        if not studio_text.strip():
            st.warning("Please enter text.")
        elif not audiobook_voice:
            st.warning("No voice is available for the selected language.")
        else:
            # A new production replaces any previous temporary subtitle timings.
            st.session_state["ab_audio_ready"] = False
            st.session_state["ab_word_timings"] = []
            source_text = studio_text
            if clean_pdf:
                source_text = re.sub(r"(?<!\n)\n(?!\n)", " ", source_text)
            status = st.empty()
            progress = st.progress(0, text="Starting audiobook production: 0%")
            audiobook_last_percent = [0]
            start_time = time.time()
            status.info(
                "⏳ Audiobook production started. Preparing the complete text and connecting to Microsoft Edge TTS..."
            )
            st.caption("The full-text request is running. Long text may take time before the first audio data arrives.")
            try:
                if not source_text.strip():
                    raise ValueError("No readable text remained after text cleanup.")

                def update_audiobook_progress(percent):
                    status.info(
                        "🔊 Microsoft Edge TTS is generating the audiobook. Audio data is being received..."
                    )
                    audiobook_last_percent[0] = advance_progress(
                        progress, percent, audiobook_last_percent[0], "Generating audiobook"
                    )

                # One Edge TTS request for the complete audiobook text.
                audiobook_audio_bytes, raw_word_timings = asyncio.run(
                    synthesize_single_request(
                        source_text,
                        audiobook_voice,
                        progress_callback=update_audiobook_progress
                    )
                )

                combined = AudioSegment.from_file(
                    io.BytesIO(audiobook_audio_bytes),
                    format="mp3"
                )

                if len(combined) == 0:
                    raise RuntimeError("Audiobook synthesis returned an empty audio track.")

                # WordBoundary timestamps already refer to the full audiobook timeline.
                word_timings_for_session = [
                    {
                        "text": item["text"],
                        "start_ms": item["offset_ms"],
                        "end_ms": item["offset_ms"] + max(1, item["duration_ms"])
                    }
                    for item in raw_word_timings
                ]

                if music_file is not None:
                    music_file.seek(0)
                    music = AudioSegment.from_file(music_file, format="mp3")
                    if len(music) == 0:
                        raise ValueError("The uploaded background music file is empty or unreadable.")
                    music = music - abs(music_volume)
                    if len(music) < len(combined):
                        repeats = (len(combined) // len(music)) + 1
                        music = music * repeats
                    music = music[:len(combined)]
                    combined = combined.overlay(music)

                output = io.BytesIO()
                combined.export(output, format="mp3", bitrate="192k")
                final_bytes = output.getvalue()
                if not final_bytes:
                    raise RuntimeError("MP3 export completed but produced an empty file.")

                duration_ms = len(combined)
                audiobook_last_percent[0] = advance_progress(
                    progress, 100, audiobook_last_percent[0], "Audiobook ready"
                )
                status.success("Audiobook created successfully.")
                st.caption(
                    f"⏱️ Generated in {time.time() - start_time:.1f} seconds | "
                    f"Audio duration: {duration_ms / 60000:.1f} minutes"
                )
                st.audio(final_bytes, format="audio/mp3")
                st.download_button(
                    "⬇️ Download Full Audiobook (MP3)", final_bytes,
                    "WordWave_Audiobook.mp3", "audio/mpeg", use_container_width=True
                )

                # Timing data is held in Streamlit session memory for optional SRT creation.
                st.session_state["ab_word_timings"] = word_timings_for_session
                st.session_state["ab_audio_duration_ms"] = duration_ms
                st.session_state["ab_audio_ready"] = True


            except Exception as error:
                progress.empty()
                status.empty()
                show_generation_error("Audiobook production failed.", error)



    # Create exact word-by-word SRT only after the user explicitly requests it.
    # Timing data is held in Streamlit session memory and is not written to disk.
    if st.session_state.get("ab_audio_ready"):
        st.divider()
        st.markdown("#### Optional word-by-word subtitles")
        st.caption("Uses Uses word-boundary timestamps from the single full-text Edge TTS request.")
        if st.button("📝 Create word-by-word SRT", key="create_word_srt"):
            saved_timings = st.session_state.get("ab_word_timings", [])
            if not saved_timings:
                st.error(
                    "Edge TTS did not return word-boundary timing metadata for this audio. "
                    "A word-by-word SRT cannot be created accurately."
                )
            else:
                def srt_stamp(milliseconds):
                    milliseconds = max(0, int(milliseconds))
                    hours = milliseconds // 3600000
                    minutes = (milliseconds % 3600000) // 60000
                    seconds = (milliseconds % 60000) // 1000
                    millis = milliseconds % 1000
                    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"

                srt_entries = []
                for item in saved_timings:
                    word = item.get("text", "").strip()
                    if not word:
                        continue
                    begin = item["start_ms"]
                    finish = max(begin + 1, item["end_ms"])
                    srt_entries.append(
                        f"{len(srt_entries) + 1}\n"
                        f"{srt_stamp(begin)} --> {srt_stamp(finish)}\n"
                        f"{word}\n"
                    )

                if srt_entries:
                    st.download_button(
                        "⬇️ Download Word-by-Word SRT",
                        "\n".join(srt_entries).encode("utf-8"),
                        "WordWave_Word_Timing.srt",
                        "application/x-subrip",
                        use_container_width=True,
                        key="download_word_srt"
                    )
                else:
                    st.error("No usable word-boundary timing entries were returned by Edge TTS.")
