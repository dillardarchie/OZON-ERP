# GeekOzon ERP 版本与仓库结构说明

当前版本：`1.0.0`（唯一来源：仓库根目录 [`VERSION`](../VERSION)）。

## 1. 版本号在哪里

| 位置 | 读取方式 | 说明 |
| --- | --- | --- |
| `VERSION` | 手工修改的唯一位置 | `1.0.0`，只写 `X.Y.Z` |
| `backend/erp/core/config.py` | 启动时读取 `VERSION` 得到 `APP_VERSION` | FastAPI `app.version`、`/api/system/info`、`/api/system/capabilities` 的 `microkernel.version` 均来自这里 |
| `backend/config.py` / `backend/app.py` | 读取 `VERSION` | 旧 Flask 入口的 `/api/health` 版本保持一致 |
| `frontend-vue/package.json` | 由 `scripts/bump_version.py` 同步 | 前端包版本 |
| `frontend-vue/package-lock.json` | 由 `scripts/bump_version.py` 同步 | npm lockfile 根版本 |

前端系统状态页（`frontend-vue/src/modules/system/views/SystemStatus.vue`）直接展示后端返回的 `microkernel.version`，因此不需要再改前端代码里的版本常量。`extension/manifest.json` 的 `3.0.2` 是浏览器扩展自身版本，能力契约里的 `1.0.0` 是各自契约版本，均独立于 ERP 应用版本。

## 2. 升级版本（一条命令）

```bash
# 例：1.0.0 -> 1.1.0（接受 1.1.0 或 v1.1.0；必须是 X.Y.Z）
python scripts/bump_version.py 1.1.0

# 只做一致性校验，不改文件（CI/提交前可用）
python scripts/bump_version.py --check
```

脚本会校验语义化版本格式，更新 `VERSION`、`frontend-vue/package.json`、`frontend-vue/package-lock.json`，然后重新读取后端 `APP_VERSION` 与前端版本做一致性校验；不一致时以非零状态退出。后端运行时和旧 Flask 入口直接读 `VERSION`，无需另外修改。

## 3. 发布流程（简单版）

1. **测试**：`python scripts/bump_version.py --check`；`cd backend && python -m pytest`；`cd frontend-vue && npm run build && npm test`。
2. **提交并打带注释 tag**：
   ```bash
   git add -A && git commit -m "release: v1.1.0"
   git tag -a v1.1.0 -m "v1.1.0 — GeekOzon ERP"
   ```
3. **推送 fork 的 main 与 tag**（`origin` 是上游只读参考，禁止推送）：
   ```bash
   git fetch fork
   git push fork main
   git push fork refs/tags/v1.1.0
   ```
4. **创建 GitHub Release**（标题 `v1.1.0`，非 draft、非 prerelease）：
   ```bash
   gh release create v1.1.0 --repo dillardarchie/OZON-ERP \
     --title "v1.1.0" --notes-file release-notes.md
   ```

> 仅当 `v1.0.0` 尚未发布 Release 且确认远端 tag 指向需要修正时，才可在本 fork 用 `git push --force-with-lease fork refs/tags/v1.0.0` 修正 tag；已发布后不要移动旧 tag，应发新版本。

## 4. 验证版本一致

```bash
python scripts/bump_version.py --check
curl http://127.0.0.1:5001/api/system/info
# 期望: {"app":"GeekOzon ERP","version":"1.0.0","database":{...}}
git rev-parse main fork/main v1.0.0^{}
gh release view v1.0.0 --repo dillardarchie/OZON-ERP
```

## 5. 仓库目录结构

```text
geekozon-erp/
├── VERSION                 # 应用版本唯一来源（X.Y.Z）
├── README.md               # 项目入口说明
├── AGENTS.md               # 开发约定与架构基准索引
├── run_api.py              # 当前 FastAPI 服务启动入口（默认 127.0.0.1:5001）
├── requirements-api.txt    # API 运行依赖
├── scripts/                # 维护脚本（bump_version.py 版本升级/校验）
├── backend/
│   ├── erp/                # 当前 FastAPI 底盘：core / capabilities / modules / shared
│   ├── alembic/versions/   # 数据库迁移（当前最新 0041_online_product_status_issues）
│   ├── tests/              # 后端 pytest 测试
│   ├── data/               # 运行时数据（忽略，不提交）：SQLite、JSON、uploads、cache、ozon_profiles 等
│   ├── .env                # 本机密钥与数据库连接（忽略，不提交）
│   └── app.py, config.py, routes/, services/, models/, utils/  # 旧 Flask 入口与遗留代码
├── frontend-vue/           # 当前 Vue 3 + TypeScript + Vite 前端
│   ├── src/modules/        # 业务模块页面与 API
│   ├── tests/              # Vitest 前端测试
│   ├── dist/               # 构建产物（忽略，由 npm run build 生成，后端静态托管）
│   └── node_modules/       # 前端依赖（忽略）
├── frontend/               # 旧版静态 HTML/CSS/JS 前端（遗留参考）
├── extension/              # Chrome Manifest V3 浏览器扩展（当前 3.0.2）
├── docs/                   # 架构/规划/ADR/版本与清理记录；docs/videos 为本地参考素材（忽略）
├── research/               # QA 过程记录与截图；*.log 为本地旧日志（忽略）
├── 采集信息文档.md          # 采集侧资料
├── .venv/                  # 本机 Python 虚拟环境（忽略，运行 5001 服务使用）
├── .agents/                # 本地旧 worktree/备份（忽略，不提交；其中有未提交改动，暂保留）
└── .github/workflows/      # CI 配置模板
```

**不入库 / 不要提交**：`.venv/`、`frontend-vue/node_modules/`、`frontend-vue/dist/`、`backend/.env`、`backend/data/`（含数据库、上传、缓存、`ozon_profiles`、`identity_shots`）、`docs/videos/`、`*.log`、`__pycache__/`、`.pytest_cache/`、`*.bak-*`、`.agents/`。这些均已写入 `.gitignore`。

**清理原则**：只删除可再生的缓存、旧日志和过期构建产物；数据库、上传、`.env`/密钥、`backend/data` 与 `ozon_profiles`、`docs/`、`research/`、`采集信息文档.md` 以及含未提交改动的旧 worktree 全部保留。本次清理明细见 [`repo-cleanup-2026-12-19.md`](./repo-cleanup-2026-12-19.md)。
