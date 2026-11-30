# -*- coding: utf-8 -*-
import subprocess
import re
from datetime import datetime


ADB = "adb"

PROCESS_TOP_N = 10


def adb_shell(cmd, timeout=10):
    try:
        result = subprocess.run(
            [ADB, "shell", cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout
        )
        return result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return "", "timeout"
    except FileNotFoundError:
        return "", "adb not found"


def kb_to_mb(kb):
    return kb / 1024.0


def bytes_to_mb(size):
    return size / 1024.0 / 1024.0


def parse_meminfo(text):
    meminfo = {}

    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            key = parts[0].rstrip(":")
            try:
                meminfo[key] = int(parts[1])
            except ValueError:
                pass

    return meminfo


def get_meminfo():
    out, _ = adb_shell("cat /proc/meminfo")
    return parse_meminfo(out)


def page_size_from_auxv(text):
    # 按目标设备的辅助向量读取 AT_PAGESZ，兼容 32 位和 64 位字长。
    words = [int(value) for value in text.split()]
    for width, reverse in ((1, False), (2, False), (2, True)):
        if len(words) % (width * 2):
            continue
        for index in range(0, len(words), width * 2):
            key_words = words[index:index + width]
            value_words = words[index + width:index + width * 2]
            if reverse:
                key_words = key_words[::-1]
                value_words = value_words[::-1]
            key = sum(value << (32 * part) for part, value in enumerate(key_words))
            value = sum(value << (32 * part) for part, value in enumerate(value_words))
            if key == 0:
                break
            if key == 6 and 1024 <= value <= 1024 * 1024 and value & (value - 1) == 0:
                return value
    raise ValueError("AT_PAGESZ not found")


def get_page_size():
    out, _ = adb_shell("getconf PAGESIZE 2>/dev/null || getconf PAGE_SIZE 2>/dev/null")
    if out.isdigit():
        size = int(out)
        if 1024 <= size <= 1024 * 1024 and size & (size - 1) == 0:
            return size, "getconf"

    out, _ = adb_shell("hexdump -v -e '1/4 \"%u \"' /proc/self/auxv", timeout=5)
    try:
        return page_size_from_auxv(out), "auxv"
    except ValueError:
        return None, "page size unavailable"


def parse_pagetypeinfo(text, page_size):
    # 表内数值是各阶空闲块数，必须乘以 2**order，不能直接当作页数相加。
    orders = None
    pages_per_block = None
    block_types = None
    categories = {}
    free_zones = {}
    pageblock_zones = {}
    for line in text.splitlines():
        if line.startswith("Page block order:"):
            pages_per_block = None
            block_types = None
            continue
        if line.startswith("Pages per block:"):
            value = line.split(":", 1)[1].strip()
            pages_per_block = int(value) if value.isdigit() and int(value) > 0 else None
            continue
        if "Free pages count per migrate type at order" in line:
            orders = [int(value) for value in re.findall(r"\d+", line.split("order", 1)[1])]
            block_types = None
            continue
        if line.strip().startswith("Number of blocks type"):
            block_types = line.split("Number of blocks type", 1)[1].split()
            continue
        if line.strip().startswith("Number of "):
            block_types = None
            continue
        match = re.match(r"\s*Node\s+(\d+),\s+zone\s+(\S+),\s+type\s+(\S+)\s+(.+)", line)
        if match is not None and orders is not None:
            counts = [int(value) for value in match.group(4).split()]
            if len(counts) != len(orders):
                raise ValueError("unexpected free-list column count")
            category = categories.setdefault(match.group(3), {"pages": 0, "blocks": 0, "largest": 0})
            category["pages"] += sum(count * (1 << order) for order, count in zip(orders, counts))
            category["blocks"] += sum(counts)
            category["largest"] = max(
                category["largest"],
                max((page_size * (1 << order) for order, count in zip(orders, counts) if count), default=0),
            )
            free_zones.setdefault(match.group(3), set()).add((int(match.group(1)), match.group(2)))
            continue
        match = re.match(r"\s*Node\s+(\d+),\s+zone\s+(\S+)\s+(.+)", line)
        if match is not None and block_types and pages_per_block is not None:
            values = match.group(3).split()
            if len(values) != len(block_types) or not all(value.isdigit() for value in values):
                continue
            # 页块数量与上面的各阶空闲块数量不同，用于估算当前分组的名义容量。
            pageblock_zones[(int(match.group(1)), match.group(2))] = {
                name: (int(value), int(value) * pages_per_block)
                for name, value in zip(block_types, values)
            }
    if not categories:
        raise ValueError("free-list rows not available")
    for name, category in categories.items():
        category["pageblocks"] = None
        category["total_pages"] = None
        # 每个参与汇总的 zone 都必须提供该类型的总量，避免部分数据被误当成完整总量。
        if all(name in pageblock_zones.get(zone, {}) for zone in free_zones[name]):
            category["pageblocks"] = sum(pageblock_zones[zone][name][0] for zone in free_zones[name])
            category["total_pages"] = sum(pageblock_zones[zone][name][1] for zone in free_zones[name])
    return categories


def get_page_free_info():
    out, err = adb_shell("cat /proc/pagetypeinfo")
    if not out:
        return {"ok": False, "error": err or "pagetypeinfo unavailable"}
    page_size, source = get_page_size()
    if page_size is None:
        return {"ok": False, "error": source}
    try:
        categories = parse_pagetypeinfo(out, page_size)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    return {"ok": True, "page_size": page_size, "source": source, "categories": categories}


def get_process_list():
    # 一个 awk 进程读取全部状态，避免逐进程反复启动 grep、awk 导致超时。
    cmd = r'''
for status in /proc/[0-9]*/status; do
    printf '%s\n' "$status"
done | awk '
{
    path = $0
    split(path, parts, "/")
    pid = parts[3]
    name = ""
    rss = -1
    vmsize = vmdata = threads = 0
    while ((getline line < path) > 0) {
        split(line, fields, /[ \t]+/)
        if (fields[1] == "Name:") { sub(/^Name:[ \t]*/, "", line); name = line }
        if (fields[1] == "VmRSS:") rss = fields[2]
        if (fields[1] == "VmSize:") vmsize = fields[2]
        if (fields[1] == "VmData:") vmdata = fields[2]
        if (fields[1] == "Threads:") threads = fields[2]
    }
    close(path)
    if (rss < 0) next
    command_path = "/proc/" pid "/cmdline"
    command = ""
    getline command < command_path
    close(command_path)
    if (command == "") command = name
    printf "%d|%d|%d|%d|%s|%s|%s\n", rss, vmsize, vmdata, threads, pid, name, command
}'
'''
    out, err = adb_shell(cmd, timeout=20)

    processes = []

    for line in out.splitlines():
        parts = line.split("|", 6)
        if len(parts) != 7:
            continue

        rss, vmsize, vmdata, threads, pid, name, cmdline = parts
        # 在主机端处理 NUL，避免 BusyBox awk 将 NUL 正则当作空表达式。
        cmdline = cmdline.replace("\x00", " ").strip()

        try:
            processes.append({
                "rss": int(rss),
                "vmsize": int(vmsize),
                "vmdata": int(vmdata),
                "threads": int(threads),
                "pid": pid,
                "name": name,
                "cmdline": cmdline,
            })
        except ValueError:
            pass

    if not processes:
        raise RuntimeError(err or "process snapshot unavailable")
    processes.sort(key=lambda x: x["rss"], reverse=True)
    return processes


def get_dma_buf_info():
    out, _ = adb_shell("cat /sys/kernel/debug/dma_buf/bufinfo 2>/dev/null", timeout=10)

    info = {
        "ok": False,
        "objects": 0,
        "total_size": 0,
        "ion_size": 0,
        "ve_size": 0,
        "disp_size": 0,
        "unattached_size": 0,
    }

    if not out:
        return info

    info["ok"] = True

    current_size = None
    current_exp = ""
    attached_devices = []
    in_attached = False

    def flush():
        nonlocal current_size, current_exp, attached_devices

        if current_size is None:
            return

        info["objects"] += 1
        info["total_size"] += current_size

        if current_exp == "ion_dma_buf":
            info["ion_size"] += current_size

        if not attached_devices:
            info["unattached_size"] += current_size

        for dev in attached_devices:
            dev_l = dev.lower()

            if "1c0e000" in dev_l or "ve" in dev_l:
                info["ve_size"] += current_size

            if "5000000" in dev_l or "disp" in dev_l:
                info["disp_size"] += current_size

    for line in out.splitlines():
        s = line.strip()
        if not s:
            continue

        if s.startswith("Attached Devices"):
            in_attached = True
            continue

        if s.startswith("Total "):
            in_attached = False
            continue

        parts = s.split()

        # dma-buf 对象行依次包含 size、flags、mode、count、exp_name、ino。
        if len(parts) >= 6:
            try:
                size = int(parts[0])
                exp = parts[4]

                flush()

                current_size = size
                current_exp = exp
                attached_devices = []
                in_attached = False
                continue
            except Exception:
                pass

        if in_attached and current_size is not None:
            attached_devices.append(s)

    flush()

    return info


def check_adb():
    out, err = adb_shell("echo ok", timeout=5)
    if "ok" not in out:
        print("adb 连接异常，请先确认：adb devices / adb shell")
        if err:
            print(err)
        return False
    return True


def print_system(mem, total_rss):
    print("========== System ==========")
    print(
        "MemTotal={:.2f}MB  Free={:.2f}MB  Available={:.2f}MB  Cached={:.2f}MB".format(
            kb_to_mb(mem.get("MemTotal", 0)),
            kb_to_mb(mem.get("MemFree", 0)),
            kb_to_mb(mem.get("MemAvailable", 0)),
            kb_to_mb(mem.get("Cached", 0)),
        )
    )

    print(
        "Slab={:.2f}MB  SUnreclaim={:.2f}MB  Anon={:.2f}MB  Mapped={:.2f}MB".format(
            kb_to_mb(mem.get("Slab", 0)),
            kb_to_mb(mem.get("SUnreclaim", 0)),
            kb_to_mb(mem.get("AnonPages", 0)),
            kb_to_mb(mem.get("Mapped", 0)),
        )
    )

    print(
        "CmaTotal={:.2f}MB  CmaFree={:.2f}MB  ProcessRSS={}".format(
            kb_to_mb(mem.get("CmaTotal", 0)),
            kb_to_mb(mem.get("CmaFree", 0)),
            "{:.2f}MB".format(kb_to_mb(total_rss)) if total_rss is not None else "N/A",
        )
    )
    print()


def print_page_free(info):
    print("========== Pages by Migration Type (Pageblock Estimates) ==========")
    if not info["ok"]:
        print("[WARN] Free-list snapshot unavailable: {}".format(info["error"]))
        print()
        return

    print("Page size: {} KiB ({})".format(info["page_size"] // 1024, info["source"]))
    row_format = "{:<14} {:>10} {:>15} {:>10} {:>12} {:>12} {:>12}"
    header = row_format.format(
        "TYPE", "TOTAL_MiB", "NONFREE_EST_MiB", "FREE_MiB", "FREE_PAGES", "FREE_BLOCKS", "LARGEST_KiB"
    )
    print(header)
    print("-" * len(header))
    categories = info["categories"]
    names = ["Unmovable", "Movable", "Reclaimable", "CMA", "HighAtomic"]
    names += sorted(name for name in categories if name not in names)
    for name in names:
        category = categories.get(name)
        if category is None:
            print(row_format.format(name, "N/A", "N/A", "N/A", "N/A", "N/A", "N/A"))
            continue
        total_pages = category.get("total_pages")
        # 总量和空闲量采样可能不同步，出现反向差额时不输出负占用或伪造为零。
        nonfree_pages = total_pages - category["pages"] if total_pages is not None else None
        print(row_format.format(
            name,
            "{:.2f}".format(bytes_to_mb(total_pages * info["page_size"])) if total_pages is not None else "N/A",
            "{:.2f}".format(bytes_to_mb(nonfree_pages * info["page_size"]))
            if nonfree_pages is not None and nonfree_pages >= 0 else "N/A",
            "{:.2f}".format(bytes_to_mb(category["pages"] * info["page_size"])),
            category["pages"], category["blocks"], "{:.0f}".format(category["largest"] / 1024.0),
        ))

    if all(category.get("total_pages") is not None for category in categories.values()):
        print("Pageblock nominal total (all types): {:.2f} MiB".format(
            bytes_to_mb(sum(category["total_pages"] for category in categories.values()) * info["page_size"])
        ))
    else:
        print("[INFO] Incomplete pageblock totals; affected totals and estimates are N/A.")
    if any(category.get("total_pages") is not None and category["total_pages"] < category["pages"]
           for category in categories.values()):
        print("[INFO] Free pages exceed nominal capacity in some rows; affected estimates are N/A.")
    if all(name in categories for name in ("Unmovable", "Movable", "Reclaimable")):
        ordinary_pages = sum(categories[name]["pages"] for name in ("Unmovable", "Movable", "Reclaimable"))
        print("Ordinary free-list total (U+M+R): {:.2f} MiB".format(bytes_to_mb(ordinary_pages * info["page_size"])))
    print("Summed across nodes/zones; free buddy lists exclude per-CPU cached pages.")
    print("TOTAL_MiB = pageblock count * pages per block * page size; nominal capacity may include reserved pages.")
    print("NONFREE_EST_MiB = TOTAL_MiB - FREE_MiB; includes reserved and per-CPU free pages, not exact allocation usage.")
    print("Pageblock groups can contain allocations of other types; totals are not directly comparable to MemTotal.")
    print("Migration types are not fixed-size RAM partitions or allocation guarantees.")
    print("CMA is already included in MemFree; MemAvailable also estimates reclaimable memory.")
    print("Largest block is an observed free block, not a guaranteed contiguous allocation.")
    print()


def print_process_top(processes):
    print("========== Process Top {} RSS ==========".format(PROCESS_TOP_N))
    if processes is None:
        print("Process snapshot unavailable")
        print()
        return
    print("{:<6} {:>8} {:>8} {:>8} {:>5} {:<18} {}".format(
        "PID", "RSS_MB", "VSZ_MB", "DATA_MB", "THR", "NAME", "CMD"
    ))
    print("-" * 90)

    for p in processes[:PROCESS_TOP_N]:
        print("{:<6} {:>8.2f} {:>8.2f} {:>8.2f} {:>5} {:<18} {}".format(
            p["pid"],
            kb_to_mb(p["rss"]),
            kb_to_mb(p["vmsize"]),
            kb_to_mb(p["vmdata"]),
            p["threads"],
            p["name"][:18],
            p["cmdline"][:45]
        ))

    print()


def print_dma_buf(dma):
    print("========== dma_buf ==========")

    if not dma["ok"]:
        print("dma_buf not available")
        print()
        return

    print(
        "objects={}  total={:.2f}MB  ion={:.2f}MB  VE={:.2f}MB  DISP={:.2f}MB  unattached={:.2f}MB".format(
            dma["objects"],
            bytes_to_mb(dma["total_size"]),
            bytes_to_mb(dma["ion_size"]),
            bytes_to_mb(dma["ve_size"]),
            bytes_to_mb(dma["disp_size"]),
            bytes_to_mb(dma["unattached_size"]),
        )
    )
    print()


def print_diagnose(mem, total_rss, dma):
    print("========== Diagnose ==========")

    mem_avail = mem.get("MemAvailable", 0)
    cma_total = mem.get("CmaTotal", 0)
    cma_free = mem.get("CmaFree", 0)
    sunreclaim = mem.get("SUnreclaim", 0)

    has_warn = False

    if mem_avail < 20 * 1024:
        print("[WARN] MemAvailable < 20MB，可用内存偏低")
        has_warn = True

    if cma_total > 0 and cma_free == 0:
        print("[INFO] CmaFree = 0; movable pages may borrow CMA. Check actual DMA allocation failures.")
        has_warn = True

    if sunreclaim > 12 * 1024:
        print("[WARN] SUnreclaim 偏高，内核不可回收内存需要关注")
        has_warn = True

    if total_rss is not None and total_rss < 60 * 1024 and mem_avail < 25 * 1024:
        print("[INFO] 进程 RSS 不高但可用内存低，优先怀疑内核/驱动/ION/CMA/dma_buf/显示/视频 buffer")
        has_warn = True

    if dma["ok"] and dma["total_size"] > 8 * 1024 * 1024:
        print("[INFO] dma_buf > 8MB，重点观察播放/停止后是否持续增长或不释放")
        has_warn = True

    if not has_warn:
        print("当前没有明显异常")

    print()


def main():
    if not check_adb():
        return

    # 记录采样开始时间，避免把较慢的进程读取结束时间误作内存快照时间。
    captured_at = datetime.now()
    mem = get_meminfo()
    page_free = get_page_free_info()
    process_error = None
    try:
        processes = get_process_list()
    except RuntimeError as error:
        processes = None
        process_error = str(error)
    dma = get_dma_buf_info()

    total_rss = sum(p["rss"] for p in processes) if processes is not None else None

    print("========== ADB MEM CHECK ==========")
    print("Time: {} (snapshot started)".format(captured_at.strftime("%Y-%m-%d %H:%M:%S")))
    print()

    print_system(mem, total_rss)
    print_page_free(page_free)
    if process_error:
        print("[WARN] Process snapshot failed: {}".format(process_error))
    print_process_top(processes)
    print_dma_buf(dma)
    print_diagnose(mem, total_rss, dma)


if __name__ == "__main__":
    main()
