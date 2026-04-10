# ComfyUI 联调与压测执行环境要求

## 1. 适用范围

本文档适用于以下链路的联调与压测：
- Master（调度与恢复）
- Worker（执行与上报）
- comfyui_b（webApp API 与任务执行）
- PostgreSQL（任务与热度数据）

---

## 2. 联调环境要求（功能正确性）

## 2.1 最低配置（可跑通）
- 机器：1 台（多进程部署）
- CPU：8 核
- 内存：16GB
- GPU：NVIDIA 1 张（显存 8GB+）
- 磁盘：SSD 100GB+
- 网络：千兆网

## 2.2 推荐配置（更稳定）
- 机器：2 台（Master/DB 与 Worker 分离）
- CPU：每台 8~16 核
- 内存：每台 16~32GB
- GPU：Worker 节点 1 张（显存 12GB+）
- 磁盘：NVMe SSD

## 2.3 软件要求
- 操作系统：Windows 或 Linux（建议 Linux）
- Python：3.10/3.11
- 数据库：PostgreSQL 14+（联调可临时 SQLite）
- 组件：Master、Worker、comfyui_b 同分支版本
- 工具：ruff、unittest

---

## 3. 压测环境要求（性能结论）

## 3.1 最小可用压测拓扑
- 机器数量：至少 3 台
  - 节点 A：Master + PostgreSQL
  - 节点 B：Worker-1
  - 节点 C：Worker-2 + 发压

## 3.2 推荐压测拓扑
- 机器数量：4 台
  - 节点 A：Master
  - 节点 B：PostgreSQL
  - 节点 C：Worker-1
  - 节点 D：Worker-2 + 发压机

## 3.3 推荐硬件规格
- Master：16 核 CPU / 32GB RAM
- PostgreSQL：16 核 CPU / 64GB RAM / NVMe 独立盘
- Worker：每台 8~16 核 CPU / 32GB RAM / 1 张 GPU（12GB+）
- 发压机：8 核 CPU / 16GB RAM

## 3.4 网络要求
- 内网带宽：千兆起步，建议万兆
- 节点间 RTT：建议 < 1ms
- 发压机与 Master 分离，避免资源争抢导致结果失真

---

## 4. 数据库与存储要求

## 4.1 PostgreSQL
- 版本：14+
- 必备能力：
  - 慢查询日志
  - `pg_stat_statements`
  - 可采集 `EXPLAIN (ANALYZE, BUFFERS)` 执行计划

## 4.2 磁盘与空间
- DB 数据盘：NVMe SSD（建议独立）
- 总可用空间：建议 300GB+（模型、日志、压测结果）

---

## 5. 观测与诊断要求

## 5.1 应用指标
- 任务吞吐（Task/s）
- 时延（提交→派单→执行→完成，P50/P95/P99）
- 错误率、超时率、重试率、回收率
- 热度命中率与负载均衡度

## 5.2 系统指标
- CPU、内存、磁盘 IO、网络吞吐
- PostgreSQL：连接数、锁等待、慢 SQL、缓存命中

## 5.3 日志要求
- Master/Worker/comfyui_b 三端统一 request_id
- 日志可按任务维度串联追踪

---

## 6. 环境分级建议

## 6.1 POC 级（快速验证）
- 1 台机器
- SQLite 或 PostgreSQL
- 1 Worker + 1 GPU

## 6.2 预生产级（可出结论）
- 4 台机器
- PostgreSQL 独立部署
- 2 Worker（每台 1 GPU）
- 独立发压机

## 6.3 生产近似级（稳定性验证）
- 6 台及以上
- 4+ Worker
- 故障注入与 12~24 小时长稳压测

---

## 7. 验收门槛建议
- 调度层 QPS（PostgreSQL）达到目标值（建议 5000+）
- 高并发错误率 < 1%
- 故障注入后可恢复率 > 99%
- 实验组（热度感知+衰减）相对控制组具备可解释收益
