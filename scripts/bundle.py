#!/usr/bin/env python3
"""把各组合的 wheelhouse 合并、去重，并按已交付 state 生成 delta 或 full 压缩包。

delta 模式只把 state 里没有（或 sha256 变了）的文件打进压缩包；元数据
（index/state/lock/manifest/install）每次都带，方便内网合并。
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

STATE_SCHEMA = 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="生成 delta/full 扁平 wheelhouse")
    parser.add_argument("--plan", required=True)
    parser.add_argument("--staging", required=True)
    parser.add_argument("--out", default="dist")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--mode", default="delta", choices=["delta", "full"])
    parser.add_argument("--state", default=".wheelhouse/state.json")
    parser.add_argument("--update-state", default="true", help="true/false")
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
    update_state = str2bool(args.update_state)

    state_path = Path(args.state)
    old_files = load_state(state_path)

    staging = Path(args.staging)
    out = Path(args.out)
    rm_rf(out)
    out.mkdir(parents=True, exist_ok=True)

    flat = Path(tempfile.mkdtemp(prefix="wheelhouse-flat-", dir=str(out.parent)))
    pack = Path(tempfile.mkdtemp(prefix="wheelhouse-pack-", dir=str(out.parent)))
    try:
        entries, stats, artifacts = merge_targets(plan, staging, flat)
        counts = {"planned": len(entries), "ok": 0, "partial": 0, "failed": 0, "missing": 0}
        for entry in entries:
            counts[entry["status"]] = counts.get(entry["status"], 0) + 1

        current_files = {item["name"]: item["sha256"] for item in artifacts}
        if args.mode == "full":
            selected = list(artifacts)
            new_state = {"schema": STATE_SCHEMA, "files": dict(current_files)}
        else:
            selected = [
                item
                for item in artifacts
                if old_files.get(item["name"]) != item["sha256"]
            ]
            merged = dict(old_files)
            merged.update(current_files)
            new_state = {"schema": STATE_SCHEMA, "files": merged}

        selected_names = {item["name"] for item in selected}
        for item in selected:
            shutil.copy2(item["path"], pack / item["name"])
        for target in plan["targets"]:
            copy_target_metadata(target, plan, staging, pack)

        archive_name = f"python-wheelhouse-{args.mode}-{args.run_id or 'latest'}{suffix}"
        index = {
            "schema": SCHEMA,
            "generator": GENERATOR,
            "created_at": utcnow(),
            "run_id": args.run_id,
            "mode": args.mode,
            "format": fmt,
            "flat": True,
            "archive": archive_name,
            "state_file": "state.json",
            "counts": counts,
            "total_files": len(artifacts),
            "new_files": len(selected),
            "skipped_files": len(artifacts) - len(selected),
            "duplicate_files": stats["duplicates"],
            "total_size": stats["size"],
            "files": {
                item["name"]: {
                    "sha256": item["sha256"],
                    "size": item["size"],
                    "included": item["name"] in selected_names,
                }
                for item in artifacts
            },
            "targets": entries,
        }

        write_json(pack / "index.json", index)
        write_json(pack / "state.json", new_state)
        write_text(pack / "README.txt", render_readme(index))
        write_checksums(pack)

        archive = out / archive_name
        create_archive(pack, archive, fmt, arc_root="")
        write_text(out / f"{archive_name}.sha256", f"{sha256_file(archive)}  {archive_name}\n")
        shutil.copy2(pack / "index.json", out / "index.json")

        if update_state:
            write_json(state_path, new_state)

        summary = render_summary(index, archive)
        print(summary)
        append_summary(args.summary, summary)
    finally:
        shutil.rmtree(flat, ignore_errors=True)
        shutil.rmtree(pack, ignore_errors=True)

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
# state
# --------------------------------------------------------------------------- #
def load_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"无法读取 state 文件 {path}: {exc}")
    if data.get("schema") != STATE_SCHEMA or not isinstance(data.get("files"), dict):
        raise SystemExit(f"state 文件格式不正确: {path}")
    return {str(key): str(value) for key, value in data["files"].items()}


# --------------------------------------------------------------------------- #
# 合并
# --------------------------------------------------------------------------- #
def merge_targets(
    plan: dict,
    staging: Path,
    flat: Path,
) -> tuple[list[dict], dict, list[dict]]:
    entries: list[dict] = []
    stats = {"unique": 0, "duplicates": 0, "size": 0}
    artifacts: list[dict] = []
    seen: dict[str, str] = {}

    for target in plan["targets"]:
        target_id = target["id"]
        source = source_dir(target_id, plan, staging)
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

        if not source.exists():
            entry["errors"] = ["未生成 wheelhouse：构建 job 失败、被取消或未运行"]
            entries.append(entry)
            continue

        manifest_path = source / "manifest.json"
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
                artifacts.append(
                    {
                        "name": artifact.name,
                        "path": destination,
                        "sha256": digest,
                        "size": destination.stat().st_size,
                    }
                )
            entry["files"].append(artifact.name)

        entries.append(entry)

    return entries, stats, artifacts


def source_dir(target_id: str, plan: dict, staging: Path) -> Path:
    source = staging / f"target-{target_id}"
    # download-artifact 在 pattern 只匹配一个 artifact 时会直接解到 path 根目录
    if not source.exists() and len(plan["targets"]) == 1 and (staging / "manifest.json").exists():
        return staging
    return source


def copy_target_metadata(target: dict, plan: dict, staging: Path, pack: Path) -> None:
    source = source_dir(target["id"], plan, staging)
    if not source.exists():
        return
    target_id = target["id"]
    for name in ("requirements.in", "requirements.lock", "manifest.json"):
        path = source / name
        if path.exists():
            shutil.copy2(path, pack / prefixed_name(name, target_id))

    lock_name = f"requirements-{target_id}.lock"
    for source_name, destination_name in (
        ("install.sh", f"install-{target_id}.sh"),
        ("install.ps1", f"install-{target_id}.ps1"),
    ):
        path = source / source_name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8").replace("requirements.lock", lock_name)
        write_text(pack / destination_name, text, executable=source_name.endswith(".sh"))


def prefixed_name(name: str, target_id: str) -> str:
    if name == "requirements.in":
        return f"requirements-{target_id}.in"
    if name == "requirements.lock":
        return f"requirements-{target_id}.lock"
    if name == "manifest.json":
        return f"manifest-{target_id}.json"
    return f"{target_id}-{name}"


# --------------------------------------------------------------------------- #
# 归档内文件
# --------------------------------------------------------------------------- #
def write_checksums(pack: Path) -> None:
    lines = []
    for path in sorted(pack.iterdir()):
        if path.is_file() and path.name != "SHA256SUMS":
            lines.append(f"{sha256_file(path)}  {path.name}")
    write_text(pack / "SHA256SUMS", "\n".join(lines) + "\n")


def render_readme(index: dict) -> str:
    is_delta = index["mode"] == "delta"
    lines = [
        "Python Wheelhouse " + ("增量包（delta）" if is_delta else "全量包（full）"),
        "=" * 60,
        f"archive      : {index['archive']}",
        f"created      : {index['created_at']}",
        f"targets      : {index['counts']['planned']}",
        f"new files    : {index['new_files']}",
        f"skipped      : {index['skipped_files']}",
        f"total files  : {index['total_files']}",
        "",
        "解压并合并到已有 mirror 目录：",
        "  unzip -o <archive> -d /path/to/mirror",
        "",
        "同名文件会被新版本覆盖；state.json 记录已交付文件，下次 delta 会跳过它们。",
        "如果内网 mirror 为空或状态丢失，请用 workflow 的 mode=full 重新生成全量包。",
        "",
        "组合列表：",
    ]
    for entry in index["targets"]:
        lines.append(
            f"  - {entry['id']}: {len(entry['files'])} files, "
            f"{entry['package_count']} packages, {entry['status']}"
        )
    if index["counts"]["missing"]:
        lines.append("")
        lines.append(
            "缺失组合："
            + ", ".join(
                entry["id"] for entry in index["targets"] if entry["status"] == "missing"
            )
        )
    return "\n".join(lines) + "\n"


def render_summary(index: dict, archive: Path) -> str:
    counts = index["counts"]
    lines = [
        f"## Wheelhouse {index['mode']} 包（扁平 + 去重）",
        "",
        f"- 组合：**{counts['ok']}** 成功 / **{counts['partial']}** 不完整 / "
        f"**{counts['failed']}** 失败 / **{counts['missing']}** 缺失（共 {counts['planned']}）",
        f"- 当前文件：{index['total_files']} 个；本次新增：**{index['new_files']}** 个；"
        f"跳过已交付：{index['skipped_files']} 个",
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
