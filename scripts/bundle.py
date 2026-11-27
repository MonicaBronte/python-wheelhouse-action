#!/usr/bin/env python3
"""把各组合的 wheelhouse 合并成一个扁平目录，去重后打成单个压缩包。

最终压缩包解压后没有子目录：wheel/sdist、每个组合的 lock/manifest/安装脚本
全部在同一层。同一个 wheel 在多个组合中出现时只保留一份。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (  # noqa: E402
    GENERATOR,
    SCHEMA,
    append_summary,
    collect_artifacts,
    create_archive,
    human_size,
    load_plan,
    rm_rf,
    sha256_file,
    utcnow,
    write_json,
    write_text,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="合并成扁平 wheelhouse 并打成一个压缩包")
    parser.add_argument("--plan", required=True)
    parser.add_argument("--staging", required=True)
    parser.add_argument("--out", default="dist")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--fail-on-missing", default="", help="留空则按 plan.json 的 on_error 决定")
    parser.add_argument("--summary", default="")
    return parser.parse_args(argv)


def str2bool(value: str) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    plan = load_plan(Path(args.plan))
    fmt = plan["options"]["format"]
    suffix = ".zip" if fmt == "zip" else ".tar.gz"
    fail_on_missing = (
        str2bool(args.fail_on_missing)
        if args.fail_on_missing
        else plan["options"].get("on_error", "fail") == "fail"
    )

    staging = Path(args.staging)
    out = Path(args.out)
    rm_rf(out)
    out.mkdir(parents=True, exist_ok=True)

    flat = Path(tempfile.mkdtemp(prefix="wheelhouse-flat-", dir=str(out.parent)))
    try:
        entries, stats = merge_targets(plan, staging, flat)
        counts = {"planned": len(entries), "ok": 0, "partial": 0, "failed": 0, "missing": 0}
        for entry in entries:
            counts[entry["status"]] = counts.get(entry["status"], 0) + 1

        archive_name = f"python-wheelhouse-{args.run_id or 'latest'}{suffix}"
        index = {
            "schema": SCHEMA,
            "generator": GENERATOR,
            "created_at": utcnow(),
            "run_id": args.run_id,
            "format": fmt,
            "flat": True,
            "archive": archive_name,
            "counts": counts,
            "unique_files": stats["unique"],
            "duplicate_files": stats["duplicates"],
            "total_size": stats["size"],
            "targets": entries,
        }

        write_json(flat / "index.json", index)
        write_text(flat / "README.txt", render_readme(index))
        write_checksums(flat)

        archive = out / archive_name
        create_archive(flat, archive, fmt, arc_root="")
        write_text(out / f"{archive_name}.sha256", f"{sha256_file(archive)}  {archive_name}\n")
        shutil.copy2(flat / "index.json", out / "index.json")

        summary = render_summary(index, archive)
        print(summary)
        append_summary(args.summary, summary)
    finally:
        shutil.rmtree(flat, ignore_errors=True)

    for entry in entries:
        if entry["status"] == "missing":
            print(f"::error::{entry['id']}: 未生成 wheelhouse")
        elif entry["status"] == "failed":
            print(f"::error::{entry['id']}: 构建失败")
        elif entry["status"] == "partial":
            print(f"::warning::{entry['id']}: 部分包缺失，产物不完整")

    if fail_on_missing and (
        counts["missing"] or counts["failed"] or counts["partial"]
    ):
        print(
            f"::error::有 {counts['missing']} 个组合缺失、{counts['failed']} 个失败、"
            f"{counts['partial']} 个不完整"
        )
        return 2
    return 0


# --------------------------------------------------------------------------- #
# 合并与去重
# --------------------------------------------------------------------------- #
def merge_targets(
    plan: dict,
    staging: Path,
    flat: Path,
) -> tuple[list[dict], dict]:
    entries: list[dict] = []
    stats = {"unique": 0, "duplicates": 0, "size": 0}
    seen: dict[str, str] = {}

    for target in plan["targets"]:
        target_id = target["id"]
        source = staging / f"target-{target_id}"
        # download-artifact 在 pattern 只匹配一个 artifact 时会直接解到 path 根目录
        if not source.exists() and len(plan["targets"]) == 1 and (staging / "manifest.json").exists():
            source = staging
        entry = {
            "id": target_id,
            "python": target["python"],
            "os": target["os"],
            "arch": target["arch"],
            "mode": target["mode"],
            "runtime": target.get("runtime", "native"),
            "status": "missing",
            "package_count": 0,
            "packages": [],
            "files": [],
            "lock": f"requirements-{target_id}.lock",
            "install_sh": f"install-{target_id}.sh",
            "install_ps1": f"install-{target_id}.ps1",
            "errors": [],
        }

        manifest_path = source / "manifest.json"
        if not source.exists():
            entry["errors"] = ["未生成 wheelhouse：构建 job 失败、被取消或未运行"]
            entries.append(entry)
            continue

        manifest = None
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            entry["status"] = manifest.get("status", "ok")
            packages = manifest.get("packages", [])
            entry["package_count"] = len(packages)
            entry["packages"] = [f"{item['name']}=={item['version']}" for item in packages]
            entry["errors"] = list(manifest.get("errors", []))
        else:
            entry["status"] = "partial"
            entry["errors"] = ["缺少 manifest.json，无法核对包列表"]

        for artifact in collect_artifacts(source):
            digest = sha256_file(artifact)
            destination = flat / artifact.name
            if destination.exists():
                if seen.get(artifact.name) != digest:
                    raise SystemExit(
                        f"文件名冲突且内容不同: {artifact.name}；"
                        "无法在扁平目录里同时保留，请检查构建日志"
                    )
                stats["duplicates"] += 1
            else:
                shutil.copy2(artifact, destination)
                seen[artifact.name] = digest
                stats["unique"] += 1
                stats["size"] += destination.stat().st_size
            entry["files"].append(artifact.name)

        copy_target_metadata(source, flat, target_id)
        entries.append(entry)

    return entries, stats


def copy_target_metadata(source: Path, flat: Path, target_id: str) -> None:
    for name in ("requirements.in", "requirements.lock", "manifest.json"):
        path = source / name
        if not path.exists():
            continue
        destination = flat / prefixed_name(name, target_id)
        shutil.copy2(path, destination)

    lock_name = f"requirements-{target_id}.lock"
    for source_name, destination_name in (
        ("install.sh", f"install-{target_id}.sh"),
        ("install.ps1", f"install-{target_id}.ps1"),
    ):
        path = source / source_name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8").replace("requirements.lock", lock_name)
        write_text(flat / destination_name, text, executable=source_name.endswith(".sh"))


def prefixed_name(name: str, target_id: str) -> str:
    if name == "requirements.in":
        return f"requirements-{target_id}.in"
    if name == "requirements.lock":
        return f"requirements-{target_id}.lock"
    if name == "manifest.json":
        return f"manifest-{target_id}.json"
    return f"{target_id}-{name}"


# --------------------------------------------------------------------------- #
# 归档内的说明与校验
# --------------------------------------------------------------------------- #
def write_checksums(flat: Path) -> None:
    lines = []
    for path in sorted(flat.iterdir()):
        if path.is_file() and path.name != "SHA256SUMS":
            lines.append(f"{sha256_file(path)}  {path.name}")
    write_text(flat / "SHA256SUMS", "\n".join(lines) + "\n")


def render_readme(index: dict) -> str:
    lines = [
        "Python Wheelhouse（扁平目录）",
        "=" * 60,
        f"archive      : {index['archive']}",
        f"created      : {index['created_at']}",
        f"targets      : {index['counts']['planned']}",
        f"unique files : {index['unique_files']}",
        f"deduplicated : {index['duplicate_files']}",
        "",
        "解压后所有 wheel/sdist 都在同一层，没有子目录；同名同内容的 wheel 只保留一份。",
        "",
        "安装某个组合（先解压，进入本目录）：",
        "  Linux/macOS : bash install-<id>.sh",
        "  Windows     : powershell -ExecutionPolicy Bypass -File install-<id>.ps1",
        "  或手动      : python -m pip install --no-index --find-links . -r requirements-<id>.lock",
        "",
        "组合列表：",
    ]
    for entry in index["targets"]:
        lines.append(
            f"  - {entry['id']}: {len(entry['files'])} files, {entry['package_count']} packages, "
            f"{entry['status']}"
        )
    if index["counts"]["missing"]:
        lines.append("")
        lines.append("缺失组合：" + ", ".join(
            entry["id"] for entry in index["targets"] if entry["status"] == "missing"
        ))
    return "\n".join(lines) + "\n"


def render_summary(index: dict, archive: Path) -> str:
    counts = index["counts"]
    lines = [
        "## Wheelhouse 汇总（扁平 + 去重）",
        "",
        f"- 组合：**{counts['ok']}** 成功 / **{counts['partial']}** 不完整 / "
        f"**{counts['failed']}** 失败 / **{counts['missing']}** 缺失（共 {counts['planned']}）",
        f"- 唯一文件：{index['unique_files']} 个；去重：{index['duplicate_files']} 个；"
        f"内容大小：{human_size(index['total_size'])}",
        f"- 交付压缩包：`{archive.name}`（{human_size(archive.stat().st_size)}）",
        "",
        "| 组合 | Python | 模式 | 包数 | 文件数 | 状态 |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    for entry in index["targets"]:
        status = {"ok": "✅ ok", "partial": "⚠️ partial", "failed": "❌ failed", "missing": "⛔ missing"}.get(
            entry["status"], entry["status"]
        )
        lines.append(
            f"| {entry['id']} | {entry['python']} | {entry['mode']} | "
            f"{entry['package_count']} | {len(entry['files'])} | {status} |"
        )

    missing = [entry["id"] for entry in index["targets"] if entry["status"] == "missing"]
    if missing:
        lines += ["", "缺失组合：" + ", ".join(f"`{item}`" for item in missing)]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
