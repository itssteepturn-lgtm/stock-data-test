#!/usr/bin/env python3
"""
研究数据 v4：从 baostock 能拿到的最早日线（1990-12-19 / 各股上市日）抓到本次冻结的截止日。

算法沿用 fetch-research.py v3，不改 ChipModel / chip_series / adjusted_avg：
  前复权 OHLC（adjustflag=2）+ 成交量/成交额/换手率；另抓不复权收盘，
  用 v3 的 5 日中位数复权因子把均价换到前复权口径，再算 cost/zq/hlb。

和 v3 的差别只在窗口、存放位置和分片：
  - 输出 data/research-v4/，不改 data/research/（v3）。
  - 每只股票只存自己有K线的那段日历（上市前不占位），避免长日历把未压缩体积撑过 20MB。
  - 分片在写入前同时检查 gzip 与解压后字节，任一超过 --max-mb（默认 19，硬顶 20）就先落盘再开新片。
  - 每成功一片就写 meta.json / manifest.json；工作流里每片发布一次 gh-pages，下次运行按已有分片续抓。
  - 截止日期在第一次成功运行时冻结，续跑不改窗口，避免前复权基准漂移。

文件格式（gzip 解开后可有多个块首尾相接）：
  b'RSH4' + u32 头长度 + u32 数据长度 + 头(JSON) + 数据
  头：fmt=4, codes, names, dates（全市场交易日历）, series, scales, spans
  spans[i] = [i0, i1]，该股数值对应 dates[i0..i1]（含两端）。上市前、退市后不存。
  数据：按 series 顺序，再按股票顺序，每段一个与 v3 相同的 varint 差分序列。
  0=无数据，否则 zigzag(与上一个有效值的差)+1。
"""
import argparse
import datetime
import gzip
import hashlib
import json
import os
import pathlib
import struct
import subprocess
import sys
import threading
import time
import numpy as np
from concurrent.futures import TimeoutError as FutureTimeoutError

HERE = pathlib.Path(__file__).resolve().parent
import importlib.util
_spec = importlib.util.spec_from_file_location("fr", HERE / "fetch-research.py")
fr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fr)

fd = fr.fd
OUT_DIR = pathlib.Path("data/research-v4")
SERIES = list(fr.SERIES)
SCALES = dict(fr.SCALES)
FMT = 4
STOCK_PREFIXES = fr.STOCK_PREFIXES
START_DATE = "1990-12-19"
HARD_MAX_BYTES = 20 * 1024 * 1024


def log(*a):
    print(*a, flush=True)


def write_bytes(path, data):
    fr.write_bytes(path, data)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def encode_block(codes, names, cal, spans, cols_by_code):
    payload = bytearray()
    for k in SERIES:
        for code in codes:
            fr.enc_row(cols_by_code[code][k], payload)
    header = json.dumps({
        "fmt": FMT,
        "codes": codes,
        "names": {c: names.get(c, "") for c in codes},
        "dates": cal,
        "series": SERIES,
        "scales": SCALES,
        "spans": spans,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return b"RSH4" + struct.pack("<II", len(header), len(payload)) + header + bytes(payload)


def parse_blocks(gz_path):
    blob = gzip.open(gz_path, "rb").read()
    p, blocks = 0, []
    while p < len(blob):
        if blob[p:p + 4] != b"RSH4":
            raise ValueError("bad magic")
        hl, pl = struct.unpack("<II", blob[p + 4:p + 12])
        header = json.loads(blob[p + 12:p + 12 + hl])
        blocks.append(header)
        p += 12 + hl + pl
    if p != len(blob):
        raise ValueError("truncated block")
    return blocks, len(blob)


def get_listed_a_codes():
    """上市 A 股，含当日停牌。query_all_stock 的 status=1 会漏掉停牌股。"""
    def f():
        rs = fd.bs.query_stock_basic()
        if rs.error_code != "0":
            raise RuntimeError(rs.error_msg or rs.error_code)
        out = []
        while rs.next():
            if rs.error_code != "0":
                raise RuntimeError(rs.error_msg or "stock basic stream error")
            r = rs.get_row_data()
            if len(r) < 6 or r[4] != "1" or r[5] != "1":
                continue
            code = r[0].split(".")[-1]
            if len(code) == 6 and code.isdigit() and code.startswith(STOCK_PREFIXES):
                out.append(code)
                if r[1]:
                    fd.CODE_NAMES[code] = r[1]
        if rs.error_code != "0":
            raise RuntimeError(rs.error_msg or "stock basic stream error")
        return out
    for _ in range(3):
        try:
            codes = sorted(set(fd.call_with_timeout(f, 180)))
            if len(codes) >= 3000:
                return codes
            log(f"listed codes short n={len(codes)}")
        except Exception as e:
            log(f"stock basic err {e}")
        time.sleep(3)
        fr.robust_relogin()
    return []


def fetch_calendar(start, end, timeout=60):
    def f():
        rs = fd.bs.query_history_k_data_plus(
            "sh.000001", "date,close",
            start_date=start, end_date=end, frequency="d", adjustflag="3")
        if rs.error_code != "0":
            raise RuntimeError(rs.error_msg or rs.error_code)
        out = []
        while rs.next():
            if rs.error_code != "0":
                raise RuntimeError(rs.error_msg or "calendar stream error")
            out.append(rs.get_row_data()[0])
        if rs.error_code != "0":
            raise RuntimeError(rs.error_msg or "calendar stream error")
        return out
    for _ in range(3):
        try:
            d = sorted(set(fd.call_with_timeout(f, timeout)))
            if len(d) >= 1000 and d[0] <= start and d[-1] == end:
                return d
            if len(d) >= 1000 and d[-1] == end:
                return d
            log(f"calendar short n={len(d)} first={d[0] if d else None} last={d[-1] if d else None}")
        except Exception as e:
            log(f"calendar err {e}")
        time.sleep(3)
        fr.robust_relogin()
    return []


def fetch_bars_range(code, start, end):
    rs = fd.bs.query_history_k_data_plus(
        fd.bs_code(code), "date,open,high,low,close,volume,amount,turn",
        start_date=start, end_date=end, frequency="d", adjustflag="2")
    if rs.error_code != "0":
        return [], False
    bars = []
    while rs.next():
        if rs.error_code != "0":
            return [], False
        r = rs.get_row_data()
        try:
            bars.append({
                "date": r[0], "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]),
                "vol": float(r[5]) / 100.0, "amount": float(r[6]),
                "turnover": float(r[7]) if r[7] else 0.0,
            })
        except Exception:
            continue
    if rs.error_code != "0":
        return [], False
    return bars, True


def fetch_raw_range(code, start, end):
    rs = fd.bs.query_history_k_data_plus(
        fd.bs_code(code), "date,close",
        start_date=start, end_date=end, frequency="d", adjustflag="3")
    if rs.error_code != "0":
        return {}, False
    out = {}
    while rs.next():
        if rs.error_code != "0":
            return {}, False
        r = rs.get_row_data()
        try:
            out[r[0]] = float(r[1])
        except Exception:
            pass
    if rs.error_code != "0":
        return {}, False
    return out, True


def get_bars(code, start, end, timeout):
    for attempt in range(3):
        try:
            bars, ok = fd.call_with_timeout(fetch_bars_range, timeout, code, start, end)
            if ok and bars:
                return bars, "ok"
            if ok:
                return [], "empty"
        except FutureTimeoutError:
            log(f"{code} timeout {timeout}s attempt {attempt+1}")
        except Exception as e:
            log(f"{code} err {e} attempt {attempt+1}")
        time.sleep(2 * (attempt + 1))
        fr.robust_relogin()
    return [], "error"


def get_raw_close(code, start, end, timeout):
    for attempt in range(2):
        try:
            d, ok = fd.call_with_timeout(fetch_raw_range, timeout, code, start, end)
            if ok and d:
                return d
        except FutureTimeoutError:
            log(f"{code} raw timeout {timeout}s attempt {attempt+1}")
        except Exception as e:
            log(f"{code} raw err {e} attempt {attempt+1}")
        time.sleep(2 * (attempt + 1))
        fr.robust_relogin()
    return {}


def build_row(code, bars, raw, cal, cal_idx):
    try:
        avg, used_raw = fr.adjusted_avg(bars, raw)
        O = np.array([x["open"] for x in bars], float)
        H = np.array([x["high"] for x in bars], float)
        Lw = np.array([x["low"] for x in bars], float)
        C = np.array([x["close"] for x in bars], float)
        V = np.array([x["vol"] for x in bars], float)
        T = np.array([x["turnover"] for x in bars], float)
        ind = fr.chip_series(O, H, Lw, C, V, T, avg)
    except Exception as e:
        log(f"{code} compute fail {e}")
        return None, True
    placed = []
    for i, b in enumerate(bars):
        j = cal_idx.get(b["date"])
        if j is None:
            continue
        placed.append((j, i))
    if not placed:
        return None, used_raw
    i0, i1 = placed[0][0], placed[-1][0]
    n = i1 - i0 + 1
    cols = {k: [None] * n for k in SERIES}
    for j, i in placed:
        p = j - i0
        b = bars[i]
        cols["open"][p] = fr.q(b["open"], 1000)
        cols["high"][p] = fr.q(b["high"], 1000)
        cols["low"][p] = fr.q(b["low"], 1000)
        cols["close"][p] = fr.q(b["close"], 1000)
        cols["vol"][p] = fr.q(b["vol"], 1)
        cols["turn"][p] = fr.q(b["turnover"], 100)
        cols["avg"][p] = fr.q(avg[i], 1000)
        for k in ("c50", "c75", "c90"):
            cols[k][p] = fr.q(ind[k][i], 1000)
        for k in ("zq", "zq1", "hlb50", "hlb75", "hlb90"):
            cols[k][p] = fr.q(ind[k][i], 100)
    return {"span": [i0, i1], "cols": cols, "first": bars[0]["date"], "last": bars[-1]["date"]}, used_raw


def publish_now():
    if os.environ.get("RESEARCH_V4_PUBLISH") != "1":
        return
    env = os.environ.copy()
    env["CODE_DIR"] = env.get("CODE_DIR", "../code")
    env["SITE_DIR"] = env.get("SITE_DIR", ".")
    log("发布本批到 gh-pages")
    subprocess.check_call(["bash", str(HERE / "site.sh"), "publish"], env=env)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=START_DATE)
    ap.add_argument("--unit", type=int, default=200, help="每多少只保存一批；体积先到上限也会提前落盘")
    ap.add_argument("--max-mb", type=float, default=19.0, help="单文件 gzip 与解压后都不得超过该值，且不超过 20")
    ap.add_argument("--max-minutes", type=float, default=300)
    ap.add_argument("--watchdog-extra-min", type=float, default=8)
    ap.add_argument("--rebuild", type=str, default="false")
    ap.add_argument("--stop-after-units", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=150, help="单次全历史查询超时秒数")
    ap.add_argument("--raw-timeout", type=float, default=90)
    ap.add_argument("--min-codes", type=int, default=3000)
    ap.add_argument("--codes", default="", help="仅测试：逗号分隔代码，跳过全市场列表")
    args = ap.parse_args(argv)
    rebuild = args.rebuild.lower() in ("true", "1", "yes")
    max_bytes = int(min(args.max_mb, 20.0) * 1024 * 1024)
    if max_bytes > HARD_MAX_BYTES:
        max_bytes = HARD_MAX_BYTES
    t_start = time.time()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    def watchdog():
        log(f"看门狗：已超过 {args.max_minutes + args.watchdog_extra_min} 分钟，强制结束（已发布的分片都在，下次接着做）")
        sys.stdout.flush()
        os._exit(0)
    wd = threading.Timer((args.max_minutes + args.watchdog_extra_min) * 60, watchdog)
    wd.daemon = True
    wd.start()

    try:
        lg = fr.with_timeout(fd.bs.login, 30)
        ok = lg.error_code == "0"
    except Exception as e:
        log(f"login err {e}")
        ok = False
    if not ok:
        log("baostock login fail")
        return 1

    meta_path = OUT_DIR / "meta.json"
    manifest_path = OUT_DIR / "manifest.json"
    if rebuild:
        for old in list(OUT_DIR.glob("s*.gz")) + list(OUT_DIR.glob("*.tmp")) + [meta_path, manifest_path]:
            if old.exists():
                old.unlink()
        log("rebuild：v4 旧数据已清空")
    meta = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    if meta and (meta.get("fmt") != FMT or meta.get("series") != SERIES or meta.get("start") != args.start):
        log("发现不兼容的 v4 元数据，整体作废")
        for old in list(OUT_DIR.glob("s*.gz")) + [manifest_path]:
            if old.exists():
                old.unlink()
        meta = {}
    elif not meta:
        for old in list(OUT_DIR.glob("s*.gz")) + list(OUT_DIR.glob("*.tmp")):
            old.unlink()

    if meta.get("cal_last"):
        end = meta["cal_last"]
        log(f"沿用截止日期 {end}")
    else:
        end = fd.get_latest_trading_day()
        log(f"本次数据截止日期 {end}")
    cal = fetch_calendar(args.start, end)
    if not cal:
        log("拿不到交易日历，终止（不改动任何数据）")
        return 1
    if meta.get("cal_first") and (meta["cal_first"] != cal[0] or meta["cal_last"] != cal[-1] or meta.get("days") != len(cal)):
        log("交易日历与旧数据不一致，旧数据作废")
        for old in list(OUT_DIR.glob("s*.gz")):
            old.unlink()
        meta = {}
    cal_idx = {d: i for i, d in enumerate(cal)}
    D = len(cal)

    if args.codes.strip():
        codes = sorted({c.strip() for c in args.codes.split(",") if c.strip()})
    else:
        codes = get_listed_a_codes()
        if len(codes) < args.min_codes:
            log(f"上市股票列表只有 {len(codes)} 只，疑似异常，终止（不改动任何数据）")
            return 1
    log(f"A股 {len(codes)} 只，日历 {cal[0]} ~ {cal[-1]} 共 {D} 天，单文件上限 {max_bytes} 字节")

    files, covered = {}, set()
    spans_seen = {}
    for f in sorted(OUT_DIR.glob("s*.gz")):
        try:
            gz_n = f.stat().st_size
            blocks, raw_n = parse_blocks(f)
            if gz_n > HARD_MAX_BYTES or raw_n > HARD_MAX_BYTES:
                log(f"{f.name} 超过 20MB（gzip {gz_n} raw {raw_n}），丢弃")
                f.unlink()
                continue
            if any(h.get("dates") != cal or h.get("fmt") != FMT for h in blocks):
                log(f"{f.name} 的日期或格式与当前不同，丢弃")
                f.unlink()
                continue
            cs = [c for h in blocks for c in h["codes"]]
            files[f.name] = {"n": len(cs), "bytes": gz_n, "raw_bytes": raw_n, "sha256": sha256_file(f)}
            covered.update(cs)
            for h in blocks:
                for c, sp in zip(h["codes"], h["spans"]):
                    spans_seen[c] = sp
        except Exception as e:
            log(f"{f.name} 读取失败({e})，丢弃")
            f.unlink()
    empty = set(meta.get("empty", []))
    proxy = set(meta.get("proxy", []))
    fails = dict(meta.get("fails", {}))
    log(f"已有数据覆盖 {len(covered)} 只，已确认无数据 {len(empty)} 只")

    def next_name():
        n = 0
        while (OUT_DIR / f"s{n}.gz").exists():
            n += 1
        return f"s{n}.gz"

    state = {"complete": False}

    def file_records():
        names = sorted(files, key=lambda n: int(n[1:-3]))
        return [{"f": n, "n": files[n]["n"], "bytes": files[n]["bytes"],
                 "raw_bytes": files[n]["raw_bytes"], "sha256": files[n]["sha256"]} for n in names]

    def save_meta():
        retryable = [c for c in codes if c not in covered and c not in empty and fails.get(c, 0) < 2]
        got = len([c for c in codes if c in covered])
        meta.update({
            "fmt": FMT, "version": "v4", "source": "baostock",
            "adjust": "qfq adjustflag=2; raw close adjustflag=3; avg factor = v3",
            "start": args.start, "series": SERIES, "scales": SCALES,
            "cal_first": cal[0], "cal_last": cal[-1], "days": D,
            "proxy": sorted(proxy), "empty": sorted(empty), "fails": fails,
            "covered": got, "target": got + len(retryable),
            "complete": state["complete"], "files": file_records(),
            "max_file_bytes": max((files[n]["bytes"] for n in files), default=0),
            "max_raw_bytes": max((files[n]["raw_bytes"] for n in files), default=0),
            "updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        meta["total"] = len(meta["files"])
        meta["done"] = meta["total"] if state["complete"] else 0
        write_bytes(meta_path, json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        manifest = {
            "fmt": FMT, "version": "v4", "source": "baostock",
            "cal_first": cal[0], "cal_last": cal[-1], "days": D,
            "stocks": got, "series": SERIES, "scales": SCALES,
            "encoding": "RSH4 gzip; per-stock span on shared calendar; v3 varint delta",
            "complete": state["complete"],
            "max_file_bytes": meta["max_file_bytes"],
            "max_raw_bytes": meta["max_raw_bytes"],
            "files": meta["files"],
            "updated": meta["updated"],
        }
        write_bytes(manifest_path, json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    pending = {"codes": [], "spans": [], "cols": {}}

    def pending_blob():
        if not pending["codes"]:
            return b"", b""
        raw = encode_block(pending["codes"], fd.CODE_NAMES, cal, pending["spans"], pending["cols"])
        return raw, gzip.compress(raw, 9)

    def flush_pending():
        if not pending["codes"]:
            return
        raw, gz = pending_blob()
        if len(raw) > HARD_MAX_BYTES or len(gz) > HARD_MAX_BYTES:
            raise RuntimeError(f"单片超过 20MB raw={len(raw)} gzip={len(gz)}")
        name = next_name()
        write_bytes(OUT_DIR / name, gz)
        files[name] = {"n": len(pending["codes"]), "bytes": len(gz), "raw_bytes": len(raw), "sha256": hashlib.sha256(gz).hexdigest()}
        covered.update(pending["codes"])
        log(f"保存 {name}：{len(pending['codes'])} 只，gzip {len(gz)}，解压 {len(raw)}")
        pending["codes"], pending["spans"], pending["cols"] = [], [], {}
        save_meta()
        publish_now()

    def would_exceed(code, span, cols):
        trial_codes = pending["codes"] + [code]
        trial_spans = pending["spans"] + [span]
        trial_cols = dict(pending["cols"])
        trial_cols[code] = cols
        raw = encode_block(trial_codes, fd.CODE_NAMES, cal, trial_spans, trial_cols)
        gz = gzip.compress(raw, 9)
        return len(raw) > max_bytes or len(gz) > max_bytes, len(raw), len(gz)

    def run_pass(todo, label):
        errs, consecutive, units_done = [], 0, 0
        for ci, code in enumerate(todo):
            if (time.time() - t_start) > args.max_minutes * 60:
                flush_pending()
                log(f"到达时间上限 {args.max_minutes} 分钟，已保存手上这一批")
                return True, errs
            bars, st = get_bars(code, args.start, end, args.timeout)
            if st == "empty":
                empty.add(code)
                consecutive = 0
            elif st == "error":
                errs.append(code)
                consecutive += 1
                if consecutive >= 5:
                    log("连续出错，可能被限流，休息 60 秒并重新登录")
                    time.sleep(60)
                    fr.robust_relogin()
                    consecutive = 0
            else:
                consecutive = 0
                built, used_raw = None, True
                if len(bars) >= 30:
                    raw = get_raw_close(code, args.start, end, args.raw_timeout)
                    built, used_raw = build_row(code, bars, raw, cal, cal_idx)
                    if built is not None and not used_raw:
                        proxy.add(code)
                if built is None:
                    empty.add(code)
                else:
                    exceed, raw_n, gz_n = would_exceed(code, built["span"], built["cols"])
                    if exceed and pending["codes"]:
                        flush_pending()
                        units_done += 1
                        if args.stop_after_units and units_done >= args.stop_after_units:
                            log("（测试：到达指定分片数，提前结束）")
                            return True, errs
                        exceed, raw_n, gz_n = would_exceed(code, built["span"], built["cols"])
                    if exceed:
                        log(f"{code} 单只就超过上限 raw={raw_n} gzip={gz_n}，跳过")
                        empty.add(code)
                    else:
                        pending["codes"].append(code)
                        pending["spans"].append(built["span"])
                        pending["cols"][code] = built["cols"]
                        spans_seen[code] = built["span"]
            if len(pending["codes"]) >= args.unit:
                flush_pending()
                units_done += 1
                log(f"[{label}] 进度 {ci+1}/{len(todo)}，已覆盖 {len(covered)} 只，用时 {(time.time()-t_start)/60:.0f} 分钟")
                if args.stop_after_units and units_done >= args.stop_after_units:
                    log("（测试：到达指定分片数，提前结束）")
                    return True, errs
        flush_pending()
        return False, errs

    remaining = [c for c in codes if c not in covered and c not in empty and fails.get(c, 0) < 2]
    log(f"还需要抓 {len(remaining)} 只")
    stopped, errs = run_pass(remaining, "第1轮")
    if not stopped and errs:
        log(f"第1轮有 {len(errs)} 只超时/断线，休息 30 秒后重试一轮")
        time.sleep(30)
        fr.robust_relogin()
        stopped, errs2 = run_pass(errs, "重试")
        if not stopped:
            for c in errs2:
                fails[c] = fails.get(c, 0) + 1
    elif stopped:
        for c in errs:
            fails[c] = fails.get(c, 0) + 1
    remaining = [c for c in codes if c not in covered and c not in empty and fails.get(c, 0) < 2]
    if not stopped and not remaining:
        state["complete"] = True
        log("全部完成")
    save_meta()
    publish_now()
    log(f"本次结束：覆盖 {len(covered)} 只，无数据 {len(empty)} 只，待重试 {len(remaining)} 只，complete={state['complete']}，用时 {(time.time()-t_start)/60:.0f} 分钟")
    try:
        fr.with_timeout(fd.bs.logout, 15)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        sys.stdout.flush()
        os._exit(code if isinstance(code, int) else 0)
