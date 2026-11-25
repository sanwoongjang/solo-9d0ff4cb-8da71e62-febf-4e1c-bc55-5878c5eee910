# 容器网关发布系统

一套可启动的 Docker Compose 环境：Flask 发布页 + HTTP 网关 + 两个样例后端。
发布页与网关共用同一个配置卷，发布时整表替换路由配置；网关每个请求在入口处
取一次配置快照，在途请求不受后续发布影响。

## 启动

```bash
docker compose up -d --build
```

| 服务 | 地址 | 说明 |
| --- | --- | --- |
| 发布页 | http://localhost:8081/ | 填写后端表 + 路由表，发布；延时试请求；勾选路由的“流式上传” |
| 网关 | http://localhost:8080/ | 按配置卷中的路由转发；`/__gateway/status` 查看现役配置 |
| 样例 A | http://localhost:9001/ | Compose 中的 `sample-a` |
| 样例 B | http://localhost:9002/ | Compose 中的 `sample-b` |
| 归档端 | http://localhost:9003/ | Compose 中的 `archive`，CI 构建包上传/接收结果页 |

首次启动时 `config-init` 会准备共享卷并写入版本 1 的示例配置：
`/sample-a` → `sample-a`，`/sample-b` → `sample-b`，
`/archive` → `archive`（该路由带 `upload: true` 流式上传标记）。

```bash
curl -i http://localhost:8080/sample-a/hello   # 200，X-Gateway-Backend: sample-a
curl -i http://localhost:8080/nope             # 404 route_not_found
# 打开 http://localhost:8080/archive/ 即可选择构建包上传、取消并查看接收结果
```

## 关键行为

- **整表发布**：发布页一次提交完整的后端表与路由表，校验通过后写入整个配置，
  不做逐条合并。每次写入 `version` 自增。
- **后端选自 Compose**：后端名必须是 `BACKEND_CATALOG` 中的样例服务
  （`sample-a` / `sample-b`），且地址必须与 Compose 声明一致；服务端校验，
  不依赖网页下拉框。
- **无效配置不生效**：路由引用不存在的后端、路径不合法或重复、后端名不在
  样例列表等，发布页返回 400 并列出全部错误，磁盘文件与现役配置均不变。
- **写入失败不生效**：写入使用同目录临时文件 + `fsync` + `os.replace` 原子替换。
  失败时发布页返回 500，原文件保持不变。
- **网关按快照转发**：每个请求在 `before_request` 取一次不可变配置快照，
  路由匹配与后端选择都基于该快照；发布只替换引用，不修改在途请求使用的对象。
- **撤下路径**：新配置中不存在的路径对新请求立即返回 404
  （`{"error":"route_not_found"}`），在途请求继续用旧快照完成。
- **坏配置兜底**：网关读取或校验配置失败时记录错误并继续使用上一次成功加载的
  配置；`/__gateway/status` 的 `config_file_error` 会显示原因。
- **延时试请求**：发布页向网关发请求并带上 `?delay_ms=N`，样例后端在处理期间
  睡眠 N 毫秒；结果显示状态码、实际后端（`X-Gateway-Backend`）、命中的路由
  （`X-Gateway-Route`）和使用的配置版本（`X-Gateway-Config-Version`）。
  因此可以在一次慢请求进行期间发布新配置，观察“新请求 404 / 在途请求 200”。

## 流式构建包上传

路由配置中的 `upload: true` 把一条路由标记为流式上传路由（仅对 POST/PUT 生效，
其余方法与普通转发一致）。发布页路由表中的“流式上传”勾选框即该标记。

- **只接收带 Content-Length 的原始文件**：上传请求必须声明 `Content-Length`；
  分块传输（无 Content-Length）在网关返回 411，非法长度返回 400。
- **超限在连接后端前拒绝**：上限默认 128 MiB（`MAX_UPLOAD_BYTES`）。
  超限请求仅凭请求头即可判定，网关不会向后端打开任何连接，直接返回
  413 `upload_too_large`。
- **边收边转、固定缓冲**：网关把入站流包装成固定 64 KiB 读取的文件式对象交给
  requests/urllib3 转发，内存占用不随包大小增长（20 MiB 包实测网关 RSS 增量
  约为 0）；归档端在上传结束前就能持续收到字节。
- **收齐才替换**：归档端把每个上传写入独立临时文件并计算 SHA-256，完整收齐后
  才用 `os.replace` 原子替换上一份包，返回字节数与 SHA-256；空上传体按 400
  拒绝，不替换现有包。
- **中途断开可恢复**：客户端提前断连时，网关关闭到归档端的连接，归档端删除未
  收齐的临时文件并记录一条 `aborted` 接收结果；上一份包及其接收结果仍可通过
  `GET /archive/receipts` 查询。归档端启动时还会清扫进程崩溃遗留的 `.part`。
- **多 worker 一致**：接收结果持久化在归档卷的 `receipts.json`，任意 worker
  响应查询结果都相同。

归档端页面（经网关 `http://localhost:8080/archive/` 或直连 9003）支持选择文件
上传、进度显示、中途取消，并列出当前包与最近接收记录。

## 配置格式

共享卷中的 `/data/routes.json`：

```json
{
  "schema_version": 1,
  "version": 7,
  "published_at": "2026-11-24T12:00:00+00:00",
  "backends": [
    {"name": "sample-a", "url": "http://sample-a:9000"},
    {"name": "sample-b", "url": "http://sample-b:9000"}
  ],
  "routes": [
    {"path": "/api", "match": "prefix", "backend": "sample-a"},
    {"path": "/health", "match": "exact", "backend": "sample-b"},
    {"path": "/archive", "match": "prefix", "backend": "archive", "upload": true}
  ]
}
```

匹配规则：`exact` 只匹配完全相同的路径；`prefix` 匹配该路径本身及其
`/` 子路径（`/api` 不会匹配 `/apifoo`）；多条命中时取最长路径。
路由可选的 `upload` 为布尔值，缺省为 `false`；为 `true` 时该路径的
POST/PUT 按上面的“流式构建包上传”处理。

## 配置项（`x-app-env`，见 `docker-compose.yml`）

| 变量 | 默认 | 用途 |
| --- | --- | --- |
| `CONFIG_PATH` | `/data/routes.json` | 共享卷中的配置文件 |
| `BACKEND_CATALOG` | 两个样例服务 | 允许的后端名 → 地址（JSON） |
| `BACKEND_LABELS` | 中文名 | 发布页显示名（JSON） |
| `UPSTREAM_CONNECT_TIMEOUT` / `UPSTREAM_READ_TIMEOUT` | 3 / 150 秒 | 网关到后端超时（Compose 中读超时调到 300 秒以容纳慢速上传） |
| `MAX_UPLOAD_BYTES` | 134217728（128 MiB） | 流式上传路由的请求体上限，超限在连接后端前拒绝 |
| `MAX_REQUEST_BYTES` | 同上传上限 | 网关 WSGI 输入流的通用安全上限，实际取两者较大值 |
| `PROBE_TIMEOUT` | 180 秒 | 发布页试请求超时 |

归档端（`archive` 服务）专用变量：

| 变量 | 默认 | 用途 |
| --- | --- | --- |
| `ARCHIVE_DATA` | `/data/archive` | 构建包、临时文件与 `receipts.json` 的存放卷 |
| `ARCHIVE_PREFIX` | （空） | 经网关访问时的路径前缀，会额外注册一套带前缀的路由 |

## 目录结构

```
common/      共享配置模型、原子存储、初始化脚本
gateway/     Flask 反向代理 + 配置快照存储 + 流式上传转发
publisher/   发布页（Flask + 服务端校验 + 延时试请求）
samples/     可自报身份、可延时的样例后端；archive 为构建包归档端
tests/       pytest 单元/集成测试
```

## 本地测试

```bash
python3 -m pytest -q tests
```

测试覆盖：配置校验与路由匹配（含 `upload` 标记）、原子写入与并发读取、
网关转发/404/在途请求/坏配置兜底/后端不可达、流式上传的 Content-Length
透传/分块拒绝/超限不连后端/客户端中断/有界读取、归档端收齐替换/SHA-256/
中断清理/空包拒绝/重启后接收结果可查/孤儿临时文件清扫、发布页的成功发布/
校验拒绝/写入失败/试请求/上传标记回填。

## 已知限制

- 发布页的试请求任务记录保存在进程内存，发布页重启后丢失（不影响配置）。
- 配置卷为 Docker 命名卷，多发布页实例写同一文件时靠文件锁串行化版本号，
  但本项目仅运行一个发布页。
- 网关只支持 HTTP 后端，不终止 TLS；鉴权、限流不在本任务范围内。
