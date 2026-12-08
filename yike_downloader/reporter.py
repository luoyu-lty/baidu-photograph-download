from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class FailureDetail:
    filename: str
    fsid: int
    capture_date: str
    albums: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class RunSummary:
    mode: str
    output_dir: Path
    total: int
    downloaded: int
    skipped: int
    failed: int
    interrupted: bool = False
    failures: list[FailureDetail] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return self.downloaded + self.skipped

    @property
    def unprocessed(self) -> int:
        return max(0, self.total - self.succeeded - self.failed)


def format_summary(summary: RunSummary, now: datetime | None = None) -> str:
    ts = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    status_tag = " (用户中断)" if summary.interrupted else ""
    stats_line = (
        f"总计: {summary.total} | "
        f"成功: {summary.succeeded} (本次新下载: {summary.downloaded}, 已存在跳过: {summary.skipped}) | "
        f"失败: {summary.failed}"
    )
    if summary.unprocessed > 0:
        stats_line += f" | 未完成(已取消): {summary.unprocessed}"

    lines = [
        f"[{ts}] 一刻相册下载任务总结{status_tag}",
        f"运行模式: {summary.mode} | 输出目录: {summary.output_dir}",
        stats_line,
    ]

    if summary.failed > 0 and summary.failures:
        lines.append("失败文件明细:")
        for item in summary.failures:
            meta_parts = [f"fsid={item.fsid}", f"日期={item.capture_date}"]
            if item.albums:
                meta_parts.append(f"相册={'/'.join(item.albums)}")
            meta = ", ".join(meta_parts)
            clean_err = " ".join(str(item.error).splitlines()).strip() or "未知错误"
            lines.append(f"- {item.filename} [{meta}]: {clean_err}")

    return "\n".join(lines) + "\n"


def write_summary_file(
    summary: RunSummary,
    summary_path: Path,
    now: datetime | None = None,
) -> Path:
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    content = format_summary(summary, now=now)
    tmp_path = summary_path.with_suffix(summary_path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(summary_path)
    return summary_path
