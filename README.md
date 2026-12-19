# GeekOzon ERP 系统

面向 Ozon 电商平台的全链路 ERP 管理系统，集成在线商品同步、内容评分与优化、促销/余额联动、商品采集、AI 撰写、自动刊登与选品分析等能力。

当前版本：**1.0.0**（唯一来源：[`VERSION`](./VERSION)）

## 当前主线技术栈

| 层级 | 技术 |
| --- | --- |
| 前端 | Vue 3 + TypeScript + Vite + Element Plus（`frontend-vue/`） |
| 后端 | Python FastAPI + SQLAlchemy 2.0 + PostgreSQL（`backend/erp/`，默认 `127.0.0.1:5001`） |
| 数据库迁移 | Alembic（`backend/alembic/versions/`，当前最新 `0041_online_product_status_issues`） |
| 浏览器扩展 | Chrome Extension Manifest V3（`extension/`，当前 `3.0.2`） |
| 旧版入口 | Flask + SQLite + 静态 HTML（`backend/app.py`、`frontend/`，仅遗留兼容参考） |

## 快速启动（当前主线）

```bash
# 1. 启动后端 API（仓库根 .venv 已安装依赖）
.venv\Scripts\python.exe run_api.py        # Windows
# python run_api.py                         # Linux/macOS

# 2. 前端开发（可选；后端已托管 frontend-vue/dist）
cd frontend-vue && npm install && npm run dev
```

- API 地址：`http://127.0.0.1:5001`，系统信息：`GET http://127.0.0.1:5001/api/system/info`
- 首页：`http://127.0.0.1:5001/`
- 首次部署请配置 `backend/.env`（数据库连接、`GEEKOZON_SECRET_KEY` 等；不入库）

## 测试与构建

```bash
# 后端
cd backend && ../.venv/Scripts/python.exe -m pytest

# 前端
cd frontend-vue && npm run build && npm test
```

## 版本升级与发布

- 版本只改根目录 `VERSION`；`python scripts/bump_version.py 1.1.0` 会同步前端 `package.json` / `package-lock.json` 并校验后端版本一致。
- 完整说明（版本来源、bump 脚本、tag、GitHub Release、验证命令、仓库目录结构与忽略规则）见 [`docs/versioning.md`](./docs/versioning.md)。
- 目标远端：`fork` → `https://github.com/dillardarchie/OZON-ERP.git`；`origin` 为上游参考，禁止推送。

## 文档索引

- [`docs/versioning.md`](./docs/versioning.md) — 版本规则、发布步骤、目录结构、清理原则
- [`docs/能力中枢与采集上架架构规划.md`](./docs/能力中枢与采集上架架构规划.md) — 当前架构基准
- [`docs/repo-cleanup-2026-12-19.md`](./docs/repo-cleanup-2026-12-19.md) — 2026-12-19 目录清理记录
- [`AGENTS.md`](./AGENTS.md) — 开发约定与文档层级
