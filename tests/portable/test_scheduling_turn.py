"""An ordinary timer request reaches both durable stores through run_turn."""
from dataclasses import asdict
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


pytestmark = pytest.mark.skipif(os.name != "posix", reason="native POSIX turn runtime")


@pytest.fixture
def timer_turn(tmp_path, monkeypatch, request):
    import agent_runtime as runtime
    import detection_lexicon as lexicon
    import devices
    import i18n
    import loader
    import recurring_tasks as tasks
    import sign
    from scheduler_v2 import client

    # Exercise the real verifier using this test's authoring copies and keys.
    monkeypatch.setattr(sign, "KEYS_DIR", tmp_path / "keys")
    sign.generate_keypair("timer-test")
    contracts = tmp_path / "contracts"
    directory = contracts / "create_tasks"
    shutil.copytree(Path(tasks.__file__).parent / "builtin_executor_contracts" / "create_tasks", directory)
    manifest = (directory / "manifest.toml").read_bytes()
    (directory / "manifest.toml.sig").write_bytes(
        sign.sign_manifest_bytes(manifest, private_key=sign.load_private("timer-test")))
    monkeypatch.setattr(loader, "BUILTIN_EXECUTOR_CONTRACTS_DIR", contracts)
    runtime._builtin_execution_executor.cache_clear()
    request.addfinalizer(runtime._builtin_execution_executor.cache_clear)
    monkeypatch.setattr(tasks, "DB_PATH", tmp_path / "tasks.sqlite")
    monkeypatch.setenv("METNOS_SCHEDULER_V2_DB", str(tmp_path / "scheduler.sqlite"))
    monkeypatch.setattr(client, "_try_kick_local_daemon", lambda: None)
    monkeypatch.setattr(runtime, "load_catalog", lambda: [SimpleNamespace(name="demo")])
    monkeypatch.setattr(runtime, "filter_for_visibility", lambda rows, _: rows)
    monkeypatch.setattr(runtime, "try_fast_path", lambda *_a, **_k: None)
    monkeypatch.setattr(runtime.Scratchpad, "open", lambda: SimpleNamespace(gc=lambda: None))
    monkeypatch.setattr(runtime.TurnLog, "write", lambda log: asdict(log))
    monkeypatch.setattr(devices, "list_devices", lambda: [])
    monkeypatch.setattr(runtime, "_run_engine",
                        lambda *_a, **_k: pytest.fail("timer reached the planner"))

    def turn(query, lang):
        monkeypatch.setattr(lexicon, "current_lang", lambda: lang)
        monkeypatch.setattr(i18n, "current_lang", lambda: lang)
        return runtime.run_turn(query, actor="timer-test", owner_user_id="timer-test",
                                channel="http", credentials_prepared=True,
                                bypass_rejected_pipelines=True)

    return turn, tasks, client


@pytest.mark.parametrize("lang,clause,body,when,times", [
    ("it", "ogni mattina alle ore 8", "mandami un briefing di prova", "daily@08:00", None),
    ("it", "ogni sera alle 21", "controlla gli avvisi di prova", "daily@21:00", None),
    ("it", "ogni giorno alle ore 8:30", "controlla gli avvisi di prova", "daily@08:30", None),
    ("it", "tutte le mattine alle 7:30", "controlla gli avvisi di prova", "daily@07:30", None),
    ("en", "every morning at 8", "send me a test briefing", "daily@08:00", None),
    ("it", "fra 10 minuti", "ricordami di bere acqua", "every_10m", 1),
    ("it", "tra 2 ore", "controlla gli avvisi di prova", "every_120m", 1),
    ("en", "in 10 minutes", "remind me to drink water", "every_10m", 1),
])
def test_timer_from_the_real_turn(timer_turn, lang, clause, body, when, times):
    turn, tasks, client = timer_turn
    log = turn(f"{clause} {body}", lang)
    assert log.final_kind == "answer"
    assert len(log.steps) == 1 and log.steps[0].chosen_tool == "create_tasks"
    assert log.steps[0].result["ok"] is True
    records = tasks.list_user_tasks(owner_user_id="timer-test")
    jobs = client.list_jobs(origin="user")
    assert len(records) == len(jobs) == 1
    assert (records[0]["schedule"], records[0]["times"], records[0]["query"]) == (when, times, body)
    assert jobs[0]["trigger"] == when and jobs[0]["remaining_runs"] == (times or 0)
    assert jobs[0]["payload"]["query"] == body


@pytest.mark.parametrize("lang,query", [
    ("it", "ogni mattina mandami un briefing di prova"),
    ("en", "every week send me a test briefing"),
])
def test_an_unreadable_schedule_registers_nothing(timer_turn, lang, query):
    from messages import get

    turn, tasks, client = timer_turn
    log = turn(query, lang)
    assert not log.steps
    message = get("ERR_SCHEDULE_NOT_UNDERSTOOD")
    assert "ERR_SCHEDULE_NOT_UNDERSTOOD" not in message
    assert log.final_message == message and "8" in message
    assert tasks.list_user_tasks(owner_user_id="timer-test") == []
    assert client.list_jobs(origin="user") == []


@pytest.mark.parametrize("lang,query", [
    ("it", "dimmi che tempo farà fra 2 ore a Milano"),
    ("it", "cerca i voli per Roma che partono tra 2 ore"),
    ("it", "riassumi le mail che arrivano ogni giorno"),
    ("en", "what flights leave in 2 hours"),
])
def test_a_temporal_reference_keeps_the_normal_turn(timer_turn, monkeypatch, lang, query):
    import agent_runtime as runtime
    from messages import get

    turn, tasks, client = timer_turn
    engine = Mock(return_value=None)
    monkeypatch.setattr(runtime, "_run_engine", engine)
    log = turn(query, lang)
    engine.assert_called_once()
    assert not log.steps
    assert log.final_message != get("ERR_SCHEDULE_NOT_UNDERSTOOD")
    assert tasks.list_user_tasks(owner_user_id="timer-test") == []
    assert client.list_jobs(origin="user") == []
