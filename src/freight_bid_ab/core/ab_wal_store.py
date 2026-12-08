"""SQLite WAL 乐观锁状态存储、只读路径自动降级与原子 JSON 落盘。"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any


class FreightABError(Exception):
    """领域基础异常，携带机器可读错误码与 HTTP 状态映射。"""

    def __init__(
        self,
        message: str,
        error_code: str = "ERR_INVALID_PAYLOAD",
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.status_code = status_code
        self.details = details or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error_code": self.error_code,
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class StaleVersionError(FreightABError):
    """乐观锁版本号不匹配异常。"""

    def __init__(self, layer_id: str, expected_version: int, actual_version: int) -> None:
        super().__init__(
            message=(
                f"Layer '{layer_id}' version conflict: expected {expected_version}, "
                f"current is {actual_version}"
            ),
            error_code="ERR_VERSION_CONFLICT",
            status_code=409,
            details={
                "layer_id": layer_id,
                "expected_version": expected_version,
                "actual_version": actual_version,
            },
        )


class LayerNotFoundError(FreightABError):
    """目标实验层不存在异常。"""

    def __init__(self, layer_id: str) -> None:
        super().__init__(
            message=f"Experiment layer '{layer_id}' does not exist",
            error_code="ERR_LAYER_NOT_FOUND",
            status_code=404,
            details={"layer_id": layer_id},
        )


class InvalidTransitionError(FreightABError):
    """非法熔断状态迁移异常。"""

    def __init__(self, layer_id: str, from_state: str, to_state: str) -> None:
        super().__init__(
            message=f"Invalid state transition for layer '{layer_id}': {from_state} -> {to_state}",
            error_code="ERR_INVALID_TRANSITION",
            status_code=409,
            details={
                "layer_id": layer_id,
                "from_state": from_state,
                "to_state": to_state,
            },
        )


def utc_now_iso() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def load_json_file(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as fh:
        return json.load(fh)


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """使用同目录临时文件 + fsync + os.replace 原子写入 JSON。"""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


def compute_routing_digest(layer_rows: list[dict[str, Any]]) -> str:
    """对所有实验层的状态、版本号与实验配置生成确定性 SHA-256 路由摘要。"""
    canonical = []
    for row in sorted(layer_rows, key=lambda item: item["layer_id"]):
        canonical.append(
            {
                "layer_id": row["layer_id"],
                "domain_id": row["domain_id"],
                "salt": row["salt"],
                "baseline_variant": row["baseline_variant"],
                "state": row["state"],
                "version": int(row["version"]),
                "tripped_experiments": sorted(row.get("tripped_experiments", [])),
                "experiments": sorted(
                    row.get("experiments", []),
                    key=lambda exp: exp.get("experiment_id", ""),
                ),
            }
        )
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ABWalStore:
    """支持 SQLite WAL 乐观锁与只读路径自动回退的实验状态存储。"""

    def __init__(self, db_path: str | Path) -> None:
        self.requested_path = Path(db_path)
        self.degraded_storage = False
        self.fallback_reason: str | None = None
        self.active_path = self.requested_path
        self._lock = threading.RLock()
        self._prepare_database()

    def _open_connection(self, path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # journal_mode=WAL 是数据库文件级持久属性，仅在初始化连接上设置一次；
        # 新连接只需设置连接级的 synchronous/busy_timeout，避免高频建连开销。
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _prepare_database(self) -> None:
        try:
            self._init_at_path(self.requested_path)
        except (OSError, sqlite3.Error) as exc:
            fallback_dir = Path(tempfile.mkdtemp(prefix="freight_bid_ab_fallback_"))
            fallback_path = fallback_dir / "freight_bid_ab_fallback.sqlite3"
            self.degraded_storage = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            self.active_path = fallback_path
            self._init_at_path(fallback_path)

    def _init_at_path(self, path: Path) -> None:
        parent = path.parent
        if parent.exists() and not parent.is_dir():
            raise OSError(f"Database parent path is blocked by a non-directory file: {parent}")
        parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.is_dir():
            raise OSError(f"Database path points to a directory: {path}")
        conn = self._open_connection(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS experiment_layers (
                    layer_id TEXT PRIMARY KEY,
                    domain_id TEXT NOT NULL,
                    salt TEXT NOT NULL,
                    baseline_variant TEXT NOT NULL,
                    state TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    tripped_experiments_json TEXT NOT NULL,
                    experiments_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS routing_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS routing_decisions (
                    ticket_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    driver_id TEXT NOT NULL,
                    lane_id TEXT NOT NULL,
                    routing_digest TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS breaker_vouchers (
                    voucher_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    from_state TEXT NOT NULL,
                    to_state TEXT NOT NULL,
                    previous_version INTEGER NOT NULL,
                    new_version INTEGER NOT NULL,
                    routing_digest TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS layer_version_bindings (
                    layer_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    previous_version INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    routing_digest TEXT NOT NULL,
                    change_kind TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (layer_id, version)
                )
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _decode_layer_row(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "layer_id": row["layer_id"],
            "domain_id": row["domain_id"],
            "salt": row["salt"],
            "baseline_variant": row["baseline_variant"],
            "state": row["state"],
            "version": int(row["version"]),
            "tripped_experiments": json.loads(row["tripped_experiments_json"]),
            "experiments": json.loads(row["experiments_json"]),
            "updated_at": row["updated_at"],
            "updated_by": row["updated_by"],
            "reason": row["reason"],
        }

    def _refresh_digest_in_tx(self, conn: sqlite3.Connection) -> str:
        rows = [
            self._decode_layer_row(r)
            for r in conn.execute("SELECT * FROM experiment_layers ORDER BY layer_id").fetchall()
        ]
        digest = compute_routing_digest(rows)
        conn.execute(
            """
            INSERT INTO routing_meta (meta_key, meta_value, updated_at)
            VALUES ('routing_digest', ?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET
                meta_value = excluded.meta_value,
                updated_at = excluded.updated_at
            """,
            (digest, utc_now_iso()),
        )
        return digest

    def seed_layers_if_empty(self, layers: list[dict[str, Any]], actor: str = "bootstrap") -> str:
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                conn.execute("BEGIN IMMEDIATE;")
                count = conn.execute("SELECT COUNT(*) FROM experiment_layers").fetchone()[0]
                if count == 0:
                    now = utc_now_iso()
                    for layer in layers:
                        conn.execute(
                            """
                            INSERT INTO experiment_layers (
                                layer_id, domain_id, salt, baseline_variant,
                                state, version, tripped_experiments_json,
                                experiments_json, updated_at, updated_by, reason
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                layer["layer_id"],
                                layer["domain_id"],
                                layer["salt"],
                                layer["baseline_variant"],
                                layer.get("state", "ACTIVE"),
                                int(layer.get("version", 1)),
                                json.dumps(layer.get("tripped_experiments", []), ensure_ascii=False),
                                json.dumps(layer.get("experiments", []), ensure_ascii=False),
                                now,
                                actor,
                                "initial_seed",
                            ),
                        )
                digest = self._refresh_digest_in_tx(conn)
                conn.execute("COMMIT;")
                return digest
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def list_layers(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                rows = conn.execute("SELECT * FROM experiment_layers ORDER BY layer_id").fetchall()
                return [self._decode_layer_row(r) for r in rows]
            finally:
                conn.close()

    def get_layer(self, layer_id: str) -> dict[str, Any]:
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                row = conn.execute(
                    "SELECT * FROM experiment_layers WHERE layer_id = ?",
                    (layer_id,),
                ).fetchone()
                if row is None:
                    raise LayerNotFoundError(layer_id)
                return self._decode_layer_row(row)
            finally:
                conn.close()

    def get_routing_digest(self) -> str:
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                row = conn.execute(
                    "SELECT meta_value FROM routing_meta WHERE meta_key = 'routing_digest'"
                ).fetchone()
                if row is not None:
                    return str(row["meta_value"])
                rows = [
                    self._decode_layer_row(r)
                    for r in conn.execute("SELECT * FROM experiment_layers ORDER BY layer_id").fetchall()
                ]
                return compute_routing_digest(rows)
            finally:
                conn.close()

    def get_routing_view(self) -> tuple[list[dict[str, Any]], str]:
        """在单个只读事务内原子读取全部实验层行与当前 routing_digest。

        并发切版时，调用方据此拿到的 ``(layers, digest)`` 一定来自同一个已提交
        版本，避免 ``list_layers()`` 与 ``get_routing_digest()`` 两次读之间插入
        状态迁移而导致裁决单摘要与实际生效版本错位。
        """
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                conn.execute("BEGIN;")
                try:
                    rows = conn.execute(
                        "SELECT * FROM experiment_layers ORDER BY layer_id"
                    ).fetchall()
                    layers = [self._decode_layer_row(r) for r in rows]
                    meta = conn.execute(
                        "SELECT meta_value FROM routing_meta WHERE meta_key = 'routing_digest'"
                    ).fetchone()
                    if meta is not None:
                        digest = str(meta["meta_value"])
                    else:
                        digest = compute_routing_digest(layers)
                    conn.execute("COMMIT;")
                    return layers, digest
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    raise
            finally:
                conn.close()

    def get_version_binding(self, layer_id: str, version: int) -> dict[str, Any] | None:
        """返回某层指定版本提交时落账的状态与 routing_digest 绑定记录。"""
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                row = conn.execute(
                    """
                    SELECT layer_id, version, previous_version, state, routing_digest,
                           change_kind, actor, reason, created_at
                    FROM layer_version_bindings
                    WHERE layer_id = ? AND version = ?
                    """,
                    (layer_id, int(version)),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                conn.close()

    def list_version_bindings(self, layer_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """列出版本绑定轨迹（可按层过滤），按版本倒序返回。"""
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                if layer_id is None:
                    rows = conn.execute(
                        """
                        SELECT layer_id, version, previous_version, state, routing_digest,
                               change_kind, actor, reason, created_at
                        FROM layer_version_bindings ORDER BY rowid DESC LIMIT ?
                        """,
                        (max(1, int(limit)),),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT layer_id, version, previous_version, state, routing_digest,
                               change_kind, actor, reason, created_at
                        FROM layer_version_bindings WHERE layer_id = ?
                        ORDER BY version DESC LIMIT ?
                        """,
                        (layer_id, max(1, int(limit))),
                    ).fetchall()
                return [dict(row) for row in rows]
            finally:
                conn.close()

    def transition_layer_state(
        self,
        layer_id: str,
        expected_version: int,
        target_state: str,
        reason: str,
        actor: str,
        tripped_experiments: list[str] | None = None,
    ) -> dict[str, Any]:
        """在 SQLite WAL BEGIN IMMEDIATE 事务内通过版本号 CAS 原子迁移实验层状态。"""
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM experiment_layers WHERE layer_id = ?",
                    (layer_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    raise LayerNotFoundError(layer_id)

                current_version = int(row["version"])
                current_state = str(row["state"])
                if current_version != expected_version:
                    conn.execute("ROLLBACK;")
                    raise StaleVersionError(layer_id, expected_version, current_version)
                if current_state == target_state:
                    conn.execute("ROLLBACK;")
                    raise InvalidTransitionError(layer_id, current_state, target_state)

                next_tripped = (
                    sorted(set(tripped_experiments))
                    if tripped_experiments is not None
                    else ([] if target_state == "ACTIVE" else json.loads(row["tripped_experiments_json"]))
                )
                now = utc_now_iso()
                new_version = current_version + 1
                cur = conn.execute(
                    """
                    UPDATE experiment_layers
                    SET state = ?,
                        version = ?,
                        tripped_experiments_json = ?,
                        updated_at = ?,
                        updated_by = ?,
                        reason = ?
                    WHERE layer_id = ? AND version = ?
                    """,
                    (
                        target_state,
                        new_version,
                        json.dumps(next_tripped, ensure_ascii=False),
                        now,
                        actor,
                        reason,
                        layer_id,
                        expected_version,
                    ),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK;")
                    raise StaleVersionError(layer_id, expected_version, current_version)

                digest = self._refresh_digest_in_tx(conn)
                conn.execute(
                    """
                    INSERT INTO layer_version_bindings (
                        layer_id, version, previous_version, state, routing_digest,
                        change_kind, actor, reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(layer_id, version) DO UPDATE SET
                        state = excluded.state,
                        routing_digest = excluded.routing_digest,
                        change_kind = excluded.change_kind,
                        actor = excluded.actor,
                        reason = excluded.reason,
                        created_at = excluded.created_at
                    """,
                    (
                        layer_id,
                        new_version,
                        current_version,
                        target_state,
                        digest,
                        "STATE_TRANSITION",
                        actor,
                        reason,
                        now,
                    ),
                )
                conn.execute("COMMIT;")
                return {
                    "layer_id": layer_id,
                    "from_state": current_state,
                    "to_state": target_state,
                    "previous_version": current_version,
                    "new_version": new_version,
                    "tripped_experiments": next_tripped,
                    "routing_digest": digest,
                    "updated_at": now,
                }
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def update_layer_experiments(
        self,
        layer_id: str,
        expected_version: int,
        experiments: list[dict[str, Any]],
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        """乐观锁更新指定实验层的实验权重/配置并刷新全局 routing_digest。"""
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM experiment_layers WHERE layer_id = ?",
                    (layer_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    raise LayerNotFoundError(layer_id)
                current_version = int(row["version"])
                current_state = str(row["state"])
                if current_version != expected_version:
                    conn.execute("ROLLBACK;")
                    raise StaleVersionError(layer_id, expected_version, current_version)
                new_version = current_version + 1
                now = utc_now_iso()
                cur = conn.execute(
                    """
                    UPDATE experiment_layers
                    SET version = ?,
                        experiments_json = ?,
                        updated_at = ?,
                        updated_by = ?,
                        reason = ?
                    WHERE layer_id = ? AND version = ?
                    """,
                    (
                        new_version,
                        json.dumps(experiments, ensure_ascii=False),
                        now,
                        actor,
                        reason,
                        layer_id,
                        expected_version,
                    ),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK;")
                    raise StaleVersionError(layer_id, expected_version, current_version)
                digest = self._refresh_digest_in_tx(conn)
                conn.execute(
                    """
                    INSERT INTO layer_version_bindings (
                        layer_id, version, previous_version, state, routing_digest,
                        change_kind, actor, reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(layer_id, version) DO UPDATE SET
                        routing_digest = excluded.routing_digest,
                        change_kind = excluded.change_kind,
                        actor = excluded.actor,
                        reason = excluded.reason,
                        created_at = excluded.created_at
                    """,
                    (
                        layer_id,
                        new_version,
                        current_version,
                        current_state,
                        digest,
                        "CONFIG_REBALANCE",
                        actor,
                        reason,
                        now,
                    ),
                )
                conn.execute("COMMIT;")
                return {
                    "layer_id": layer_id,
                    "previous_version": current_version,
                    "new_version": new_version,
                    "routing_digest": digest,
                    "updated_at": now,
                }
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def insert_decision(self, ticket: dict[str, Any]) -> None:
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO routing_decisions (
                        ticket_id, request_id, driver_id, lane_id,
                        routing_digest, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket["ticket_id"],
                        ticket["request_id"],
                        ticket["driver_id"],
                        ticket["lane_id"],
                        ticket["routing_digest"],
                        json.dumps(ticket, ensure_ascii=False),
                        ticket["created_at"],
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def insert_voucher(self, voucher: dict[str, Any]) -> None:
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO breaker_vouchers (
                        voucher_id, layer_id, action, from_state, to_state,
                        previous_version, new_version, routing_digest,
                        reason, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        voucher["voucher_id"],
                        voucher["layer_id"],
                        voucher["action"],
                        voucher["from_state"],
                        voucher["to_state"],
                        int(voucher["previous_version"]),
                        int(voucher["new_version"]),
                        voucher["routing_digest"],
                        voucher["reason"],
                        json.dumps(voucher, ensure_ascii=False),
                        voucher["created_at"],
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def fetch_recent_decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                rows = conn.execute(
                    "SELECT payload_json FROM routing_decisions ORDER BY rowid DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
                return [json.loads(r["payload_json"]) for r in rows]
            finally:
                conn.close()

    def fetch_recent_vouchers(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._open_connection(self.active_path)
            try:
                rows = conn.execute(
                    "SELECT payload_json FROM breaker_vouchers ORDER BY rowid DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
                return [json.loads(r["payload_json"]) for r in rows]
            finally:
                conn.close()
