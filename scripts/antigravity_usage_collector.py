#!/usr/bin/env python3
"""Antigravity 本机用量采集端（仅标准库，Python 3.9+）。

读取本机 Antigravity 会话日志 transcript.jsonl，按
(对话ID, 上海自然日, 模型) 聚合为用量桶并幂等上报到网关。
只上报模型名、Token 数、时间与对话 ID，不上传任何对话内容。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

CLIENT_NAME = "antigravity-usage-collector"
COLLECTOR_VERSION = "1.0.0"
SHANGHAI_OFFSET = timedelta(hours=8)
MAX_BATCH_ROWS = 500
LOCK_STALE_SECONDS = 10 * 60
LOG_MAX_BYTES = 1_000_000
UPLOAD_ATTEMPTS = 4  # 首次 + 重试 3 次

LOGGER = logging.getLogger("agy_usage_collector")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def default_app_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "agy-usage"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "agy-usage"
    return Path.home() / ".config" / "agy-usage"


def load_config_file(path: Path | None = None) -> dict[str, Any]:
    config_path = path or (default_app_dir() / "config.json")
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def setup_logging(log_path: Path) -> None:
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    for handler in list(LOGGER.handlers):
        LOGGER.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            str(log_path), maxBytes=LOG_MAX_BYTES, backupCount=1, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOGGER.addHandler(handler)
    except OSError:
        LOGGER.addHandler(logging.NullHandler())


class StateLock:
    """同一状态文件只允许一个采集进程运行。"""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self.held = False

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(str(os.getpid()))
                self.held = True
                return True
            except FileExistsError:
                try:
                    age = time.time() - os.path.getmtime(str(self.lock_path))
                except OSError:
                    age = 0
                if age > LOCK_STALE_SECONDS:
                    try:
                        os.unlink(str(self.lock_path))
                    except OSError:
                        pass
                    continue
                return False
        return False

    def release(self) -> None:
        if not self.held:
            return
        self.held = False
        try:
            os.unlink(str(self.lock_path))
        except OSError:
            pass


def load_state(state_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def atomic_write_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(state_path.name + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(str(tmp_path), str(state_path))


def parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        match = re.match(r"^(.*\.\d{6})\d+(.*)$", text)
        if not match:
            return None
        try:
            parsed = datetime.fromisoformat(match.group(1) + match.group(2))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc_z(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if value < 0 or value != int(value):
            return None
        return int(value)
    return None


def scan_transcript(
    transcript_path: Path, conv_id: str
) -> tuple[dict[tuple[str, str, str], dict[str, Any]], int, int, int]:
    """解析单个 transcript.jsonl，返回 (桶字典, 有效调用行数, 坏行数, 总行数)。"""
    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    call_lines = 0
    bad_lines = 0
    total_lines = 0
    with open(transcript_path, "r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            total_lines += 1
            try:
                obj = json.loads(line)
            except (ValueError, TypeError):
                bad_lines += 1
                continue
            if not isinstance(obj, dict):
                bad_lines += 1
                continue
            if "input_tokens" not in obj:
                continue
            created = parse_timestamp(obj.get("created_at"))
            input_tokens = safe_non_negative_int(obj.get("input_tokens"))
            if created is None or input_tokens is None:
                bad_lines += 1
                continue
            output_tokens = safe_non_negative_int(obj.get("output_tokens")) or 0
            cache_read_tokens = safe_non_negative_int(obj.get("cache_read_tokens")) or 0
            raw_model = obj.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                model = raw_model.strip()
            elif obj.get("type") == "CHECKPOINT":
                model = "antigravity-checkpoint"
            else:
                model = "unknown"
            day = (created + SHANGHAI_OFFSET).date().isoformat()
            key = (conv_id, day, model)
            timestamp = format_utc_z(created)
            bucket = buckets.get(key)
            if bucket is None:
                buckets[key] = {
                    "calls": 1,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_tokens": cache_read_tokens,
                    "first_at": timestamp,
                    "last_at": timestamp,
                }
            else:
                bucket["calls"] += 1
                bucket["input_tokens"] += input_tokens
                bucket["output_tokens"] += output_tokens
                bucket["cache_read_tokens"] += cache_read_tokens
                if timestamp < bucket["first_at"]:
                    bucket["first_at"] = timestamp
                if timestamp > bucket["last_at"]:
                    bucket["last_at"] = timestamp
            call_lines += 1
    return buckets, call_lines, bad_lines, total_lines


def external_id_for(conv_id: str, day: str, model: str) -> str:
    return f"agy:{conv_id}:{day}:{model}"


def bucket_payload(
    conv_id: str, day: str, model: str, bucket: dict[str, Any]
) -> dict[str, Any]:
    return {
        "external_id": external_id_for(conv_id, day, model),
        "session_id": conv_id,
        "model": model,
        "calls": int(bucket["calls"]),
        "input_tokens": int(bucket["input_tokens"]),
        "output_tokens": int(bucket["output_tokens"]),
        "cache_read_tokens": int(bucket["cache_read_tokens"]),
        "first_at": bucket["first_at"],
        "last_at": bucket["last_at"],
    }


def _iter_transcripts(brain_dir: Path) -> list[tuple[str, Path]]:
    items: list[tuple[str, Path]] = []
    if not brain_dir.is_dir():
        return items
    for conv_dir in sorted(brain_dir.iterdir()):
        if not conv_dir.is_dir():
            continue
        transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if transcript.is_file():
            items.append((conv_dir.name, transcript))
    return items


def send_batch(server: str, token: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    url = server.rstrip("/") + "/api/usage/ingest"
    body = json.dumps(
        {
            "client": CLIENT_NAME,
            "version": COLLECTOR_VERSION,
            "rows": rows,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": f"{CLIENT_NAME}/{COLLECTOR_VERSION}",
    }
    last_error: Exception | None = None
    for attempt in range(UPLOAD_ATTEMPTS):
        request = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                detail = error.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            last_error = RuntimeError(f"HTTP {error.code}: {detail}")
            if 400 <= error.code < 500 and error.code != 429:
                raise last_error from error
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as error:
            last_error = error
        if attempt < UPLOAD_ATTEMPTS - 1:
            delay = 2**attempt
            LOGGER.warning("上报失败，%s 秒后重试：%s", delay, last_error)
            time.sleep(delay)
    assert last_error is not None
    raise last_error


def upload_rows(server: str, token: str, rows: list[dict[str, Any]]) -> dict[str, int]:
    totals = {"inserted": 0, "updated": 0, "unchanged": 0, "rejected": 0}
    for start in range(0, len(rows), MAX_BATCH_ROWS):
        batch = rows[start : start + MAX_BATCH_ROWS]
        result = send_batch(server, token, batch)
        totals["inserted"] += int(result.get("inserted") or 0)
        totals["updated"] += int(result.get("updated") or 0)
        totals["unchanged"] += int(result.get("unchanged") or 0)
        totals["rejected"] += len(result.get("rejected") or [])
    return totals


def _print_dry_run(all_buckets: list[dict[str, Any]]) -> None:
    print(f"Antigravity 用量汇总（dry-run，共 {len(all_buckets)} 个桶）")
    total_calls = sum(item["calls"] for item in all_buckets)
    total_input = sum(item["input_tokens"] for item in all_buckets)
    total_output = sum(item["output_tokens"] for item in all_buckets)
    total_cache = sum(item["cache_read_tokens"] for item in all_buckets)
    print(
        f"调用: {total_calls}  输入: {total_input}  输出: {total_output}  缓存读取: {total_cache}"
    )
    if all_buckets:
        print("external_id\tcalls\tinput\toutput\tcache\tlast_at")
        for item in sorted(all_buckets, key=lambda row: str(row["external_id"])):
            print(
                f"{item['external_id']}\t{item['calls']}\t{item['input_tokens']}\t"
                f"{item['output_tokens']}\t{item['cache_read_tokens']}\t{item['last_at']}"
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Antigravity 本机用量采集端")
    parser.add_argument("--server", help="网关地址，例如 https://你的站点")
    parser.add_argument("--token", help="账号详情页生成的采集令牌（agy-...）")
    parser.add_argument("--brain-dir", help="Antigravity brain 目录")
    parser.add_argument("--state", help="状态文件路径")
    parser.add_argument("--config", help="配置文件路径")
    parser.add_argument("--dry-run", action="store_true", help="只打印汇总表，不发送也不写状态")
    parser.add_argument("--full", action="store_true", help="忽略文件大小/修改时间，重新读取全部会话")
    parser.add_argument(
        "--once",
        action="store_true",
        help="只执行一轮（默认即单次执行，保留给 Hook / 计划任务调用）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config_file(Path(args.config) if args.config else None)
    server = (args.server or os.environ.get("AGY_USAGE_SERVER") or config.get("server") or "").strip()
    token = (args.token or os.environ.get("AGY_USAGE_TOKEN") or config.get("token") or "").strip()
    brain_dir_raw = (
        args.brain_dir
        or os.environ.get("AGY_USAGE_BRAIN_DIR")
        or config.get("brain_dir")
        or ""
    )
    brain_dir = (
        Path(brain_dir_raw).expanduser()
        if str(brain_dir_raw).strip()
        else Path.home() / ".gemini" / "antigravity" / "brain"
    )
    state_raw = args.state or config.get("state")
    state_path = (
        Path(str(state_raw)).expanduser()
        if state_raw and str(state_raw).strip()
        else default_app_dir() / "state.json"
    )
    log_path = state_path.parent / "collector.log"
    setup_logging(log_path)

    lock = StateLock(state_path.with_name(state_path.name + ".lock"))
    if not lock.acquire():
        LOGGER.info("已有采集进程在运行，跳过本轮")
        return 0
    try:
        if args.dry_run:
            all_buckets: list[dict[str, Any]] = []
            for conv_id, transcript in _iter_transcripts(brain_dir):
                buckets, call_lines, bad_lines, total_lines = scan_transcript(transcript, conv_id)
                if total_lines > 0 and call_lines == 0:
                    LOGGER.warning("会话 %s 没有识别到用量记录，transcript 格式可能已变化", conv_id)
                elif bad_lines > 0:
                    LOGGER.warning("会话 %s 跳过 %s 条无法解析的行", conv_id, bad_lines)
                for (bucket_conv, day, model), bucket in buckets.items():
                    all_buckets.append(bucket_payload(bucket_conv, day, model, bucket))
            _print_dry_run(all_buckets)
            return 0

        if not server or not token:
            print(
                "缺少网关地址或采集令牌：请通过 --server/--token、环境变量 "
                "AGY_USAGE_SERVER/AGY_USAGE_TOKEN 或 config.json 配置",
                file=sys.stderr,
            )
            return 1

        old_state = load_state(state_path)
        pending_state: dict[str, Any] = {}
        rows_to_send: list[dict[str, Any]] = []
        skipped_files = 0
        for conv_id, transcript in _iter_transcripts(brain_dir):
            try:
                stat = transcript.stat()
            except OSError:
                continue
            entry = old_state.get(conv_id)
            entry_dict = entry if isinstance(entry, dict) else {}
            old_size = entry_dict.get("size")
            old_mtime = entry_dict.get("mtime")
            if (
                not args.full
                and old_size == stat.st_size
                and isinstance(old_mtime, (int, float))
                and abs(float(old_mtime) - float(stat.st_mtime)) < 1e-6
            ):
                skipped_files += 1
                continue
            buckets, call_lines, bad_lines, total_lines = scan_transcript(transcript, conv_id)
            if total_lines > 0 and call_lines == 0:
                LOGGER.warning("会话 %s 没有识别到用量记录，transcript 格式可能已变化", conv_id)
            elif bad_lines > 0:
                LOGGER.warning("会话 %s 跳过 %s 条无法解析的行", conv_id, bad_lines)
            sent_raw = entry_dict.get("sent")
            sent = dict(sent_raw) if isinstance(sent_raw, dict) else {}
            new_sent = dict(sent)
            for (bucket_conv, day, model), bucket in buckets.items():
                external_id = external_id_for(bucket_conv, day, model)
                if len(external_id) > 200:
                    LOGGER.warning("external_id 超过 200 字符，已跳过：%s", external_id[:80])
                    continue
                snapshot = [
                    int(bucket["calls"]),
                    int(bucket["input_tokens"]),
                    int(bucket["output_tokens"]),
                    int(bucket["cache_read_tokens"]),
                    bucket["last_at"],
                ]
                if sent.get(external_id) == snapshot:
                    continue
                rows_to_send.append(bucket_payload(bucket_conv, day, model, bucket))
                new_sent[external_id] = snapshot
            pending_state[conv_id] = {
                "size": stat.st_size,
                "mtime": stat.st_mtime,
                "sent": new_sent,
            }

        totals = {"inserted": 0, "updated": 0, "unchanged": 0, "rejected": 0}
        if rows_to_send:
            totals = upload_rows(server, token, rows_to_send)

        new_state = dict(old_state)
        new_state.update(pending_state)
        if pending_state:
            atomic_write_state(state_path, new_state)
        message = (
            f"采集完成：跳过未变化会话 {skipped_files} 个，上报 {len(rows_to_send)} 个桶"
            f"（新增 {totals['inserted']}，更新 {totals['updated']}，"
            f"未变 {totals['unchanged']}，拒绝 {totals['rejected']}）"
        )
        LOGGER.info(message)
        print(message)
        return 0
    except Exception as error:
        LOGGER.exception("采集失败：%s", error)
        print(f"采集失败：{error}", file=sys.stderr)
        return 1
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
