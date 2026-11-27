"""python-wheelhouse-action 共用工具。

只依赖标准库；如果环境里恰好有 packaging，则用它做 PEP 508 解析和
环境标记求值，否则自动退化为轻量正则实现。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

VERSION = "1.0.0"
SCHEMA = 1
GENERATOR = f"python-wheelhouse-action/{VERSION}"

WHEEL_SUFFIX = ".whl"
SDIST_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".zip")

try:  # pragma: no cover - 取决于运行环境
    from packaging.markers import default_environment as _default_marker_env
    from packaging.requirements import Requirement as _Requirement

    HAVE_PACKAGING = True
except Exception:  # noqa: BLE001
    HAVE_PACKAGING = False


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def human_size(num_bytes: int | float) -> str:
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TiB"


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=False)
        fh.write("\n")
    tmp.replace(path)


def write_text(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    if executable:
        try:
            path.chmod(path.stat().st_mode | 0o111)
        except OSError:
            pass


def rm_rf(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def py_tuple(version: str) -> tuple[int, int]:
    match = re.match(r"^(\d+)\.(\d+)", version)
    if not match:
        raise ValueError(f"无法解析 Python 版本: {version!r}")
    return int(match.group(1)), int(match.group(2))


def python_tag(version: str) -> str:
    """3.12 -> cp312；3.13t -> cp313t。"""
    return "cp" + version.replace(".", "")


def parse_list(text: str | None) -> list[str]:
    """支持 JSON 数组、逗号/空白分隔、换行分隔。"""
    if not text:
        return []
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        data = json.loads(stripped)
        if not isinstance(data, list):
            raise ValueError("期望 JSON 数组")
        return [str(item).strip() for item in data if str(item).strip()]
    return [item for item in re.split(r"[\s,]+", stripped) if item]


def append_summary(path: str | None, markdown: str) -> None:
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(markdown.rstrip() + "\n")
    except OSError as exc:  # pragma: no cover
        print(f"::warning::写入 job summary 失败: {exc}", file=sys.stderr)


def run(cmd: list[str], cwd: Path | None = None) -> int:
    printable = " ".join(_quote(part) for part in cmd)
    print(f"+ {printable}", flush=True)
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=False).returncode


def _quote(value: str) -> str:
    if not value or re.search(r"[\s\"'$`\\]", value):
        return "'" + value.replace("'", "'\\''") + "'"
    return value


# --------------------------------------------------------------------------- #
# 计划文件
# --------------------------------------------------------------------------- #
def load_plan(path: Path) -> dict[str, Any]:
    plan = read_json(path)
    if not isinstance(plan, dict) or plan.get("schema") != SCHEMA:
        raise SystemExit(f"{path}: 不是受支持的 plan.json（schema != {SCHEMA}）")
    if not plan.get("targets"):
        raise SystemExit(f"{path}: plan 中没有任何目标")
    return plan


def find_target(plan: dict[str, Any], target_id: str) -> dict[str, Any]:
    for target in plan["targets"]:
        if target["id"] == target_id:
            return target
    available = ", ".join(t["id"] for t in plan["targets"])
    raise SystemExit(f"plan 中没有目标 {target_id!r}；可用目标: {available}")


# --------------------------------------------------------------------------- #
# requirements / 环境标记
# --------------------------------------------------------------------------- #
def iter_requirement_lines(text: str) -> Iterator[str]:
    """合并反斜杠续行，跳过空行和整行注释。"""
    buffer = ""
    for raw in text.splitlines():
        line = raw.rstrip()
        if not buffer and (not line.strip() or line.lstrip().startswith("#")):
            continue
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        yield (buffer + line).strip()
        buffer = ""
    if buffer.strip():
        yield buffer.strip()


def strip_inline_comment(line: str) -> str:
    return re.sub(r"\s+#.*$", "", line).strip()


def requirement_name(line: str) -> str | None:
    """尽力从一行 requirements 里取项目名；选项/URL 返回 None。"""
    candidate = strip_inline_comment(line)
    if not candidate or candidate.startswith("-"):
        return None
    if re.match(r"^(https?://|git\+|file:|\.{1,2}/|/)", candidate):
        return None
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", candidate)
    if not match:
        return None
    return normalize_name(match.group(1))


def marker_environment(target: dict[str, Any]) -> dict[str, str]:
    if HAVE_PACKAGING:
        env = dict(_default_marker_env())
    else:  # pragma: no cover
        env = {
            "implementation_name": "cpython",
            "implementation_version": "0",
            "os_name": "posix",
            "platform_machine": "x86_64",
            "platform_release": "",
            "platform_system": "Linux",
            "platform_version": "",
            "python_full_version": "3.12.0",
            "platform_python_implementation": "CPython",
            "python_version": "3.12",
            "sys_platform": "linux",
        }

    os_name = target["os"]
    arch = target["arch"]
    version = target["python"]
    major_minor = ".".join(version.split(".")[:2])

    sys_platform = {"windows": "win32", "macos": "darwin"}.get(os_name, "linux")
    platform_system = {"windows": "Windows", "macos": "Darwin"}.get(os_name, "Linux")
    machine = {
        "x86_64": "x86_64",
        "amd64": "AMD64",
        "arm64": "arm64",
        "aarch64": "aarch64",
        "x86": "x86",
    }.get(arch, arch)

    env.update(
        {
            "python_version": major_minor,
            "python_full_version": f"{major_minor}.0",
            "sys_platform": sys_platform,
            "os_name": "nt" if os_name == "windows" else "posix",
            "platform_system": platform_system,
            "platform_machine": machine,
            "implementation_name": "cpython",
            "platform_python_implementation": "CPython",
        }
    )
    return env


def requirement_is_active(line: str, target: dict[str, Any]) -> bool:
    """判断一行 requirement 的环境标记在目标平台上是否为真。"""
    candidate = strip_inline_comment(line)
    if ";" not in candidate or not HAVE_PACKAGING:
        return True
    try:
        requirement = _Requirement(candidate)
        if requirement.marker is None:
            return True
        return bool(requirement.marker.evaluate(marker_environment(target)))
    except Exception:  # noqa: BLE001 - 解析失败时宁可保留
        return True


def load_requirement_lines(path: Path) -> list[str]:
    if not path.exists():
        raise SystemExit(f"requirements 文件不存在: {path}")
    lines = list(iter_requirement_lines(path.read_text(encoding="utf-8")))
    real = [line for line in lines if not line.startswith("-")]
    if not real:
        raise SystemExit(f"requirements 文件里没有任何包: {path}")
    return lines


# --------------------------------------------------------------------------- #
# wheel / sdist 文件名解析
# --------------------------------------------------------------------------- #
def parse_artifact(path: Path) -> dict[str, Any]:
    filename = path.name
    if filename.endswith(WHEEL_SUFFIX):
        stem = filename[: -len(WHEEL_SUFFIX)]
        parts = stem.split("-")
        if len(parts) < 5:
            return _unknown_artifact(filename)
        dist, version = parts[0], parts[1]
        build = "-".join(parts[2:-3]) or None
        py_tags = parts[-3].split(".")
        abi_tags = parts[-2].split(".")
        platform_tags = parts[-1].split(".")
        return {
            "file": filename,
            "kind": "wheel",
            "name": normalize_name(dist),
            "display_name": dist,
            "version": version,
            "build": build,
            "python_tags": py_tags,
            "abi_tags": abi_tags,
            "platform_tags": platform_tags,
        }

    for suffix in sorted(SDIST_SUFFIXES, key=len, reverse=True):
        if filename.endswith(suffix):
            stem = filename[: -len(suffix)]
            if "-" in stem:
                dist, version = stem.rsplit("-", 1)
            else:
                dist, version = stem, ""
            return {
                "file": filename,
                "kind": "sdist",
                "name": normalize_name(dist),
                "display_name": dist,
                "version": version,
                "build": None,
                "python_tags": [],
                "abi_tags": [],
                "platform_tags": [],
            }
    return _unknown_artifact(filename)


def _unknown_artifact(filename: str) -> dict[str, Any]:
    return {
        "file": filename,
        "kind": "unknown",
        "name": normalize_name(filename),
        "display_name": filename,
        "version": "",
        "build": None,
        "python_tags": [],
        "abi_tags": [],
        "platform_tags": [],
    }


def collect_artifacts(directory: Path) -> list[Path]:
    result = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        name = path.name.lower()
        if name.endswith(WHEEL_SUFFIX) or name.endswith(SDIST_SUFFIXES):
            result.append(path)
    return result


def verify_wheel_zip(path: Path) -> tuple[bool, str]:
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
        if not any(name.endswith(".dist-info/WHEEL") for name in names):
            return False, "缺少 .dist-info/WHEEL"
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"不是有效的 wheel/zip: {exc}"


# --------------------------------------------------------------------------- #
# 归档
# --------------------------------------------------------------------------- #
def create_archive(source_dir: Path, archive_path: Path, fmt: str, arc_root: str = "") -> None:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = archive_path.with_name(archive_path.name + ".tmp")
    files = sorted(p for p in source_dir.rglob("*") if p.is_file())
    prefix = f"{arc_root}/" if arc_root else ""

    if fmt == "zip":
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for path in files:
                arcname = f"{prefix}{path.relative_to(source_dir).as_posix()}"
                zf.write(path, arcname)
    elif fmt == "tar.gz":
        with tarfile.open(tmp, "w:gz", compresslevel=6) as tf:
            for path in files:
                arcname = f"{prefix}{path.relative_to(source_dir).as_posix()}"
                tf.add(path, arcname=arcname, recursive=False)
    else:
        raise ValueError(f"不支持的归档格式: {fmt}")

    tmp.replace(archive_path)
