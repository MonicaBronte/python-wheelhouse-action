#!/usr/bin/env python3
"""按固定范围展开构建矩阵：python_versions × platforms。

每个组合一个 job。linux arm64 的 3.8–3.10 没有 setup-python 官方构建，
这些组合自动走 manylinux2014_aarch64 容器里的原生 Python。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (  # noqa: E402
    GENERATOR,
    SCHEMA,
    load_requirement_lines,
    parse_list,
    py_tuple,
    python_tag,
    utcnow,
    write_json,
)

MAX_JOBS = 256
MANYLINUX_IMAGE = "quay.io/pypa/manylinux2014_aarch64"
PY38_IMAGE = "python:3.8-bullseye"

# (os, 规范化后的 arch) -> (默认 runner, 默认 setup-python architecture)
RUNNER_DEFAULTS: dict[tuple[str, str], tuple[str, str]] = {
    ("linux", "x86_64"): ("ubuntu-22.04", "x64"),
    ("linux", "aarch64"): ("ubuntu-24.04-arm", "arm64"),
    ("windows", "amd64"): ("windows-2022", "x64"),
    ("windows", "arm64"): ("windows-11-arm", "arm64"),
    ("windows", "x86"): ("windows-2022", "x86"),
    ("macos", "arm64"): ("macos-15", "arm64"),
    ("macos", "x86_64"): ("macos-15-intel", "x64"),
}

OS_ALIASES = {
    "linux": "linux",
    "windows": "windows",
    "win": "windows",
    "macos": "macos",
    "mac": "macos",
    "darwin": "macos",
}

ARCH_ALIASES = {
    "linux": {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
        "x86": "x86",
        "i386": "x86",
    },
    "windows": {
        "x86_64": "amd64",
        "amd64": "amd64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "x86": "x86",
        "i386": "x86",
    },
    "macos": {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
    },
}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="展开 Python wheelhouse 构建矩阵")
    parser.add_argument("--config", default="config/wheelhouse.yml")
    parser.add_argument("--packages", default="", help="JSON 数组 / 每行一个 / 单个 spec；优先于文件")
    parser.add_argument("--requirements-file", default="requirements.txt")
    parser.add_argument("--only", default="", help="只构建指定 id 或平台名，逗号分隔；留空=全部")
    parser.add_argument("--format", default="", choices=["", "zip", "tar.gz"])
    parser.add_argument("--allow-sdist", default="true", help="true/false")
    parser.add_argument("--on-error", default="fail", choices=["fail", "best-effort"])
    parser.add_argument("--out", default="plan.json")
    parser.add_argument("--github-output", default="")
    parser.add_argument("--summary", default="")
    parser.add_argument("--list-platforms", action="store_true")
    return parser.parse_args(argv)


def str2bool(value: str) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    catalog = load_catalog(Path(args.config))

    versions = normalize_versions(catalog.get("python_versions"))
    platforms = normalize_platforms(catalog.get("platforms"))
    if args.list_platforms:
        print_platforms(platforms)
        return 0

    entries = build_matrix(versions, platforms)
    entries = filter_entries(entries, args.only)
    if not entries:
        raise SystemExit("没有可构建的组合，请检查 python_versions / platforms / --only")
    if len(entries) > MAX_JOBS:
        raise SystemExit(
            f"组合数 {len(entries)} 超过 GitHub Actions 单次 {MAX_JOBS} 个 job 的上限"
        )

    requirements = resolve_requirements(args)
    fmt = args.format or str(catalog.get("format") or "zip")
    if fmt not in {"zip", "tar.gz"}:
        raise SystemExit(f"不支持的格式: {fmt}")

    plan = {
        "schema": SCHEMA,
        "generator": GENERATOR,
        "created_at": utcnow(),
        "requirements": requirements,
        "options": {
            "format": fmt,
            "allow_sdist": str2bool(args.allow_sdist),
            "on_error": args.on_error,
        },
        "meta": {
            "config": str(args.config),
            "python_versions": versions,
            "platforms": list(platforms),
        },
        "targets": entries,
    }

    out = Path(args.out)
    write_json(out, plan)

    summary = render_summary(plan)
    print(summary)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(summary + "\n")

    if args.github_output:
        matrix_entries = [
            {key: value for key, value in entry.items() if key != "platforms"}
            for entry in entries
        ]
        matrix = json.dumps(matrix_entries, ensure_ascii=False, separators=(",", ":"))
        lines = [
            f"matrix={matrix}",
            f"count={len(entries)}",
            f"format={fmt}",
            f"plan_path={out.as_posix()}",
        ]
        with open(args.github_output, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")

    return 0


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def resolve_requirements(args: argparse.Namespace) -> dict[str, Any]:
    inline_text = (args.packages or "").strip()
    if inline_text:
        if inline_text.startswith("["):
            data = json.loads(inline_text)
            if not isinstance(data, list):
                raise SystemExit("--packages 的 JSON 必须是数组")
            packages = [str(item).strip() for item in data if str(item).strip()]
        else:
            packages = [
                line.strip()
                for line in inline_text.splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
        if not packages:
            raise SystemExit("--packages 没有解析出任何包")
        return {"source": "input", "inline": packages}

    path = Path(args.requirements_file or "requirements.txt")
    load_requirement_lines(path)  # 校验存在且非空
    return {"source": "file", "file": path.as_posix()}


def load_catalog(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"配置文件不存在: {path}")
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yml", ".yaml"}:
        try:
            import yaml
        except ImportError:  # pragma: no cover
            raise SystemExit(
                "读取 YAML 配置需要 PyYAML：python -m pip install 'pyyaml>=6,<7'"
            )
        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: 顶层结构必须是 mapping")
    if data.get("schema", SCHEMA) != SCHEMA:
        raise SystemExit(f"{path}: schema 必须为 {SCHEMA}")
    return data


def normalize_versions(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise SystemExit("config 里必须提供非空的 python_versions 列表")
    result: list[str] = []
    for item in value:
        version = str(item).strip()
        if not re.match(r"^\d+\.\d+t?$", version):
            raise SystemExit(f"python_versions 里的版本无法识别: {version!r}（示例: 3.8、3.12）")
        if version not in result:
            result.append(version)
    return result


def normalize_platforms(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict) or not value:
        raise SystemExit("config 里必须提供非空的 platforms mapping")
    result: dict[str, dict[str, Any]] = {}
    for name, spec in value.items():
        if not isinstance(spec, dict):
            raise SystemExit(f"platforms.{name} 必须是 mapping")
        os_name = normalize_os(spec.get("os"), name)
        arch = normalize_arch(os_name, spec.get("arch"), name)
        default_runner, default_python_arch = RUNNER_DEFAULTS.get((os_name, arch), (None, None))
        runner = str(spec.get("runner") or default_runner or "").strip()
        python_arch = str(spec.get("python_arch") or default_python_arch or "").strip()
        if not runner or not python_arch:
            raise SystemExit(
                f"platforms.{name} 无法推断 runner/python_arch，请显式提供（os={os_name}, arch={arch}）"
            )

        result[name] = {
            "name": name,
            "os": os_name,
            "arch": arch,
            "runner": runner,
            "python_arch": python_arch,
        }
    return result


def normalize_os(value: Any, name: str) -> str:
    raw = str(value or "").strip().lower()
    if raw not in OS_ALIASES:
        raise SystemExit(f"platforms.{name}.os 无法识别: {value!r}（linux/windows/macos）")
    return OS_ALIASES[raw]


def normalize_arch(os_name: str, value: Any, name: str) -> str:
    raw = str(value or "").strip().lower()
    mapping = ARCH_ALIASES.get(os_name, {})
    if raw not in mapping:
        allowed = ", ".join(sorted(mapping))
        raise SystemExit(
            f"platforms.{name}.arch 无法识别: {value!r}（{os_name} 可用: {allowed}）"
        )
    return mapping[raw]


def build_matrix(
    versions: list[str],
    platforms: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for platform_name, platform in platforms.items():
        for version in versions:
            use_container = needs_container(version, platform)
            container_image = ""
            python_bin = ""
            if use_container:
                container_image, python_bin = container_spec(version)
            if use_container and version.endswith("t"):
                raise SystemExit(
                    f"{platform_name} / {version}: 容器模式不支持 free-threaded"
                )
            entry = {
                "id": f"{platform_name}-{python_tag(version)}",
                "name": platform_name,
                "platform": platform_name,
                "mode": "native",
                "runtime": "container" if use_container else "native",
                "os": platform["os"],
                "arch": platform["arch"],
                "runner": platform["runner"],
                "python": version,
                "setup_python": "3.12" if use_container else version,
                "python_arch": platform["python_arch"],
                "implementation": "cp",
                "abi": python_tag(version),
                "platforms": [],
                "container": container_image if use_container else "",
                "python_bin": python_bin if use_container else "",
            }
            entries.append(entry)
    return entries


def needs_container(version: str, platform: dict[str, Any]) -> bool:
    # setup-python 没有 linux arm64 的 3.8–3.10 官方构建；
    # 用 manylinux2014_aarch64 里的原生 CPython 补上，环境标记仍然正确。
    return (
        platform["os"] == "linux"
        and platform["arch"] == "aarch64"
        and py_tuple(version) < (3, 11)
    )


def container_spec(version: str) -> tuple[str, str]:
    # 3.8 已从 manylinux2014 最新镜像中移除，改用官方 Python arm64 镜像
    if version == "3.8":
        return PY38_IMAGE, "/usr/local/bin/python"
    digits = version.replace(".", "")
    return MANYLINUX_IMAGE, f"/opt/python/cp{digits}-cp{digits}/bin/python"


def filter_entries(entries: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    if not text.strip():
        return entries
    wanted = parse_list(text)
    result: list[dict[str, Any]] = []
    for item in wanted:
        matches = [
            entry
            for entry in entries
            if item == entry["id"] or item == entry["platform"]
        ]
        if not matches:
            available = ", ".join(entry["id"] for entry in entries)
            raise SystemExit(f"没有组合或平台 {item!r}；可用 id: {available}")
        for entry in matches:
            if entry not in result:
                result.append(entry)
    return result


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def print_platforms(platforms: dict[str, dict[str, Any]]) -> None:
    print(f"{'platform':20} {'os/arch':16} {'runner':18} container")
    for name, platform in platforms.items():
        print(
            f"{name:20} {platform['os'] + '/' + platform['arch']:16} "
            f"{platform['runner']:18} {platform['container'] or '-'}"
        )


def render_summary(plan: dict[str, Any]) -> str:
    requirements = plan["requirements"]
    if requirements.get("inline"):
        package_text = ", ".join(f"`{item}`" for item in requirements["inline"])
    else:
        package_text = f"`{requirements['file']}`"

    targets = plan["targets"]
    lines = [
        "## Wheelhouse 构建计划",
        "",
        f"- 包：{package_text}",
        f"- Python：{', '.join(plan['meta']['python_versions'])}",
        f"- 平台：{', '.join(plan['meta']['platforms'])}",
        f"- job：**{len(targets)}** 个",
        f"- 格式：`{plan['options']['format']}`；允许 sdist：`{plan['options']['allow_sdist']}`；"
        f"失败策略：`{plan['options']['on_error']}`",
        "",
        "| ID | Python | OS/架构 | 运行方式 | Runner |",
        "| --- | --- | --- | --- | --- |",
    ]
    for entry in targets:
        runtime = "container" if entry["runtime"] == "container" else "native"
        lines.append(
            f"| `{entry['id']}` | {entry['python']} | {entry['os']}/{entry['arch']} | "
            f"{runtime} | `{entry['runner']}` |"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
