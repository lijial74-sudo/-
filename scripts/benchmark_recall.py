"""用临时 SQLite 库和合成对话测本地回忆路径，无 QQ、无模型请求。"""
from __future__ import annotations

from array import array
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from dafeiyu_lite.storage import LiteStore


@contextmanager
def measure(label: str):
    started = perf_counter()
    yield
    print(f"{label}  {(perf_counter() - started) * 1000:.1f} ms")


def run(path: Path) -> None:
    scope = "private:example"
    count = 30_000
    store = LiteStore(path)
    # 模拟升级前已积累的聊天记录，正文只在第 3 条提及过一次帆布鞋。
    with closing(store._connect()) as db, db:
        db.executemany(
            "INSERT INTO turns(scope_key, role, sender_id, content, created_at) VALUES (?,?,?,?,?)",
            ((scope, "user" if i % 2 == 0 else "assistant", "example" if i % 2 == 0 else "dafeiyu",
              "上次下大雨，帆布鞋都湿透了" if i == 2 else
              f"今天路过图书馆，日常阅读一段，这个故事里的主角接下来会怎样呢。我刚读到了第{i}页。",
              1_700_000_000 + i * 30) for i in range(count)),
        )
        db.execute("DELETE FROM kv_state WHERE key='detail_backfill_before'")
    with measure("重开旧库并建立首批索引"):
        store = LiteStore(path)
    with measure("完成余下的索引"):
        while store.backfill_turn_details():
            pass
    with measure("查询罕见旧事 × 20"):
        for _ in range(20):
            results = store.search_turn_details(scope, "又下雨了", before_id=count - 12)
            assert results and "帆布鞋" in results[0].content
    with measure("查询常见话题 × 5"):
        for _ in range(5):
            results = store.search_turn_details(scope, "图书馆", before_id=count - 12)
            assert results
    with measure("首次切分历史情景"):
        created = store.sync_turn_episodes(scope)
    with measure("无新增消息 × 3"):
        for _ in range(3):
            added = store.sync_turn_episodes(scope)
            assert not added
    store.append_turn(scope, role="user", sender_id="example", content="今天新办了张图书卡")
    with measure("新增一条消息后切分"):
        added = store.sync_turn_episodes(scope)
        assert added == 1
    vector = array("f", [1] + [0] * 767)
    with closing(store._connect()) as db, db:
        db.execute("UPDATE turn_episodes SET vec=?,model='sample',dim=768", (vector.tobytes(),))
    with measure(f"检索约 {created} 个 768 维模拟情景向量"):
        hits = store.search_turn_episodes(scope, vector, model="sample", dim=768)
        assert len(hits) == 2


if __name__ == "__main__":
    with TemporaryDirectory(prefix="fish-recall-") as tmp:
        run(Path(tmp) / "history.db")
