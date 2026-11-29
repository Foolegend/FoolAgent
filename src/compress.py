#!/usr/bin/env python3
"""compress.py — 上下文压缩：历史太长时，先瘦身旧工具输出，再成对丢弃旧轮次。

设计文档 §四.3 反对的是「自动摘要」——调模型把上下文总结一遍，
会丢信息、会幻觉、还多一次 API 调用。这���不做摘要，只做两件事：

    L1 瘦身：把旧的 tool_result 内容换成「（已省略，原 N 字符）」+ 开头一小段。
             tool_use 块原封不动，所以 tool_use / tool_result 的配对关系天然不变。

    L2 丢弃：从最旧开始，成对丢掉 (助手消息 + 紧随其后的 tool_result 消息)，
             直到体积达标。成对丢，所以配对关系也不变。

不做摘要还有个好处：模型自己说过的话、函数签名、思考过程全在
assistant 的 text/thinking 块里，一点没动；丢掉的只是早就过期��工具输出。

**硬约束**：压缩后的消息列表必须仍然满足 API 的要求——
  1. 每个 tool_use 块都要有配对的 tool_result（就在下一条 user 消息里）
  2. 每个 tool_result 都要有对应的 tool_use
  3. user / assistant 必须交替，第一条必须是 user
违反了就压缩失败，调用方会退回「报错让人处理」的老路。
"""

from __future__ import annotations

import json

# 旧工具输出保留多少字符开头
DEFAULT_KEEP_HEAD = 200
# 最近几轮完全不动
DEFAULT_KEEP_RECENT = 2


def estimate_chars(messages) -> int:
    """估算消息列表占多少字符（跟 agent 估算上下文用同一个口径）。"""
    total = 0
    for message in messages:
        try:
            total += len(json.dumps(message, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            total += len(str(message))
    return total


def _copy_messages(messages) -> list:
    """浅拷贝一层：消息 dict 和 content 列表各复制一份，块本身共用。"""
    copied = []
    for message in messages:
        if not isinstance(message, dict):
            copied.append(message)
            continue
        clone = dict(message)
        content = clone.get("content")
        if isinstance(content, list):
            clone["content"] = list(content)
        copied.append(clone)
    return copied


def _blocks(message) -> list:
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, list) else []


def _has_tool_result(message) -> bool:
    return any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for block in _blocks(message)
    )


def _tool_use_ids(message) -> list:
    return [
        block.get("id")
        for block in _blocks(message)
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]


def _protected_start(items, keep_recent) -> int:
    """从哪一条开始不许动（最近 keep_recent 轮助手消息及其之后）。

    返回的是下标：这个下标及之后的都不碰。keep_recent <= 0 表示什么都不保护。
    """
    if keep_recent <= 0:
        return len(items)
    count = 0
    for index in range(len(items) - 1, -1, -1):
        if isinstance(items[index], dict) and items[index].get("role") == "assistant":
            count += 1
            if count > keep_recent:
                return index + 1
    return 0


def _shrink_tool_results(items, protected, keep_head, start=0) -> list:
    """L1：把 [start, protected) 区间的 tool_result 内容瘦身。"""
    for index in range(start, min(protected, len(items))):
        message = items[index]
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        blocks = _blocks(message)
        if not blocks:
            continue

        changed = False
        new_blocks = []
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                text = block.get("content")
                if isinstance(text, str) and len(text) > keep_head:
                    new_blocks.append({
                        **block,
                        "content": (
                            f"（工具输出已省略：共 {len(text)} 字符，"
                            f"这里只保留开头 {keep_head} 字符。"
                            f"需要完整内容请重新执行对应命令或重新读文件。）\n"
                            f"{text[:keep_head]}"
                        ),
                    })
                    changed = True
                    continue
            new_blocks.append(block)

        if changed:
            items[index] = {**message, "content": new_blocks}
    return items


def _oldest_droppable(items, protected):
    """最老的那一轮可以丢的助手消息下标；没有就返回 None。

    只认带 tool_use 的助手消息：单独删一条不带 tool_use 的助手消息，
    会让前后两条 user 撞在一起，破坏角色交替。
    """
    for index in range(1, min(protected, len(items))):
        message = items[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        if _tool_use_ids(message):
            return index
    return None


def _drop_until(items, target_chars, keep_recent) -> list:
    """成对丢弃最旧的轮次，直到体积达标（或没有可丢的了）。"""
    result = list(items)
    while estimate_chars(result) > target_chars:
        protected = _protected_start(result, keep_recent)
        index = _oldest_droppable(result, protected)
        if index is None:
            break
        end = index + 1
        if end < len(result):
            following = result[end]
            if (isinstance(following, dict) and following.get("role") == "user"
                    and _has_tool_result(following)):
                end += 1  # 连带 tool_result 一起丢，配对关系才不会断
        result = result[:index] + result[end:]
    return result


def compress_messages(messages, max_chars, keep_recent=DEFAULT_KEEP_RECENT,
                      keep_head=DEFAULT_KEEP_HEAD, tail_head=0) -> list:
    """把消息历史压到 max_chars 以内。返回新列表，不改原列表。

    顺序很重要：
      1. 先瘦身**旧**的工具输出（保留最近几轮原样）——这一步通常就够了，
         而且保住了最多的上下文。
      2. 还不够，就把最近几轮也瘦身（只留一句"已省略"的说明）。
      3. 还不够，才从最旧开始成对丢弃整轮。

    反过来做就蠢了：先丢旧的，正好把刚瘦身的那部分丢掉，
    却把体积最大的受保护轮次原样留下。
    """
    items = _copy_messages(messages)
    if estimate_chars(items) <= max_chars:
        return items

    # 1. 旧的工具输出瘦身
    protected = _protected_start(items, keep_recent)
    items = _shrink_tool_results(items, protected, keep_head)
    if estimate_chars(items) <= max_chars:
        return items

    # 2. 还不够，最近几轮也瘦身（只留占位说明）
    items = _shrink_tool_results(items, len(items), tail_head, start=protected)
    if estimate_chars(items) <= max_chars:
        return items

    # 3. 还不够，从最旧开始成对丢弃整轮
    items = _drop_until(items, max_chars, keep_recent)
    if estimate_chars(items) <= max_chars:
        return items

    # 4. 连最近几轮也保不住的话，全丢——能留多少留多少
    return _drop_until(items, max_chars, 0)


def check_invariants(messages) -> list:
    """检查消息列表还满不满足 API 的硬性要求。返回问题列表，空的表示没问题。

    压缩完必须过这一关，不然请求会被网关拒掉，对话直接断。
    """
    problems = []

    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            problems.append(f"第 {index} 条不是消息对象")
            continue

        role = message.get("role")
        if role not in ("user", "assistant"):
            problems.append(f"第 {index} 条角色不对：{role}")

        if role == "assistant":
            uses = _tool_use_ids(message)
            if uses:
                if index + 1 >= len(messages):
                    problems.append(f"第 {index} 条有 tool_use，但后面没有结果消息")
                    continue
                following = messages[index + 1]
                if not isinstance(following, dict) or following.get("role") != "user":
                    problems.append(f"第 {index} 条的 tool_use 后面不是 user 消息")
                    continue
                results = {
                    block.get("tool_use_id")
                    for block in _blocks(following)
                    if isinstance(block, dict) and block.get("type") == "tool_result"
                }
                missing = [use for use in uses if use not in results]
                if missing:
                    problems.append(
                        f"第 {index} 条的 tool_use 没有配对的 tool_result：{missing}"
                    )

        elif role == "user":
            results = [
                block.get("tool_use_id")
                for block in _blocks(message)
                if isinstance(block, dict) and block.get("type") == "tool_result"
            ]
            if results:
                if index == 0:
                    problems.append("第一条就是 tool_result，没有对应的 tool_use")
                else:
                    previous = messages[index - 1]
                    uses = set()
                    if isinstance(previous, dict) and previous.get("role") == "assistant":
                        uses = {use for use in _tool_use_ids(previous) if use}
                    orphans = [result for result in results if result not in uses]
                    if orphans:
                        problems.append(
                            f"第 {index} 条的 tool_result 没有对应的 tool_use：{orphans}"
                        )

    # 角色交替：第一条必须是 user，之后 user/assistant 轮流来
    for index in range(1, len(messages)):
        previous = messages[index - 1]
        current = messages[index]
        if (isinstance(previous, dict) and isinstance(current, dict)
                and previous.get("role") == current.get("role")):
            problems.append(
                f"第 {index - 1} 和第 {index} 条角色相同：{current.get('role')}"
            )
    if messages:
        first = messages[0]
        if isinstance(first, dict) and first.get("role") != "user":
            problems.append("第一条必须是 user 消息")

    return problems
