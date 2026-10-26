"""被动记忆抽取（C3）：会话安静下来后，由模型从**已经聊过的内容**里补抽客户事实。

为什么要有它：主动写入（`memory_save` 工具）取决于模型这轮想不想记，漏记很常见；
被动抽取是同一套记忆的第二条入口，把「聊到了但没记」的事实补上。

边界（全部在代码里，不靠提示词）：
  ① 只对 `policy.write_mode` 为 `passive` / `both` 的记忆集生效（`explicit` 表示"只信任模型主动记"）；
  ② 会话必须**安静**了 `EXTRACT_IDLE_SECONDS` 才抽（边聊边抽 = 把半句话当结论）；
  ③ 每轮最多 `EXTRACT_MAX_CONVERSATIONS_PER_TICK` 个会话、每个会话最多 `EXTRACT_MAX_FACTS` 条，
     单条超 `ITEM_MAX_CHARS` 截断 —— 控 LLM 成本，也防一次性糊一大堆；
  ④ 认不出客户就跳过（不按群名/发言者乱建客户，宁可漏记）；
  ⑤ 命中 `policy.sensitive.forbid_patterns` 的条目不写；写的条目 `source='agent'`、`origin='自动抽取'`，
     与模型主动写的事实走同一套判重（`add_item`），不会重复。
"""

import json
import logging
from typing import Dict, List, Optional

from . import memory_service
from .memory_service import (
    ITEM_MAX_CHARS,
    normalize_clue,
    truncate,
)
from .memory_cleanup_service import _extract_json_array

logger = logging.getLogger(__name__)

EXTRACT_TICK_SECONDS = 300          # 每 5 分钟看一次
EXTRACT_IDLE_SECONDS = 120          # 会话安静 2 分钟才抽
EXTRACT_MAX_HISTORY_ENTRIES = 12    # 只看最近 12 条（6 轮）
EXTRACT_MAX_FACTS = 5
EXTRACT_MAX_CONVERSATIONS_PER_TICK = 20

SYSTEM_PROMPT = """你是"客户事实抽取器"。输入是一段客服与客户的对话，请抽出**值得长期记住的客户事实**。

值得记：客户的身份/公司/角色、偏好与禁忌、产品兴趣、订购意向、订单要点、承诺与约定时间、投诉与顾虑。
不值得记：寒暄、一次性的临时问答、能从知识库查到的通用信息、你自己的推测或评价、对方没说过的内容。

规则：
1. 每条一句话，只写客户的事实；单条不超过 %d 字；最多 %d 条。
2. 同一件事不要拆成多条；对话里没提到客户身份时不要编造客户名。
3. 只输出一个 JSON 数组（字符串数组），不要解释、不要 markdown 代码块；没有值得记的就输出 []。

输出示例：
["客户是苏州的经销商", "账期要求 35 天", "对交期很敏感，要求 7 天内发货"]""" % (
    ITEM_MAX_CHARS, EXTRACT_MAX_FACTS,
)


class MemoryExtractService:
    def __init__(self):
        self._task = None
        self._running = False

    async def start(self):
        import asyncio

        if self._task is not None:
            return
        self._running = True
        self._task = asyncio.get_event_loop().create_task(self._loop())
        logger.info(
            f"🫥 被动记忆抽取已启动（每 {EXTRACT_TICK_SECONDS // 60} 分钟检查一次，"
            f"会话安静 {EXTRACT_IDLE_SECONDS}s 后抽取）"
        )

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None

    async def _loop(self):
        import asyncio

        await asyncio.sleep(90)     # 让启动流程先跑完
        while self._running:
            try:
                await self.run_once()
            except Exception:
                logger.exception("被动记忆抽取出错（不影响服务）")
            await asyncio.sleep(EXTRACT_TICK_SECONDS)

    # ── 建表 ────────────────────────────────────────────

    async def ensure_table(self) -> None:
        async with memory_service._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """CREATE TABLE IF NOT EXISTS memory_extract_state (
                        conv_id BIGINT PRIMARY KEY,
                        extracted_at DATETIME NOT NULL,
                        KEY idx_extract_at (extracted_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
                )
                await conn.commit()

    # ── 一轮抽取 ────────────────────────────────────────

    async def run_once(self) -> Dict:
        """扫一遍「安静了、又有新内容」的会话。返回汇总（日志/测试用）。"""
        if not getattr(memory_service, "_pool", None):
            return {"ok": False, "note": "数据库未就绪", "conv": 0, "added": 0}
        await self.ensure_table()
        rows = await self._due_conversations()
        summary = {"ok": True, "conv": 0, "added": 0, "skipped": 0, "failed": 0}
        for r in rows:
            try:
                added, status = await self._extract_conversation(r)
            except Exception:
                logger.exception(f"被动抽取失败 conv={r['conv_id']}")
                added, status = 0, "failed"
            summary["conv"] += 1
            summary["added"] += added
            if status == "ok":
                pass
            elif status == "skipped":
                summary["skipped"] += 1
            else:
                summary["failed"] += 1
            await self._mark_done(int(r["conv_id"]))
        if summary["conv"]:
            logger.info(f"🫥 被动抽取完成 {summary}")
        return summary

    async def _due_conversations(self) -> List[dict]:
        async with memory_service._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """SELECT c.id, c.robot_id, c.room_name, c.speaker, c.room_type,
                              c.history, c.last_msg_at
                       FROM agent_conversations c
                       LEFT JOIN memory_extract_state s ON s.conv_id = c.id
                       WHERE c.last_msg_at < NOW() - INTERVAL %s SECOND
                         AND (s.extracted_at IS NULL
                              OR c.last_msg_at > s.extracted_at + INTERVAL 30 SECOND)
                       ORDER BY c.last_msg_at DESC
                       LIMIT %s""",
                    (EXTRACT_IDLE_SECONDS, EXTRACT_MAX_CONVERSATIONS_PER_TICK),
                )
                rows = await cur.fetchall()
        return [
            {"conv_id": r[0], "robot_id": r[1], "room_name": r[2] or "",
             "speaker": r[3] or "", "room_type": int(r[4] or 0),
             "history": r[5] or "[]", "last_msg_at": r[6]}
            for r in rows
        ]

    async def _mark_done(self, conv_id: int) -> None:
        async with memory_service._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """INSERT INTO memory_extract_state (conv_id, extracted_at)
                       VALUES (%s, NOW())
                       ON DUPLICATE KEY UPDATE extracted_at=NOW()""",
                    (conv_id,),
                )
                await conn.commit()

    async def _extract_conversation(self, conv: dict):
        """抽一个会话。返回 (写入条数, 状态)。状态: ok / skipped / failed。"""
        link = await memory_service.get_robot_memory_sets(conv["robot_id"])
        write_id = int(link.get("write") or 0)
        if not write_id:
            return 0, "skipped"
        st = await memory_service.get_set(write_id)
        if not st:
            return 0, "skipped"
        policy = st["policy"]
        if policy["write_mode"] == "explicit":
            return 0, "skipped"
        agent_id = int(st.get("cleanup_agent_id") or 0)
        if not agent_id:
            # 没有整理/抽取用的智能体就抽不了（不额外引入一份 LLM 配置）
            return 0, "skipped"

        # 线索 → 客户：群聊按发言者，私聊按会话名（与 memory_save 同一套规矩）
        clue = normalize_clue(conv["speaker"]) if conv["room_type"] in (1, 3) else normalize_clue(conv["room_name"])
        hit = await memory_service.resolve_customer(write_id, clue) if clue else None
        if not hit:
            return 0, "skipped"
        cid, customer_name = hit

        turns = self._recent_turns(conv["history"])
        if not turns:
            return 0, "skipped"

        from .agent_service import agent_service

        agent = await agent_service.get_agent(agent_id)
        if agent is None:
            return 0, "skipped"
        user_prompt = (
            f"客户：{customer_name}\n\n【最近的对话】\n" + turns
        )
        text = await agent_service._chat_completion(
            agent,
            [{"role": "system", "content": SYSTEM_PROMPT},
             {"role": "user", "content": user_prompt}],
            allow_extra_tools=False,
        )
        facts = _extract_json_array(text)
        if facts is None:
            logger.warning(f"被动抽取输出无法解析 conv={conv['conv_id']}: {str(text)[:120]}")
            return 0, "failed"
        added = 0
        for content in facts[:EXTRACT_MAX_FACTS]:
            content = (content or "").strip()[:ITEM_MAX_CHARS]
            if not content:
                continue
            if memory_service.check_sensitive(policy, content):
                continue
            try:
                if await memory_service.add_item(
                    write_id, cid, content, source="agent",
                    origin="自动抽取", policy=policy,
                ):
                    added += 1
            except ValueError:
                continue
        if added:
            logger.info(
                f"🫥 自动抽取 conv={conv['conv_id']} 客户={customer_name} 新增 {added} 条"
            )
        return added, "ok"

    @staticmethod
    def _recent_turns(history_json: str) -> str:
        """把最近几轮对话压成给模型看的文本（过长截断，避免把整个 session 塞进去）。"""
        try:
            data = json.loads(history_json or "[]")
        except Exception:
            return ""
        if not isinstance(data, list):
            return ""
        lines = []
        for msg in data[-EXTRACT_MAX_HISTORY_ENTRIES:]:
            if not isinstance(msg, dict):
                continue
            role = {"user": "客户", "assistant": "客服", "system": "系统"}.get(
                msg.get("role") or "", msg.get("role") or ""
            )
            content = str(msg.get("content") or "").strip()
            if not content:
                continue
            lines.append(f"{role}：{truncate(content, 300)}")
        return "\n".join(lines)


memory_extract_service = MemoryExtractService()
