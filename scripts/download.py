#!/usr/bin/env python3
"""为单个目标平台下载 wheel（及可选 sdist）并生成离线安装材料。

native 目标：直接使用当前解释器执行 `pip download`，依赖标记、ABI、平台
都由真实的解释器决定，最可靠。

cross 目标：在相同 OS/架构的 runner 上用 `--platform/--abi/--python-version`
限定标签，用来生成老 glibc / musl / 指定 manylinux 下限的 wheelhouse。
"""

from __future__ import annotations

import argparse
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (  # noqa: E402
    GENERATOR,
    SCHEMA,
    append_summary,
    collect_artifacts,
    find_target,
    human_size,
    iter_requirement_lines,
    load_plan,
    load_requirement_lines,
    parse_artifact,
    requirement_is_active,
    requirement_name,
    run,
    sha256_file,
    utcnow,
    verify_wheel_zip,
    write_json,
    write_text,
)

HASH_OPTION_RE = re.compile(r"\s+--hash(?:=|\s+)\S+")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="下载单个目标的 Python wheelhouse")
    parser.add_argument("--plan", required=True)
    parser.add_argument("--target-id", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--index-url", default="")
    parser.add_argument(
        "--extra-index-url",
        action="append",
        default=[],
        help="可重复；也可以用逗号分隔",
    )
    parser.add_argument("--pip-args", default="")
    parser.add_argument("--summary", default="")
    parser.add_argument("--no-cache", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    plan = load_plan(Path(args.plan))
    target = find_target(plan, args.target_id)
    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)

    requirements_lines, requirements_file = materialize_requirements(plan, out)
    options = plan.get("options", {})
    allow_sdist_requested = bool(options.get("allow_sdist", True))
    on_error = options.get("on_error", "fail")

    warnings: list[str] = []
    errors: list[str] = []

    allow_sdist = allow_sdist_requested and target["mode"] == "native"
    if allow_sdist_requested and target["mode"] == "cross":
        warnings.append(
            "cross 模式必须使用 --only-binary=:all:，已忽略 allow_sdist；"
            "缺少 wheel 的包不会回退到源码包。"
        )

    work_root = Path(tempfile.mkdtemp(prefix="wheelhouse-", dir=str(out.parent)))
    try:
        artifacts = download_all(
            target=target,
            requirements_file=requirements_file,
            work_root=work_root,
            out=out,
            args=args,
            allow_sdist=allow_sdist,
            on_error=on_error,
            warnings=warnings,
            errors=errors,
        )
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    entries = [parse_artifact(path) for path in sorted(out.iterdir()) if path.is_file()]
    entries = [entry for entry in entries if entry["kind"] in {"wheel", "sdist"}]
    validate_entries(entries, target, out, warnings, errors)
    attach_hashes(out, entries)

    requested = requested_requirements(requirements_lines, target)
    missing = check_requested(requested, entries, warnings, errors)

    status = "ok"
    if errors:
        status = "partial" if on_error == "best-effort" else "failed"
    if not entries:
        status = "failed"
        errors.append("没有下载到任何 wheel/sdist")

    manifest = {
        "schema": SCHEMA,
        "generator": GENERATOR,
        "created_at": utcnow(),
        "status": status,
        "target": target,
        "host": host_info(),
        "requirements": {
            "source": plan["requirements"].get("source"),
            "file": plan["requirements"].get("file"),
            "inline": plan["requirements"].get("inline"),
        },
        "options": options,
        "requested": requested,
        "packages": summarize_packages(entries),
        "files": entries,
        "warnings": warnings,
        "errors": errors,
    }

    if entries:
        write_install_scripts(out, target, entries)
        write_readme(out, target, manifest)
        write_checksums(out, entries)
        write_lock(out, entries, target)
    write_json(out / "manifest.json", manifest)

    summary = render_summary(manifest)
    print(summary)
    append_summary(args.summary, summary)

    for warning in warnings:
        print(f"::warning::{warning}")
    for error in errors:
        print(f"::error::{error}")

    if status == "failed":
        return 1
    if on_error == "fail" and (errors or missing):
        return 1
    return 0


# --------------------------------------------------------------------------- #
# requirements
# --------------------------------------------------------------------------- #
def materialize_requirements(plan: dict[str, Any], out: Path) -> tuple[list[str], Path]:
    inline = plan["requirements"].get("inline")
    if inline:
        text = "\n".join(inline) + "\n"
        path = out / "requirements.in"
        write_text(path, "# 由 workflow 输入生成\n" + text)
        return list(iter_requirement_lines(text)), path

    source = Path(plan["requirements"]["file"])
    if not source.exists():
        raise SystemExit(f"requirements 文件不存在: {source}")
    text = source.read_text(encoding="utf-8")
    write_text(out / "requirements.in", text)
    return list(iter_requirement_lines(text)), source


def requested_requirements(lines: list[str], target: dict[str, Any]) -> list[dict[str, str]]:
    result = []
    for line in lines:
        name = requirement_name(line)
        if not name:
            continue
        if not requirement_is_active(line, target):
            continue
        result.append({"name": name, "line": line})
    return result


def check_requested(
    requested: list[dict[str, str]],
    entries: list[dict[str, Any]],
    warnings: list[str],
    errors: list[str],
) -> list[str]:
    present = {entry["name"] for entry in entries}
    missing = []
    for item in requested:
        if item["name"] in present:
            continue
        missing.append(item["name"])
        if ";" in item["line"]:
            warnings.append(
                f"顶层包 {item['name']} 未出现在下载结果中（requirements 里带环境标记，可能是预期行为）"
            )
        else:
            errors.append(f"顶层包 {item['name']} 未出现在下载结果中")
    return missing


# --------------------------------------------------------------------------- #
# 下载
# --------------------------------------------------------------------------- #
def download_all(
    *,
    target: dict[str, Any],
    requirements_file: Path,
    work_root: Path,
    out: Path,
    args: argparse.Namespace,
    allow_sdist: bool,
    on_error: str,
    warnings: list[str],
    errors: list[str],
) -> list[Path]:
    dest = work_root / "all"
    code = attempt(
        target=target,
        requirements_file=requirements_file,
        dest=dest,
        args=args,
        allow_sdist=False,
        label="binary-only",
    )
    if code == 0:
        merge_into(dest, out)
        return collect_artifacts(out)

    if allow_sdist:
        print("::warning::没有可用 wheel，按 allow_sdist=true 回退到源码包（可能需要构建依赖）")
        warnings.append("没有可用 wheel，已回退到 sdist；部分包在目标机器安装时需要编译。")
        dest2 = work_root / "all-sdist"
        code = attempt(
            target=target,
            requirements_file=requirements_file,
            dest=dest2,
            args=args,
            allow_sdist=True,
            label="with-sdist",
        )
        if code == 0:
            merge_into(dest2, out)
            return collect_artifacts(out)

    if on_error == "best-effort":
        print("::warning::整体解析失败，改为逐包下载（best-effort），依赖解析结果可能不完整")
        warnings.append("整体依赖解析失败，已退化为逐包下载；同一项目可能出现多个版本。")
        download_each(
            target=target,
            requirements_file=requirements_file,
            work_root=work_root,
            out=out,
            args=args,
            allow_sdist=allow_sdist,
            errors=errors,
        )
        return collect_artifacts(out)

    errors.append("pip download 失败（详见日志）")
    return []


def attempt(
    *,
    target: dict[str, Any],
    requirements_file: Path,
    dest: Path,
    args: argparse.Namespace,
    allow_sdist: bool,
    label: str,
) -> int:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    cmd = build_pip_command(target, requirements_file, dest, args, allow_sdist)
    print(f"::group::pip download ({label})")
    code = run(cmd)
    print("::endgroup::")
    if code != 0:
        print(f"::error::pip download 退出码 {code}")
    return code


def build_pip_command(
    target: dict[str, Any],
    requirements_file: Path,
    dest: Path,
    args: argparse.Namespace,
    allow_sdist: bool,
) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--dest",
        str(dest),
        "--disable-pip-version-check",
        "--progress-bar",
        "off",
        "--no-input",
        "--retries",
        "5",
        "--timeout",
        "60",
    ]
    if not allow_sdist:
        cmd.append("--only-binary=:all:")
    else:
        cmd.append("--prefer-binary")
    if args.no_cache:
        cmd.append("--no-cache-dir")

    if target["mode"] == "cross":
        cmd += [
            "--implementation",
            target["implementation"],
            "--python-version",
            target["python"],
            "--abi",
            target["abi"],
        ]
        for platform_tag in target["platforms"]:
            cmd += ["--platform", platform_tag]

    if args.index_url:
        cmd += ["--index-url", args.index_url]
    for url in normalize_urls(args.extra_index_url):
        cmd += ["--extra-index-url", url]
    if args.pip_args:
        cmd += shlex.split(args.pip_args)

    cmd += ["-r", str(requirements_file)]
    return cmd


def normalize_urls(values: list[str]) -> list[str]:
    result = []
    for value in values:
        for part in value.split(","):
            part = part.strip()
            if part:
                result.append(part)
    return result


def download_each(
    *,
    target: dict[str, Any],
    requirements_file: Path,
    work_root: Path,
    out: Path,
    args: argparse.Namespace,
    allow_sdist: bool,
    errors: list[str],
) -> None:
    lines = load_requirement_lines(requirements_file)
    specs = []
    for line in lines:
        if line.startswith("-"):
            continue
        if not requirement_is_active(line, target):
            continue
        cleaned = HASH_OPTION_RE.sub("", line).strip()
        if cleaned:
            specs.append(cleaned)

    if not specs:
        errors.append("没有可用于逐包下载的顶层 requirement")
        return

    for index, spec in enumerate(specs):
        name = requirement_name(spec) or f"package-{index}"
        package_dir = work_root / f"pkg-{index:03d}"
        package_dir.mkdir(parents=True, exist_ok=True)
        req = package_dir / "requirements.txt"
        write_text(req, spec + "\n")

        dest = package_dir / "binary"
        dest.mkdir(parents=True, exist_ok=True)
        print(f"::group::pip download {name}")
        code = run(build_pip_command(target, req, dest, args, False))
        if code != 0 and allow_sdist:
            print(f"::warning::{name}: 二进制下载失败，回退允许 sdist")
            dest = package_dir / "source"
            dest.mkdir(parents=True, exist_ok=True)
            code = run(build_pip_command(target, req, dest, args, True))
        print("::endgroup::")

        if code != 0:
            errors.append(f"{name}: 下载失败")
            continue
        merge_into(dest, out)


def merge_into(source: Path, out: Path) -> None:
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        if path.name in {"requirements.txt", "requirements.in"}:
            continue
        target = out / path.name
        if target.exists():
            if sha256_file(target) != sha256_file(path):
                print(f"::warning::同名文件内容不同，保留先下载的版本: {path.name}")
            continue
        shutil.move(str(path), str(target))


# --------------------------------------------------------------------------- #
# 校验与元数据
# --------------------------------------------------------------------------- #
def validate_entries(
    entries: list[dict[str, Any]],
    target: dict[str, Any],
    out: Path,
    warnings: list[str],
    errors: list[str],
) -> None:
    allowed = set(target.get("platforms", []))
    for entry in entries:
        if entry["kind"] == "wheel":
            ok, reason = verify_wheel_zip(out / entry["file"])
            if not ok:
                errors.append(f"{entry['file']}: {reason}")
        else:
            continue

        if allowed and entry["kind"] == "wheel":
            platforms = set(entry["platform_tags"])
            if "any" not in platforms and not (platforms & allowed):
                errors.append(
                    f"{entry['file']}: 平台标签 {sorted(platforms)} 不在目标允许集合 "
                    f"{sorted(allowed)} 中"
                )

    versions: dict[str, set[str]] = {}
    for entry in entries:
        versions.setdefault(entry["name"], set()).add(entry["version"])
    for name, found in versions.items():
        if len(found) > 1:
            warnings.append(f"{name} 同时存在多个版本: {', '.join(sorted(found))}")


def attach_hashes(out: Path, entries: list[dict[str, Any]]) -> None:
    for entry in entries:
        path = out / entry["file"]
        entry["size"] = path.stat().st_size
        entry["sha256"] = sha256_file(path)


def summarize_packages(entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    seen: dict[tuple[str, str], dict[str, str]] = {}
    for entry in entries:
        key = (entry["name"], entry["version"])
        if key not in seen:
            seen[key] = {
                "name": entry["name"],
                "version": entry["version"],
                "kind": entry["kind"],
            }
        elif entry["kind"] == "wheel":
            seen[key]["kind"] = "wheel"
    return [seen[key] for key in sorted(seen)]


def host_info() -> dict[str, str]:
    try:
        pip_version = subprocess.run(
            [sys.executable, "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    except Exception:  # noqa: BLE001
        pip_version = "unknown"
    return {
        "python": platform.python_version(),
        "python_executable": sys.executable,
        "pip": pip_version,
        "platform": platform.platform(),
        "machine": platform.machine(),
    }


# --------------------------------------------------------------------------- #
# 安装材料
# --------------------------------------------------------------------------- #
def write_lock(out: Path, entries: list[dict[str, Any]], target: dict[str, Any]) -> None:
    packages = summarize_packages(entries)
    lines = [
        f"# Resolved for {target['id']} (os={target['os']}, arch={target['arch']}, python={target['python']})",
        f"# Generated by {GENERATOR} at {utcnow()}",
    ]
    seen: set[str] = set()
    duplicates: list[str] = []
    for package in packages:
        if not package["version"]:
            continue
        if package["name"] in seen:
            duplicates.append(f"{package['name']}=={package['version']}")
            continue
        seen.add(package["name"])
        lines.append(f"{package['name']}=={package['version']}")
    if duplicates:
        lines.append("# WARNING: 同名包存在多个版本，以下版本未写入 lock：")
        lines.extend(f"#   {item}" for item in duplicates)
    write_text(out / "requirements.lock", "\n".join(lines) + "\n")


def write_install_scripts(out: Path, target: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    has_sdist = any(entry["kind"] == "sdist" for entry in entries)
    bash = f"""#!/usr/bin/env bash
# 离线安装 {target['id']} 的 wheelhouse
set -euo pipefail
cd "$(dirname "$0")"
PY="${{PYTHON:-python}}"
if ! command -v "$PY" >/dev/null 2>&1; then PY=python3; fi
ARGS=(--no-index --find-links . -r requirements.lock)
{"# 本目录包含源码包，安装时可能需要编译工具" if has_sdist else "ARGS+=(--only-binary=:all:)"}
exec "$PY" -m pip install "${{ARGS[@]}}"
"""
    write_text(out / "install.sh", bash, executable=True)

    powershell = f"""# 离线安装 {target['id']} 的 wheelhouse
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$py = if ($env:PYTHON) {{ $env:PYTHON }} else {{ "python" }}
$pipArgs = @("--no-index", "--find-links", ".", "-r", "requirements.lock")
{"# 本目录包含源码包，安装时可能需要编译工具" if has_sdist else '$pipArgs += "--only-binary=:all:"'}
& $py -m pip install @pipArgs
exit $LASTEXITCODE
"""
    write_text(out / "install.ps1", powershell)


def write_readme(out: Path, target: dict[str, Any], manifest: dict[str, Any]) -> None:
    packages = manifest["packages"]
    lines = [
        "Python wheelhouse",
        "=" * 40,
        f"target      : {target['id']}",
        f"os / arch   : {target['os']} / {target['arch']}",
        f"python      : {target['python']}",
        f"mode        : {target['mode']}",
        f"created     : {manifest['created_at']}",
        f"packages    : {len(packages)}",
        f"status      : {manifest['status']}",
        "",
        "安装：",
        "  Linux/macOS : bash install.sh",
        "  Windows     : powershell -ExecutionPolicy Bypass -File install.ps1",
        "",
        "或者手动：",
        "  python -m pip install --no-index --find-links . -r requirements.lock",
        "",
        "包列表：",
    ]
    for package in packages:
        lines.append(f"  - {package['name']}=={package['version']} ({package['kind']})")
    if manifest.get("warnings"):
        lines += ["", "警告："] + [f"  - {item}" for item in manifest["warnings"]]
    if manifest.get("errors"):
        lines += ["", "错误："] + [f"  - {item}" for item in manifest["errors"]]
    write_text(out / "README.txt", "\n".join(lines) + "\n")


def write_checksums(out: Path, entries: list[dict[str, Any]]) -> None:
    lines = [f"{entry['sha256']}  {entry['file']}" for entry in entries]
    write_text(out / "SHA256SUMS", "\n".join(lines) + "\n")


def render_summary(manifest: dict[str, Any]) -> str:
    target = manifest["target"]
    files = manifest["files"]
    total = sum(item["size"] for item in files)
    lines = [
        f"## {target['id']}",
        "",
        f"- 模式：`{target['mode']}`；Runner：`{target['runner']}`；"
        f"Python：`{target['python']}`",
        f"- 文件：{len(files)} 个，共 {human_size(total)}；状态：**{manifest['status']}**",
        f"- 包：{len(manifest['packages'])} 个",
    ]
    if manifest["packages"]:
        preview = ", ".join(
            f"{item['name']}=={item['version']}" for item in manifest["packages"][:25]
        )
        if len(manifest["packages"]) > 25:
            preview += f" …（共 {len(manifest['packages'])} 个）"
        lines.append(f"- 已解析：{preview}")
    if manifest["warnings"]:
        lines.append(f"- 警告：{len(manifest['warnings'])} 条（见日志）")
    if manifest["errors"]:
        lines.append(f"- 错误：{len(manifest['errors'])} 条（见日志）")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
