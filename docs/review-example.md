# 一条审查意见如何跟进修复

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [发布选项](configuration.md#自动审查与发布)

虚构的 GitHub PR `#42` 新增一个计算平均值的函数，并已指派（Assign）给机器人账号。以下示例用模拟的审查结果生成，链接指向本页。默认只生成本地报告，启用发布后才会出现评论。

*This fictional PR adds an average function and is assigned to the bot account. The examples use simulated findings and link within this page. Only the local report is written by default. The comments below illustrate opt-in publishing. Review text is in Chinese.*

## 首次提交

`src/stats.py` · `22222222`

```python
def average(values):
    """Return None for an empty list."""
    return sum(values) / len(values)
```

## 本地报告

服务把报告按仓库、请求编号和完整提交 SHA 存放。这个例子的路径是 `reports/github-67890/mr-42/<SHA>.md`。下面节选了编号为 `V1-1` 的问题。

*The local report assigns the finding a stable ID, `V1-1`. An empty list causes division by zero instead of returning the documented `None`.*

> ### [P2] [V1-1] 空列表会触发除零错误
>
> **新增** · `src/stats.py:3`
>
> 传入空列表时，分母为零，调用方拿不到约定的 None。建议在计算平均值前先处理空列表。

## 首次汇总

*With publishing enabled, one summary links to the inline discussion and the affected line.*

> ### 尚有 1 项建议待处理
>
> [首次全量审查 · `11111111 → 22222222`](#首次提交) · 1 个文件 · 新增 1 项
>
> | 优先级 | 问题与讨论 | 位置 | 状态 |
> | --- | --- | --- | --- |
> | P2 | [空列表会触发除零错误](#行内讨论) | [`stats.py:3`](#首次提交) | 新增 |
>
> Docker 检查未配置测试

## 行内讨论

`src/stats.py:3`

> **[P2] 空列表会触发除零错误**
>
> 传入空列表时，分母为零，调用方拿不到约定的 `None`。
>
> **建议**　在计算平均值前先处理空列表。

## 修复提交

`src/stats.py` · `33333333`

```diff
 def average(values):
     """Return None for an empty list."""
+    if not values:
+        return None
     return sum(values) / len(values)
```

## 更新后的汇总

第二次审查仅比较两个提交之间的变化。原汇总更新如下。

*The incremental review updates the same summary. The finding is now marked as fixed.*

> ### 未发现待处理的审查问题
>
> [增量审查 · `22222222 → 33333333`](#修复提交) · 1 个文件 · 已修复 1 项
>
> | 优先级 | 问题与讨论 | 位置 | 状态 |
> | --- | --- | --- | --- |
> | P2 | [~~空列表会触发除零错误~~](#原讨论的更新) | [`stats.py:3`](#修复提交) | ✓ 已修复 |
>
> Docker 检查未配置测试

## 原讨论的更新

原评论保留问题与建议，末尾补上修复提交和依据。权限允许时，Menderbug 自动解决这条讨论，并在核验完成后点上 `🚀`。

*The original comment keeps the finding and suggestion. The edit records the fixing commit and explains that empty lists now return before division. Menderbug resolves the thread when permissions allow and reacts with `🚀` once verified.*

> **[P2] 空列表会触发除零错误**
>
> 传入空列表时，分母为零，调用方拿不到约定的 `None`。
>
> **建议**　在计算平均值前先处理空列表。
>
> ---
>
> **✓ 已修复** · 提交 [`333333333333`](#修复提交) · [查看代码](#修复提交)
>
> **修复依据**　第 3 行先判断列表是否为空。空列表直接返回 `None`，只有非空列表才会执行除法。

这里的「Docker 检查未配置测试」指 Menderbug 没有为目标仓库运行测试。仓库自己的 CI 独立运行。测试通过或下一轮没有提到旧问题，都不足以确认修复。

*The Docker status means Menderbug had no tests configured for this repository. Repository CI runs independently. A passing test or an omitted finding alone does not establish a fix.*
