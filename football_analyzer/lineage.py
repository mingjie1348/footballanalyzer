"""快照血缘：确定性引擎指纹与权重档位，供每条快照记录追溯。"""
import hashlib
from pathlib import Path

from .config import ACTIVE_WEIGHT_PROFILE, SNAPSHOT_SCHEMA_VERSION

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 只覆盖会改变分析/选票/比分结果的模块；展示层与脚本不参与指纹
CORE_ENGINE_FILES = (
    "football_analyzer/config.py",
    "football_analyzer/models.py",
    "football_analyzer/analyzers/match_analyzer.py",
    "football_analyzer/analyzers/strategy.py",
    "football_analyzer/score_picks.py",
    "football_analyzer/mixed_parlay.py",
)


def compute_engine_version(project_root=None) -> str:
    """对核心模块源码做稳定哈希；同一份代码多次调用结果相同。"""
    root = Path(project_root) if project_root else PROJECT_ROOT
    digest = hashlib.sha256()
    for relative in CORE_ENGINE_FILES:
        path = root / relative
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        if path.exists():
            digest.update(path.read_bytes())
        else:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()[:12]


ENGINE_VERSION = compute_engine_version()


def record_lineage() -> dict:
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "weight_profile": ACTIVE_WEIGHT_PROFILE,
        "engine_version": ENGINE_VERSION,
    }


def lineage_of(record: dict) -> dict:
    """安全读取旧记录血缘；缺失字段返回 None，不报错、不伪造。"""
    record = record or {}
    return {
        "schema_version": record.get("schema_version"),
        "weight_profile": record.get("weight_profile"),
        "engine_version": record.get("engine_version"),
    }
