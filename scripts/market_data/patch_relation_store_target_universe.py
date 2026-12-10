from pathlib import Path
from datetime import datetime
import shutil
import sys

ROOT = Path.cwd()
REL = ROOT / "trendradar/market_data/relation_store.py"
TEST = ROOT / "tests/market_data/test_relation_store.py"

def fail(message):
    print(f"ERROR: {message}")
    raise SystemExit(1)

for path in (REL, TEST):
    if not path.is_file():
        fail(f"missing file: {path.relative_to(ROOT)}")

rel = REL.read_text(encoding="utf-8")
test = TEST.read_text(encoding="utf-8")

if "def _normalize_target_security_code" in rel and "test_rejects_out_of_scope_security_codes" in test:
    print("Patch already applied; no changes made.")
    raise SystemExit(0)

checks = [
    ("relation import", "from trendradar.market_data.models import MappingEvidence"),
    ("allowed directions", '_ALLOWED_DIRECTIONS = {"positive", "negative", "mixed", "neutral", "unknown"}'),
    ("proposal validation", 'if not us_entity.strip() or not cn_security_code.strip() or not sector_code.strip() or not evidence.strip():'),
    ("proposal tuple", 'direction,confidence,evidence.strip(),source.strip(),source_url.strip())).fetchone()'),
    ("trusted return", 'return [MappingEvidence(target_code=row["cn_security_code"],mapping_type=row["mapping_type"],'),
]
for label, needle in checks:
    if needle not in rel:
        fail(f"precondition failed in relation_store.py: {label}")
if 'cn_security_code="688012"' not in test:
    fail("expected original relation-store test fixture not found")
if 'def test_missing_relation_review_raises(self):' not in test:
    fail("test insertion point not found")

rel_new = rel.replace(
    "from trendradar.market_data.models import MappingEvidence",
    "from trendradar.market_data.models import MappingEvidence\nfrom trendradar.market_data.security_master import normalize_security_code",
    1,
)
anchor = '_ALLOWED_DIRECTIONS = {"positive", "negative", "mixed", "neutral", "unknown"}\n'
helper = '''

_TARGET_SH_PREFIXES = ("600", "601", "603", "605")
_TARGET_SZ_PREFIXES = ("000", "001", "002", "003", "300", "301", "302")


def _normalize_target_security_code(code: str) -> str:
    """Normalize and enforce the radar's eligible A-share universe."""
    normalized = normalize_security_code(str(code).strip().upper())
    if not normalized.startswith(_TARGET_SH_PREFIXES + _TARGET_SZ_PREFIXES):
        raise ValueError(
            f"证券代码不属于目标股票池（沪深主板、创业板）: {code!r}"
        )
    return normalized
'''
rel_new = rel_new.replace(anchor, anchor + helper, 1)

old_validation = '''        if not us_entity.strip() or not cn_security_code.strip() or not sector_code.strip() or not evidence.strip():
            raise ValueError("us_entity, cn_security_code, sector_code and evidence are required")
        if mapping_type not in _ALLOWED_TYPES or direction not in _ALLOWED_DIRECTIONS:
'''
new_validation = '''        if not us_entity.strip() or not cn_security_code.strip() or not sector_code.strip() or not evidence.strip():
            raise ValueError("us_entity, cn_security_code, sector_code and evidence are required")
        normalized_security_code = _normalize_target_security_code(cn_security_code)
        if mapping_type not in _ALLOWED_TYPES or direction not in _ALLOWED_DIRECTIONS:
'''
if old_validation not in rel_new:
    fail("proposal validation block changed; refusing to patch")
rel_new = rel_new.replace(old_validation, new_validation, 1)

old_tuple = 'direction,confidence,evidence.strip(),source.strip(),source_url.strip())).fetchone()'
new_tuple = 'direction,confidence,evidence.strip(),source.strip(),source_url.strip())).fetchone()'
# Replace only the cn_security_code value in the INSERT argument tuple.
old_args = '(us_entity.strip(),us_ticker.strip().upper(),cn_security_code.strip(),sector_code.strip(),mapping_type,'
new_args = '(us_entity.strip(),us_ticker.strip().upper(),normalized_security_code,sector_code.strip(),mapping_type,'
if old_args not in rel_new:
    fail("proposal SQL argument tuple changed; refusing to patch")
rel_new = rel_new.replace(old_args, new_args, 1)

old_trusted = '''        return [MappingEvidence(target_code=row["cn_security_code"],mapping_type=row["mapping_type"],
            confidence=float(row["confidence"]),evidence=row["evidence"],source=row["source"],
            source_url=row["source_url"],direction=row["direction"],verified=True) for row in rows]
'''
new_trusted = '''        trusted: list[MappingEvidence] = []
        for row in rows:
            try:
                code = _normalize_target_security_code(row["cn_security_code"])
            except (TypeError, ValueError):
                # Ignore legacy or externally-written relations outside the configured universe.
                continue
            trusted.append(MappingEvidence(target_code=code,mapping_type=row["mapping_type"],
                confidence=float(row["confidence"]),evidence=row["evidence"],source=row["source"],
                source_url=row["source_url"],direction=row["direction"],verified=True))
        return trusted
'''
if old_trusted not in rel_new:
    fail("trusted relation construction changed; refusing to patch")
rel_new = rel_new.replace(old_trusted, new_trusted, 1)

test_new = test.replace(
    'def propose(self, url="https://evidence.example/relation", evidence="reviewed supplier relationship"):',
    'def propose(self, url="https://evidence.example/relation", evidence="reviewed supplier relationship", cn_security_code="600012"):',
    1,
)
test_new = test_new.replace('us_entity="NVIDIA", us_ticker="nvda", cn_security_code="688012",',
                            'us_entity="NVIDIA", us_ticker="nvda", cn_security_code=cn_security_code,', 1)
test_new = test_new.replace('cn_security_code="688012",\n                sector_code=', 'cn_security_code="600012",\n                sector_code=', 1)

insert = '''    def test_proposal_normalizes_security_code_and_trusted_result(self):
        relation_id = self.propose(cn_security_code="600012.SH")
        stored = self.store.list_by_status("pending")[0]
        self.assertEqual(stored["cn_security_code"], "600012")
        self.store.review(relation_id, "verified", "reviewer-1")
        trusted = self.store.trusted_by_sector("sector:半导体")
        self.assertEqual([item.target_code for item in trusted], ["600012"])

    def test_rejects_out_of_scope_security_codes(self):
        for code in ("688012", "689001", "920001", "830799", "900001", "200001", "123456"):
            with self.subTest(code=code):
                with self.assertRaises(ValueError):
                    self.propose(cn_security_code=code)

'''
test_new = test_new.replace('    def test_missing_relation_review_raises(self):\n', insert + '    def test_missing_relation_review_raises(self):\n', 1)

stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
backups = []
try:
    for path, content in ((REL, rel_new), (TEST, test_new)):
        backup = path.with_name(path.name + f".relation_scope_{stamp}.bak")
        shutil.copy2(path, backup)
        backups.append((path, backup))
        path.write_text(content, encoding="utf-8", newline="")
except Exception as exc:
    for path, backup in reversed(backups):
        shutil.copy2(backup, path)
    fail(f"write failed; original files restored where possible: {exc}")

print("Patch applied.")
for path, backup in backups:
    print(f"UPDATED {path.relative_to(ROOT)}")
    print(f"BACKUP  {backup.relative_to(ROOT)}")
print("No database file or other source file was modified.")
