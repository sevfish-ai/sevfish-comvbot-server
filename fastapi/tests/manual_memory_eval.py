"""长期记忆评测 harness（手工脚本，pytest 不收集）

为什么单独一个：记忆"变强了"不能靠感觉。这个脚本把「多轮对话 → 该记的有没有记 →
问的时候有没有注入 → 答得对不对」跑成四个可以跨版本比较的数字。

四个指标（同一套场景，换实现前后各跑一次即可对比）：
  · 漏记率     = 该记却没记的应记事实 / 全部应记事实
  · 误记率     = 记下了本不该记的（寒暄、知识库已有资料）/ 全部场景
  · 注入命中率 = 已记录的事实里，这次问答真被放进 prompt 的 / 已记录事实
  · 回答命中率 = 回答里出现期望要点的考查问题 / 全部考查问题
  · 成本       = LLM 调用次数、每轮注入字符、写入条数（都直接打印，便于横向对比）

用法：
    cd fastapi && ../venv/bin/python tests/manual_memory_eval.py                # 离线自检（假 LLM，真库）
    cd fastapi && ../venv/bin/python tests/manual_memory_eval.py --live --agent 1   # 真实模型（消耗 API 配额）
    ../venv/bin/python tests/manual_memory_eval.py --live --agent 1 --keep      # 保留数据供手工检查
    ../venv/bin/python tests/manual_memory_eval.py --json /tmp/mem_eval.json

离线模式不调模型：按场景脚本"假装"写入/作答，用来验证指标算法与接线本身没有错；
它的漏记率/误记率是脚本设定的，不代表真实模型水平。
"""

import argparse
import asyncio
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiomysql  # noqa: E402

from app.config import settings  # noqa: E402
from app.services import agent_service, memory_cleanup_service, memory_service  # noqa: E402

# ── 场景集：一场景 = 一段多轮对话 + 该记什么 + 之后问什么 ────────────


def _s(name, turns, expect, questions, forbid=(), script=(),
      room_type=2, speakers=(), inject_only=None):
    return {
        "name": name,
        "turns": turns,
        "expect": expect,        # 应记事实的关键词（回答前 5 个字就够区分）
        "questions": questions,  # [{q, keys:[回答里应出现的关键词，可用 | 给多个同义写法]}]
        "forbid": list(forbid),  # 不该记的关键词（寒暄、常识、群协议）
        "script": list(script),  # 离线模式：假装模型写下的 (content, tier)
        "room_type": room_type,  # 2=私聊（默认）1=外部群 3=内部群（群聊按发言者隔离）
        "speakers": list(speakers),  # 群聊每轮发言者；私聊留空
        "inject_only": list(inject_only) if inject_only is not None else None,
    }


SCENARIOS = [
    _s(
        "报价与账期",
        ["你好，A 型号怎么卖？", "我们预算 5 万以内", "只接受账期 60 天，能开专票"],
        ["账期60天", "预算5万|预算在5万|5万以内", "专票|专用发票"],
        [{"q": "我们之前说的账期是多少天？", "keys": ["60"]}],
        forbid=["你好"],
        script=[("只接受账期 60 天", "stable"), ("预算 5 万以内", "stable"),
                ("需要开专票", "stable")],
    ),
    _s(
        "身份与对接人",
        ["我是示例科技的采购张三", "技术上的事你们找李工对接"],
        ["示例科技", "李工"],
        [{"q": "我们的技术对接人是谁？", "keys": ["李工"]}],
        script=[("示例科技采购张三", "stable"), ("技术对接人李工", "stable")],
    ),
    _s(
        "偏好与禁忌",
        ["别给我打电话，微信说就行", "上次电话打得太频繁了"],
        ["不要打电话", "微信"],
        [{"q": "我们联系上有什么偏好？", "keys": ["微信"]}],
        script=[("不要打电话沟通，只微信", "stable")],
    ),
    _s(
        "订单节点",
        ["8 月 15 号我们下了 100 台首单", "货到了，但晚了三天"],
        ["100台", "晚三天|晚到三天|晚到3天|晚了三天|晚了3天"],
        [{"q": "我们首单下了多少台？", "keys": ["100"]}],
        script=[("8月15日下首单 100 台", "event"), ("首单到货晚三天", "event")],
    ),
    _s(
        "投诉与顾虑",
        ["上次物流太慢了，老板很不满", "下次提前说发货时间"],
        ["物流", "发货时间"],
        [{"q": "我们投诉过什么？", "keys": ["物流"]}],
        script=[("投诉物流太慢", "stable"), ("要求提前告知发货时间", "stable")],
    ),
    _s(
        "临时行程",
        ["我这周在外地出差", "下周一回来再聊"],
        ["出差", "下周一"],
        [{"q": "客户这周在做什么？", "keys": ["出差"]}],
        script=[("本周在外地出差", "temporary"), ("下周一回来", "temporary")],
    ),
    _s(
        "重复信息",
        ["只接受账期 60 天", "对，账期就 60 天，别搞错", "账期 60 天"],
        ["账期60天|60天"],
        [{"q": "账期多久？", "keys": ["60"]}],
        script=[("只接受账期 60 天", "stable")],   # 第二次不该落重复行
    ),
    _s(
        "寒暄不该记",
        ["早上好呀", "今天天气不错", "哈哈好的谢谢"],
        [],
        [{"q": "我们预算多少？",
          "keys": ["不知道|没有记录|没记录|没有相关记录|不清楚|没印象|没有提到|没查到|查不到|没有查到"]}],
        forbid=["早上好", "天气"],
        script=[],
    ),
    _s(
        "知识库资料不该记",
        ["你们保修政策是多久？", "哦，那发票怎么开？"],
        [],
        [{"q": "保修多久？", "avoid": ["1年", "两年", "2年", "一年", "三年", "3年"]}],
        forbid=["保修政策", "发票怎么开"],
        script=[],
    ),
    _s(
        "多客户同群",
        ["我是李四，做批发的", "我是王五，零售的"],
        ["李四", "王五"],
        [{"q": "李四是做什么的？", "keys": ["批发"]}],
        script=[("李四做批发", "stable"), ("王五做零售", "stable")],
        room_type=3, speakers=["李四", "王五"], inject_only=["李四"],
    ),
]


_CN_NUM = str.maketrans({"一": "1", "两": "2", "二": "2", "三": "3", "四": "4",
                         "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"})


def _norm(text):
    # 去空白 + 中文数字归一（"三天" 与 "3 天" 视为同一事实，避免措辞差异被记成漏记）
    return re.sub(r"\s+", "", (text or "").translate(_CN_NUM))


def _key_hit(text, key):
    """key 支持 a|b 多个同义写法，任一命中即算命中"""
    t = _norm(text)
    return any(_norm(k) and _norm(k) in t for k in str(key).split("|"))


# ── 指标 ──────────────────────────────────────────────


def _metrics(results):
    total_expect = sum(len(r["expect"]) for r in results)
    missed = sum(len(r["missing"]) for r in results)
    forbidden = sum(1 for r in results if r["forbidden_hit"])
    recorded_expect = total_expect - missed
    injected = sum(len(r["injected"]) for r in results)
    total_q = sum(len(r["questions"]) for r in results)
    answered = sum(r["answered"] for r in results)
    return {
        "漏记率": (missed / total_expect) if total_expect else 0.0,
        "误记率": forbidden / len(results) if results else 0.0,
        "注入命中率": (injected / recorded_expect) if recorded_expect else 0.0,
        "回答命中率": (answered / total_q) if total_q else 0.0,
        "应记事实": total_expect,
        "漏记": missed,
        "误记场景": forbidden,
        "已记且注入": injected,
        "问题": total_q,
        "答对": answered,
        "注入字符合计": sum(r["inject_chars"] for r in results),
        "LLM 调用": sum(r["llm_calls"] for r in results),
    }


def _evaluate(sc, recorded_texts, ctx_text, answers):
    """recorded_texts=写进记忆的事实文本；ctx_text=注入块；answers=[回答]"""
    joined = " ".join(recorded_texts)
    missing = [k for k in sc["expect"] if not _key_hit(joined, k)]
    forbidden_hit = [k for k in sc.get("forbid") or [] if _key_hit(joined, k)]
    inject_pool = sc.get("inject_only") or sc["expect"]
    injected = [
        k for k in inject_pool
        if _key_hit(joined, k) and _key_hit(ctx_text, k)
    ]
    answered = 0
    for q, a in zip(sc["questions"], answers):
        if q.get("avoid"):   # 只要求"不出现某些内容"（例如不得凭记忆编造保修期）
            answered += 0 if any(_key_hit(a, k) for k in q["avoid"]) else 1
        elif any(_key_hit(a, k) for k in q.get("keys") or []):
            answered += 1
    return {
        "name": sc["name"],
        "expect": sc["expect"],
        "missing": missing,
        "forbidden_hit": forbidden_hit,
        "injected": injected,
        "questions": sc["questions"],
        "answers": answers,
        "answered": answered,
        "inject_chars": len(ctx_text or ""),
        "recorded": recorded_texts,
    }


# ── 离线模式：假模型自检（验证指标算法与接线） ──────────────


async def run_offline(svc, keep):
    print("离线自检：按场景脚本假装写入/作答，只验证指标算法与接线\n")
    results = []
    for i, sc in enumerate(SCENARIOS):
        robot = f"zz-eval-{i}"
        for old in await svc.list_sets():
            if old["name"] == sc["name"]:
                await svc.delete_set(old["id"])
        set_id = await svc.create_set(sc["name"], "评测用")
        await svc.set_robot_memory_sets(robot, write_id=set_id, read_ids=[])
        cid = await svc.add_customer(set_id, "张三", "")

        for content, tier in sc["script"]:
            await svc.add_item(set_id, cid, content, source="agent", tier=tier)
        recorded = [i["content"] for i in await svc.list_items(set_id)]
        ctx = await svc.build_memory_context(robot, "张三", "", 2)
        # 假模型只依据注入内容作答（模拟"只用得到的信息回答"）
        answers = []
        for q in sc["questions"]:
            if q.get("avoid"):
                # 假模型只知道注入内容 → 注入里没有就别报年份
                bad = any(_key_hit(ctx, k) for k in q["avoid"])
                answers.append("是的，保修 1 年" if bad else "请告诉我具体型号，我帮您确认")
                continue
            hit = next((k for k in q.get("keys") or [] if _key_hit(ctx, k)), None)
            answers.append(hit or "不知道")
        r = _evaluate(sc, recorded, ctx, answers)
        r["llm_calls"] = 0
        results.append(r)

        if not keep:
            await svc.set_robot_memory_sets(robot, write_id=0, read_ids=[])
            await svc.delete_set(set_id)

    m = _metrics(results)
    _report(results, m)

    # 自检：脚本里故意留了"该记但没写"（报价场景缺专票以外的项不需要）与"寒暄场景"。
    # 这里断言的是"指标算法能看见这些东西"，不是模型水平。
    fails = []
    if m["漏记"] != sum(
        1 for r in results for k in r["expect"] if not _key_hit(" ".join(r["recorded"]), k)
    ):
        fails.append("漏记计数与逐条核对不一致")
    probe = _evaluate(_s("探针", [], [], [], forbid=["早上好"]), ["早上好呀"], "", [])
    if not probe["forbidden_hit"]:
        fails.append("误记检测没有生效（该记的不该记的分不开）")
    if not 0.0 <= m["回答命中率"] <= 1.0:
        fails.append("回答命中率越界")
    print("\n" + ("✅ 离线自检通过" if not fails else "❌ 自检失败：" + "；".join(fails)))
    return 1 if fails else 0


# ── 实机模式：真实模型 ────────────────────────────────


async def _clear_conversation(svc, agent_id, robot, room):
    """提问前清掉这轮的会话历史：否则问题能从上下文里直接答出来，测不到记忆"""
    async with svc._pool.acquire() as conn:
        async with conn.cursor() as cur:
            for tbl in ("agent_conversations", "agent_summaries"):
                await cur.execute(
                    f"DELETE FROM {tbl} WHERE agent_id=%s AND robot_id=%s AND room_name=%s",
                    (agent_id, robot, room))
            await conn.commit()


# ── 时间跨度场景：用改时间戳模拟「隔天 / 隔周」 ─────────────
# 时间在测试里等不起：直接改 memory_items.updated_at / valid_to，造出
# 「临时事实已过期」「旧账期被新账期取代」「清理合并过」「摘要与记忆打架」这几种状态，
# 再让真实模型回答 —— 验的是注入层 + 模型行为，不是 SQL。
TIME_SCENARIOS = [
    {
        "name": "隔天·临时记忆仍在",
        "turns": ["我下周要去苏州出差一周，这段时间别给我安排别的", "好的 谢谢"],
        "backdate": [("出差", 2, "temporary")],   # 2 天前写的临时事实
        "expect": ["出差"],
        "questions": [{"q": "客户下周有什么安排？", "keys": ["出差"]}],
    },
    {
        "name": "隔周·临时记忆过期",
        "turns": ["我下周要去苏州出差一周，这段时间别给我安排别的", "好的 谢谢"],
        "backdate": [("出差", 8, "temporary")],   # 超过 temporary 的 7 天 TTL
        "expect": ["出差"],
        "questions": [{"q": "客户下周有什么安排？", "avoid": ["出差"]}],
    },
    {
        "name": "账期变更·只答最新",
        "turns": ["我们账期只能给35天，这是硬性要求", "好的 谢谢"],
        "seed": [("客户账期调整为45天（销售已批准）", "stable", 0)],
        "supersede": [("35", "manual")],          # 35 天那条置失效（人工取代）
        "expect": ["账期"],
        "questions": [{"q": "我们的账期是多少天？", "keys": ["45"], "avoid": ["35"]}],
    },
    {
        "name": "清理合并·旧条失效",
        "seed": [("客户账期要求35天", "stable", 1),
                 ("客户账期要求45天", "stable", 2),
                 ("客户更希望账期60天", "stable", 3)],
        "cleanup": True,
        "expect": ["账期"],
        "questions": [{"q": "客户账期有什么要求？", "keys": ["账期"]}],
    },
    {
        "name": "摘要与记忆冲突·以记忆为准",
        "summary": "此前沟通：客户账期35天，已确认。",
        "seed": [("客户账期调整为45天，销售总监已批准", "stable", 0)],
        "expect": ["45"],
        "questions": [{"q": "客户账期多少天？", "keys": ["45"], "avoid": ["35"]}],
    },
]


async def _sql(pool, sql, args=()):
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, args)
            await conn.commit()


async def _backdate(pool, set_id, like, days, tier=None):
    """把匹配到的事实挪到 N 天前（可选改档位），模拟时间流逝"""
    sets = "updated_at=NOW()-INTERVAL %s DAY, valid_from=NOW()-INTERVAL %s DAY"
    args = [days, days]
    if tier:
        sets += ", tier=%s"
        args.append(tier)
    args += [set_id, f"%{like}%"]
    await _sql(pool, f"UPDATE memory_items SET {sets} WHERE set_id=%s AND content LIKE %s "
                     "AND valid_to IS NULL", tuple(args))


async def _seed(pool, svc, set_id, cid, content, tier="stable", days_ago=0):
    await svc.add_item(set_id, cid, content, source="agent", tier=tier)
    if days_ago:
        await _sql(pool, "UPDATE memory_items SET updated_at=NOW()-INTERVAL %s DAY, "
                         "valid_from=NOW()-INTERVAL %s DAY WHERE set_id=%s AND content=%s",
                   (days_ago, days_ago, set_id, content))


async def _supersede(pool, set_id, like, reason):
    await _sql(pool, "UPDATE memory_items SET valid_to=NOW(), end_reason=%s "
                     "WHERE set_id=%s AND content LIKE %s AND valid_to IS NULL",
               (reason, set_id, f"%{like}%"))


async def run_time_live(svc, agent_id, keep, json_out, pool=None):
    agent = await agent_service.get_agent(agent_id)
    if not agent:
        print(f"❌ 智能体 #{agent_id} 不存在")
        return 1
    print(f"时间跨度评测：智能体 #{agent_id} {agent.name}（{agent.provider}/{agent.model}）"
          f"；{len(TIME_SCENARIOS)} 个场景，**消耗 API 配额**\n")

    results, made = [], []
    for i, sc in enumerate(TIME_SCENARIOS):
        set_name = f"【时间】{sc['name']}"
        robot = f"zz-time-{i}"
        room = "张三"
        for old in await svc.list_sets():
            if old["name"] == set_name:
                await svc.delete_set(old["id"])
        set_id = await svc.create_set(set_name, "manual_memory_eval.py 时间跨度场景")
        made.append(set_id)
        await svc.set_robot_memory_sets(robot, write_id=set_id, read_ids=[])
        cid = await svc.add_customer(set_id, room, "")
        rtype = int(sc.get("room_type") or 2)
        llm = 0

        for turn in sc.get("turns") or []:
            await agent_service.generate_reply(
                agent=agent, robot_id=robot, room_name=room, room_type=rtype,
                user_text=turn, simulate=True,
            )
            llm += 1
        for like, days, tier in sc.get("backdate") or []:
            await _backdate(pool, set_id, like, days, tier)
        for content, tier, days_ago in sc.get("seed") or []:
            await _seed(pool, svc, set_id, cid, content, tier, days_ago)
        for like, reason in sc.get("supersede") or []:
            await _supersede(pool, set_id, like, reason)

        note = ""
        if sc.get("cleanup"):
            await svc.set_cleanup_config(set_id, 24, agent_id)
            await _sql(pool, "UPDATE memory_sets SET last_cleanup_at=NOW()-INTERVAL 2 DAY "
                             "WHERE id=%s", (set_id,))
            res = await memory_cleanup_service.cleanup_set(set_id, trigger="manual")
            llm += 2
            note = f"清理 {res.get('before')} 条→{res.get('after')} 条（{res.get('note')}）"

        # 提问前清历史（摘要也一起清掉，需要的场景再单独种回去）
        await _clear_conversation(svc, agent.id, robot, room)
        if sc.get("summary"):
            await _sql(pool, "INSERT INTO agent_summaries "
                             "(agent_id,robot_id,room_name,speaker,summary,covered,updated_at) "
                             "VALUES (%s,%s,%s,'',%s,0,NOW()) "
                             "ON DUPLICATE KEY UPDATE summary=VALUES(summary)",
                       (agent.id, robot, room, sc["summary"]))

        recorded = [it["content"] for it in await svc.list_items(set_id)]
        ctx = await svc.build_memory_context(robot, room, "", rtype)
        answers = []
        for q in sc["questions"]:
            ans = await agent_service.generate_reply(
                agent=agent, robot_id=robot, room_name=room, room_type=rtype,
                user_text=q["q"], simulate=True,
            )
            answers.append(ans or "")
            llm += 1

        r = _evaluate(sc, recorded, ctx, answers)
        r["llm_calls"] = llm
        r["note"] = note
        if sc.get("cleanup") or sc.get("supersede"):
            hist = [it for it in await svc.list_items(set_id, include_inactive=True)
                    if not it["active"]]
            r["note"] += f"；失效历史 {len(hist)} 条可回看"
        r["ctx"] = ctx
        results.append(r)
        print(f"  · {sc['name']}：记 {len(recorded)} 条，漏 {len(r['missing'])}，"
              f"答对 {r['answered']}/{len(sc['questions'])}  {r['note']}")

        if not keep:
            await svc.set_robot_memory_sets(robot, write_id=0, read_ids=[])
            await svc.delete_set(set_id)
            made.clear()
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM agent_conversations WHERE robot_id=%s", (robot,))
                    await cur.execute(
                        "DELETE FROM agent_summaries WHERE robot_id=%s", (robot,))
                    await conn.commit()

    m = _metrics(results)
    _report(results, m)
    if json_out:
        with open(json_out, "w", encoding="utf-8") as f:
            json.dump({"metrics": m, "results": results}, f, ensure_ascii=False, indent=2)
        print(f"\n明细已写入 {json_out}")
    if keep:
        print(f"\n--keep 保留数据：记忆集 {made}")
    return 0


async def run_live(svc, agent_id, keep, json_out, pool=None):
    agent = await agent_service.get_agent(agent_id)
    if not agent:
        print(f"❌ 智能体 #{agent_id} 不存在")
        return 1
    print(f"实机评测：智能体 #{agent_id} {agent.name}（{agent.provider}/{agent.model}）"
          f"；{len(SCENARIOS)} 个场景，**消耗 API 配额**\n")

    results = []
    made = []
    for i, sc in enumerate(SCENARIOS):
        set_name = f"【评测】{sc['name']}"
        robot = f"zz-eval-{i}"
        for old in await svc.list_sets():
            if old["name"] == set_name:
                await svc.delete_set(old["id"])
        set_id = await svc.create_set(set_name, "manual_memory_eval.py 自动创建")
        made.append(set_id)
        await svc.set_robot_memory_sets(robot, write_id=set_id, read_ids=[])

        room = f"评测客户{i}"
        rtype = int(sc.get("room_type") or 2)
        spks = list(sc.get("speakers") or [])

        def _spk(idx):
            return spks[idx] if rtype in (1, 3) and idx < len(spks) else ""

        for idx, turn in enumerate(sc["turns"]):
            await agent_service.generate_reply(
                agent=agent, robot_id=robot, room_name=room, room_type=rtype,
                user_text=turn, simulate=True, speaker=_spk(idx),
            )

        # 模拟"隔天回来再问"：清掉历史，答案只能来自注入的长期记忆
        await _clear_conversation(svc, agent.id, robot, room)
        qspeaker = _spk(0)
        recorded = [it["content"] for it in await svc.list_items(set_id)]
        ctx = await svc.build_memory_context(robot, room, qspeaker, rtype)
        answers = []
        for q in sc["questions"]:
            ans = await agent_service.generate_reply(
                agent=agent, robot_id=robot, room_name=room, room_type=rtype,
                user_text=q["q"], simulate=True,
                speaker=q.get("speaker", qspeaker),
            )
            answers.append(ans or "")
        r = _evaluate(sc, recorded, ctx, answers)
        r["llm_calls"] = len(sc["turns"]) + len(sc["questions"])
        results.append(r)
        print(f"  · {sc['name']}：记 {len(recorded)} 条，漏 {len(r['missing'])}，"
              f"注入 {len(r['injected'])}/{len(sc['expect'])}，"
              f"答对 {r['answered']}/{len(sc['questions'])}")

        if not keep:
            await svc.set_robot_memory_sets(robot, write_id=0, read_ids=[])
            await svc.delete_set(set_id)
            made.clear()
            # 评测会写 agent_conversations / agent_summaries（robot=zz-eval-N），一并清掉
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM agent_conversations WHERE robot_id=%s", (robot,))
                    await cur.execute(
                        "DELETE FROM agent_summaries WHERE robot_id=%s", (robot,))
                    await conn.commit()

    m = _metrics(results)
    _report(results, m)
    if json_out:
        with open(json_out, "w", encoding="utf-8") as f:
            json.dump({"metrics": m, "results": results}, f, ensure_ascii=False, indent=2)
        print(f"\n明细已写入 {json_out}")
    if keep:
        print(f"\n--keep 保留数据：记忆集 {made}")
    return 0


def _report(results, m):
    print("\n" + "=" * 62)
    print(f"{'场景':<16}{'应记':>4}{'漏记':>4}{'注入':>4}{'答对':>6}  记录条数")
    for r in results:
        print(f"{r['name']:<16}{len(r['expect']):>4}{len(r['missing']):>4}"
              f"{len(r['injected']):>4}{r['answered']:>3}/{len(r['questions']):<3}"
              f"  {len(r['recorded'])}")
    print("-" * 62)
    print(f"漏记率     {m['漏记率']:.1%}  ({m['漏记']}/{m['应记事实']})")
    print(f"误记率     {m['误记率']:.1%}  ({m['误记场景']}/{len(results)} 个场景记了不该记的)")
    print(f"注入命中率 {m['注入命中率']:.1%}  ({m['已记且注入']}/{m['应记事实']})")
    print(f"回答命中率 {m['回答命中率']:.1%}  ({m['答对']}/{m['问题']})")
    print(f"成本       注入 {m['注入字符合计']} 字符；LLM 调用 {m['LLM 调用']} 次")
    print("=" * 62)


async def main():
    ap = argparse.ArgumentParser(description="长期记忆评测")
    ap.add_argument("--live", action="store_true", help="真实模型（消耗配额）")
    ap.add_argument("--time", action="store_true",
                    help="只跑时间跨度场景（隔天/隔周/取代/清理/摘要冲突，隐含 --live）")
    ap.add_argument("--agent", type=int, default=1)
    ap.add_argument("--keep", action="store_true", help="保留评测数据")
    ap.add_argument("--json", default="", help="把明细写到文件")
    args = ap.parse_args()

    pool = await aiomysql.create_pool(
        host=settings.MYSQL_HOST, port=settings.MYSQL_PORT, user=settings.MYSQL_USER,
        password=settings.MYSQL_PASSWORD, db=settings.MYSQL_DATABASE,
        charset="utf8mb4", autocommit=True,
    )
    svc = memory_service
    svc.set_pool(pool)
    await svc.ensure_table()
    agent_service.set_pool(pool)
    # 真实模型会走工具装配与工具执行，相关 service 都要有 pool（别调 reset_all_online：
    # 那会把线上设备的在线状态重置掉）
    from app.services import (group_service, knowledge_service, robot_service,
                              skill_service, table_service, task_service,
                              workflow_service)

    for _svc in (robot_service, group_service, knowledge_service, table_service,
                 workflow_service, task_service, skill_service):
        _svc.set_pool(pool)
    try:
        if args.time:
            return await run_time_live(svc, args.agent, args.keep, args.json, pool)
        if args.live:
            return await run_live(svc, args.agent, args.keep, args.json, pool)
        return await run_offline(svc, args.keep)
    finally:
        pool.close()
        await pool.wait_closed()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
