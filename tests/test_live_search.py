"""A key with no Google Search allowance: Gemini refuses the whole conversation as "over quota" when search is offered."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from bob import live


class Box:
    def declarations(self):
        return []
    builtin_declarations = declarations


def run(refuse, monkeypatch):
    calls, logs = [], []

    async def fake(model, cfg, key, decls, instruction, search=True):
        calls.append((model, search))
        why = refuse(model, search)
        if why:
            raise RuntimeError(why)
        return 'ws'
    monkeypatch.setattr(live, '_try', fake)
    monkeypatch.setattr(live, 'system_instruction', lambda cfg: 'x')
    monkeypatch.setattr(live, '_good_model', {})
    cfg = {'model': 'a', 'model_fallback': 'b'}

    def go():
        return asyncio.run(live._connect(cfg, 'k', Box(), logs.append))
    return go, calls, logs


def test_search_is_offered_by_default(monkeypatch):
    go, calls, _ = run(lambda m, s: None, monkeypatch)
    assert go() == ('ws', 'a') and calls == [('a', True)]
    tools = live.setup_message({}, 'a', [], 'x')['setup']['tools']
    assert {'googleSearch': {}} in tools and {'googleSearch': {}} not in live.setup_message({}, 'a', [], 'x', False)['setup']['tools']


def test_no_search_allowance_still_talks_and_is_remembered(monkeypatch):
    go, calls, logs = run(lambda m, s: 'You exceeded your current quota' if s else None, monkeypatch)
    assert go() == ('ws', 'a') and calls == [('a', True), ('a', False)] and 'without web search' in logs[0]
    calls.clear()
    assert go() == ('ws', 'a') and calls == [('a', False)]


def test_other_errors_do_not_drop_search(monkeypatch):
    go, calls, _ = run(lambda m, s: 'model not found' if m == 'a' else None, monkeypatch)
    assert go() == ('ws', 'b') and all(s for _, s in calls)
