"""Conservative offline classification; never authorizes execution."""
import re

class TaskClassifier:
    RULES = (
        (5, 'critical', r'безопасност|уязвимост|шифрован|миграци|production|security|credential|payment|платеж|финансов|rollback|аварийн'),
        (4, 'architecture', r'архитектур|architecture|deadlock|race condition|конкурент|рефакторинг|refactor'),
        (3, 'debugging', r'pytest|debug|traceback|интеграц|integration|отлад|тест|test|sql|database'),
        (2, 'development', r'реализ|разработ|implement|function|функци|добав|созда|create|endpoint|api'),
    )
    def classify(self, query: str, context_hint: str | None = None):
        if not isinstance(query,str) or not query.strip() or len(query)>100000:
            raise ValueError('invalid query')
        if context_hint is not None and (not isinstance(context_hint,str) or len(context_hint)>100000):
            raise ValueError('invalid context')
        text=(query+' '+(context_hint or '')).casefold()
        factors=[(level,name) for level,name,pattern in self.RULES if re.search(pattern,text)]
        level=max((n for n,_ in factors),default=2)
        if not factors and re.search(r'опечатк|typo|форматирован|formatting|rename|переимен',text): level=1
        return {'complexity_level':f'L{level}','score':level,'factors':[name for _,name in factors], 'reason':'offline_heuristic','execution_allowed':False}
