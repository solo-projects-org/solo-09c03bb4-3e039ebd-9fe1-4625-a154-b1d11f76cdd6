# 测深图档案补齐（Sounding Tile Archive）

给数据湖补齐历版测深图的后台工具。核心模型：

* **图幅（sheet）** 有多个**登记版本（manifest）**；版本登记一组**瓦片（tile）+ 版次（edition）**及拼回顺序。
* 瓦片以「瓦片号 + 版次」唯一标识；**同版瓦片可被多个图幅的清单共用**（例如 `H48-1-003@2` 同时被 H-48-1 与 H-48-2 引用）。
* **拼回图幅必须集齐清单指定版次的瓦片**——版次不符不算数。
* **备份库（library）** 下有一批**副本（copy）**，每个副本是磁盘/磁带上的一个实存文件，装有一片或多片瓦片。
* 备份库可**停用 / 恢复**。状态变更时**只复核**该库可能供片的瓦片，以及引用这些瓦片的图幅版本；其余结果原样保留。
* 页面列出**缺件**（分「无实存副本」与「仅存于停用库」），并对可拼回的版本给出**从可用库实存副本出发的拆拼步骤**。

## 目录结构

```
app/
  __init__.py         Flask 应用工厂与页面/接口
  schema.sql          SQLite 表结构
  db.py               连接、事务、建表
  cli.py              flask 命令：init-db / import-manifest / import-library / recheck
  services/
    imports.py        清单与备份库导入（单事务，失败整体回滚）
    status.py         可用性复核引擎（按范围计算，写入结果与缺件）
    planner.py        拆拼步骤生成（贪心选副本，最少开箱）
  templates/ static/
demo/
  manifests/*.json    演示用图幅清单
  libraries/*.json    演示用备份库实存副本
seed.py               建库并加载演示数据（幂等，单事务）
tests/test_archive.py 关键流程自测
Dockerfile / docker-compose.yml
```

## 启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器启动时会执行 `seed.py` 建表并导入 `demo/` 下的演示数据，SQLite 文件保存在 `archive-data` 卷中。端口可用 `PORT=8080 docker compose up` 覆盖。

## 本地运行（无 Docker）

```bash
python3 -m pip install -r requirements.txt
DATABASE_PATH=$PWD/data/archive.db python3 seed.py --demo-dir demo
DATABASE_PATH=$PWD/data/archive.db flask --app app.wsgi run -p 8000
```

## 导入数据

三种方式，行为一致（每次导入 = 一个事务，清单变更 + 复核结果一起提交；失败则回滚，沿用原结果）：

1. 网页「导入」页上传 JSON；
2. CLI：

```bash
flask --app app.wsgi import-manifest demo/manifests/h48-1_2024a.json
flask --app app.wsgi import-library  demo/libraries/BK-01.json
```

3. `seed.py` 批量加载演示数据。

备份库清单里的瓦片必须已被某个图幅清单登记，否则拒绝导入（提示具体瓦片）。备份库清单是其副本的**权威列表**：重新导入会替换旧副本，被移除副本上的瓦片会重新复核。

### JSON 格式

图幅清单：

```json
{
  "sheet": {"code": "H-48-1", "name": "东部测区 1 号图幅", "scale": "1:50000"},
  "version": "2024A",
  "title": "2024 年度重测成果",
  "activate": true,
  "tiles": [
    {"code": "H48-1-001", "edition": "2", "row": 1, "col": 1, "description": "西北角"}
  ]
}
```

备份库清单：

```json
{
  "library": {"code": "BK-01", "name": "一号备份库", "location": "/srv/backup/bk01", "status": "enabled"},
  "copies": [
    {"copy": "BK01-C01", "path": "/srv/backup/bk01/H48/C01.tar", "medium": "LTO-6",
     "tiles": [{"code": "H48-1-001", "edition": "2"}]}
  ]
}
```

## 复核语义

* `tile_status`：某版次瓦片是否至少在一个**可用**库中有实存副本；同时记录可用/停用来源。
* `manifest_status`：版本内所有瓦片都可用才为 `ready`；否则 `missing` 并逐片写 `missing_pieces`。
* 停用/恢复某库：`recompute(scope="library")` 只处理该库的瓦片和引用它们的图幅；未受影响行的 `checked_rev` 不变（可据此审计「只复核了受影响部分」）。
* 全量复核：页面按钮 / `flask recheck`。
* 每次复核写 `recompute_log`；失败尝试以 `ok=0` 记录但不改结果。

## 自测

```bash
python3 -m pytest tests -q
```

覆盖：同版瓦片跨图幅共用、指定版次（不能用他版替代）、停用库仅影响相关图幅（未影响行 `checked_rev` 不变）、恢复后重新可拼、失败回滚（状态与结果一起不变）、备份库导入拒绝未登记瓦片、重新导入移除副本后可用性更新、拆拼步骤分箱与阻断、网页路由与表单停用/恢复。

## 已知限制 / 未完成

* 未做用户认证与权限控制；写操作（导入、停用/恢复）对任何能访问页面的人开放，适合内网部署。
* 备份库副本只记录路径与校验和，不实际读取/校验归档文件，也不执行真实的拆包/拼接；「拆拼步骤」是操作指令而非自动动作。
* 导入以整份清单覆盖某图幅版本/某备份库的登记；无增量 diff、删除图幅/版本的界面，也无历史版本回看。
* SQLite 单文件 + WAL，适合单机小团队；高并发或多实例需换 PostgreSQL 并加锁。
