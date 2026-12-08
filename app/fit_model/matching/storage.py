"""Immutable SQLite snapshots support exact replay. Contains sensitive business evidence."""
import json
import sqlite3
from .engine import canonical, evaluate, InputError


class RunStore:
    # 建立匹配运行结果和快照索引表。创建 RunStore 实例时调用。
    def __init__(self, path):
        self.path = str(path)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, snapshot_id TEXT NOT NULL, input_hash TEXT NOT NULL, input_json TEXT NOT NULL, output_json TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS snapshots (snapshot_id TEXT PRIMARY KEY, content_hash TEXT NOT NULL)")

    # 计算匹配结果并按请求与快照标识去重保存。供 RunStore.recompute、_process_personnel_jobs 调用。
    def save(self, payload):
        result = evaluate(payload)
        from hashlib import sha256
        snapshot = {k: v for k, v in payload.items() if k not in ("request_id", "rule_version", "score_version")}
        digest = sha256(canonical(snapshot).encode()).hexdigest()
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT input_hash, output_json FROM runs WHERE request_id=?", (payload["request_id"],)).fetchone()
            if old:
                if old[0] != result["input_hash"]:
                    raise InputError("request_id already used with different input")
                return json.loads(old[1])
            snap = db.execute("SELECT content_hash FROM snapshots WHERE snapshot_id=?", (payload["snapshot_id"],)).fetchone()
            if snap and snap[0] != digest:
                raise InputError("snapshot_id is immutable; create a new snapshot for changes")
            db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?)", (payload["snapshot_id"], digest))
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", (result["run_id"], payload["request_id"], payload["snapshot_id"], result["input_hash"], canonical(payload), canonical(result)))
        return result

    # 用原始输入重放匹配计算并核对输出。由 do_POST 分发 /fit/replay 请求时调用。
    def replay(self, run_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT input_json, output_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            raise KeyError(run_id)
        result = evaluate(json.loads(row[0]))
        return {"run_id": run_id, "identical": canonical(result) == row[1], "result": result}

    # 使用新快照重新计算同一任务并保留原结果。由 do_POST 分发 /fit/recompute 请求时调用。
    def recompute(self, previous_run_id, payload):
        """New evidence never overwrites historical evidence. Recompute all current candidates."""
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT input_json FROM runs WHERE run_id=?", (previous_run_id,)).fetchone()
        if not row:
            raise KeyError(previous_run_id)
        previous = json.loads(row[0])
        if payload.get("snapshot_id") == previous["snapshot_id"] or payload.get("request_id") == previous["request_id"]:
            raise InputError("Recompute requires new snapshot_id and request_id")
        if payload.get("task", {}).get("task_id") != previous["task"]["task_id"]:
            raise InputError("Recompute must refer to the same task")
        result = self.save(payload)
        return {"previous_run_id": previous_run_id, "strategy": "FULL_TASK_RECOMPUTE", "result": result}
