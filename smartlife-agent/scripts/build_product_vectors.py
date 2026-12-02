#!/usr/bin/env python3
"""批量/增量构建商品 ChromaDB 向量索引（`products_v1` collection）。

用法（项目根目录）::

    python scripts/build_product_vectors.py --stats
    python scripts/build_product_vectors.py                 # 增量同步 / 断点续跑
    python scripts/build_product_vectors.py --full          # 全量重建
    python scripts/build_product_vectors.py --batch-size 60 --workers 4
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.selection.product_index import (  # noqa: E402
    DEFAULT_DB_PATH,
    DEFAULT_PERSIST_DIR,
    ProductVectorIndex,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="构建商品 ChromaDB 向量索引（products_v1）")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="商品 SQLite 路径")
    parser.add_argument("--persist-dir", default=str(DEFAULT_PERSIST_DIR), help="ChromaDB 目录")
    parser.add_argument("--full", action="store_true", help="全量重建")
    parser.add_argument("--batch-size", type=int, default=60, help="每次 upsert 的商品条数")
    parser.add_argument("--workers", type=int, default=4, help="Embedding 并发线程数")
    parser.add_argument("--stats", action="store_true", help="仅查看当前索引状态")
    args = parser.parse_args()

    index = ProductVectorIndex(persist_dir=args.persist_dir)
    if args.stats:
        info = index.stats(db_path=args.db)
        print(
            f"collection={info['collection']} indexed={info['indexed_count']} "
            f"db_total={info['db_total']} need_upsert={info['need_upsert']} "
            f"stale={info['stale_ids']}"
        )
        return 0

    started = time.perf_counter()

    def _on_progress(done: int, total: int) -> None:
        if done == total or done % 300 < args.batch_size:
            elapsed = time.perf_counter() - started
            rate = done / elapsed if elapsed > 0 else 0.0
            print(f"[products_v1] 进度 {done}/{total} ({done / total * 100:.1f}%) · {rate:.1f} 条/s", flush=True)

    result = index.sync_from_sqlite(
        db_path=args.db,
        full=args.full,
        batch_size=args.batch_size,
        max_workers=args.workers,
        progress_cb=_on_progress,
    )
    print(
        f"构建完成：db={result['db_total']} written={result['written']} "
        f"skipped={result['skipped']} deleted={result['deleted']} "
        f"indexed_total={result['indexed_total']} elapsed={result['elapsed_seconds']}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
