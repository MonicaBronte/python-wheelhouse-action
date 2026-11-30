# Python Wheelhouse Action

只维护一份「要装的包」清单和一份固定范围（Python 版本 + 平台），按
`python_versions × platforms` 全量展开，每个组合一个 job，下载 wheel（含依赖）
并打包成离线 wheelhouse。当前默认范围：**3.8–3.12 × Linux amd64/arm64 + Windows
amd64 = 15 个 job**。

适合这些场景：

- 内网/离线机器需要 `pip install`，但目标机不能访问 PyPI；
- 默认覆盖 Linux amd64、Linux arm64、Windows amd64 的 Python 3.8–3.12；
- 需要 macOS 或 Windows arm64 时，再往 `platforms` 里加平台；
- 不想在本地开一堆虚拟机，借用 GitHub 的 matrix 一次性产出所有组合。

> 它不是 `cibuildwheel`：cibuildwheel 负责「从源码编译 wheel」，本项目负责
> 「把 PyPI 上已经发布的 wheel 按目标平台正确挑出来并离线打包」。

---

## 1. 快速开始

1. 把本目录提交到一个 GitHub 仓库（公开仓库使用 arm64 runner 免费）。
2. 编辑 [`requirements.txt`](requirements.txt)，一行一个包，支持 PEP 508：

   ```text
   numpy==2.1.0
   requests>=2.32,<3
   pandas; python_version >= "3.10"
   ```

3. 提交后会自动触发：`requirements.txt` 或
   [`config/wheelhouse.yml`](config/wheelhouse.yml) 变化时，
   [`on-requirements.yml`](.github/workflows/on-requirements.yml) 会调用主 workflow。
   也可以打开 **Actions → python-wheelhouse → Run workflow** 手动运行，临时在
   `packages` 里填包名。
4. 运行结束后下载 artifact：

   - `python-wheelhouse-delta-<run_id>.zip`：默认**增量包**，只含 state 中未交付的文件；
   - `python-wheelhouse-full-<run_id>.zip`：`mode=full` 时的全量包；
   - `target-<id>`：每个组合的中间 artifact，例如 `target-linux-amd64-cp312`，
     只用于 workflow 内部汇总，不是最终交付。

如果只想在 UI 里临时指定包，`packages` 输入填 JSON 数组即可：

```json
["numpy==2.1.0", "requests==2.32.3"]
```

---

## 2. 工作原理

```text
requirements.txt / packages 输入
              │
        scripts/plan.py          展开组合，校验版本范围，生成 plan.json + matrix
              │
   ┌──────────┴───────────┐
   ▼                      ▼
native 组合            容器组合
真实解释器              arm64 3.8–3.10：manylinux 容器里的真 arm64 CPython
   │                      │
   └──────────┬───────────┘
              ▼
     scripts/download.py        pip download -> wheelhouse 目录 + manifest/lock/安装脚本
              ▼
     scripts/bundle.py          合并所有组合、同名去重，打成一个扁平压缩包
```

- **native**：`pip download` 直接运行在目标 OS/架构的 runner 上，由真实解释器决定
  ABI、平台标签和依赖标记，最可靠。
- **容器**：只用于 linux arm64 的 3.8–3.10（setup-python 没有这些官方构建）。
  在 `manylinux2014_aarch64` 容器里执行 `pip download`，解释器仍是真 arm64，
  环境标记与目标一致；打包、上传仍在 runner 上完成。

---

## 3. 输入参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `packages` | 空 | JSON 数组或每行一个包；非空时**覆盖** `requirements_file` |
| `requirements_file` | `requirements.txt` | 仓库内路径；支持注释、环境标记、`-r`/`-c` 等 pip 语法 |
| `only` | 全部 | 只构建指定组合：`id` 或平台名，逗号分隔；例如 `linux-amd64-cp312` |
| `format` | YAML 的 `format` | `zip` 或 `tar.gz`；留空用 YAML 默认 |
| `allow_sdist` | `true` | 先只下 wheel；失败后是否回退 `.tar.gz`/`.zip` 源码包 |
| `on_error` | `fail` | `fail`：任一组合失败则 workflow 失败；`best-effort`：逐包下载，尽量产出 |
| `mode` | `delta` | `delta` 只打包 state 中未交付的文件；`full` 打全量并重置 state |
| `update_state` | `true` | 上传成功后是否把 `.wheelhouse/state.json` 自动提交回仓库 |
| `index_url` | 空（PyPI） | 主索引；国内可填 `https://pypi.tuna.tsinghua.edu.cn/simple` |
| `extra_index_url` | 空 | 额外索引，逗号分隔 |
| `pip_args` | 空 | 透传给 `pip download` 的参数，例如 `--pre`、`--proxy ...` |
| `cache` | `false` | 跨 workflow 缓存 pip 下载；会占仓库 cache 配额 |
| `retention_days` | `14` | artifact 保留天数 |
| `max_parallel` | `10` | 最大并行 job 数 |
| `timeout_minutes` | `60` | 单 job 超时 |

被其它 workflow 复用时：

```yaml
jobs:
  wheelhouse:
    uses: ./.github/workflows/wheelhouse.yml
    with:
      requirements_file: requirements-prod.txt
      only: 'linux-amd64-cp312,linux-arm64-cp312'
      format: 'tar.gz'
    permissions:
      contents: read
```

> 注意：reusable workflow 里的 `actions/checkout` 检出的仍是**调用方仓库**，
> 因此 `scripts/`、`config/`、`requirements.txt` 必须和 workflow 在同一个仓库。
> 想跨仓库复用，请把整个目录复制过去，或在调用方额外 checkout 工具仓库并调整脚本路径。

---

## 4. 范围配置

### 4.1 `config/wheelhouse.yml`

`python_versions` × `platforms` 全量展开，5 个版本 × 3 个平台 = **15 个 job**：

```yaml
python_versions: ["3.8", "3.9", "3.10", "3.11", "3.12"]

platforms:
  linux-amd64:
    os: linux
    arch: amd64
  linux-arm64:
    os: linux
    arch: arm64
  windows-amd64:
    os: windows
    arch: amd64
```

`runner` 和 `python_arch` 会自动推断。需要特别说明的是 **Linux arm64 的 3.8–3.10**：
`actions/setup-python` 没有这些版本的官方 arm64 构建，所以 `plan.py` 会自动改用
`manylinux2014_aarch64` 容器里的 `/opt/python/cpXX-cpXX/bin/python`，**YAML 里不用写
任何额外字段**。容器里的解释器仍然是真 arm64，`python_version` /
`platform_machine` 标记正确；3.11/3.12 则直接使用 setup-python 的原生 arm64 构建。

### 4.2 字段

| 字段 | 说明 |
| --- | --- |
| `python_versions` | 版本列表，如 `["3.8", ..., "3.12"]`；也支持 `3.13t` |
| `platforms.<name>.os` / `arch` | 目标平台，如 `linux` + `amd64` |
| `platforms.<name>.runner` / `python_arch` | 可选，默认按 os/arch 推断 |
| `format` | `zip` 或 `tar.gz` |

### 4.3 增删范围 / 只跑部分

- 只保留 3.11/3.12：从 `python_versions` 删掉 3.8–3.10。
- 只跑 Linux：删掉 `windows-amd64`。
- 加 macOS arm64：复制一个 platform 块；注意 macOS arm64 只有 3.11+ 的官方构建，需相应调整 `python_versions`。
- 临时只跑一个组合：手动运行 workflow 时 `only` 填 `linux-amd64-cp312`；
  也可以填平台名 `linux-arm64`，跑该平台的全部版本。

runner 对照：

| os/arch | 默认 runner |
| --- | --- |
| linux amd64 | `ubuntu-22.04` |
| linux arm64 | `ubuntu-24.04-arm` |
| windows amd64 | `windows-2022` |
| windows arm64 | `windows-11-arm` |
| windows x86 | `windows-2022` |
| macos arm64 | `macos-15` |
| macos x86_64 | `macos-15-intel` |

不写进 `python_versions` / `platforms` 的组合不会下载。

## 5. 产物：delta / full 扁平压缩包

最终 artifact 是一个压缩包：

- 默认 `mode=delta`：`python-wheelhouse-delta-<run_id>.zip`，只包含 **state 里没有的** wheel/sdist；
- 手动 `mode=full`：`python-wheelhouse-full-<run_id>.zip`，包含当前全量。

两者解压后都**没有子目录**，所有文件在同一层。

### 5.1 增量逻辑

`.wheelhouse/state.json` 由 workflow 自动提交，记录已交付的 `文件名 -> sha256`：

```json
{"schema": 1, "files": {"idna-3.10-py3-none-any.whl": "sha256..."}}
```

每次构建：

1. 照常下载全部依赖；
2. 计算每个文件的 sha256；
3. state 中同名同 hash → **不放进 delta**；
4. 新文件 → 放进 delta；
5. 上传成功后，把新增文件写回 state 并提交回仓库。

所以：

- 第一次 state 为空，delta 实际上就是全量；
- 依赖没变时，delta 只有 `index.json`、lock、manifest、install 等元数据，通常几 KB；
- 只升级一个包时，delta 里只有这个包的新 wheel。

### 5.2 压缩包内容

delta 示例：

```text
idna-3.10-py3-none-any.whl        # 本次新增才出现
uwsgi-2.0.28.tar.gz               # 本次新增才出现
requirements-linux-amd64-cp311.in
requirements-linux-amd64-cp311.lock
manifest-linux-amd64-cp311.json
install-linux-amd64-cp311.sh
install-linux-amd64-cp311.ps1
...
index.json
state.json
README.txt
SHA256SUMS
```

- wheels/sdists 只含新增；
- lock/manifest/install 每次都是最新版，方便覆盖；
- `index.json` 描述当前完整 pool，已交付但本次跳过的文件标记 `included: false`；
- `state.json` 是本次更新后的累计清单，内网可以导入 SQLite。

`SHA256SUMS` 覆盖本次压缩包内所有文件。

### 5.3 内网合并

```bash
unzip -o python-wheelhouse-delta-<run_id>.zip -d /path/to/mirror
```

同名文件覆盖，旧文件保留。`index.json` 可以用来校验当前 mirror 是否完整。

### 5.4 全量恢复

如果内网 mirror 为空、state 丢失，或漏掉了某个 delta：

```text
Actions -> python-wheelhouse -> Run workflow -> mode = full
```

full 会包含当前全量文件，并把 `state.json` 重置为当前文件集合。建议定期留一个 full 基线。

### 5.5 安装

```bash
# Linux
bash install-linux-amd64-cp312.sh

# Windows
powershell -ExecutionPolicy Bypass -File .\install-windows-amd64-cp312.ps1

# 或者手动
python -m pip install --no-index --find-links . -r requirements-linux-amd64-cp312.lock
```

> state 自动提交要求 workflow 有 `contents: write` 权限；如果 main 有分支保护，
> 需要允许 GitHub Actions 推送，否则上传后的 state 提交会失败。

## 6. 关键设计说明

### 6.1 native 与容器

默认 15 个组合都是 native：在目标 OS/架构上跑真实解释器，ABI、平台标签、依赖标记最准。

Linux arm64 的 3.8–3.10 是唯一例外：`actions/setup-python` 没有官方 arm64 构建，
所以这些组合用 `manylinux2014_aarch64` 容器里的原生 CPython。它仍然是真 arm64
解释器，`python_version` / `platform_machine` 标记正确；容器只包住 `pip download`
这一步，打包和上传仍在 runner 上。

### 6.2 glibc 下限

native `linux-amd64` 在 `ubuntu-22.04` 上跑，pip 可能选到 `manylinux_2_35` 的 wheel；
目标机更老时，需要额外扩展 manylinux cross 支持（当前范围配置未内置）。

### 6.3 Python 版本、3.13t、PyPy

- 版本列表来自 `python_versions`，默认 3.8–3.12；要加 3.13 就加一行。
- 自由线程可写 `3.13t`；容器模式不支持，plan 会报错。
- PyPy 未内置；需要时扩展配置和 `plan.py`。

### 6.4 没有 wheel 时会怎样

默认 `allow_sdist=true`，`download.py` 的顺序是：

1. 先执行 `pip download --only-binary=:all:`，只接受 wheel；
2. 如果没有可用 wheel，去掉 `--only-binary` 并加 `--prefer-binary` 重试，允许下载
   `.tar.gz` / `.zip` 源码包；
3. sdist 需要先构建 metadata 才能解析依赖；如果缺编译工具或构建依赖，这一步会失败，
   该组合标记为失败（`best-effort` 下会逐包继续）。

`allow_sdist=false` 时只下 wheel，缺 wheel 直接失败。最终压缩包里的 sdist 同样在
根目录，和 wheel 一起扁平存放、按文件名去重。

### 6.5 失败策略

- `on_error=fail`（默认）：任一组合下载失败 → 该 job 失败 → 最终汇总把组合标为
  `missing`，workflow 失败。产物仍会尽量上传（`if: always()`），方便排查。
- `on_error=best-effort`：整体解析失败时退化为**逐包下载**，能下多少下多少；同名包出现
  多个版本会给出 warning。适合「先跑通大部分、缺的再单独处理」。

### 6.6 关于 hash 与可复现

- `manifest.json` 记录每个文件的 sha256，`SHA256SUMS` 提供整体校验。
- `requirements.lock` 只是**版本锁定**，不是 `--require-hashes` 锁；因为 pip 的
  `--report` 在部分发行版被裁剪，本项目改为从 wheel 文件名反解版本。
- 需要完全可复现时，建议在 `requirements.txt` 里写死 `==` 版本，并用
  `manifest.json` 的 sha256 做二次校验。

---

## 7. 本地使用

脚本本身只依赖标准库；读取 YAML 配置需要 PyYAML（workflow 的 plan job 会自动安装）。可以在本机复现 CI 的任意一步：

```bash
# YAML 配置解析需要 PyYAML（workflow 的 plan job 会自动装）
python3 -m pip install "pyyaml>=6,<7"

# 1) 生成计划（只选一个组合）
python3 scripts/plan.py \
  --config config/wheelhouse.yml \
  --requirements-file requirements.txt \
  --only linux-amd64-cp312 \
  --out plan.json

# 2) 下载：native 组合要用与组合一致的 Python 解释器
python3.12 scripts/download.py \
  --plan plan.json \
  --target-id linux-amd64-cp312 \
  --out out/linux-amd64-cp312

# 3) 本地产物在 out/linux-amd64-cp312/，所有 wheel 和元数据同层
#    需要压缩时自己 zip -r 即可；CI 里由 bundle.py 统一合并去重

# 4) 查看配置里的平台
python3 scripts/plan.py --config config/wheelhouse.yml --list-platforms
```

如果只是给**当前机器**准备离线包，不需要本项目的 workflow：

```bash
pip download -r requirements.txt -d wheelhouse --only-binary=:all:
```

---

## 8. 常见问题

**Q：改了 `requirements.txt` 为什么没有自动运行？**
A：push 触发在 [`on-requirements.yml`](.github/workflows/on-requirements.yml) 里，只匹配
`requirements.txt` 和 `config/wheelhouse.yml`，且必须是推到远端的提交；确认仓库已启用
Actions、对应分支上存在该 workflow。也可以在 Actions 页面手动 Run workflow。注意一次 push 会跑 YAML 里的全部组合（默认 15 个 job）；想省额度，先删 `python_versions`
里的版本或 `platforms` 里的平台。

**Q：某个包在 arm64 上没有 wheel，整个组合都失败了？**
A：用 `on_error=best-effort` 先把其它包下下来；或对该包单独走 native + `allow_sdist=true`，
此时会下载 sdist，目标机安装时需要编译工具链。

**Q：为什么 Linux arm64 的 job 一直 pending/失败？**
A：`ubuntu-24.04-arm`、`windows-11-arm` 属于 GitHub 的 arm64 runner，公开仓库免费；
私有仓库可能不可用或按更高倍率计费。此时从 `platforms` 删掉 `linux-arm64`（或只用 `only` 跑其它组合），
或改用 self-hosted arm64 runner。

**Q：为什么 Linux arm64 的 3.8–3.10 要用 Docker？**
A：`actions/setup-python` 没有这三个版本的官方 arm64 构建。配置里用
`quay.io/pypa/manylinux2014_aarch64` 镜像里的 `/opt/python/cp38-cp38` 等原生
CPython，解释器仍是真 arm64，环境标记正确；容器只负责 `pip download`，打包和
上传仍在 runner 上完成。首次运行需要拉取镜像。

**Q：macOS job 很贵？**
A：默认没有 macOS；如果加 `os: macos` 的平台，runner 按 10 倍分钟计费。默认 15 个 job，
删版本或平台可以进一步减少。

**Q：国内下载慢 / 想用私有源？**
A：`index_url` 填镜像，`extra_index_url` 填补充源。需要认证的私有源建议在仓库里加一层
环境变量/secret，并把凭证通过 `pip_args` 或 `PIP_INDEX_URL` 注入；不要把 token 写进
`requirements.txt`（会进 git 历史）。

**Q：Python 3.13 的包能不能给 3.12 用？**
A：纯 Python 包（`py3-none-any`）通常可以；带 C 扩展的 `cp313-*` 不能。所以必须按
Python 版本分别构建，不能“打一份通吃”。

**Q：产物里的 wheel 能在别的发行版直接用吗？**
A：取决于 wheel 的 `manylinux_*` 标签和 glibc 下限。默认 native 在 `ubuntu-22.04`
上跑，wheel 下限可能到 glibc 2.35；更老的系统需要额外扩展 manylinux 支持。

**Q：组合太多跑不完？**
A：GitHub 单次 matrix 上限 256 个 job；脚本会提前报错。删掉 `python_versions` /
`platforms` 里的条目，或手动运行时用 `only: linux-amd64-cp312` 只跑其中一个。

---

## 9. 目录结构

```text
.
├── .github/workflows/
│   ├── wheelhouse.yml      # 主 workflow（workflow_dispatch + workflow_call）
│   ├── on-requirements.yml # push 到 requirements.txt / config 时调用主 workflow
│   └── smoke.yml           # 小规模冒烟测试
├── .wheelhouse/state.json  # 已交付文件清单（workflow 自动提交）
├── config/wheelhouse.yml   # 固定范围：python_versions + platforms
├── scripts/
│   ├── plan.py             # 版本 × 平台 -> matrix
│   ├── download.py         # 单个组合 pip download + manifest
│   ├── bundle.py           # 合并去重，打成一个扁平压缩包
│   └── common.py
├── requirements.txt        # 你要装的包
└── README.md
```

## 10. 可选：发布到 GitHub Release

artifact 默认有保留期（`retention_days`）。需要长期保存时，在调用方 workflow 里加一个
job，把最终 artifact 挂到 Release：

```yaml
jobs:
  wheelhouse:
    uses: ./.github/workflows/wheelhouse.yml
    with:
      requirements_file: requirements.txt

  publish:
    needs: wheelhouse
    if: startsWith(github.ref, 'refs/tags/')
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - uses: actions/download-artifact@v8
        with:
          name: ${{ needs.wheelhouse.outputs.artifact-name }}
          path: dist
      - run: gh release upload "$GITHUB_REF_NAME" dist/* --clobber
        env:
          GH_TOKEN: ${{ github.token }}
```

## 11. 安全建议

- Action 版本已固定到当前大版本（`checkout@v7`、`setup-python@v7`、
  `upload-artifact@v7`、`download-artifact@v8`、`cache@v6`）；对供应链敏感的场景请再固定到
  具体 commit SHA。
- workflow 只申请 `contents: read`，不使用 `GITHUB_TOKEN` 写入。
- 所有 pip 输出都会出现在 job 日志中；不要在 `index_url`/`pip_args` 里放明文密码。
- 第三方包本身的可信度由 PyPI / 你的私有源保证；本项目只做下载与打包。
