# 仓库目录清理记录（2026-12-19）

范围：`E:\AI\项目\5ozon自动化软件\standalone\geekozon-erp` 主工作树。只删除确认可再生的缓存、过期日志与废弃本地备份；未触碰 `.env`、数据库、`backend/data/` 下业务数据、上传/图库/浏览器资料与正在运行的 5001 服务依赖。

## 已删除（45 项，共 6,838,870 字节 ≈ 6.52 MiB）

| 类别 | 数量 | 释放空间 | 原因 |
| --- | ---: | ---: | --- |
| `.pytest_cache/`、`backend/.pytest_cache/` | 2 项 | 117,312 B | pytest 缓存，可自动再生 |
| `backend/**/__pycache__/` | 38 项 | 6,620,751 B | Python 字节码缓存，可自动再生 |
| `backend/erp/modules/content_optimizer/attributes.py.bak-20261208-matchname`、`attributes.py.bak-20261208-write` | 2 个文件 | 95,089 B | 2026-12-08 的旧本地备份，当前源码已由 git 提交维护 |
| `research/api-5001-store-linkage.err.log`、`api-5001-store-linkage.out.log` | 2 个文件 | 3,342 B | 早先本地启动的旧日志，非当前服务日志 |
| `frontend-vue/node_modules/.vite/` | 1 项 | 2,376 B | Vite 本地缓存 |

说明：
- `frontend-vue/dist/` 已通过 `npm run build` 重新生成，当前为 1.0.0 版本的新构建产物（ignored，不提交）。
- 重启后的 5001 服务日志写入 `backend/data/api_stdout.log`、`backend/data/api_stderr.log`（运行时文件，ignored，保留）。

## 明确保留（未删除）

| 路径 | 约占用 | 保留原因 |
| --- | ---: | --- |
| `backend/data/`（含 `ozon_profiles/` 约 1.9 GB、`cache/` 约 49.6 MB、`gallery/`、`uploads/`、`identity_shots/`、`geekozon.db` 及 JSON 数据） | ~1.97 GB | 运行时业务数据、上传与账号浏览器资料，按任务要求保留；含敏感资料，未查看/未外传 |
| `backend/.env` | 663 B | 本机密钥与数据库连接，保留且不入库 |
| `.venv/` | ~296.6 MB | 当前 5001 服务正是用该虚拟环境启动，保留 |
| `frontend-vue/node_modules/`、`frontend-vue/dist/` | ~244.7 MB（含 dist） | 前端依赖与当前构建产物，服务运行/后续开发需要 |
| `.agents/worktrees/`（`dsh-fe39c82b-7267`、`feat/autofill-materials`） | ~242 MB | 两个旧嵌套 worktree 含未提交修改/未跟踪文件和未合并分支（`git status` 非空），不能当作垃圾删除；建议后续人工确认后单独处理 |
| `.agents/autofill-backup-20261208/` | 91 KB | 旧自动填充备份，体积小且不确定是否仍有参考价值，先保留 |
| `docs/videos/` | ~31.9 MB | `.gitignore` 标注为“仅本地留用”的视频抽帧参考素材，保留 |
| `docs/`、`docs/research/`、`research/`（tracked 文档/QA 截图）、`采集信息文档.md` | — | 有参考价值的文档与过程记录，全部保留 |
| `frontend/`、`backend/app.py`、`backend/routes/` 等旧 Flask 静态站/遗留源码 | — | 仍为仓库 tracked 源码，任务要求保留源码，未删除 |

## 建议后续确认（本次未动）

1. `.agents/worktrees/` 中两个旧 worktree 有未提交修改（例如 `backend/erp/modules/online_products/*`、未跟踪文件），确认其成果已合入或不再需要后，再由维护者清理 worktree/分支。
2. `.agents/autofill-backup-20261208/` 若确认自动填充功能已由正式实现替代，可删除。
3. `docs/videos/` 体积较大且仅本地使用，如不再需要可手动移出仓库外。

清理后 `git status` 干净；未提交的忽略文件均保留在本地。
