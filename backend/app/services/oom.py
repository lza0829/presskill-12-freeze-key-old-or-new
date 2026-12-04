from __future__ import annotations
import sqlite3
from app.services.common import now, row_dict


def active_node_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT id FROM nodes WHERE active='是' ORDER BY id LIMIT 1").fetchone()
    if not row:
        raise RuntimeError("无活动节点")
    return int(row["id"])


def get_pressure(conn: sqlite3.Connection, node_id: int) -> dict:
    row = conn.execute("SELECT * FROM pressure WHERE node_id=?", (node_id,)).fetchone()
    return row_dict(row)


SORT_KEYS = ("oom_score", "rss_mb", "started_at")


def get_rules(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT * FROM rules WHERE id=1").fetchone()
    return row_dict(row)


def is_frozen(rules: dict) -> bool:
    return (rules or {}).get("frozen") == "是"


def freeze_snapshot(conn: sqlite3.Connection, node_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM rules_freeze WHERE node_id=?", (node_id,)
    ).fetchone()
    return row_dict(row)


def listening_sort_key(conn: sqlite3.Connection, node_id: int) -> str:
    """冻结期间听冻结时抄下的旧键；未冻结听当前排序键。一次只听一种。"""
    rules = get_rules(conn)
    if is_frozen(rules):
        snap = freeze_snapshot(conn, node_id)
        if snap.get("frozen_sort_key"):
            return str(snap["frozen_sort_key"])
    return str(rules.get("sort_key") or SORT_KEYS[0])


def listening_mode(conn: sqlite3.Connection, node_id: int) -> str:
    return "旧序" if is_frozen(get_rules(conn)) else "新键"


def effective_rules(conn: sqlite3.Connection, node_id: int) -> dict:
    rules = get_rules(conn)
    snap = freeze_snapshot(conn, node_id)
    rules["生效排序键"] = listening_sort_key(conn, node_id)
    rules["听法"] = "旧序" if is_frozen(rules) else "新键"
    rules["旧键拓印"] = snap.get("frozen_sort_key")
    rules["新键拓印"] = rules.get("sort_key")
    rules["旧首位"] = snap.get("frozen_top_name")
    rules["旧首位ID"] = snap.get("frozen_top_id")
    return rules


def take_freeze_snapshot(conn: sqlite3.Connection, sort_key: str) -> None:
    """冻结那一拍抄下旧键与各节点旧首位；冻结期间改键不重抄。"""
    ts = now()
    conn.execute("DELETE FROM rules_freeze")
    for row in conn.execute("SELECT id FROM nodes ORDER BY id").fetchall():
        nid = int(row["id"])
        top = top_under_key(conn, nid, sort_key)
        conn.execute(
            "INSERT INTO rules_freeze(node_id, frozen_sort_key, frozen_top_id, frozen_top_name, at) "
            "VALUES (?,?,?,?,?)",
            (nid, sort_key, int(top["id"]) if top else None, top["name"] if top else None, ts),
        )


def top_under_key(conn: sqlite3.Connection, node_id: int, sort_key: str) -> dict | None:
    rows = conn.execute(
        "SELECT * FROM procs WHERE node_id=? AND alive='是' ORDER BY id", (node_id,)
    ).fetchall()
    prot = protected_ids(conn, node_id)
    items = []
    for r in rows:
        d = row_dict(r)
        d["受护"] = "是" if int(d["id"]) in prot else "否"
        d["可杀"] = "否" if d["受护"] == "是" else "是"
        items.append(d)
    items = order_items(items, sort_key)
    return first_killable(items)


def get_watermarks(conn: sqlite3.Connection, node_id: int) -> dict:
    row = conn.execute("SELECT * FROM watermarks WHERE node_id=?", (node_id,)).fetchone()
    return row_dict(row)


def get_throttle(conn: sqlite3.Connection, node_id: int) -> dict:
    row = conn.execute("SELECT * FROM throttle WHERE node_id=?", (node_id,)).fetchone()
    return row_dict(row)


def add_event(conn: sqlite3.Connection, node_id: int, kind: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO events(node_id, kind, detail, at) VALUES (?,?,?,?)",
        (node_id, kind, detail, now()),
    )


def protected_ids(conn: sqlite3.Connection, node_id: int) -> set[int]:
    rows = conn.execute(
        "SELECT proc_id FROM protect WHERE node_id=? AND active='是'",
        (node_id,),
    ).fetchall()
    ids = {int(r["proc_id"]) for r in rows}
    for r in conn.execute(
        "SELECT id FROM procs WHERE node_id=? AND protected='是' AND alive='是'",
        (node_id,),
    ):
        ids.add(int(r["id"]))
    return ids


def order_items(items: list[dict], sort_key: str) -> list[dict]:
    if sort_key == "rss_mb":
        items.sort(key=lambda x: (-int(x["rss_mb"]), int(x["id"])))
    elif sort_key == "started_at":
        items.sort(key=lambda x: (x["started_at"], -int(x["oom_score"]), int(x["id"])))
    else:
        items.sort(key=lambda x: (-int(x["oom_score"]), -int(x["rss_mb"]), int(x["id"])))
    items.sort(key=lambda x: (0 if x["可杀"] == "是" else 1,))
    return items


def list_candidates(conn: sqlite3.Connection, node_id: int) -> list[dict]:
    sort_key = listening_sort_key(conn, node_id)
    rows = conn.execute(
        "SELECT * FROM procs WHERE node_id=? AND alive='是' ORDER BY id",
        (node_id,),
    ).fetchall()
    prot = protected_ids(conn, node_id)
    items = []
    for r in rows:
        d = row_dict(r)
        d["受护"] = "是" if int(d["id"]) in prot else "否"
        d["可杀"] = "否" if d["受护"] == "是" else "是"
        items.append(d)
    items = order_items(items, sort_key)
    for idx, d in enumerate(items, start=1):
        d["顺位"] = idx
        d["排序键"] = sort_key
    return items


def first_killable(candidates: list[dict]) -> dict | None:
    for d in candidates:
        if d.get("可杀") == "是":
            return d
    return None


def refresh_verify(conn: sqlite3.Connection, node_id: int) -> None:
    p = get_pressure(conn, node_id)
    alive = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(rss_mb),0) AS s FROM procs WHERE node_id=? AND alive='是'",
        (node_id,),
    ).fetchone()
    dead = conn.execute(
        "SELECT COUNT(*) AS c FROM procs WHERE node_id=? AND alive='否'",
        (node_id,),
    ).fetchone()
    th = get_throttle(conn, node_id)
    eff = effective_rules(conn, node_id)
    last_kill = conn.execute(
        "SELECT proc_name, result FROM kill_log WHERE node_id=? ORDER BY id DESC LIMIT 1",
        (node_id,),
    ).fetchone()
    projections = [
        ("压力册", f"占用{p.get('used_mb',0)}/{p.get('total_mb',0)} 分{p.get('score',0)}"),
        ("进程台账", f"存活{alive['c']} RSS合计{alive['s']} 已死{dead['c']}"),
        ("限流态", f"{th.get('mode','无')}|帽{th.get('cap_mb',0)}"),
        (
            "冻结听法",
            f"听{eff['听法']} 生效{eff['生效排序键']} 旧键{eff['旧键拓印']} 新键{eff['新键拓印']} 旧首位{eff['旧首位']}",
        ),
        (
            "回执名",
            f"{last_kill['proc_name'] if last_kill else '无'} · {last_kill['result'] if last_kill else '-'}",
        ),
    ]
    conn.execute("DELETE FROM verify_proj WHERE node_id=?", (node_id,))
    ts = now()
    for kind, proj in projections:
        conn.execute(
            "INSERT INTO verify_proj(node_id, kind, projection, at) VALUES (?,?,?,?)",
            (node_id, kind, proj, ts),
        )


def recompute_score(conn: sqlite3.Connection, node_id: int) -> float:
    p = get_pressure(conn, node_id)
    if not p or not p.get("total_mb"):
        return 0.0
    used = int(p["used_mb"])
    total = int(p["total_mb"])
    score = round(used / total * 100.0, 1)
    conn.execute(
        "UPDATE pressure SET score=?, at=? WHERE node_id=?",
        (score, now(), node_id),
    )
    return score


def bump_pressure(conn: sqlite3.Connection, node_id: int, delta_mb: int) -> dict:
    p = get_pressure(conn, node_id)
    used = max(0, min(int(p["total_mb"]), int(p["used_mb"]) + delta_mb))
    conn.execute(
        "UPDATE pressure SET used_mb=?, at=? WHERE node_id=?",
        (used, now(), node_id),
    )
    score = recompute_score(conn, node_id)
    out = get_pressure(conn, node_id)
    out["score"] = score
    return out
