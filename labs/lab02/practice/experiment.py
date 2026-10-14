"""Lab 2 experiments: compare LRU and Clock and test page persistence."""

import tempfile
from pathlib import Path

import student

from buffer_pool import BufferPoolManager 
from replacers import LRUReplacer, ClockReplacer
from disk_manager import DiskManager


def compare_policies():
    """Compare LRU and Clock using the provided traces."""

    short_trace = [0, 1, 2, 0, 3, 1]
    hot_and_scan = [0, 1, 0, 1, 10, 11, 12, 0, 1]

    traces = {
        "short_trace": short_trace,
        "hot_and_scan": hot_and_scan,
    }

    policies = {
        "LRU": LRUReplacer,
        "Clock": ClockReplacer,
    }

    pool_size = 3

    print("\n=== LRU vs Clock Comparison ===")

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        for trace_name, trace in traces.items():
            for policy_name, replacer_cls in policies.items():

                # Create a fresh disk manager for each experiment.
                disk_path = temp_path / f"{trace_name}_{policy_name}.db"
                disk = DiskManager(str(disk_path))

                try:
                    results = student.run_trace(
                        disk=disk,
                        replacer_cls=replacer_cls,
                        pool_size=pool_size,
                        trace=trace,
                    )

                    print(
                        f"Policy: {policy_name} | "
                        f"Trace: {trace_name} | "
                        f"Hits: {results['hits']} | "
                        f"Misses: {results['misses']} | "
                        f"Hit ratio: {results['hit_ratio']:.2%}"
                    )

                finally:
                    disk.close()


def test_message_persistence():
    """Write a message, reopen the disk, and verify persistence."""

    message = b"Hello from Lab 2!"
    page_id = 0
    pool_size = 3

    print("\n=== Page Persistence Test ===")

    with tempfile.TemporaryDirectory() as temp_dir:
        disk_path = Path(temp_dir) / "persistence.db"

        # Phase 1: Save the message.
        disk = DiskManager(str(disk_path))

        try:
            pool = BufferPoolManager(
                pool_size,
                disk,
                LRUReplacer(pool_size),
            )

            student.save_message(pool, page_id, message)

            print(f"Message written: {message!r}")

        finally:
            disk.close()

  
        disk = DiskManager(str(disk_path))

        try:
            pool = BufferPoolManager(
                pool_size,
                disk,
                LRUReplacer(pool_size),
            )

            page = pool.fetch_page(page_id)

            saved_message = bytes(page[:len(message)])

            success = saved_message == message

            pool.unpin_page(page_id)

            print(f"Message read:    {saved_message!r}")
            print(
                "Persistence verification: "
                f"{'PASSED' if success else 'FAILED'}"
            )

        finally:
            disk.close()


def main():
    compare_policies()
    test_message_persistence()


if __name__ == "__main__":
    main()