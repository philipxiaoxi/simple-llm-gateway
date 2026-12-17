from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_collector():
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts" / "antigravity_usage_collector.py"
    spec = importlib.util.spec_from_file_location("antigravity_usage_collector", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collector = _load_collector()


def _write_transcript(brain: Path, conv_id: str, lines: list[str]) -> Path:
    path = brain / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _call(step: int, created_at: str, model: str | None, input_tokens: int, output_tokens: int, cache: int, **extra) -> str:
    obj = {
        "step_index": step,
        "source": "MODEL" if model else "SYSTEM",
        "type": "PLANNER_RESPONSE" if model else "CHECKPOINT",
        "status": "DONE",
        "created_at": created_at,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache,
        **extra,
    }
    if model:
        obj["model"] = model
    return json.dumps(obj)


def test_scan_transcript_buckets_bad_lines_checkpoint_and_shanghai_day(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    transcript = _write_transcript(
        brain,
        "conv-a",
        [
            _call(0, "2026-12-15T15:35:04Z", "gemini-4-neon-high", 100, 10, 1000),
            "not-json",
            json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "hello"}),
            _call(2, "2026-12-15T16:30:00Z", "gemini-4-neon-high", 200, 20, 2000),
            _call(3, "2026-12-15T17:00:00Z", "gemini-4-neon-high", 50, 5, 500),
            _call(4, "2026-12-15T16:10:00Z", None, 300, 30, 3000),
            json.dumps({"step_index": 5, "input_tokens": 1}),  # 缺 created_at，跳过
        ],
    )
    buckets, calls, bad_lines, total_lines = collector.scan_transcript(transcript, "conv-a")
    assert calls == 4
    assert bad_lines == 2
    assert total_lines == 7

    # 15:35Z -> 上海 23:35（15 日）；16:30Z -> 上海 00:30（16 日）
    day15 = buckets[("conv-a", "2026-12-15", "gemini-4-neon-high")]
    assert day15["calls"] == 1
    assert day15["input_tokens"] == 100
    assert day15["output_tokens"] == 10
    assert day15["cache_read_tokens"] == 1000
    assert day15["first_at"] == day15["last_at"] == "2026-12-15T15:35:04Z"

    day16 = buckets[("conv-a", "2026-12-16", "gemini-4-neon-high")]
    assert day16["calls"] == 2
    assert day16["input_tokens"] == 250
    assert day16["output_tokens"] == 25
    assert day16["cache_read_tokens"] == 2500
    assert day16["first_at"] == "2026-12-15T16:30:00Z"
    assert day16["last_at"] == "2026-12-15T17:00:00Z"

    checkpoint = buckets[("conv-a", "2026-12-16", "antigravity-checkpoint")]
    assert checkpoint["calls"] == 1
    assert checkpoint["input_tokens"] == 300

    payload = collector.bucket_payload("conv-a", "2026-12-16", "gemini-4-neon-high", day16)
    assert payload["external_id"] == "agy:conv-a:2026-12-16:gemini-4-neon-high"
    assert payload["session_id"] == "conv-a"


def test_collector_dry_run_prints_summary_without_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    brain = tmp_path / "brain"
    _write_transcript(
        brain,
        "conv-dry",
        [
            _call(0, "2026-12-15T15:35:04Z", "gemini-4-neon-high", 100, 10, 1000),
            _call(1, "2026-12-15T15:40:00Z", "gemini-4-neon-high", 200, 20, 2000),
        ],
    )
    state = tmp_path / "state" / "state.json"
    code = collector.main(
        [
            "--dry-run",
            "--brain-dir",
            str(brain),
            "--state",
            str(state),
            "--config",
            str(tmp_path / "missing-config.json"),
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "调用: 2" in out
    assert "agy:conv-dry:2026-12-15:gemini-4-neon-high" in out
    assert not state.exists()
    assert not state.with_name("state.json.lock").exists()


def test_collector_incremental_upload_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    brain = tmp_path / "brain"
    transcript = _write_transcript(
        brain,
        "conv-inc",
        [_call(0, "2026-12-15T15:35:04Z", "gemini-4-neon-high", 100, 10, 1000)],
    )
    state = tmp_path / "state" / "state.json"
    uploads: list[list[dict]] = []

    def fake_upload(server: str, token: str, rows: list[dict]) -> dict[str, int]:
        assert server == "https://gateway.example"
        assert token == "agy-test"
        uploads.append(rows)
        return {"inserted": len(rows), "updated": 0, "unchanged": 0, "rejected": 0}

    monkeypatch.setattr(collector, "upload_rows", fake_upload)
    args = [
        "--server",
        "https://gateway.example",
        "--token",
        "agy-test",
        "--brain-dir",
        str(brain),
        "--state",
        str(state),
        "--config",
        str(tmp_path / "missing-config.json"),
    ]
    assert collector.main(args) == 0
    assert len(uploads) == 1 and len(uploads[0]) == 1
    assert uploads[0][0]["calls"] == 1
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["conv-inc"]["sent"]["agy:conv-inc:2026-12-15:gemini-4-neon-high"] == [
        1,
        100,
        10,
        1000,
        "2026-12-15T15:35:04Z",
    ]

    # 文件未变化：跳过且不上报
    assert collector.main(args) == 0
    assert len(uploads) == 1

    # 追加一行同桶：只上报变化的桶；再追加新模型桶：只上报新桶
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(_call(1, "2026-12-15T15:50:00Z", "gemini-4-neon-high", 50, 5, 500) + "\n")
    assert collector.main(args) == 0
    assert len(uploads) == 2
    assert len(uploads[1]) == 1
    assert uploads[1][0]["calls"] == 2
    assert uploads[1][0]["input_tokens"] == 150
    assert uploads[1][0]["last_at"] == "2026-12-15T15:50:00Z"

    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(_call(2, "2026-12-16T02:00:00Z", "claude-opus-5-5-medium", 80, 8, 800) + "\n")
    assert collector.main(args) == 0
    assert len(uploads) == 3
    assert len(uploads[2]) == 1
    assert uploads[2][0]["external_id"] == "agy:conv-inc:2026-12-16:claude-opus-5-5-medium"

    # --full 重新读取全部文件，但桶未变化时不重复上报
    assert collector.main(args + ["--full"]) == 0
    assert len(uploads) == 3


def test_send_batch_retries_exponential_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = {"count": 0}
    sleeps: list[int] = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self) -> bytes:
            return b'{"inserted": 1, "updated": 0, "unchanged": 0, "rejected": []}'

    def fake_urlopen(_request, timeout=0):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise OSError("network down")
        return FakeResponse()

    monkeypatch.setattr(collector.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(collector.time, "sleep", lambda seconds: sleeps.append(seconds))
    result = collector.send_batch("https://gateway.example", "agy-test", [{"external_id": "agy:x"}])
    assert result["inserted"] == 1
    assert attempts["count"] == 3
    assert sleeps == [1, 2]
