"""竞彩中文队名 -> 数据源球队的本地映射。

只做精确/规范化匹配，匹配不到或匹配到多个时返回 None（由调用方放弃该场），
不做模糊猜测，避免把错误球队的战绩算进分析。

映射分两层：
- data/team_aliases.json：人工维护的静态别名表，优先级最高；
- data/team_aliases_learned.json：运行时自动学习（仅当数据源返回的赛程里
  双方球队可互相印证时才落盘），只增不改，静态表已有的球队不会被覆盖。
"""
import json
import re
import time
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..infra.storage import atomic_write_json, file_lock

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_GENERIC_TOKENS = {
    "fc", "cf", "sc", "afc", "club", "calcio", "the",
    # 欧洲俱乐部名称里的常见法律/组织形式缩写（按独立词去除，不拆词内字符）
    "sk", "fk", "kv", "jk", "ac", "as", "sv", "vfl", "vfb", "bsc", "ssc", "ss",
    "šk",
}

# 竞彩常用简称（如「加拉塔萨」）与表中全称之间的唯一包含匹配
_CONTAIN_MIN_LENGTH = 3

# 杯赛球队来自各国联赛：本联赛索引找不到时，跨联赛索引做唯一匹配。
# 只在确认唯一时返回，重名/歧义一律放弃，避免把错误球队的战绩算进分析。
_CROSS_LEAGUE_COMPETITIONS = {"欧冠", "欧联", "亚冠精英"}


def normalize_name(name: str) -> str:
    """NFKC + 去标点/空白/常见队名后缀，转小写"""
    if not name:
        return ""
    text = unicodedata.normalize("NFKC", str(name)).strip().lower()
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text)
    tokens = [token for token in text.split() if token not in _GENERIC_TOKENS]
    return "".join(tokens)


class TeamMapper:
    def __init__(self, alias_path: Optional[str] = None,
                 learned_path: Optional[str] = None):
        self.alias_path = Path(alias_path) if alias_path else (
            PROJECT_ROOT / "data" / "team_aliases.json")
        self.learned_path = Path(learned_path) if learned_path else (
            PROJECT_ROOT / "data" / "team_aliases_learned.json")
        self.leagues: Dict[str, Dict] = {}
        self.teams: Dict[str, Dict[str, dict]] = {}
        self._learned: Dict[str, Dict[str, List[str]]] = {}
        self._evidence: Dict[str, dict] = {}
        self._load()

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _add_team(self, league: str, cn_name: str, aliases: List[str],
                  overwrite: bool) -> None:
        index = self.teams.setdefault(league, {})
        if cn_name in index and not overwrite:
            return
        normalized = {normalize_name(alias) for alias in aliases} - {""}
        record = {"cn": cn_name, "aliases": aliases, "normalized": normalized}
        index[cn_name] = record
        for norm in normalized:
            # 规范化后同名的球队保留第一个，出现歧义时不覆盖，由 resolve 判定
            index.setdefault(f"__norm__{norm}", record)

    def _collides(self, league: str, team_cn: str, aliases: List[str]) -> bool:
        """别名是否与同联赛其他球队规范化重名（重名即放弃，避免歧义）"""
        norms = {normalize_name(alias) for alias in aliases} - {""}
        if not norms:
            return True
        for key, record in self.teams.get(league, {}).items():
            if record["cn"] == team_cn:
                continue
            if record["normalized"] & norms:
                return True
            if key.startswith("__norm__") and key[len("__norm__"):] in norms:
                return True
        return False

    def _merge_teams(self, raw_teams: Dict, overwrite: bool) -> None:
        for league, entries in (raw_teams or {}).items():
            if not isinstance(entries, dict):
                continue
            for cn_name, value in entries.items():
                aliases = [value] if isinstance(value, str) else list(value)
                aliases = [str(alias) for alias in aliases if alias]
                if not aliases:
                    continue
                if not overwrite and self._collides(league, cn_name, aliases):
                    continue
                self._add_team(league, cn_name, aliases, overwrite)

    def _load(self):
        payload = self._read_json(self.alias_path)
        self.leagues = payload.get("leagues", {}) if isinstance(
            payload.get("leagues"), dict) else {}
        self._merge_teams(payload.get("teams", {}), overwrite=True)
        self._refresh_learned()

    def _refresh_learned(self) -> None:
        learned = self._read_json(self.learned_path)
        self._learned = {}
        self._evidence = {}
        raw = learned.get("teams", {})
        if isinstance(raw, dict):
            self._learned = {league: {cn: list(aliases) for cn, aliases in entries.items()
                                      if isinstance(aliases, list)}
                             for league, entries in raw.items()
                             if isinstance(entries, dict)}
        evidence = learned.get("evidence", {})
        if isinstance(evidence, dict):
            self._evidence = evidence
        self._merge_teams(self._learned, overwrite=False)

    def _write_learned(self) -> None:
        payload = {
            "updated": time.strftime("%Y-%m-%d"),
            "source": "auto-learned",
            "teams": self._learned,
        }
        if self._evidence:
            payload["evidence"] = self._evidence
        try:
            atomic_write_json(self.learned_path, payload, indent=2)
        except OSError:
            pass

    def learn(self, league: str, team_cn: str, aliases: List[str],
              source: str, source_id: Optional[int] = None,
              evidence: Optional[dict] = None) -> bool:
        """登记一条已验证的自动映射；任何不确定情况都拒绝并返回 False。

        拒绝条件：联赛不可定位、球队已有映射（静态表优先）、别名与同联赛
        其他球队规范化重名、别名为空。成功时写入 self.teams 并持久化。
        """
        league_key = self._league_key(league)
        team_cn = str(team_cn or "").strip()
        if not league_key or not team_cn:
            return False
        clean = [str(alias).strip() for alias in (aliases or [])
                 if str(alias or "").strip()]
        if not clean:
            return False
        lock_path = self.learned_path.with_name(self.learned_path.name + ".lock")
        try:
            with file_lock(lock_path, timeout=30.0, stale_seconds=120.0):
                self._refresh_learned()
                if self.resolve(league_key, team_cn):
                    return False
                if self._collides(league_key, team_cn, clean):
                    return False
                cn_norm = normalize_name(team_cn)
                if cn_norm and f"__norm__{cn_norm}" in self.teams.get(league_key, {}):
                    return False

                self._add_team(league_key, team_cn, clean, overwrite=False)
                self._learned.setdefault(league_key, {})[team_cn] = clean
                if evidence:
                    record = dict(evidence)
                    record.setdefault("league", league_key)
                    record.setdefault("source", source)
                    if source_id is not None:
                        record.setdefault("source_id", int(source_id))
                    record.setdefault("learned_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
                    self._evidence[f"{league_key}|{team_cn}"] = record
                self._write_learned()
                return True
        except OSError:
            return False

    def learned_teams(self) -> Dict[str, Dict[str, List[str]]]:
        """已自动学习的别名（只读副本，供报告/测试使用）"""
        return {league: dict(entries) for league, entries in self._learned.items()}

    def _league_key(self, league: str) -> Optional[str]:
        """联赛名定位：精确优先，其次兼容“英超联赛”这类带后缀的竞彩名称。

        空值直接返回 None，避免空串被模糊匹配成第一个联赛。
        """
        name = str(league or "").strip()
        if not name:
            return None
        if name in self.leagues:
            return name
        for key in self.leagues:
            if key in name or name in key:
                return key
        return None

    def league_meta(self, league: str) -> Dict:
        key = self._league_key(league)
        return self.leagues.get(key, {}) if key else {}

    def league_for_code(self, code: str) -> str:
        """按 football-data 联赛代码反查竞彩联赛名，用于已知缺口清单落条目"""
        if not code:
            return ""
        for key, meta in self.leagues.items():
            if meta.get("football_data") == code:
                return key
        return ""

    @staticmethod
    def _find_in_index(index: Dict[str, dict], team_cn: str) -> Optional[dict]:
        """在单个联赛索引内做精确/规范化唯一匹配"""
        exact = index.get(team_cn)
        if exact:
            return exact
        norm = normalize_name(team_cn)
        if not norm:
            return None
        candidates = [value for key, value in index.items()
                      if key.startswith("__norm__") and key[len("__norm__"):] == norm]
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            return None
        # 竞彩常用简称：输入被表中唯一一个全称包含（如「加拉塔萨」→「加拉塔萨雷」）。
        # 长度不足、命中多个全称一律放弃，避免把两支球队映射成同一支。
        if len(norm) < _CONTAIN_MIN_LENGTH:
            return None
        contained = [record for key, record in index.items()
                     if not key.startswith("__norm__")
                     and norm in normalize_name(key)]
        return contained[0] if len(contained) == 1 else None

    def resolve(self, league: str, team_cn: str) -> Optional[dict]:
        """返回 {cn, aliases}；未覆盖或同名歧义返回 None"""
        # 与 league_meta 使用同一套联赛名定位规则，避免带后缀的联赛名映射失败
        league_key = self._league_key(league)
        if not league_key:
            return None
        index = self.teams.get(league_key)
        if index:
            found = self._find_in_index(index, team_cn)
            if found:
                return found
        if league_key not in _CROSS_LEAGUE_COMPETITIONS:
            return None
        # 欧冠/欧联：跨各国联赛索引查找，只有唯一命中才采用
        hits = []
        for key, other in self.teams.items():
            if key == league_key:
                continue
            found = self._find_in_index(other, team_cn)
            if found:
                hits.append(found)
        return hits[0] if len(hits) == 1 else None

    def match_payload_team(self, aliases: List[str], payload_names: List[Tuple[str, object]]) -> Optional[object]:
        """在一组候选（名称, 对象）中按规范化名精确匹配，多个命中则放弃"""
        targets = {normalize_name(alias) for alias in aliases}
        hits = []
        for name, obj in payload_names:
            if normalize_name(name) in targets and obj not in hits:
                hits.append(obj)
        if len(hits) == 1:
            return hits[0]
        return None
