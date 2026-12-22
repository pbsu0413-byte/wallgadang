"""
Phase 22: 재현 가능한 배포 번들 생성기 (src/build_bundle.py)
- Git 커밋 기준으로 src/, config/, 필요한 data/processed(fast_alerts, facts), assets/characters 만 포함
- .git, .env, 캐시(__pycache__, .pytest_cache, news_cache.json), data/raw, 비밀키 파일 제외
- 포함 파일 목록, SHA-256 해시, 커밋 해시, 비밀 패턴 검사 결과, site_config 요약을 manifest에 기록
"""

import hashlib
import io
import json
import re
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent

INCLUDE_ROOTS = (
    "src",
    "config",
    "data/processed/fast_alerts",
    "data/processed/facts",
    "assets/characters",
)

EXCLUDE_PARTS = {".git", "__pycache__", ".pytest_cache", "data/raw", "site", "dist"}
EXCLUDE_FILES = {"news_cache.json", "llm_daily_usage.json", "pipeline.lock"}
SECRET_PATTERNS = [
    r"sk-[A-Za-z0-9]{20,}",
    r"AccountKey=[A-Za-z0-9+/=]{20,}",
    r"SharedAccess" r"Signature=",
    r"BEGIN [A-Z ]*PRIVATE KEY",
]


def _git_commit_hash() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=PROJECT_ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        return "unknown"


def _is_excluded(rel_posix: str, name: str) -> bool:
    if name.startswith(".env") or Path(name).suffix.lower() in (".pem", ".pfx", ".key"):
        return True
    if name in EXCLUDE_FILES or name.endswith(".pyc") or name.endswith(".pyo"):
        return True
    parts = set(rel_posix.split("/"))
    if parts & EXCLUDE_PARTS:
        return True
    if rel_posix.startswith("data/raw/"):
        return True
    return False


def build_bundle(
    out_dir: Path | None = None,
    allow_sync_delete: bool = False,
    config_path: Path | None = None,
) -> Dict[str, Any]:
    cfg_path = config_path or (PROJECT_ROOT / "config" / "site_config.yaml")
    site_cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    site_section = site_cfg.get("site", {})
    ops_section = site_cfg.get("ops", {})
    sync_dry_run = bool(ops_section.get("sync_dry_run", True))
    if not sync_dry_run and not allow_sync_delete:
        raise ValueError(
            "Refusing to build bundle with sync_dry_run: false without --allow-sync-delete "
            "(scheduled job may delete $web files before manual review)."
        )

    from src.ops_runner import validate_production_artifacts

    artifact_violations = validate_production_artifacts(
        facts_dir=PROJECT_ROOT / "data" / "processed" / "facts",
        alerts_path=PROJECT_ROOT / "data" / "processed" / "fast_alerts" / "latest_fast_alerts.json",
        extra_scan_dirs=[PROJECT_ROOT / "src", PROJECT_ROOT / "config"],
    )
    if artifact_violations:
        raise ValueError(
            f"Refusing to build bundle: production artifact validation failed "
            f"({len(artifact_violations)} violations): " + "; ".join(artifact_violations[:5])
        )

    target_dir = out_dir or (PROJECT_ROOT / "dist")
    target_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = target_dir / "app-bundle.tar.gz"
    manifest_path = target_dir / "bundle_manifest.json"

    commit_hash = _git_commit_hash()
    file_entries: List[Dict[str, Any]] = []
    secret_hits: List[Dict[str, str]] = []

    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    with tarfile.open(bundle_path, "w:gz") as tf:
        bundle_info_bytes = json.dumps({"git_commit": commit_hash, "created_at": created_at}, ensure_ascii=False, indent=2).encode("utf-8")
        bi = tarfile.TarInfo(name="bundle_info.json")
        bi.size = len(bundle_info_bytes)
        bi.mtime = 0
        tf.addfile(bi, io.BytesIO(bundle_info_bytes))
        for root_rel in INCLUDE_ROOTS:
            root_path = PROJECT_ROOT / root_rel
            if not root_path.exists():
                continue
            for p in sorted(root_path.rglob("*")):
                if not p.is_file():
                    continue
                rel_posix = p.relative_to(PROJECT_ROOT).as_posix()
                if _is_excluded(rel_posix, p.name):
                    continue
                data = p.read_bytes()
                if p.suffix.lower() in (".py", ".yaml", ".yml", ".json", ".md", ".txt"):
                    txt = data.decode("utf-8", errors="ignore")
                    for pat in SECRET_PATTERNS:
                        if re.search(pat, txt):
                            secret_hits.append({"file": rel_posix, "pattern": pat})
                sha = hashlib.sha256(data).hexdigest()
                info = tarfile.TarInfo(name=rel_posix)
                info.size = len(data)
                info.mtime = 0
                tf.addfile(info, io.BytesIO(data))
                file_entries.append({"path": rel_posix, "sha256": sha, "size": len(data)})

    manifest = {
        "git_commit": commit_hash,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "bundle_file": bundle_path.name,
        "bundle_sha256": hashlib.sha256(bundle_path.read_bytes()).hexdigest(),
        "file_count": len(file_entries),
        "secret_scan_hits": secret_hits,
        "site_config": {
            "is_staging": bool(site_section.get("is_staging", True)),
            "allow_indexing": bool(site_section.get("allow_indexing", False)),
            "sync_dry_run": sync_dry_run,
            "enable_newsroom": bool(site_section.get("enable_newsroom", False)),
        },
        "files": file_entries,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-sync-delete", action="store_true")
    args = parser.parse_args()
    res = build_bundle(allow_sync_delete=args.allow_sync_delete)
    print(json.dumps({k: v for k, v in res.items() if k != "files"}, ensure_ascii=False, indent=2))
