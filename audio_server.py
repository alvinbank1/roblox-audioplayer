
import os
import time
import requests
import numpy as np
import soundfile as sf
import io
import struct

from flask import Flask, request, jsonify, send_file, Response
from numpy.lib.stride_tricks import sliding_window_view

try:
    from scipy.fft import rfft
except ImportError:
    rfft = np.fft.rfft


# ==========================================
# 설정
# ==========================================

N_FFT = 4096
HOP_LENGTH = 1024

OUTPUT_RATE = 44100
ANALYSIS_INTERVAL = HOP_LENGTH / OUTPUT_RATE

MAX_COMPONENTS = 1000

MIN_FREQUENCY = 0.0
MAX_FREQUENCY = 2000000.0

MIN_AMPLITUDE = 0
SILENCE_THRESHOLD = 0

BATCH_SIZE = 64

MAX_AUDIO_BYTES = 100 * 1024 * 1024

DEBUG = True

BINARY_MAGIC = b"AFB1"
BINARY_VERSION = 1

BINARY_HEADER = struct.Struct("<4sBBHIIIHH")
BINARY_FRAME = struct.Struct("<IH")
BINARY_COMPONENT = struct.Struct("<HHH")


app = Flask(__name__)

# ==========================================
# FFT 사전 계산
# ==========================================

WINDOW = np.hanning(N_FFT + 1)[:-1].astype(np.float32)
WINDOW_SUM = float(np.sum(WINDOW))
HALF_FFT = N_FFT // 2

FREQUENCIES = (
    np.arange(1, HALF_FFT, dtype=np.float64)
    * OUTPUT_RATE / N_FFT
)

VALID_FREQUENCY_MASK = (
    (FREQUENCIES >= MIN_FREQUENCY)
    & (FREQUENCIES <= MAX_FREQUENCY)
)

VALID_BIN_INDICES = np.flatnonzero(
    VALID_FREQUENCY_MASK
)

VALID_BIN_COUNT = len(VALID_BIN_INDICES)


# ==========================================
# 오디오 다운로드 및 디코딩
# ==========================================

def download_audio(url):

    response = requests.get(
        url,
        timeout=(5, 120),
        headers={
            "User-Agent": "Mozilla/5.0"
        },
        stream=True
    )

    response.raise_for_status()

    chunks = []
    total_bytes = 0

    try:

        for chunk in response.iter_content(
            chunk_size=1024 * 1024
        ):

            if not chunk:
                continue

            total_bytes += len(chunk)

            if total_bytes > MAX_AUDIO_BYTES:
                raise ValueError("Audio file is too large")

            chunks.append(chunk)

    finally:
        response.close()

    content = b"".join(chunks)

    audio, sr = sf.read(
        io.BytesIO(content),
        dtype="float32",
        always_2d=False
    )

    del content
    del chunks

    if audio.ndim > 1:
        audio = np.mean(
            audio,
            axis=1,
            dtype=np.float32
        )

    audio = np.nan_to_num(
        audio,
        nan=0.0,
        posinf=0.0,
        neginf=0.0
    )

    audio = np.ascontiguousarray(
        audio,
        dtype=np.float32
    )

    if len(audio) == 0:
        raise ValueError("Audio file is empty")

    return audio, int(sr)


# ==========================================
# 샘플레이트 변환
# ==========================================

def resample_audio(audio, source_rate, target_rate):

    if source_rate == target_rate:
        return audio

    try:
        import scipy.signal

        divisor = np.gcd(
            source_rate,
            target_rate
        )

        up = target_rate // divisor
        down = source_rate // divisor

        converted = scipy.signal.resample_poly(
            audio,
            up,
            down
        )

        return np.ascontiguousarray(
            converted,
            dtype=np.float32
        )

    except ImportError:

        raise RuntimeError(
            "Sample-rate conversion requires scipy. "
            "Install it with: pip install scipy"
        )


# ==========================================
# 배치 FFT 분석 준비
# ==========================================

def prepare_frames(audio):

    total_frames = (
        len(audio) + HOP_LENGTH - 1
    ) // HOP_LENGTH

    padded = np.pad(
        audio,
        (HALF_FFT, N_FFT),
        mode="constant"
    )

    frames = sliding_window_view(
        padded,
        N_FFT
    )[::HOP_LENGTH][:total_frames]

    return frames, total_frames


# ==========================================
# 배치 FFT 분석
# ==========================================

def analyze_batch(frame_batch, start_index):

    windowed = frame_batch * WINDOW

    spectrum = rfft(
        windowed,
        axis=1
    )

    valid_spectrum = spectrum[
        :,
        VALID_BIN_INDICES + 1
    ]

    magnitudes = np.abs(valid_spectrum)

    batch_count = magnitudes.shape[0]

    component_count = min(
        MAX_COMPONENTS,
        VALID_BIN_COUNT
    )

    # ======================================
    # 상위 성분 선택
    # ======================================

    if component_count < VALID_BIN_COUNT:

        selected = np.argpartition(
            magnitudes,
            -component_count,
            axis=1
        )[:, -component_count:]

        selected_magnitudes = np.take_along_axis(
            magnitudes,
            selected,
            axis=1
        )

        order = np.argsort(
            selected_magnitudes,
            axis=1
        )[:, ::-1]

        selected = np.take_along_axis(
            selected,
            order,
            axis=1
        )

    else:

        selected = np.argsort(
            magnitudes,
            axis=1
        )[:, ::-1]

    # ======================================
    # 성분 추출
    # ======================================

    rows = np.arange(batch_count)[:, None]

    selected_magnitudes = magnitudes[
        rows,
        selected
    ]

    selected_spectrum = valid_spectrum[
        rows,
        selected
    ]

    amplitudes = (
        2.0 * selected_magnitudes / WINDOW_SUM
    )

    selected_bins = (
        VALID_BIN_INDICES[selected] + 1
    )

    frequencies = (
        selected_bins.astype(np.float64)
        * OUTPUT_RATE / N_FFT
    )

    # ======================================
    # 위상 계산
    # ======================================

    phases = np.angle(
        selected_spectrum
    )

    phases += (
        2.0 * np.pi
        * frequencies
        * HALF_FFT
        / OUTPUT_RATE
    )

    phases = (
        phases + np.pi
    ) % (2.0 * np.pi) - np.pi

    # ======================================
    # 무음 및 진폭 필터
    # ======================================

    frame_rms = np.sqrt(
        np.mean(
            frame_batch * frame_batch,
            axis=1
        )
    )

    valid = (
        (amplitudes >= MIN_AMPLITUDE)
        & (frame_rms[:, None] >= SILENCE_THRESHOLD)
        & (frequencies >= MIN_FREQUENCY)
        & (frequencies <= MAX_FREQUENCY)
    )

    # ======================================
    # 최종 데이터 생성
    # ======================================

    batch_results = []

    for row in range(batch_count):

        frame_index = start_index + row

        valid_indices = np.flatnonzero(
            valid[row]
        )

        components = []

        for idx in valid_indices:

            components.append((
                int(selected_bins[row, idx]),
                float(amplitudes[row, idx]),
                float(phases[row, idx])
            ))

        batch_results.append({
            "frame": frame_index,
            "components": components
        })

    return batch_results


# ==========================================
# 전체 오디오 FFT 분석
# ==========================================

def analyze_audio(audio):

    frames, total_frames = prepare_frames(audio)

    results = []

    analysis_start = time.perf_counter()

    if DEBUG:
        print(
            f"[FFT] Analysis started: "
            f"{total_frames} frames"
        )

    for batch_start in range(
        0,
        total_frames,
        BATCH_SIZE
    ):

        batch_end = min(
            batch_start + BATCH_SIZE,
            total_frames
        )

        frame_batch = frames[
            batch_start:batch_end
        ]

        batch_results = analyze_batch(
            frame_batch,
            batch_start
        )

        results.extend(batch_results)

        if DEBUG and (
            batch_start % 640 == 0
            or batch_end == total_frames
        ):

            elapsed = time.perf_counter() - analysis_start

            print(
                f"[FFT] "
                f"{batch_end}/{total_frames} frames "
                f"({batch_end / total_frames * 100:.1f}%), "
                f"Time: {elapsed:.3f}s"
            )

    if DEBUG:
        print(
            f"[FFT] Analysis completed: "
            f"{len(results)} frames, "
            f"{time.perf_counter() - analysis_start:.3f}s"
        )

    return results


# ==========================================
# 최적화된 바이너리 인코딩
# ==========================================

def encode_binary(frames, cursor, done):

    frame_count = len(frames)

    total_components = sum(
        len(frame["components"])
        for frame in frames
    )

    total_size = (
        BINARY_HEADER.size
        + frame_count * BINARY_FRAME.size
        + total_components * BINARY_COMPONENT.size
    )

    buffer = bytearray(total_size)

    flags = 1 if done else 0

    BINARY_HEADER.pack_into(
        buffer,
        0,
        BINARY_MAGIC,
        BINARY_VERSION,
        flags,
        0,
        cursor,
        frame_count,
        OUTPUT_RATE,
        N_FFT,
        HOP_LENGTH
    )

    offset = BINARY_HEADER.size

    component_dtype = np.dtype([
        ("frequency_bin", "<u2"),
        ("amplitude", "<u2"),
        ("phase", "<u2")
    ])

    for frame in frames:

        components = frame["components"]
        count = len(components)

        BINARY_FRAME.pack_into(
            buffer,
            offset,
            frame["frame"],
            count
        )

        offset += BINARY_FRAME.size

        if count == 0:
            continue

        values = np.asarray(
            components,
            dtype=np.float64
        )

        encoded = np.empty(
            count,
            dtype=component_dtype
        )

        encoded["frequency_bin"] = values[:, 0].astype(
            np.uint16
        )

        encoded["amplitude"] = np.clip(
            np.rint(values[:, 1] * 65535.0),
            0,
            65535
        ).astype(np.uint16)

        encoded["phase"] = np.clip(
            np.rint(
                (values[:, 2] + np.pi)
                * (65535.0 / (2.0 * np.pi))
            ),
            0,
            65535
        ).astype(np.uint16)

        component_bytes = encoded.tobytes()

        buffer[
            offset:offset + len(component_bytes)
        ] = component_bytes

        offset += len(component_bytes)

    return bytes(buffer)


# ==========================================
# 단일 GET 요청 전체 처리
# ==========================================

@app.route("/process_sound", methods=["GET"])
def process_sound_once():

    url = request.args.get("url", "").strip()

    if not url:
        return jsonify({
            "success": False,
            "error": "url parameter required"
        }), 400

    if not url.startswith(("http://", "https://")):
        return jsonify({
            "success": False,
            "error": "invalid URL"
        }), 400

    request_start = time.perf_counter()

    try:

        # ==================================
        # 다운로드
        # ==================================

        if DEBUG:
            print("=" * 60)
            print("[PROCESS] New request")
            print("[DOWNLOAD] Starting:", url)

        audio, source_rate = download_audio(url)

        if DEBUG:
            print(
                f"[DOWNLOAD] Completed: "
                f"{len(audio) / source_rate:.2f}s, "
                f"{source_rate}Hz"
            )

        # ==================================
        # 리샘플링
        # ==================================

        resample_start = time.perf_counter()

        audio = resample_audio(
            audio,
            source_rate,
            OUTPUT_RATE
        )

        duration = len(audio) / OUTPUT_RATE

        if DEBUG:
            print(
                f"[RESAMPLE] Completed: "
                f"{duration:.2f}s, "
                f"{OUTPUT_RATE}Hz, "
                f"{time.perf_counter() - resample_start:.3f}s"
            )

        # ==================================
        # 전체 FFT 분석
        # ==================================

        all_frames = analyze_audio(audio)

        # ==================================
        # 바이너리 인코딩
        # ==================================

        encode_start = time.perf_counter()

        if DEBUG:
            print("[ENCODE] Starting...")

        binary_data = encode_binary(
            all_frames,
            0,
            True
        )

        if DEBUG:
            print(
                f"[ENCODE] Completed: "
                f"{len(binary_data) / 1024 / 1024:.2f} MB, "
                f"Time: {time.perf_counter() - encode_start:.3f}s"
            )

        # ==================================
        # 결과 출력
        # ==================================

        if DEBUG:
            print("-" * 60)
            print("[PROCESS] ALL COMPLETED")
            print("Duration:", round(duration, 3), "seconds")
            print("Frames:", len(all_frames))
            print("Binary:", round(len(binary_data) / 1024 / 1024, 2), "MB")
            print(
                "Total Time:",
                round(time.perf_counter() - request_start, 3),
                "seconds"
            )
            print("=" * 60)

        # ==================================
        # 전체 바이너리 한 번에 반환
        # ==================================

        return Response(
            binary_data,
            status=200,
            mimetype="application/octet-stream",
            headers={
                "Cache-Control": "no-store",
                "Content-Length": str(len(binary_data)),
                "X-Frame-Count": str(len(all_frames)),
                "X-Sample-Rate": str(OUTPUT_RATE),
                "X-Duration": str(duration)
            }
        )

    except Exception as e:

        print("[PROCESS ERROR]", repr(e))

        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


# ==========================================
# 테스트 오디오 제공
# ==========================================

@app.route("/audio.mp3", methods=["GET"])
def serve_audio():

    audio_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "testaudio.mp3"
    )

    if not os.path.isfile(audio_path):
        return jsonify({
            "error": "testaudio.mp3 not found"
        }), 404

    return send_file(
        audio_path,
        mimetype="audio/mpeg"
    )


# ==========================================
# 서버 실행
# ==========================================

if __name__ == "__main__":

    print("=" * 60)
    print(" COMPACT BINARY AUDIO ANALYSIS SERVER")
    print("=" * 60)

    print("Protocol:", BINARY_MAGIC.decode())
    print("Version:", BINARY_VERSION)

    print("Header Size:", BINARY_HEADER.size)
    print("Frame Header Size:", BINARY_FRAME.size)
    print("Component Size:", BINARY_COMPONENT.size)

    print("FFT Size:", N_FFT)
    print("Hop Length:", HOP_LENGTH)
    print("Sample Rate:", OUTPUT_RATE)
    print("Frame Interval:", ANALYSIS_INTERVAL)

    print(
        "Frequency Range:",
        MIN_FREQUENCY,
        "-",
        MAX_FREQUENCY
    )

    print("Actual Components:", VALID_BIN_COUNT)

    print("Minimum Amplitude:", MIN_AMPLITUDE)
    print("Silence Threshold:", SILENCE_THRESHOLD)

    print("Batch Size:", BATCH_SIZE)

    print("Binary Transfer: ENABLED")
    print("Single GET Request: ENABLED")
    print("Full FFT Analysis: ENABLED")
    print("Vectorized Binary Encoding: ENABLED")
    print("Compact Frequency: ENABLED")
    print("Quantized Amplitude: ENABLED")
    print("Quantized Phase: ENABLED")

    print("JSON Frame Transfer: DISABLED")
    print("WAV Export: DISABLED")

    app.run(
        host="0.0.0.0",
        port=9999,
        threaded=True,
        use_reloader=False
    )
