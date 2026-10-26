"""长期记忆向量回填/重算（手工脚本，pytest 不收集；**可能调 Embedding API**）

为什么需要：`memory_items.embedding`（A4）只在**写入时**按当时的记忆集策略计算。
把记忆集从"只按最近"改成"相关度+近因"（`policy.retrieval.mode = hybrid`）之后，
存量事实的 embedding 还是 NULL —— `build_memory_context` 对没有向量的条目只按近因兜底
（`_memory_score` 返回 `0.2*近因`），**不报错、日志干净、相关性排序基本不起作用**。
换向量模型/换维度之后必须 `--force` 重算：本地哈希向量是 512 维，远程模型可能是 1024 维，
`_cosine` 的 `zip(a,b)` 会静默截断到较短的那个，混存＝结果全错（与知识库 `manual_reembed.py` 同一个坑）。

只写 `memory_items.embedding` 一列，不删数据；向量化走与运行时完全相同的
`memory_service._embed_texts_for`，不复制第二套实现。

用法：
    cd fastapi && ../venv/bin/python tests/manual_memory_embed.py                # 只补空向量（按每套策略选后端）
    ../venv/bin/python tests/manual_memory_embed.py --set 1125                   # 只处理某个记忆集（可重复）
    ../venv/bin/python tests/manual_memory_embed.py --force                      # 全部重算（换模型后用这个）
    ../venv/bin/python tests/manual_memory_embed.py --dry-run --batch 16         # 只看会处理多少条
    ../venv/bin/python tests/manual_memory_embed.py --backend local              # 强制本地哈希向量（零成本）
"""

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiomysql  # noqa: E402

from app.config import settings  # noqa: E402
from app.services.memory_service import memory_service  # noqa: E402

DB = dict(host=settings.MYSQL_HOST, port=settings.MYSQL_PORT, user=settings.MYSQL_USER,
          password=settings.MYSQL_PASSWORD, db=settings.MYSQL_DATABASE, charset="utf8mb4")


async def embed_set(pool, st, force: bool, batch: int, dry: bool, backend: str) -> dict:
    policy = st["policy"]
    retrieval = dict(policy.get("retrieval") or {})
    if backend:
        retrieval["backend"] = backend
    if retrieval.get("mode") != "hybrid":
        print(f"· 记忆集 #{st['id']} {st['name']}：检索方式={retrieval.get('mode')}，不需要向量，跳过")
        return {"set": st["id"], "skip": retrieval.get("mode")}
    if retrieval.get("backend") == "api" and not (
        retrieval.get("base_url") and retrieval.get("model")
    ):
        print(f"· 记忆集 #{st['id']} {st['name']}：hybrid 但没配 embedding 地址/模型 → 跳过"
              f"（先用 --backend local 也可以）")
        return {"set": st["id"], "skip": "未配置 api"}

    where = "set_id=%s AND valid_to IS NULL" if force else "set_id=%s AND valid_to IS NULL AND embedding IS NULL"
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(f"SELECT id, content FROM memory_items WHERE {where} ORDER BY id", (st["id"],))
            rows = await cur.fetchall()
    desc = retrieval.get("model") or retrieval.get("backend")
    print(f"· 记忆集 #{st['id']} {st['name']}：待处理 {len(rows)} 条"
          f"（{'全部重算' if force else '仅空向量'}，{desc}）")
    if not rows or dry:
        return {"set": st["id"], "done": 0, "failed": 0, "dry": bool(rows and dry)}

    done, failed, dims = 0, 0, set()
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        texts = [(r[1] or "")[:1000] for r in part]
        try:
            vecs = await memory_service._embed_texts_for(retrieval, texts)
        except Exception as e:
            print(f"  ! 第 {i // batch + 1} 批向量化失败：{e}")
            failed += len(part)
            continue
        if len(vecs) != len(part):
            print(f"  ! 返回条数不一致（{len(vecs)} != {len(part)}），本批跳过")
            failed += len(part)
            continue
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                for (item_id, _), vec in zip(part, vecs):
                    if not vec:
                        failed += 1
                        continue
                    dims.add(len(vec))
                    await cur.execute(
                        "UPDATE memory_items SET embedding=%s WHERE id=%s",
                        (json.dumps(vec), item_id),
                    )
                    done += 1
                await conn.commit()
        print(f"  · {min(i + batch, len(rows))}/{len(rows)}")
    return {"set": st["id"], "done": done, "failed": failed, "dims": sorted(dims)}


async def main():
    ap = argparse.ArgumentParser(description="长期记忆事实向量回填（只写 memory_items.embedding）")
    ap.add_argument("--set", type=int, action="append", default=[], help="只处理这些记忆集 id（可重复）")
    ap.add_argument("--force", action="store_true", help="连已有向量的也重算（换模型/换维度后必须）")
    ap.add_argument("--batch", type=int, default=32, help="每批条数（默认 32）")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--backend", choices=["local", "api"], default="",
                    help="强制向量后端；默认按每套记忆集的策略")
    args = ap.parse_args()

    pool = await aiomysql.create_pool(**DB, autocommit=False)
    memory_service.set_pool(pool)
    try:
        sets = await memory_service.list_sets()
        if args.set:
            want = set(args.set)
            sets = [s for s in sets if s["id"] in want]
            missing = want - {s["id"] for s in sets}
            if missing:
                print(f"⚠️ 记忆集不存在：{sorted(missing)}")
        if not sets:
            print("没有要处理的记忆集")
            return
        results = []
        for st in sets:
            results.append(await embed_set(
                pool, st, args.force, max(1, args.batch), args.dry_run, args.backend))
        print("\n=== 汇总 ===")
        for r in results:
            if "skip" in r:
                print(f"  记忆集 #{r['set']}：跳过（{r['skip']}）")
            else:
                print(f"  记忆集 #{r['set']}：写入 {r['done']} 条，失败 {r['failed']} 条，"
                      f"维度 {r.get('dims') or '-'}{'（dry-run）' if r.get('dry') else ''}")
        dims = {d for r in results for d in (r.get("dims") or [])}
        if len(dims) > 1:
            print(f"⚠️ 出现多种维度 {sorted(dims)}：混存会让 _cosine 静默截断，请 --force 统一重算")
        total = sum(r.get("done", 0) for r in results)
        failed = sum(r.get("failed", 0) for r in results)
        print(f"\n完成：成功 {total} 条，失败 {failed} 条" + ("（dry-run 未写库）" if args.dry_run else ""))
    finally:
        pool.close()
        await pool.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
