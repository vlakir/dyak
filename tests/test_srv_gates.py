"""
Ожидание прогона `gates` на srv (T159): прогоны, лежавшие до push, не считаются.
Сеть, git и часы подменяются: проверяется только выбор прогона и слова отказа.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

# Импорт после правки пути: pythonpath проекта включает только `src`,
# а `scripts/` — оснастка методики, не пакет приложения.
import srv_gates as g


class Clock:
    """Часы ожидания: каждый вызов двигает время на шаг, сон ничего не ждёт."""

    def __init__(self, step: float) -> None:
        self.step = step
        self.now = 0.0

    def monotonic(self) -> float:
        self.now += self.step
        return self.now

    def sleep(self, seconds: float) -> None:
        del seconds


def run(number: int, status: str) -> g.Run:
    """Прогон в том виде, в каком его отдаёт API."""
    return g.Run('djak-dev', number, status, f'https://srv/run/{number}')


def fake(
    monkeypatch: pytest.MonkeyPatch,
    script: list[list[g.Run]],
    step: float = g.POLL_S,
) -> None:
    """Подменить прогоны очередью ответов, а часы — шагом времени.

    Очередь кончается — дальше отдаётся последний ответ: ожидание опрашивает
    снова и снова, пока не выйдет по времени. Шаг по умолчанию — такт опроса,
    поэтому зависший цикл упрётся в таймаут и упадёт, а не повиснет.
    """
    answers = list(script)

    def answer(_repo: str, _sha: str) -> list[g.Run]:
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(g, 'runs', answer)
    monkeypatch.setattr(g, 'time', Clock(step))


def test_new_run_is_taken_and_old_one_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Старый красный прогон того же коммита — не итог нового push."""
    fake(
        monkeypatch,
        [[run(235, 'failure')], [run(236, 'success'), run(235, 'failure')]],
    )
    finished = g.wait('djak', 'a' * 40, 3600.0, before=[run(235, 'failure')])
    assert finished.number == 236
    assert finished.status == 'success'


def test_without_baseline_any_run_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без списка прежних прогонов поведение прежнее: берётся самый новый."""
    fake(monkeypatch, [[run(5, 'success')]])
    finished = g.wait('djak', 'b' * 40, 3600.0)
    assert finished.number == 5


def test_old_runs_only_is_refused_with_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Нового прогона нет, а прежний лежит: отказ называет его и выход."""
    monkeypatch.setattr(g, 'runs', lambda _repo, _sha: [run(235, 'failure')])
    monkeypatch.setattr(g, 'time', Clock(step=100.0))
    with pytest.raises(g.SrvGatesError) as caught:
        g.wait('djak', 'c' * 40, 3600.0, before=[run(235, 'failure')])
    text = str(caught.value)
    assert '#235' in text
    assert 'https://srv/run/235' in text
    assert '--check' in text
    assert 'перезапускался' in text


def test_no_runs_at_all_is_refused_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Прогонов нет вовсе — прежнее сообщение про Actions и workflow."""
    fake(monkeypatch, [[]], step=100.0)
    with pytest.raises(g.SrvGatesError, match='не появился'):
        g.wait('djak', 'd' * 40, 3600.0)


def test_existing_runs_are_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    """Список прежних прогонов — объекты: в отказе нужны номер, статус и ссылка."""
    fake(monkeypatch, [[run(9, 'success'), run(8, 'failure')]])
    found = g.existing_runs('djak', 'e' * 40)
    assert [item.number for item in found] == [9, 8]
    assert found[1].url == 'https://srv/run/8'


def test_existing_runs_survives_missing_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Песочницы ещё нет (404) — прежних прогонов просто нет."""

    def missing(_repo: str, _sha: str) -> list[g.Run]:
        msg = 'Forgejo ответил 404 на /actions/runs'
        raise g.SrvGatesError(msg)

    monkeypatch.setattr(g, 'runs', missing)
    assert g.existing_runs('djak', 'f' * 40) == []


def test_push_returns_runs_seen_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """`push` снимает список прежних прогонов до отправки и возвращает его."""
    order: list[str] = []

    def before(project: str, sha: str) -> list[g.Run]:
        del project, sha
        order.append('before')
        return [run(7, 'failure')]

    def git(*args: str, env: dict[str, str] | None = None) -> str:
        del env
        order.append(args[0])
        if args[0] == 'remote':
            return 'origin'
        return ''

    monkeypatch.setattr(g, 'existing_runs', before)
    monkeypatch.setattr(g, '_git', git)
    monkeypatch.setattr(g, 'token', lambda: 'secret')
    seen = g.push('djak', 'T1-x', 'a' * 40)
    assert [item.number for item in seen] == [7]
    assert order[0] == 'before'
    assert 'push' in order


def test_full_plan_passes_baseline_to_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проводка: `_full` передаёт прежние прогоны в ожидание, а не теряет их."""
    seen: dict[str, object] = {}
    baseline = [run(7, 'failure')]

    dropped: list[str] = []
    monkeypatch.setattr(g, 'project_name', lambda: 'djak')
    monkeypatch.setattr(g, 'push', lambda *_args: baseline)
    monkeypatch.setattr(g, '_git', lambda *args, **_kw: 'branch-name')
    monkeypatch.setattr(g, 'drop_sandbox_branch', dropped.append)
    monkeypatch.setattr(
        g,
        'wait',
        lambda _project, _sha, _timeout, before=None: (
            seen.update(before=before) or run(8, 'success')
        ),
    )
    args = g._parse_args([])
    assert g._full(args, 'djak') == 0
    assert seen['before'] is baseline
    assert dropped == ['branch-name']

def test_drop_sandbox_branch_removes_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """После зелёного прогона ветка песочницы убирается."""
    calls: list[tuple[str, ...]] = []

    def git(*args: str, env: dict[str, str] | None = None) -> str:
        del env
        calls.append(args)
        return ''

    monkeypatch.setattr(g, '_git', git)
    monkeypatch.setattr(g, 'token', lambda: 'secret')
    g.drop_sandbox_branch('T160-x')
    assert calls[-1] == ('push', '--delete', g.SANDBOX_REMOTE, 'T160-x')


def test_drop_sandbox_branch_does_not_fail_the_gate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Не удалось убрать ветку — говорим словами, гейт не падает."""

    def git(*_args: str, env: dict[str, str] | None = None) -> str:
        del env
        msg = 'remote rejected'
        raise g.SrvGatesError(msg)

    monkeypatch.setattr(g, '_git', git)
    monkeypatch.setattr(g, 'token', lambda: 'secret')
    g.drop_sandbox_branch('T160-x')
    assert 'убрать не удалось' in capsys.readouterr().out


def test_red_run_keeps_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Красный прогон ветку оставляет: её разбирают."""
    dropped: list[str] = []
    monkeypatch.setattr(g, 'push', lambda *_a: [])
    monkeypatch.setattr(g, 'wait', lambda *_a, **_k: run(9, 'failure'))
    monkeypatch.setattr(g, 'drop_sandbox_branch', dropped.append)
    monkeypatch.setattr(g, 'project_name', lambda: 'djak')
    monkeypatch.setattr(g, '_git', lambda *a, **k: 'branch-name')
    args = g._parse_args([])
    assert g._full(args, 'djak') == 1
    assert dropped == []


def test_green_run_drops_branch_unless_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Зелёный прогон убирает ветку, а `--keep-branch` — нет."""
    dropped: list[str] = []
    monkeypatch.setattr(g, 'push', lambda *_a: [])
    monkeypatch.setattr(g, 'wait', lambda *_a, **_k: run(9, 'success'))
    monkeypatch.setattr(g, 'drop_sandbox_branch', dropped.append)
    monkeypatch.setattr(g, 'project_name', lambda: 'djak')
    monkeypatch.setattr(g, '_git', lambda *a, **k: 'branch-name')

    assert g._full(g._parse_args([]), 'djak') == 0
    assert dropped == ['branch-name']

    dropped.clear()
    assert g._full(g._parse_args(['--keep-branch']), 'djak') == 0
    assert dropped == []

def test_retry_family_sweeps_other_names_of_same_task() -> None:
    """Перезапуск `T147-r2` подметает и прежнее имя задачи `T147-sandbox-cleanup`."""
    names = {
        'T147-sandbox-cleanup',
        'T147-r2',
        'T147-r3',
        'T148-other-task',
        'T14-fake',
        'T1470-else',
    }
    assert g.retry_family('T147-r2', names) == [
        'T147-r2',
        'T147-r3',
        'T147-sandbox-cleanup',
    ]


def test_retry_family_keeps_other_tasks() -> None:
    """Ветки других номеров и похожих префиксов не трогаются."""
    names = {'T147-r2', 'T148-x', 'T1470-y', 'T14-z'}
    assert g.retry_family('T147-r2', names) == ['T147-r2']


def test_retry_family_without_task_id_takes_own_retries() -> None:
    """Ветка без T-ID: только сама и её `-rN`, без чужих имён."""
    names = {'rules/x', 'rules/x-r1', 'rules/x-r2', 'rules/xy', 'rules/x-other'}
    assert g.retry_family('rules/x', names) == ['rules/x', 'rules/x-r1', 'rules/x-r2']
