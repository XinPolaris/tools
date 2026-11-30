#!/usr/bin/env python3
"""在同一终端同时录音和采集日志，按一次 Ctrl+C 后等待两项任务保存完成。"""

from __future__ import annotations

import argparse
from array import array
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import runpy
import shlex
import signal
import statistics
import subprocess
import sys
import time
import wave


def save_json(path: Path, value: dict) -> None:
    """原子保存本次采集的开始时间和录音分段信息。"""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def read_device_start_time(adb_prefix: list[str], creationflags: int) -> dict:
    """读取设备内核单调时间及日历偏移，作为启动录音前的近似起点。"""
    # 当前设备 date 不支持毫秒格式，直接读取现有内核时钟信息，不新增设备程序。
    program = (
        '/^now at / {mono=$3} '
        '/\\.get_time:/ {real=($2 == "ktime_get_real")} '
        'real && /\\.offset:/ {print mono, $2; exit}'
    )
    before = time.monotonic()
    result = subprocess.run(
        [*adb_prefix, "shell", "awk " + shlex.quote(program) + " /proc/timer_list"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        creationflags=creationflags,
    )
    fields = result.stdout.split()
    if result.returncode or len(fields) != 2:
        raise RuntimeError("Unable to read device start time from /proc/timer_list")
    try:
        mono_ns, epoch_offset_ns = map(int, fields)
    except ValueError as error:
        raise RuntimeError("Invalid device clock values") from error
    if mono_ns <= 0 or mono_ns + epoch_offset_ns <= 0:
        raise RuntimeError("Device start time is unavailable")
    return {
        "start_mono_ms": mono_ns // 1_000_000,
        "start_epoch_ms": (mono_ns + epoch_offset_ns) // 1_000_000,
        "timing_reference": "device_clock_before_arecord_start",
        "timing_approximate": True,
        "startup_delay_ms": None,
        "clock_source": "/proc/timer_list:ktime_get/ktime_get_real",
        "clock_query_round_trip_ms": round((time.monotonic() - before) * 1000, 3),
    }


def run_recording_worker(script: Path) -> int:
    """沿用原录音脚本，在其启动 arecord 前取时，结束后保存各 WAV 的时间信息。"""
    spec = importlib.util.spec_from_file_location("_aitalk_recording_worker", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load recording script: {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    args = module.build_parser().parse_args()
    directory = args.output.expanduser().resolve().parent if args.output else script.parent / "recordings"
    directory.mkdir(parents=True, exist_ok=True)
    capture = {}
    outputs = []
    original_start = module.start_stream
    original_resolve = module.resolve_output

    def start_stream(adb_prefix, *values, **keywords):
        """只在真正启动采集命令前读取一次设备时间，不使用电脑文件名推测起点。"""
        capture.update(read_device_start_time(adb_prefix, module.subprocess_flags()))
        capture.update(sample_rate=args.sample_rate, channels=args.channels, device_serial=adb_prefix[-1])
        save_json(directory / "capture_start.json", capture)
        print(f"Recording start: mono_ms={capture['start_mono_ms']} "
              f"epoch_ms={capture['start_epoch_ms']} (approximate)", flush=True)
        return original_start(adb_prefix, *values, **keywords)

    def resolve_output(*values, **keywords):
        """保留录音脚本的文件命名规则，并按实际创建顺序登记分段。"""
        path = original_resolve(*values, **keywords)
        outputs.append(path)
        return path

    module.start_stream = start_stream
    module.resolve_output = resolve_output
    result = module.main()
    if capture:
        first_frame = 0
        saved = []
        for path in outputs:
            if not path.exists():
                continue
            with wave.open(str(path), "rb") as audio:
                frames = audio.getnframes()
                rate = audio.getframerate()
                channels = audio.getnchannels()
                width = audio.getsampwidth()
            metadata = {
                **capture, "wav_file": path.name, "first_frame_index": first_frame,
                "frames_written": frames, "sample_rate": rate, "channels": channels,
                "bytes_per_frame": channels * width, "duration_seconds": frames / rate,
                "estimated_start_mono_ms": capture["start_mono_ms"] + first_frame * 1000 / rate,
                "estimated_start_epoch_ms": capture["start_epoch_ms"] + first_frame * 1000 / rate,
                "recording_complete": result == 0,
            }
            save_json(path.with_suffix(".json"), metadata)
            first_frame += frames
            saved.append(path.name)
        capture.update(wav_files=saved, total_frames=first_frame, recording_exit_code=result)
        save_json(directory / "capture_start.json", capture)
    return result


def run_worker() -> None:
    """运行原有脚本，并将 Windows 进程组停止信号转为原有的 Ctrl+C 处理。"""
    if os.name == "nt":
        signal.signal(signal.SIGBREAK, lambda *_: signal.raise_signal(signal.SIGINT))
    sys.argv = sys.argv[2:]
    if Path(sys.argv[0]).name == "record_to_pc.py":
        raise SystemExit(run_recording_worker(Path(sys.argv[0])))
    runpy.run_path(sys.argv[0], run_name="__main__")


def align_recording_to_wakeup(session: Path) -> dict:
    """用“我在呢”的波形起音和 PCM 日志近似对齐，保留原始开始时间供复核。"""
    directory = session / "recordings"
    destination = directory / "alignment.json"
    result = {
        "status": "skipped", "method": "wakeup_greeting_pcm_proxy",
        "timing_approximate": True, "uncertainty_ms": None,
        "assumption": "Recorded wakeup greeting onset is approximately aligned to its first PCM write; output and capture latency is not measured.",
    }

    def finish(reason: str) -> dict:
        """保存实际对齐结果；缺少依据时明确跳过，不猜测补偿值。"""
        result["reason"] = reason
        save_json(destination, result)
        return result

    metadata_path = directory / "capture_start.json"
    if not metadata_path.is_file():
        return finish("capture_start_missing")
    capture = json.loads(metadata_path.read_text(encoding="utf-8"))
    result["recording_exit_code"] = capture.get("recording_exit_code")
    if capture.get("channels") != 8 or not capture.get("wav_files"):
        return finish("requires_current_8_channel_recording")

    # 当前设备 Ch3 的播放波形用于近似同步，只匹配“我在呢”的专用日志。
    pattern = re.compile(r"VoiceTiming node=wakeup_audio_begin mono_ms=(\d+) epoch_ms=(\d+) record_id=(-)")
    anchors = []
    for path in sorted((session / "captures").glob("*/log.txt")):
        with path.open(encoding="utf-8", errors="replace") as source:
            for line_number, line in enumerate(source, 1):
                match = pattern.search(line)
                if match:
                    mono, epoch, record = match.groups()
                    elapsed = (int(mono) - capture["start_mono_ms"]) / 1000
                    if (int(epoch) >= capture["start_epoch_ms"] and
                            0 <= elapsed <= capture["total_frames"] / capture["sample_rate"] + 2):
                        anchors.append((int(mono), int(epoch), record, path, line_number, elapsed))
    if not anchors:
        return finish("wakeup_audio_begin_missing")
    mono, epoch, record, log, line_number, elapsed = min(anchors)
    path = directory / capture["wav_files"][0]
    with wave.open(str(path), "rb") as audio:
        rate = audio.getframerate()
        if audio.getnchannels() != 8 or audio.getsampwidth() != 2 or rate < 100:
            return finish("unsupported_wave_format")
        # 只在粗对齐点附近搜索，出现多个起音候选时不自动补偿。
        begin = max(0, int((elapsed - 2) * rate))
        end = min(audio.getnframes(), int((elapsed + 1) * rate))
        if end <= begin:
            return finish("wakeup_greeting_outside_first_wave")
        audio.setpos(begin)
        samples = array("h", audio.readframes(end - begin))
    if sys.byteorder != "little":
        samples.byteswap()
    channel = samples[3::8]
    block = rate // 100
    energy = []
    for offset in range(0, len(channel) - block + 1, block):
        values = channel[offset:offset + block]
        mean = sum(values) / block
        energy.append(math.sqrt(max(0, sum(value * value for value in values) / block - mean * mean)))
    if not energy:
        return finish("audio_window_empty")
    threshold = max(30, statistics.median(sorted(energy)[:max(1, len(energy) // 4)]) * 4)
    if max(energy) < threshold * 6:
        return finish("wakeup_greeting_signal_too_weak")
    quiet = 0
    candidates = []
    for index, value in enumerate(energy):
        if value < threshold:
            quiet += 1
            continue
        if quiet >= 15 and sum(value >= threshold for value in energy[index:index + 6]) >= 4:
            candidates.append(begin + index * block)
        quiet = 0
    if len(candidates) != 1:
        return finish("wakeup_greeting_onset_missing_or_ambiguous")
    frame = candidates[0]
    adjustment = mono - capture["start_mono_ms"] - frame * 1000 / rate
    result.update(
        status="aligned", reference_channel=3, wav_file=path.name,
        anchor_frame_index=frame, anchor_wav_seconds=frame / rate,
        anchor_mono_ms=mono, anchor_epoch_ms=epoch, record_id=record,
        source_log=str(log.relative_to(session)), source_log_line=line_number,
        adjustment_ms=round(adjustment, 3),
        aligned_start_mono_ms=round(mono - frame * 1000 / rate, 3),
        aligned_start_epoch_ms=round(epoch - frame * 1000 / rate, 3),
    )
    return finish("wakeup_greeting_onset_matched_under_pcm_proxy_assumption")


def create_output_directory(root: Path) -> Path:
    """按北京时间创建本次采集目录，重名时递增编号并保留历史结果。"""
    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    name = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    index = 1
    while True:
        output = root / (name if index == 1 else f"{name}-{index:02d}")
        try:
            output.mkdir()
        except FileExistsError:
            index += 1
            continue
        (output / "captures").mkdir()
        (output / "recordings").mkdir()
        return output


def main() -> int:
    """解析公共参数，在当前终端启动两个任务并统一等待它们退出。"""
    parser = argparse.ArgumentParser(
        description="Record audio and device logs with an approximate device start time. Ctrl+C stops both."
    )
    parser.add_argument("--serial", help="ADB device serial")
    parser.add_argument("--adb", default="adb", help="ADB executable path")
    parser.add_argument("--duration", type=float, help="Stop after this many seconds")
    parser.add_argument("--pcm-device", default="default", help="ALSA capture device")
    parser.add_argument("--sample-rate", type=int, default=16000, help="Audio sample rate")
    parser.add_argument("--channels", type=int, default=8, help="Audio channel count")
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path(__file__).resolve().parent / "sessions",
        help="Output root; each run creates a timestamp directory with captures and recordings",
    )
    args = parser.parse_args()
    if args.duration is not None and args.duration <= 0:
        parser.error("--duration must be greater than zero")

    scripts = [
        Path(__file__).resolve().with_name("record_to_pc.py"),
        Path(__file__).resolve().with_name("capture_device_logs.py"),
    ]
    for script in scripts:
        if not script.is_file():
            parser.error(f"Script not found: {script}")

    shared_args = ["--adb", args.adb]
    if args.serial:
        shared_args.extend(["--serial", args.serial])
    recording_args = ["--pcm-device", args.pcm_device, "--sample-rate", str(args.sample_rate),
                      "--channels", str(args.channels)]
    if args.duration is not None:
        recording_args.extend(["--duration", str(args.duration)])

    stop_requested = False

    def request_stop(_signum: int, _frame: object) -> None:
        """仅记录停止请求，由主循环统一通知子进程安全收尾。"""
        nonlocal stop_requested
        stop_requested = True

    previous_handler = signal.signal(signal.SIGINT, request_stop)
    processes: list[subprocess.Popen] = []
    failed = False
    output = None
    try:
        output = create_output_directory(args.output_root)
        print(f"Session output: {output}", flush=True)
        print("Starting audio recording and log capture. Press Ctrl+C to stop both.", flush=True)
        for script, output_args in (
            (scripts[1], ["--output-root", str(output / "captures")]),
            (scripts[0], [*recording_args, "--output", str(output / "recordings" / "output.wav")]),
        ):
            if stop_requested:
                break
            processes.append(
                subprocess.Popen(
                    [
                        sys.executable, "-u", str(Path(__file__).resolve()), "--worker",
                        str(script), *shared_args, *output_args,
                    ],
                    # 独立进程组便于统一发送停止信号，标准输出仍继承当前终端。
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                    start_new_session=os.name != "nt",
                )
            )
        while processes and not stop_requested:
            if any(process.poll() is not None for process in processes):
                break
            time.sleep(0.2)
    except OSError as error:
        print(f"Failed to start capture: {error}", file=sys.stderr, flush=True)
        failed = True
    finally:
        if any(process.poll() is None for process in processes):
            print("Stopping both tasks; waiting for saved files...", flush=True)
        # 先停止录音并等待其收尾，再给日志跟踪预留两个轮询周期，避免漏掉末尾节点。
        stopping_order = list(reversed(processes))
        for index, process in enumerate(stopping_order):
            if index == 1 and process.poll() is None:
                deadline = time.monotonic() + 2
                while process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.1)
            if process.poll() is None:
                try:
                    process.send_signal(
                        signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT
                    )
                except OSError:
                    # 子进程可能恰好已退出，仍在运行时保留错误供调用方判断。
                    if process.poll() is None:
                        failed = True
            process.wait()
        signal.signal(signal.SIGINT, previous_handler)

    if output is not None:
        try:
            alignment = align_recording_to_wakeup(output)
            if alignment["status"] == "aligned":
                print(f"Recording alignment: adjustment_ms={alignment['adjustment_ms']} "
                      "(approximate, wakeup greeting PCM proxy)", flush=True)
            else:
                print(f"Recording alignment skipped: {alignment['reason']}", flush=True)
        except (OSError, ValueError, KeyError, wave.Error) as error:
            print(f"Recording alignment unavailable: {error}", file=sys.stderr, flush=True)
    return 1 if failed or any(process.returncode != 0 for process in processes) else 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        run_worker()
    else:
        raise SystemExit(main())
