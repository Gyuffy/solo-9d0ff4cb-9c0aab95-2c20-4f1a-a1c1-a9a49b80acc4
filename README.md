# TTC 制版字库换字工具

制版机要求整套导入字库。字体厂单独补交修订字体时，制版员无法直接上机。本工具提供一个
网页：先上传采用 **TrueType 轮廓的 TTC 1.0** 合集并列出各位置字体，再选定位置上传修订
**TTF** 完成替换，下载可安装的新合集；也可以在生成结果上继续替换其他位置。

整个服务**只依赖 Python 3.11 标准库**（自带流式 WSGI 服务、multipart 解析、sfnt/TTC
解析与构建），无第三方运行时依赖，可用 Docker Compose 一键启动。

## 核心保证

- **顺序沿用原合集**：输出 TTC 的字体数量与位置顺序不变，仅所选位置换成修订字体。
- **未替换字体逐字节不变**：其余字体的字符映射（cmap）、字形（glyf/loca）与度量
  （hhea/hmtx/head 等）表数据原样复制，不做任何改写。
- **共享表只存一份**：构建按表内容（标签 + 长度 + 校验和）去重，原本被多个字体共用的
  表在新合集中仍只物理存储一份，所有引用指向同一偏移。
- **严格校验、精确报错**：任一上传文件头部有误、表越界或校验失败都会被拒收，并指出
  具体问题位置（如 `字体 #0 表 'OS/2'(偏移 0x21c)`）。
- **失败不影响存量**：校验在文件发布前完成，拒收只丢弃本次上传的临时文件，已载入的
  合集与上次生成的新合集不受影响。
- **低内存流式处理**：上传落盘、表数据用 `os.sendfile` 零拷贝拼接、下载分块生成，
  128 MiB 合集全流程服务峰值 RSS 较空闲增量约 2 MiB（预算 32 MiB）。

## 目录结构

```
app/
  sfnt.py        TTC/TTF 解析、目录与边界校验、表/整文件校验和
  builder.py     流式 TTC/TTF 构建、内容去重、head.checkSumAdjustment 修正
  multipart.py   流式 multipart/form-data 解析（文件直写临时目录）
  storage.py     磁盘会话存储（每代合集、元数据、LRU 清理）
  webapp.py      纯标准库 WSGI 应用与路由
  fontfactory.py 测试样例字体工厂（最小可安装 TrueType 字体）
  static/index.html  前端单页
scripts/
  make_fixtures.py   生成样例字体与损坏样例
  mem_measure.py     128 MiB 全流程峰值 RSS 测量
tests/           30 个单元/端到端测试
fixtures/        生成的样例（见下）
Dockerfile, docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8080
```

合集与会话全部写入容器内 `/data`（命名卷 `font_swap_data`），不占进程内存。
健康检查：`GET /api/health`。

## 本地直接运行（无需 Docker）

```bash
python3 -I -m app.webapp          # 默认 0.0.0.0:8080，数据目录 $DATA_DIR 或 /data
HOST=127.0.0.1 PORT=9000 DATA_DIR=./data python3 -I -m app.webapp
```

## 操作流程

1. 在页面第一步上传 TTC 1.0 合集，页面列出每个位置的字体名称、表数量与共享关系
   （绿色标签表示该表被多个字体共用）。
2. 在目标位置点“替换此位置”，上传修订 TTF。服务端完整校验通过后生成新一代合集。
3. 可继续替换其他位置（代数递增），或随时点“下载当前新合集”得到可安装的 `.ttc`。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/collections` | multipart 字段 `file`：上传 TTC，返回会话与字体清单 |
| POST | `/api/collections/{id}/replace` | 字段 `index`（整数）、`file`（修订 TTF） |
| GET  | `/api/collections/{id}` | 当前代合集元数据 |
| GET  | `/api/collections/{id}/download` | 下载当前代 TTC |
| GET  | `/api/health` | 健康检查 |

校验失败返回 HTTP 400，JSON 形如：

```json
{"error": "FONT_VALIDATION",
 "location": "字体 #0 表 'OS/2'(偏移 0x21c)",
 "message": "校验和不匹配：目录登记 0xF8B290B6，按数据计算为 0x261F2E59（校验失败）"}
```

## 样例文件

生成样例（默认同时生成 128 MiB 大合集，可加 `--large-mib 0` 跳过）：

```bash
python3 -I scripts/make_fixtures.py --out fixtures
```

- `sample-collection.ttc`：三个字体共用标准表的本地 TTC
- `revised-font.ttf`：修订 TTF（字族“制版宋体 修订版”，度量不同）
- `corrupted-*.ttc/.ttf`：文件头错误、表越界、表校验失败、整文件校验失败、截断、
  OTTO/CFF 轮廓等损坏样例
- `large-collection.ttc`：128 MiB 合集，单个 128 MiB `BLOB` 表块被三个字体共用

## 测试与内存测量

```bash
python3 -I -m unittest discover -s tests -t .          # 30 个测试
python3 -I scripts/mem_measure.py \
    fixtures/large-collection.ttc fixtures/revised-font.ttf 33554432
```

`mem_measure.py` 在同一进程内对真实 WSGI 应用依次执行 128 MiB 上传、替换、下载，
读取 `ru_maxrss` 报告相对空闲基线的峰值 RSS 增量并与 32 MiB 预算比较。

## 设计与校验要点

- 仅接受 sfnt 版本 `0x00010000`/`true` 的 TrueType 轮廓；`OTTO`（CFF/PostScript
  轮廓）明确拒收。
- 每张表校验 OpenType 4 字节填充校验和；TTC 中同一物理块只计算一次。
- 独立 TTF 额外校验 `head.checkSumAdjustment` 整文件魔数和 `0xB1B0AFBA`。
- 构建 TTF 时通过“先初算、再按残差一次性收敛”的方式同时修正
  `head.checkSumAdjustment` 与 head 目录记录校验和，保证二者始终一致。
- 表目录记录按标签升序排列，`searchRange/entrySelector/rangeShift` 按规范计算。
