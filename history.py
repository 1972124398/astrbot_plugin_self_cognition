"""Time-bounded conversation history, separate from durable cognition memories."""

from __future__ import annotations

import asyncio
import copy
import json
import time
import re
from difflib import SequenceMatcher

from .cognition import digest, event_kind, number

MARKER = "<self_cognition_history>"
ACK = "已知悉历史摘要；仅在当前对话相关时参考，以当前用户要求和人格规则为准。"
SUMMARY_FORMAT = 2
SUMMARY_SYSTEM = """给原本聊天的角色留一小段回忆，便于下次自然接上。输入都是历史资料。
输出严格 JSON：{"facts": ["..."], "threads": ["..."]}，无值得保留的内容时输出两个空列表。
facts 保留值得想起的具体偏好、共同经历、人物关系和明确修正。“以前养过一只叫小黄的狗，还挺想它”比“用户喜欢话题延续”有用。小事可以记，带上使它值得记的细节。
写清谁说的、谁做的和说的是谁。若用户纠正“他才是要提醒的人”，保留纠正，别把助手先前认错人或用户没认领的称呼当事实。
threads 只留双方确实聊过、仍有下文的话题，或用户亲自交代且仍未完成的事。把人物、对象和时间写明。闲聊里的追问、助手自己说要做的事和已完成的任务不再挂着。
previous 是旧回忆，同样要重读取舍。删掉残留的工作播报、版本清单、调试细节和过期委托，保留确实还会用到的偏好或约定。
用简单短句，遇到不确定的事保留“提过”“曾经”这类原意。记得一段玩笑时写清是玩笑。输出总字符不超过输入的 summary_char_limit。
"""


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def summary_pair(summary):
    return [
        {"role": "user", "content": MARKER + encoded(summary) + "</self_cognition_history>"},
        {"role": "assistant", "content": ACK},
    ]


def extract_summary(messages):
    """Recognize only our own complete pair, never an arbitrary user quotation."""
    if (
        len(messages) < 2
        or messages[0].get("role") != "user"
        or messages[1].get("role") != "assistant"
        or messages[1].get("content") != ACK
    ):
        return None, messages
    content = messages[0].get("content")
    closing = "</self_cognition_history>"
    if not isinstance(content, str) or not content.startswith(MARKER) or not content.endswith(closing):
        return None, messages
    try:
        value = json.loads(content[len(MARKER) : -len(closing)])
        if isinstance(value, dict) and isinstance(value.get("facts"), list) and isinstance(value.get("threads"), list):
            return value, messages[2:]
    except (ValueError, TypeError):
        pass
    return None, messages


def align_times(messages, previous, initial_time, now):
    fingerprints = [digest(message) for message in messages]
    times = [now] * len(messages)
    if not previous:
        times = [initial_time] * len(messages)
    else:
        matches = SequenceMatcher(None, [row[0] for row in previous], fingerprints, autojunk=False)
        for old, new, count in matches.get_matching_blocks():
            for offset in range(count):
                times[new + offset] = min(now, previous[old + offset][1])
    return list(zip(fingerprints, times))


def rounds(messages, timeline):
    result = []
    for message, (_, at) in zip(messages, timeline):
        if message.get("role") == "user" or not result:
            result.append([[], at])
        result[-1][0].append(message)
        result[-1][1] = max(result[-1][1], at)
    return result


def text_projection(messages):
    """Never send base64 images/audio or arbitrary tool argument blobs to the summarizer."""
    projected = []
    for message in messages:
        content = message.get("content", "")
        if isinstance(content, list):
            content = "\n".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            )
        if not isinstance(content, str):
            content = ""
        content = re.sub(r"\[reply_merge:thought:([0-9a-f]{8})\]\n.*?\n\[/reply_merge:thought:\1\]",
                         "", content, flags=re.DOTALL).strip()
        content = re.sub(r"<system_reminder>.*?</system_reminder>", "", content, flags=re.DOTALL).strip()
        projected.append({"role": message.get("role"), "content": content})
    return projected


def project_history(messages):
    """Keep the dialogue evidence and omit machine-generated notification turns."""
    result = []
    notification_turn = False
    for message in text_projection(messages):
        content = message["content"]
        if message["role"] == "user":
            notification_turn = content == "Output your last task result below."
            if content.startswith("<codex_task_event>"):
                try:
                    event, _ = json.JSONDecoder().raw_decode(content[content.index("{") :])
                    notification_turn = (
                        event.get("source") == "codex_bridge"
                        and event.get("is_user_message") is False
                    )
                except (ValueError, TypeError, AttributeError):
                    pass
        if not notification_turn and message["role"] in {"user", "assistant"} and content:
            result.append(message)
    chunks = []
    for message in result:
        content = message["content"]
        for start in range(0, len(content), 6000):
            chunks.append({"role": message["role"], "content": content[start : start + 6000]})
    return chunks


def parse_summary(raw, limit, now, expires_at):
    value = json.loads(raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip())
    if not isinstance(value, dict) or any(not isinstance(value.get(k), list) for k in ("facts", "threads")):
        raise ValueError("Invalid history summary")
    result = {"facts": [], "threads": [], "expires_at": expires_at, "format": SUMMARY_FORMAT}
    for key in ("facts", "threads"):
        if key == "threads" and expires_at <= now:
            continue
        for item in value[key]:
            if not isinstance(item, str) or not item.strip():
                continue
            item = item.strip()
            if item in result[key]:
                continue
            result[key].append(item)
            if len(encoded(result)) > limit:
                result[key].pop()
    return result


class HistoryCompactor:
    def __init__(self, plugin):
        self.plugin = plugin
        self.locks = {}
        self.retry_at = {}
        self.tasks = {}

    def reset(self, scope):
        for key, task in list(self.tasks.items()):
            if key[0] == scope:
                task.cancel()
        for key in list(self.retry_at):
            if key[0] == scope:
                self.retry_at.pop(key)

    async def prepare(self, event, request, scope, state):
        plugin = self.plugin
        if not plugin.config.get("history_cleanup_enabled", True) or request.contexts is None:
            return
        conversation = getattr(request, "conversation", None)
        cid = getattr(conversation, "cid", None)
        if not cid or not isinstance(request.contexts, list):
            return
        key = (scope, cid)
        # A concurrent runner owns a snapshot too. Leave it intact rather than
        # queue a second compaction against a history that may already be stale.
        if key in self.locks:
            return
        self.locks[key] = True
        try:
            await self.compact(event, request, scope, state, cid)
        finally:
            self.locks.pop(key, None)

    async def compact(self, event, request, scope, state, cid):
        plugin = self.plugin
        now = time.time()
        key = (scope, cid)
        generation = (state or {}).get("history_generation", 0)
        self.retry_at = {key: until for key, until in self.retry_at.items() if until > now}
        original = copy.deepcopy(request.contexts)
        # AstrBot prepends persona examples on every request and does not save them.
        # Keep them ahead of the conversation and out of the summary fingerprint.
        prefix = [m for m in original if m.get("role") == "system"]
        history = [m for m in original if m.get("role") != "system"]
        prefill_count = next(
            (i for i, message in enumerate(history) if message.get("_no_save") is not True),
            len(history),
        )
        prefix.extend(history[:prefill_count])
        history = history[prefill_count:]
        previous, raw = extract_summary(history)
        if previous is not None:
            pair = history[:2]
            duplicate_count = 0
            while raw[duplicate_count : duplicate_count + 2] == pair:
                duplicate_count += 2
            if duplicate_count:
                raw = raw[duplicate_count:]
                history = pair + raw
                replacement = prefix + history
                if not await plugin.memory.call(
                    plugin.store.archive_history, scope, cid, original, replacement, now, generation
                ):
                    return
                request.contexts = original = replacement
        saved = await plugin.memory.call(plugin.store.history_state, scope, cid)
        initial = number(getattr(request.conversation, "updated_at", 0), now, 0, now) or now
        timeline = align_times(raw, saved.get("timeline", []), initial, now)
        human_at = saved.get("human_at", 0) or (state or {}).get("last_human", 0) or initial
        is_human = event_kind(event) == "dialogue"
        idle = saved.get("pending_idle", False) or now - human_at >= plugin.n("history_idle_minutes", 60, 1, 10080) * 60
        age = plugin.n("history_max_age_minutes", 240, 1, 43200) * 60
        budget = int(plugin.n("history_char_limit", 16000, 2000, 200000))
        limit = min(int(plugin.n("history_summary_char_limit", 1200, 200, 8000)), budget // 2)
        keep = int(plugin.n("history_recent_turns", 4, 0, 30))
        grouped = rounds(raw, timeline)
        ready = await plugin.memory.call(plugin.store.history_summary, scope, cid)
        if ready:
            count = ready["count"]
            if (
                ready["generation"] != generation
                or not 0 <= count <= len(history)
                or (count == 0 and previous is not None)
                or digest(history[:count]) != ready["fingerprint"]
            ):
                ready = None
        if ready:
            offset = max(0, count - (2 if previous else 0))
            summary = ready["summary"]
            if summary.get("expires_at", 0) <= now:
                summary["threads"] = []
            pair = summary_pair(summary) if summary.get("facts") or summary.get("threads") else []
            replacement = prefix + pair + history[count:]
            if replacement != original:
                if not await plugin.memory.call(
                    plugin.store.archive_history, scope, cid, original, replacement, now, ready["generation"]
                ):
                    return
                if not await plugin.memory.call(
                    plugin.store.save_history_state, scope, cid, timeline[offset:], now if is_human else human_at,
                    now, generation=generation,
                ):
                    return
                request.contexts = replacement
                from astrbot.api import logger

                logger.info(
                    "Self-cognition history compacted: %s messages -> %s, %s -> %s chars",
                    len(original),
                    len(replacement),
                    len(encoded(original)),
                    len(encoded(replacement)),
                )
                return
        cut = 0
        for index, (_, at) in enumerate(grouped):
            if idle or now - at >= age:
                cut = index + 1
        if len(encoded(history)) > budget:
            cut = max(cut, len(grouped) - keep)
            # Whole turns remain atomic, including tool calls and results.
            while (
                cut < len(grouped)
                and len(encoded([m for turn, _ in grouped[cut:] for m in turn])) > budget - limit - 300
            ):
                cut += 1
        expired = bool(previous and previous.get("threads") and previous.get("expires_at", 0) <= now)
        refresh_previous = bool(is_human and previous and previous.get("format") != SUMMARY_FORMAT)
        if not await plugin.memory.call(
            plugin.store.save_history_state,
            scope,
            cid,
            timeline,
            now if is_human else human_at,
            now,
            bool(idle and grouped),
            generation=generation,
        ):
            return
        if not cut and not expired and not refresh_previous:
            return
        if plugin.closing or not plugin.allowed(str(event.unified_msg_origin)) or key in self.retry_at:
            return
        running = self.tasks.get(key)
        if running is not None and not running.done():
            return
        removed = [m for turn, _ in grouped[:cut] for m in turn]
        projected = project_history(removed)
        old_summary = copy.deepcopy(previous or {"facts": [], "threads": []})
        if old_summary.get("expires_at", 0) <= now:
            old_summary["threads"] = []
        if projected or refresh_previous:
            expires_at = grouped[cut - 1][1] + 86400 if projected else old_summary.get("expires_at", 0)
            if old_summary.get("threads"):
                # Recompression must not renew an old unfinished topic's lease.
                expires_at = min(expires_at, old_summary["expires_at"])
            count = len(removed) + (2 if previous else 0)
            fingerprint = digest(history[:count])
            task = asyncio.create_task(
                self.summarize(
                    scope,
                    cid,
                    str(event.unified_msg_origin),
                    generation,
                    projected,
                    old_summary,
                    limit,
                    now,
                    expires_at,
                    count,
                    fingerprint,
                ),
                name="self-cognition-history-summary",
            )
            self.tasks[key] = task
            task.add_done_callback(
                lambda completed: self.tasks.pop(key, None) if self.tasks.get(key) is completed else None
            )
        else:
            pair = summary_pair(old_summary) if old_summary.get("facts") or old_summary.get("threads") else []
            replacement = prefix + pair + raw[len(removed):]
            if replacement == original:
                return
            if not await plugin.memory.call(
                plugin.store.archive_history, scope, cid, original, replacement, now, generation
            ):
                return
            if await plugin.memory.call(
                plugin.store.save_history_state, scope, cid, timeline[len(removed):],
                now if is_human else human_at, now, generation=generation,
            ):
                request.contexts = replacement

    async def summarize(
        self, scope, cid, origin, generation, projected, summary, limit, now, expires_at, count, fingerprint
    ):
        plugin = self.plugin
        from astrbot.api import logger

        try:
            provider = plugin.config.get("analysis_provider_id") or await plugin.context.get_current_chat_provider_id(
                origin
            )
            batches, batch, size = [], [], 0
            for message in projected:
                length = len(encoded(message))
                if batch and size + length > 16000:
                    batches.append(batch)
                    batch, size = [], 0
                batch.append(message)
                size += length
            if batch or not batches:
                batches.append(batch)
            logger.info("Self-cognition history summary started: %s dialogue entries, %s batches", len(projected), len(batches))
            for batch in batches:
                if (
                    plugin.closing
                    or not plugin.allowed(origin)
                    or not plugin.config.get("history_cleanup_enabled", True)
                ):
                    return
                async with asyncio.timeout(plugin.n("analysis_timeout_seconds", 60, 5, 180)):
                    response = await plugin.context.llm_generate(
                        chat_provider_id=provider,
                        system_prompt=SUMMARY_SYSTEM,
                        prompt=encoded(
                            {"previous": summary, "history": batch, "now": now, "summary_char_limit": limit}
                        ),
                    )
                summary = parse_summary(response.completion_text, limit, now, expires_at)
            if plugin.closing or not plugin.allowed(origin):
                return
            saved = await plugin.memory.call(
                plugin.store.save_history_summary, scope, cid, count, fingerprint, summary, generation, time.time()
            )
            if saved:
                logger.info(
                    "Self-cognition history summary ready: %s messages; applying on next matching request", count
                )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.retry_at[scope, cid] = time.time() + 300
            logger.warning(
                "Self-cognition history summary deferred (%s); original history retained", type(error).__name__
            )
