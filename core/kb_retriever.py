import json
from pathlib import Path
from typing import List, Dict


class KBRetriever:
    def __init__(self, kb_path: str = "kb/company_redlines.json"):
        self.kb_path = Path(kb_path)
        self.rules = self._load_kb()

    def _load_kb(self) -> List[Dict]:
        if not self.kb_path.exists():
            return []
        with open(self.kb_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def retrieve_for_clause(self, clause: Dict, top_k: int = 5) -> List[Dict]:
        """
        基于条款类别（Metadata Filter）+ 关键词重叠度进行混合检索。
        同类规则保底召回，同时兼顾跨类别关键词命中（如交付死线中提及的违约没收保证金）。
        """
        category = clause.get("category", "")
        query_text = f"{clause.get('summary', '')} {clause.get('original_quote', '')}".lower()

        scored_rules = []
        for rule in self.rules:
            score = 0
            if rule.get("category") == category:
                score += 10  # 同类别强路由，确保不被截断
            for kw in rule.get("keywords", []):
                if kw.lower() in query_text:
                    score += 3
            if score > 0:
                scored_rules.append((score, rule))

        scored_rules.sort(key=lambda x: x[0], reverse=True)
        return [item[1] for item in scored_rules[:top_k]]
