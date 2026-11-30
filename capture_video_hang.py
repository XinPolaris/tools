"""Capture device hang diagnostics and save raw output directly to the PC."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time


def beijing_now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="milliseconds")


def format_duration(seconds):
    seconds = max(0, int(seconds))
    return "{:02d}:{:02d}:{:02d}".format(seconds // 3600, seconds // 60 % 60, seconds % 60)


def format_size(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return "{:.1f}{}".format(size, unit)
        size /= 1024


def clock_command():
    return """
printf 'DEVICE_TIME '; date '+%Y-%m-%d %H:%M:%S %z'
printf 'UPTIME '; cat /proc/uptime
printf 'BOOT_ID '; cat /proc/sys/kernel/random/boot_id 2>&1
"""


def health_command():
    return clock_command() + """
printf '\nMEMINFO\n'; cat /proc/meminfo
printf '\nVMSTAT\n'; cat /proc/vmstat
printf '\nBUDDYINFO\n'; cat /proc/buddyinfo
printf '\nCPU_STAT\n'; cat /proc/stat
printf '\nSWAPS\n'; cat /proc/swaps
for task_node in /sys/block/zram*/disksize /sys/block/zram*/mm_stat /sys/block/zram*/io_stat; do
    if [ -r "$task_node" ]; then printf '\nNODE %s\n' "$task_node"; cat "$task_node" 2>&1; fi
done
for task_node in /sys/class/watchdog/watchdog0/identity /sys/class/watchdog/watchdog0/timeout /sys/class/watchdog/watchdog0/timeleft /sys/class/watchdog/watchdog0/bootstatus /sys/class/watchdog/watchdog0/state /sys/class/watchdog/watchdog0/nowayout; do
    if [ -r "$task_node" ]; then printf '\nNODE %s\n' "$task_node"; cat "$task_node" 2>&1; fi
done
task_pids="$(pidof FIKS_OS_LINUX fiks_os_linux 2>/dev/null)"
printf '\nFIKS_PIDS %s\n' "$task_pids"
for task_pid in $task_pids; do
    printf '\nPROCESS %s\n' "$task_pid"
    cat /proc/$task_pid/status /proc/$task_pid/stat 2>&1
done
"""


def threads_command(full=False):
    # Read thread nodes with shell builtins and capture the UI thread first.
    command = clock_command() + """
task_read_thread() {
    printf '\nTHREAD %s\n' "${task_thread##*/}"
    for task_field in comm stat wchan syscall""" + (" stack" if full else "") + """; do
        printf 'FIELD %s\n' "$task_field"
        if [ -r "$task_thread/$task_field" ]; then
            while IFS= read -r task_line || [ -n "$task_line" ]; do
                printf '%s\n' "$task_line"
            done < "$task_thread/$task_field" 2>&1
        else
            cat "$task_thread/$task_field" 2>&1
        fi
        printf '\n'
    done
}
task_pids="$(pidof FIKS_OS_LINUX fiks_os_linux 2>/dev/null)"
printf '\nFIKS_PIDS %s\n' "$task_pids"
for task_pid in $task_pids; do
    printf '\nPROCESS %s\n' "$task_pid"
    task_main="/proc/$task_pid/task/$task_pid"
    if [ -d "$task_main" ]; then
        task_thread="$task_main"
        task_read_thread
    fi
    for task_thread in /proc/$task_pid/task/*; do
        [ -d "$task_thread" ] || continue
        [ "$task_thread" = "$task_main" ] && continue
        task_read_thread
    done
"""
    if full:
        command += """
    printf '\nMAPS %s\n' "$task_pid"; cat /proc/$task_pid/maps 2>&1
    printf '\nOUTPUT_FDS %s\n' "$task_pid"
    for task_fd in 1 2; do printf 'FD %s\n' "$task_fd"; readlink /proc/$task_pid/fd/$task_fd 2>&1; done
"""
    return command + "done\n"


def repeat_command(command, interval):
    return "while :; do\n" + command + "\nsleep " + str(interval) + "\ndone\n"


def adb_prefix(path):
    # Allow a Python ADB substitute for tests without a real device.
    if Path(path).is_file():
        path = str(Path(path).resolve())
    return [sys.executable, path] if Path(path).suffix.lower() == ".py" else [path]


def select_device(devices, requested):
    # Keep the selected serial across reconnects to avoid mixing device logs.
    ready = []
    for line in devices.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "device" and fields[0] not in ready:
            ready.append(fields[0])
    if requested:
        if requested not in ready:
            raise ValueError("Target is not connected or authorized: " + requested)
        return requested, "explicit"
    if not ready:
        raise ValueError("No authorized device is connected. Connect a device and check adb devices -l.")
    if len(ready) == 1:
        return ready[0], "automatic"
    print("Connected devices:", flush=True)
    for index, serial in enumerate(ready, 1):
        print(str(index) + ". " + serial, flush=True)
    if not sys.stdin.isatty():
        raise ValueError("Multiple devices are connected. Use --serial SERIAL to select one.")
    while True:
        try:
            choice = input("Select device number (1-" + str(len(ready)) + "): ").strip()
        except EOFError:
            raise ValueError("No device was selected. Use --serial SERIAL to select one.") from None
        if choice in ready:
            return choice, "interactive"
        if choice.isascii() and choice.isdecimal() and 1 <= int(choice) <= len(ready):
            return ready[int(choice) - 1], "interactive"
        print("Invalid selection. Enter a listed number or serial.", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Read-only video hang capture; press Enter when the picture freezes.")
    parser.add_argument("--serial", help="Select a device; auto-select when exactly one is connected.")
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--no-pull", action="store_true", help="Skip original log copies when stopping.")
    parser.add_argument("--pull-timeout", type=int, default=120, help="Maximum seconds per original log directory (default: 120).")
    args = parser.parse_args()
    if args.pull_timeout < 1:
        parser.error("--pull-timeout must be positive")
    adb = adb_prefix(args.adb)
    hidden = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    try:
        connected = subprocess.run(adb + ["devices", "-l"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   timeout=10, **hidden)
    except (OSError, subprocess.TimeoutExpired) as error:
        print("[ERROR] Unable to list ADB devices: " + str(error), flush=True)
        return 2
    devices = connected.stdout.decode("utf-8", errors="replace")
    if connected.returncode:
        print("ADB device listing failed.")
        print(connected.stderr.decode("utf-8", errors="replace"))
        return 2
    try:
        args.serial, selection_mode = select_device(devices, args.serial)
    except ValueError as error:
        print(str(error))
        print(devices)
        return 2
    except KeyboardInterrupt:
        print("Device selection canceled.")
        return 130
    print("Selected device: " + args.serial, flush=True)

    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    output = args.output or Path(__file__).resolve().parent / ("capture_" + re.sub(r"[^A-Za-z0-9_.-]", "_", args.serial) + "_" + stamp)
    # Never reuse an existing output directory or overwrite previous evidence.
    output.mkdir(parents=True, exist_ok=False)
    stopping = threading.Event()
    frozen = threading.Event()
    event_lock = threading.Lock()
    processes_lock = threading.Lock()
    processes = []
    status_lock = threading.Lock()
    console_lock = threading.Lock()
    channel_status = {}
    freeze_count = 0
    started = time.monotonic()

    def say(message):
        with console_lock:
            print(message, flush=True)

    def record(kind, **fields):
        item = {"host_beijing": beijing_now(), "host_elapsed_seconds": round(time.monotonic() - started, 3),
                "kind": kind, **fields}
        with event_lock, (output / "collector.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")

    def run_once(name, remote, timeout=8):
        tick = datetime.now(timezone(timedelta(hours=8))).strftime("%H%M%S-%f")
        path = output / (name + "_" + tick + ".log")
        command = adb + ["-s", args.serial, "shell", remote]
        record("snapshot_begin", name=name, file=path.name)
        say("[SNAPSHOT] " + name + " started")
        with path.open("wb") as stdout, path.with_suffix(".stderr.log").open("wb") as stderr:
            try:
                result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, timeout=timeout, **hidden)
                record("snapshot_end", name=name, exit_code=result.returncode)
                say("[SNAPSHOT] {}: {} ({})".format(name, "OK" if result.returncode == 0 else "FAILED", format_size(path.stat().st_size)))
            except subprocess.TimeoutExpired:
                record("snapshot_timeout", name=name, timeout_seconds=timeout)
                say("[SNAPSHOT] " + name + ": TIMEOUT; partial output retained")

    channels = {
        "fiks": "tail -n 300 -F /tmp/cache/fiks/log.txt",
        "system": repeat_command(health_command(), 2),
        "threads": repeat_command(threads_command(), 5),
        "kernel": repeat_command(clock_command() + "printf '\nDMESG_SNAPSHOT\n'; dmesg 2>&1 | tail -n 160\n", 2),
    }
    metadata = {"serial": args.serial, "selection_mode": selection_mode, "started_beijing": beijing_now(), "duration_seconds": None,
                "channels": channels, "sampling": {"system_seconds": 2, "threads_seconds": 5, "kernel_seconds": 2},
                "progress_seconds": 5, "pull_timeout_seconds": args.pull_timeout,
                "policy": "Read-only device commands; each reconnect has separate raw files; kernel snapshots overlap; stderr is retained.",
                "limitations": "Kernel wait stacks are not C++ user stacks; playback position and frame rate require firmware instrumentation; watchdog sysfs may be unavailable."}
    (output / "capture.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "adb_devices.txt").write_bytes(connected.stdout + connected.stderr)
    channel_status.update({name: {"path": None, "attempt": 0, "closed_bytes": 0, "state": "starting"} for name in channels})

    def progress():
        previous = {}
        while not stopping.is_set():
            try:
                # Query the host ADB transport without adding device shell commands.
                transport = subprocess.run(adb + ["-s", args.serial, "get-state"], stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=2, **hidden)
                connected_now = transport.returncode == 0 and transport.stdout.strip() == b"device"
                connection = "connected" if connected_now else "disconnected; reconnecting"
            except (OSError, subprocess.TimeoutExpired):
                connection = "query timed out/unavailable"
            with status_lock:
                states = {name: dict(state) for name, state in channel_status.items()}
            parts = []
            for name, state in states.items():
                try:
                    current_size = state["path"].stat().st_size if state["path"] else 0
                except OSError:
                    current_size = 0
                total = state["closed_bytes"] + current_size
                previous_total, last_growth = previous.get(name, (0, started))
                if total > previous_total:
                    last_growth = time.monotonic()
                previous[name] = (total, last_growth)
                activity = "writing" if total > previous_total else "quiet {}s".format(int(time.monotonic() - last_growth))
                if state["state"] != "running":
                    activity = state["state"]
                parts.append("{}={} {} #{}".format(name, format_size(total), activity, state["attempt"]))
            say("[STATUS] {} | ADB {} | marks={} | {}".format(
                format_duration(time.monotonic() - started), connection, freeze_count, " | ".join(parts)))
            if stopping.wait(5):
                break

    def follow(name, remote):
        attempt = 0
        while not stopping.is_set():
            attempt += 1
            path = output / (name + "_attempt" + str(attempt).zfill(3) + "_" + stamp + ".log")
            record("stream_begin", channel=name, attempt=attempt, file=path.name)
            with status_lock:
                channel_status[name].update(path=path, attempt=attempt, state="connecting")
            with path.open("wb") as stdout, path.with_suffix(".stderr.log").open("wb") as stderr:
                try:
                    process = subprocess.Popen(adb + ["-s", args.serial, "shell", remote], stdin=subprocess.DEVNULL, stdout=stdout,
                                               stderr=stderr, **hidden)
                except OSError as error:
                    stderr.write(str(error).encode("utf-8", errors="replace"))
                    record("stream_start_failed", channel=name, attempt=attempt, error=str(error))
                    with status_lock:
                        channel_status[name].update(state="start failed; retrying")
                    say("[WARN] {} could not start: {}".format(name, error))
                    stopping.wait(2)
                    continue
                with status_lock:
                    channel_status[name].update(state="running")
                with processes_lock:
                    processes.append(process)
                while process.poll() is None and not stopping.wait(0.2):
                    pass
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                with processes_lock:
                    processes.remove(process)
                record("stream_end", channel=name, attempt=attempt, exit_code=process.returncode,
                       collector_stopping=stopping.is_set())
            with status_lock:
                channel_status[name]["closed_bytes"] += path.stat().st_size
                channel_status[name].update(path=None, state="stopped" if stopping.is_set() else "reconnecting")
            if not stopping.is_set():
                try:
                    detail = path.with_suffix(".stderr.log").read_bytes()[-240:].decode("utf-8", errors="replace").strip()
                except OSError:
                    detail = ""
                say("[WARN] {} stream ended (exit {}). Retrying. {}".format(name, process.returncode, " ".join(detail.splitlines())))
            stopping.wait(2)

    def input_marks():
        while not stopping.is_set():
            line = sys.stdin.readline()
            if not line:
                return
            if line.strip().lower() == "q":
                record("stop_requested", input="q")
                stopping.set()
                return
            frozen.set()

    def snapshots():
        nonlocal freeze_count
        while not stopping.is_set():
            if not frozen.wait(0.2):
                continue
            frozen.clear()
            freeze_count += 1
            record("freeze_mark")
            say("[FREEZE] Mark #{} saved. Capturing 3 thread snapshots.".format(freeze_count))
            for index in range(3):
                if stopping.is_set():
                    break
                run_once("freeze_threads_" + str(index + 1), threads_command(full=True), timeout=5)
                stopping.wait(1)

    workers = [threading.Thread(target=follow, args=item, daemon=True) for item in channels.items()]
    workers.append(threading.Thread(target=snapshots, daemon=True))
    workers.append(threading.Thread(target=progress, daemon=True))
    say("Saving to: " + str(output))
    say("Capture mode: continuous (manual stop only).")
    say("Press Enter when frozen. Enter q to stop and copy original logs; Ctrl+C also stops capture.")
    say("Status refreshes every 5s. 'quiet' means no new bytes; it does not prove a hang.")
    for worker in workers:
        worker.start()
    if sys.stdin.isatty():
        threading.Thread(target=input_marks, daemon=True).start()
    record("capture_begin")
    try:
        # Record the device clock, process maps and output descriptors for analysis.
        run_once("initial", health_command() + threads_command(full=True) + "\nprintf '\nPS\n'; ps\n", timeout=8)
        while not stopping.wait(0.5):
            pass
    except KeyboardInterrupt:
        record("stop_requested")
    finally:
        stopping.set()
        say("[STOP] Finishing capture. Existing log files are already saved.")
        with processes_lock:
            for process in list(processes):
                if process.poll() is None:
                    process.terminate()
        for worker in workers:
            worker.join(timeout=6)
        pull_results = []
        if not args.no_pull:
            say("[PULL] Copying 4 original log directories. Please wait; Ctrl+C cancels remaining copies.")
            # Copy existing logs and retain genuine failures when the device is unavailable.
            for index, (name, remote) in enumerate([("cache_fiks", "/tmp/cache/fiks"), ("rotated_fiks", "/mnt/UDISK/log/app/fiks"),
                                                   ("crash", "/mnt/UDISK/log/crash"), ("hal", "/mnt/UDISK/hallog")], 1):
                destination = output / ("original_" + name + "_" + stamp)
                # Use an ASCII relative destination for older Windows ADB clients.
                command = adb + ["-s", args.serial, "pull", remote, destination.name]
                pull_started = time.monotonic()
                pull_process = None
                say("[PULL {}/4] {} -> {}".format(index, remote, destination.name))
                try:
                    # Save raw ADB output and show copied file counts and bytes without estimating a percentage.
                    with (output / ("pull_" + name + ".log")).open("wb") as pull_log:
                        pull_process = subprocess.Popen(command, cwd=output, stdin=subprocess.DEVNULL, stdout=pull_log, stderr=subprocess.STDOUT, **hidden)
                        while True:
                            try:
                                exit_code = pull_process.wait(timeout=1)
                                break
                            except subprocess.TimeoutExpired:
                                elapsed = time.monotonic() - pull_started
                                if elapsed >= args.pull_timeout:
                                    raise subprocess.TimeoutExpired(command, args.pull_timeout)
                                sizes = []
                                for copied in destination.rglob("*"):
                                    try:
                                        if copied.is_file():
                                            sizes.append(copied.stat().st_size)
                                    except OSError:
                                        pass
                                say("[PULL {}/4] {}: {} files, {}, elapsed {} (limit {}s)".format(
                                    index, name, len(sizes), format_size(sum(sizes)), format_duration(elapsed), args.pull_timeout))
                    record("pull_end", source=remote, destination=destination.name, exit_code=exit_code)
                    pull_results.append(exit_code == 0)
                    say("[PULL {}/4] {}: {}".format(index, name, "OK" if exit_code == 0 else "FAILED; see pull_" + name + ".log"))
                except subprocess.TimeoutExpired:
                    record("pull_timeout", source=remote)
                    pull_results.append(False)
                    say("[PULL {}/4] {}: TIMEOUT; partial files retained".format(index, name))
                except OSError as error:
                    record("pull_failed", source=remote, error=str(error))
                    pull_results.append(False)
                    say("[PULL {}/4] {}: FAILED: {}".format(index, name, error))
                except KeyboardInterrupt:
                    record("pull_canceled")
                    say("[PULL] Canceled. Existing files retained; original log copies are incomplete.")
                    break
                finally:
                    if pull_process is not None and pull_process.poll() is None:
                        pull_process.kill()
                        pull_process.wait()
            say("[PULL SUMMARY] {}/4 original directories copied successfully.".format(sum(pull_results)))
        else:
            say("[PULL] Skipped (--no-pull).")
        record("capture_end")
    say("Capture saved: " + str(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
