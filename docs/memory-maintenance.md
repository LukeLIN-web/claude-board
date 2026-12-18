# 共享机器的系统内存维护

供在共享机器上启动训练、推理、评测和数据处理任务的 session 使用。

## 先分清三个问题

- **系统内存容量不足**：看 `MemAvailable`、任务的 cgroup 限额和内存 PSI。
- **物理内存碎片**：空闲页分散，某个 NUMA 节点难以提供大块连续物理内存。`MemAvailable` 包含可回收内存，不能说明连续空闲块有多少。
- **GPU 显存或进程分配器碎片**：由对应进程和分配器诊断。Linux 的 `vm.compact_memory` 不整理 GPU 显存，也不解决进程内存泄漏。

普通虚拟内存分配通常不要求物理页连续；缺少 2 MiB 空闲块本身不是 OOM 或故障的证明。需要同时观察大页分配回退、内存等待和任务性能。

## 为什么会碎片化

长寿命进程与反复启动、退出的任务交错分配内存，文件缓存、共享内存和内核对象分布在物理页之间；释放后留下的空闲页不一定相邻。NUMA 各节点分别分配和回收，整机空闲很多时，某个节点仍可能几乎没有大块空闲内存。

GPU 数据传输使用的 pinned host memory 等长期固定页可能限制页迁移。`Mlocked` 很低不能排除这类固定页。`nr_foll_pin_acquired` / `nr_foll_pin_released` 可提供线索，但它们是内核计数，不能直接把差值当作某个任务精确的 pinned 内存用量。

运行时间长、较大的共享内存和可回收 slab、频繁的模型加载、并行 worker 都是需要检查的背景因素。仅凭 `/proc/buddyinfo` 或一次 RSS 排名，不能把根因归到某个进程；多个进程的 RSS 还可能重复计算共享页。

## 每个 session 的约定

1. 启动大任务前检查目标机器的容量、PSI 和 NUMA 分布；不要只看 GPU 空闲或 `free` 的 available 一列。经 `scripts/gpu_wait.py` 领卡时，内存 PSI `full avg60` 在 10% 以上的那段时间它不放卡，降下来就接着领。
2. 为 worker 数、预取队列、内存缓存、共享内存和 pinned host buffer 设置与实际吞吐匹配的上限，避免重复加载不需要的模型。复用有上限的缓冲区；不要囤积任务结束后不再需要的数据。
3. 任务结束时回收自己创建的子进程、共享内存和临时资源。共享服务及其他 session 的进程需要与所有者协调，不能为“腾内存”直接终止。
4. 出现内存等待、模型加载异常或大页回退时，保存下列诊断数据并通知维护 session。先确认是容量、cgroup、NUMA、物理碎片还是显存问题。
5. 全机内存整理由一个维护 session 协调执行。收到维护通知后继续原任务，避免各 session 重复执行整理。
6. 不将 `drop_caches`、`swapoff`、重启或修改 THP / compaction 全局参数作为日常清理步骤。需要这类操作时，另行评估任务影响和维护窗口。

## 只读检查

```bash
date -Is
uptime
getconf PAGESIZE
free -h
cat /proc/buddyinfo
cat /proc/pressure/memory
grep -E 'MemAvailable|Cached|Shmem|SReclaimable|SUnreclaim|AnonHugePages|Unevictable|Mlocked|Swap' /proc/meminfo
grep -E 'compact_|allocstall|pgscan_direct|pswp|thp_fault|thp_collapse|nr_foll_pin' /proc/vmstat
cat /proc/sys/vm/compaction_proactiveness
cat /sys/kernel/mm/transparent_hugepage/enabled
cat /sys/kernel/mm/transparent_hugepage/defrag
```

`buddyinfo` 每行对应一个 node/zone，各列是 order 0、1、2……的空闲块数量。每块大小为 `PAGE_SIZE × 2^order`；在 4 KiB 页机器上，order 9 是 2 MiB，order 10 是 4 MiB。分别看每个 NUMA 节点的 Normal zone。大块空闲容量占比是观测指标，不是统一的“故障百分比”。

`vmstat` 计数自启动以来累积：隔一段时间再采样，比较增量，不要把历史失败总量当成当前失败率。PSI 表示等待压力，不能单独证明等待由碎片造成。

## 历史记录

`scripts/hostmem.py` 由各机 cron 每分钟运行一次，向本机磁盘上的月度日志追加一行 JSON：PSI、meminfo、固定页、各 NUMA 节点的空闲和 2 MiB 以上大块空闲、回收/整理/NUMA 迁移的累计计数，以及占用不可回收内存最多的进程。日志位置和 crontab 写法见脚本开头。排查某次压力是谁、在什么时候造成的，先读这份日志；计数是累计值，比较两行的差。

## 由维护 session 执行一次整理

确认目标机器和管理员权限，保存前述数据后，逐台执行：

```bash
sudo sysctl -w vm.compact_memory=1
```

该操作请求内核尽可能迁移可移动页、合并空闲块；可能产生延迟，不能保证所有固定页周围都能整理成功。不要并发对同一机器重复触发，也不要因为大块空闲数尚未上升就循环执行。

完成后再次采样 `buddyinfo`、PSI、`vmstat`，记录耗时、每节点大块空闲容量以及任务是否恢复。运行中的任务会继续分配内存，因此前后变化不全由整理导致。整理后仍很差时，调查任务的共享内存、固定页及 NUMA 策略，与所有者协调释放已无用途的资源。

没有内存压力且大块供应充足的机器可以只检查。不要为了让监控数字好看而频繁整理。凭据不写入文档、脚本、日志或 session 通知。

## 参考

- [Linux 内核：compact_memory、后台整理及 drop_caches](https://docs.kernel.org/admin-guide/sysctl/vm.html)
- [Linux 内核：透明大页](https://docs.kernel.org/admin-guide/mm/transhuge.html)
- [Linux 内核：pin_user_pages 与固定页计数](https://docs.kernel.org/core-api/pin_user_pages.html)
- [Linux 内核：/proc 与 buddyinfo](https://docs.kernel.org/filesystems/proc.html)
