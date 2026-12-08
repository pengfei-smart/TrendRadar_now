from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OLD = "(18, 19, 20, 21, 22)"
NEW = "(18, 19, 20, 21, 22, 23)"

TARGETS = [
    Path("trendradar/market_data/workflow.py"),
    Path("trendradar/market_data/workflow_context.py"),
    Path("trendradar/market_data/database_lifecycle.py"),
    Path("tests/market_data/test_database_backend.py"),
    Path("tests/market_data/test_database_lifecycle.py"),
    Path("tests/market_data/test_workflow_context.py"),
]

BACKEND_TEST = '''    def test_download_accepts_schema_v23(self):
        self.client.download_content = make_valid_database_bytes(23)
        backend = self.make_version_policy_backend()

        result = backend.download_database(self.path("market-v23.db"))

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["schema_version"], 23)

    def test_download_rejects_schema_v24(self):
        self.client.download_content = make_valid_database_bytes(24)
        backend = self.make_version_policy_backend()

        with self.assertRaises(MarketDatabaseRemoteError):
            backend.download_database(self.path("market-v24.db"))

'''

LIFECYCLE_TEST = '''    def test_remote_v23_database_is_restored_without_downgrade(self):
        self.create_database(self.remote_path, schema_version=23)
        backend = FakeBackend(
            remote_database=self.remote_path,
            exists=True,
        )
        lifecycle = MarketDatabaseLifecycle(
            self.db_path,
            backend=backend,
            storage_mode="remote",
            run_id="remote-v23-restore-test",
            download_allowed_schema_versions=(18, 19, 20, 21, 22, 23),
            current_schema_version=23,
        )

        result = lifecycle.start()

        self.assertEqual(result["status"], "success")
        self.assertEqual(
            validate_snapshot(
                self.db_path,
                expected_schema_version=23,
            )["schema_version"],
            23,
        )
        lifecycle.finish()
        self.assertEqual(backend.upload_calls, 1)

'''

def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(2)

def main() -> None:
    if not (ROOT / "trendradar/market_data/storage.py").is_file():
        fail("请在 TrendRadar 仓库根目录运行此脚本。")

    originals: dict[Path, str] = {}
    for rel in TARGETS:
        path = ROOT / rel
        if not path.is_file():
            fail(f"缺少目标文件：{rel}")
        originals[rel] = path.read_text(encoding="utf-8")

    # Preflight all exact edits before creating any backup or writing files.
    planned: dict[Path, str] = {}
    for rel, content in originals.items():
        if rel.name in {"workflow.py", "workflow_context.py", "database_lifecycle.py"}:
            count = content.count(OLD)
            if count != 1:
                fail(f"{rel} 中预期恰好有 1 处 {OLD}，实际 {count} 处；未修改任何文件。")
            content = content.replace(OLD, NEW, 1)
        else:
            count = content.count(OLD)
            if count < 1:
                fail(f"{rel} 中未找到预期版本元组；未修改任何文件。")
            content = content.replace(OLD, NEW)

        if rel.as_posix() == "tests/market_data/test_database_backend.py":
            marker = "    def test_download_accepts_schema_v19(self):\n"
            if content.count(marker) != 1:
                fail("backend 测试插入锚点不唯一；未修改任何文件。")
            if "def test_download_accepts_schema_v23" in content:
                fail("backend v23 下载测试似乎已经存在；拒绝重复插入。")
            content = content.replace(marker, BACKEND_TEST + marker, 1)

        if rel.as_posix() == "tests/market_data/test_database_lifecycle.py":
            marker = "    def test_remote_v17_database_is_rejected_without_replacing_local(self):\n"
            if content.count(marker) != 1:
                fail("lifecycle 测试插入锚点不唯一；未修改任何文件。")
            if "def test_remote_v23_database_is_restored_without_downgrade" in content:
                fail("lifecycle v23 恢复测试似乎已经存在；拒绝重复插入。")
            content = content.replace(marker, LIFECYCLE_TEST + marker, 1)

        planned[rel] = content

    changed = [rel for rel in TARGETS if planned[rel] != originals[rel]]
    if not changed:
        print("无需修改：目标内容已经符合补丁预期。")
        return

    # Back up every changed file before writing any target.
    backups: list[tuple[Path, Path]] = []
    for rel in changed:
        source = ROOT / rel
        backup = source.with_name(source.name + ".a1_v23_download_allowlist.bak")
        if backup.exists():
            fail(f"备份文件已存在，拒绝覆盖：{backup}")
        backups.append((source, backup))

    for source, backup in backups:
        shutil.copy2(source, backup)

    try:
        for rel in changed:
            path = ROOT / rel
            path.write_text(planned[rel], encoding="utf-8", newline="")
    except Exception:
        # Restore only files changed by this script from the backups it just made.
        for source, backup in backups:
            if backup.exists():
                shutil.copy2(backup, source)
        raise

    print("A1 v23 下载兼容补丁已应用。")
    print("修改文件：")
    for rel in changed:
        print(f"  - {rel}")
    print("备份文件：")
    for source, backup in backups:
        print(f"  - {backup.relative_to(ROOT)}")
    print("注意：此脚本只修改本地代码和测试，不访问 R2，不执行数据库迁移或上传。")

if __name__ == "__main__":
    main()
