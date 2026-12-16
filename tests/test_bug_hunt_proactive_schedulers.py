"""Phase 3 regression tests: Life Simulation, Proactive Gate, Schedulers & Windows File Safety."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from herandhim import config, server
from herandhim.channels.line_bot import LinePushQuota
from herandhim.core import life_sim, proactive_state, timectx
from herandhim.core.agent import Agent
from herandhim.core.co_experience import CoExperienceStore
from herandhim.core.image_gen.photo_album import PhotoAlbum
from herandhim.core.life_world import MiniArcStore
from herandhim.core.personal_dates import PersonalDates
from herandhim.core.proactive_state import UserPresenceStore
from herandhim.core.session_store import SessionStore
from herandhim.core.storage import StorageManager
from herandhim.core.tts import VoiceSurpriseLedger
from herandhim.scheduler import planner
from herandhim.scheduler.cron import CronScheduler
from herandhim.scheduler.proactive import (
    ProactiveCandidate,
    ProactiveMessenger,
    load_proactive_drafts,
    save_proactive_drafts,
    select_best_candidate_d_reflection,
)
from herandhim.scheduler.selfie_task import SelfieScheduler
from herandhim.scheduler.wishlist import WishlistManager
from herandhim.session_manager import SessionManager


def _fake_provider(reply: str = "โอเคเลยนะ") -> MagicMock:
    p = MagicMock()
    p.model_name = "mock-model"
    p.supports_images = False
    p.chat.return_value = MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(
                    content=reply,
                    tool_calls=None,
                    model_dump=lambda: {"role": "assistant", "content": reply},
                )
            )
        ]
    )
    return p


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HERANDHIM_HOME", str(tmp_path))
    config.reset()
    StorageManager.reset_for_tests()
    with proactive_state._lock:
        proactive_state._unanswered.clear()
    yield tmp_path
    StorageManager.reset_for_tests()
    with proactive_state._lock:
        proactive_state._unanswered.clear()
    config.reset()


def _write_cfg(data: dict) -> None:
    cfg = config.HERANDHIM_HOME / "herandhim.json"
    cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    config.load(str(cfg), force=True)


# ── BUG-013: SEAM-04 Unified Proactive Gate & Quota Enforcement ───────────────


def test_selfie_scheduler_enforces_hard_gates_and_two_slot_line_quota(isolated_home: Path) -> None:
    _write_cfg({
        "persona": {"timezone": "Asia/Bangkok"},
        "proactive": {"enabled": True, "quietStart": 0, "quietEnd": 8, "lineUserId": "Uselfie"},
        "selfie": {"enabled": True, "schedule": ["10:00", "25:99"], "lineUserId": "Uselfie"},
        "skills": {"seedream": {"apiKey": "ark-key"}},
        "channels": {"line": {"monthlyPushCap": 2}},
    })
    sched = AsyncIOScheduler(timezone="UTC")
    ss = SelfieScheduler(scheduler=sched)
    # Invalid "25:99" must not crash CronTrigger registration
    assert ss.register() == 1

    fake_img = isolated_home / "s.jpg"
    fake_img.write_bytes(b"JPG")
    fake_res = SimpleNamespace(path=str(fake_img), caption=lambda: "morning selfie")

    quota = LinePushQuota(path=isolated_home / "context" / "pq.json", monthly_cap=2)
    bot = MagicMock()
    bot.quota = quota
    bot.send_photo = AsyncMock(return_value=True)
    ss.set_line_bot(bot)

    # 1. Quiet hours (03:00) must block SelfieScheduler
    with patch("herandhim.scheduler.selfie_task.take_selfie", return_value=fake_res) as mock_take:
        asyncio.run(ss._fire(now=datetime(2026, 12, 16, 3, 0)))
        assert mock_take.call_count == 0
    bot.send_photo.assert_not_awaited()

    # 2. Companion sleeping/busy in today_plan.json must block SelfieScheduler
    plan = life_sim.parse_llm_plan_output(
        json.dumps({"slots": [{"start": "09:00", "end": "12:00", "activity": "deep meeting", "availability": "busy"}]}),
        date_str="2026-12-16",
    )
    life_sim.save_structured_plan(plan)
    with patch("herandhim.scheduler.selfie_task.take_selfie", return_value=fake_res) as mock_take:
        asyncio.run(ss._fire(now=datetime(2026, 12, 16, 10, 0)))
        assert mock_take.call_count == 0

    # 3. Active focus buddy mode (co_experience) must block SelfieScheduler
    free_plan = life_sim.parse_llm_plan_output(
        json.dumps({"slots": [{"start": "08:00", "end": "22:00", "activity": "chilling", "availability": "free"}]}),
        date_str="2026-12-16",
    )
    life_sim.save_structured_plan(free_plan)
    CoExperienceStore().start_focus("line:Uselfie", title="study", duration_minutes=30, now=datetime(2026, 12, 16, 13, 50))
    with patch("herandhim.scheduler.selfie_task.take_selfie", return_value=fake_res) as mock_take:
        asyncio.run(ss._fire(now=datetime(2026, 12, 16, 14, 0)))
        assert mock_take.call_count == 0

    # 4. End focus + consume 1 of 2 LINE push slots -> remaining=1 should NOT crash or drop after spending Seedream
    CoExperienceStore().end_session("line:Uselfie", now=datetime(2026, 12, 16, 14, 5))
    quota.consume(1)  # only 1 push slot left; send_photo with caption needs 2 -> must send image without caption or skip safely without losing photo
    with patch("herandhim.scheduler.selfie_task.take_selfie", return_value=fake_res) as mock_take:
        asyncio.run(ss._fire(now=datetime(2026, 12, 16, 15, 0)))
        assert mock_take.call_count == 1
    # Must pass empty caption when only 1 push slot remains so send_photo fits within 1 push
    assert bot.send_photo.await_args.kwargs.get("caption", "") == ""


def test_legacy_maybe_send_wish_and_cron_run_job_respect_gates_and_quota(isolated_home: Path) -> None:
    _write_cfg({
        "persona": {"timezone": "Asia/Bangkok"},
        "proactive": {"enabled": True, "quietStart": 0, "quietEnd": 8},
        "channels": {"line": {"monthlyPushCap": 1}},
    })
    WishlistManager().add("กินชาบู", urgency="high")

    sm = SessionManager(store=SessionStore(str(isolated_home / "sessions")), agent_factory=lambda sid: _fake_provider("ไปกินชาบูกัน"))
    quota = LinePushQuota(path=isolated_home / "context" / "pq.json", monthly_cap=1)
    line_bot = MagicMock()
    line_bot.quota = quota
    line_bot._session_id.side_effect = lambda uid: f"line:{uid}"
    line_bot.send_message = AsyncMock(return_value=True)

    pm = ProactiveMessenger(session_manager=sm, line_bot=line_bot)

    # _maybe_send_wish during quiet hours (03:00) must be blocked by evaluate_hard_gates
    sent_quiet = asyncio.run(pm._maybe_send_wish("Uw1", datetime(2026, 12, 16, 3, 0), channel="line"))
    assert sent_quiet is False
    line_bot.send_message.assert_not_awaited()

    # D-Reflection invalid selected_id with action="skip" must NOT delete top.id from drafts
    c1 = ProactiveCandidate(id="cand_top", source="wishlist", topic="sushi", prompt_hint="sushi", priority=80)
    c2 = ProactiveCandidate(id="cand_low", source="mini_arc", topic="art", prompt_hint="art", priority=50)
    save_proactive_drafts([c1, c2], now=datetime(2026, 12, 16, 12, 0))
    _write_cfg({"proactive": {"dReflection": True}})
    prov = _fake_provider('{"action": "skip", "selected_id": "nonexistent_id", "reason": "redundant"}')
    dec = select_best_candidate_d_reflection(prov, [c1, c2], {})
    assert dec["action"] == "skip"
    assert dec["selected_id"] != "cand_top"

    # CronScheduler._run_job must skip LLM call when LINE monthly push quota is exhausted
    quota.consume(1)  # now 1/1 used
    cron_prov = _fake_provider("cron summary")
    cron_sm = MagicMock()
    cron_agent = MagicMock()
    cron_agent.chat.return_value = "summary"
    cron_sm.get_or_create.return_value = cron_agent
    cron_sm.acquire.return_value.__aenter__ = AsyncMock(return_value=None)
    cron_sm.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    cs = CronScheduler(session_manager=cron_sm, jobs_path=str(isolated_home / "jobs.yaml"), line_bot=line_bot)
    asyncio.run(cs._run_job("morning_brief", "summarize", "line", "Ucron"))
    cron_agent.chat.assert_not_called()
    assert cron_prov is not None


# ── BUG-014: Cross-Module Timezone Alignment (bot_tz vs system clock) ─────────


def test_phase8_stores_and_co_experience_align_with_bot_timezone(isolated_home: Path) -> None:
    # Simulate container in UTC while persona lives in Asia/Bangkok (+07:00)
    _write_cfg({"persona": {"timezone": "Asia/Bangkok"}, "agent": {"language": "th"}})
    fake_bot_now = datetime(2026, 12, 16, 20, 0, 0)

    with patch("herandhim.core.timectx.now_in_bot_tz", return_value=fake_bot_now):
        # 1. CoExperienceStore start_focus without explicit `now` must stamp check_in_at in bot_tz
        co = CoExperienceStore()
        sess = co.start_focus("line:Uco", title="อ่านหนังสือ", duration_minutes=25)
        assert sess.started_at == "2026-12-16T20:00:00"
        assert sess.check_in_at == "2026-12-16T20:25:00"
        assert co.is_quiet_focus_active("line:Uco", now=datetime(2026, 12, 16, 20, 10)) is True

        # 2. WishlistManager.mark_surfaced without explicit `now` must stamp bot_tz
        wl = WishlistManager()
        w = wl.add("อยากกินไอติม")
        wl.mark_surfaced(w.id)
        reloaded_w = wl.list_pending()[0]
        assert reloaded_w.last_surfaced_at == "2026-12-16T20:00:00"

        # 3. PersonalDates.mark_checked_in without explicit `now` must stamp bot_tz
        pd = PersonalDates()
        d = pd.add_ephemeral_followup("นัดหมอ", check_in_after=fake_bot_now - timedelta(hours=1))
        pd.mark_checked_in(d.id)
        assert pd.all()[0].checked_in_at == "2026-12-16T20:00:00"

        # 4. CronScheduler.schedule_co_experience_checkin localizes naive run_at to bot_tz + 1s
        sm = SessionManager(lambda sid: MagicMock())
        cs = CronScheduler(session_manager=sm, jobs_path=str(isolated_home / "jobs.yaml"), timezone="UTC")
        pm = MagicMock()
        pm._tick = AsyncMock()
        cs.set_proactive_messenger(pm)
        cs._scheduler = MagicMock()
        assert cs.schedule_co_experience_checkin("line:Uco", datetime(2026, 12, 16, 20, 25, 0)) is True
        trigger = cs._scheduler.add_job.call_args.kwargs["trigger"]
        assert trigger.run_date.tzinfo is not None
        assert trigger.run_date.hour == 20
        assert trigger.run_date.minute == 25
        assert trigger.run_date.second == 1


# ── BUG-015: Midnight Rollover, Corrupt Plan & Crisis Priority Override ───────


def test_life_sim_midnight_rollover_corrupt_plan_and_crisis_cancels_callback(isolated_home: Path) -> None:
    _write_cfg({"agent": {"language": "th"}, "companion": {"companionCountry": "TH"}, "life": {"busyMode": True}})

    # 1. Plan from 3 days ago MUST NOT stay active at noon today; fallback to circadian
    old_plan = life_sim.parse_llm_plan_output(
        json.dumps({"slots": [{"start": "08:00", "end": "22:00", "activity": "old meeting", "availability": "busy"}]}),
        date_str="2026-12-12",
    )
    life_sim.save_structured_plan(old_plan, lang="th")
    st_today = life_sim.get_current_activity(datetime(2026, 12, 16, 12, 0))
    assert st_today["has_plan"] is False
    assert st_today["activity"] != "old meeting"

    # 2. Corrupt today_plan.json (written today) MUST report plan_is_stale() == True
    life_sim.plan_md_path().unlink(missing_ok=True)
    life_sim.plan_json_path().write_text("{corrupt json", encoding="utf-8")
    assert planner.plan_is_stale() is True

    # 3. Crisis safety MUST clear _last_busy_mode_active and cancel pending delayed callbacks
    busy_plan = life_sim.parse_llm_plan_output(
        json.dumps({"slots": [{"start": "00:00", "end": "23:59", "activity": "ประชุม", "availability": "busy"}]}),
        date_str=timectx.now_in_bot_tz().date().isoformat(),
    )
    life_sim.save_structured_plan(busy_plan, lang="th")
    agent = Agent(provider=_fake_provider("อือ เดี๋ยวทักกลับนะ"), session_id="line:Ucrisis")
    agent.memory.relationship.update({"trust": 65.0, "intimacy": 65.0})
    for _ in range(4):
        agent.messages.append({"role": "user", "content": "hi"})
        agent.messages.append({"role": "assistant", "content": "hey"})
    agent.chat("กินข้าวหรือยัง")
    assert agent._last_busy_mode_active is True

    t_enqueue = timectx.now_in_bot_tz() - timedelta(minutes=30)
    t_due = (timectx.now_in_bot_tz() - timedelta(minutes=5)).strftime("%H:%M")
    life_sim.enqueue_delayed_callback(
        session_id="line:Ucrisis",
        channel="line",
        target_id="Ucrisis",
        topic_summary="กินข้าวหรือยัง",
        next_free_hhmm=t_due,
        now=t_enqueue,
    )
    assert len(life_sim.get_due_callbacks(now=timectx.now_in_bot_tz() + timedelta(minutes=1), session_id="line:Ucrisis")) == 1

    # Next turn is a crisis message -> _safety_guard preempts, resets _last_busy_mode_active, cancels callback
    reply = agent.chat("ไม่อยากอยู่แล้ว อยากตาย")
    assert "1323" in reply
    assert agent._last_busy_mode_active is False
    assert life_sim.get_due_callbacks(now=timectx.now_in_bot_tz() + timedelta(minutes=1), session_id="line:Ucrisis") == []


# ── BUG-016: SEAM-05 Storage Prune & PhotoAlbum Pinned Exemption ─────────────


def test_storage_prune_respects_pinned_photos_and_dry_run(isolated_home: Path) -> None:
    album = PhotoAlbum(retention_days=30)
    now = datetime(2026, 12, 16, 12, 0)
    pinned = album.add_user_photo_bytes(
        b"\xff\xd8\xff\xe0PINNED",
        caption="ภาพสำคัญห้ามลบ",
        pinned=True,
        timestamp=now - timedelta(days=90),
    )
    unpinned = album.add_user_photo_bytes(
        b"\xff\xd8\xff\xe0EXPIRED",
        caption="ภาพเก่าหมดอายุ",
        pinned=False,
        timestamp=now - timedelta(days=45),
    )

    sm = StorageManager.instance()
    with patch("herandhim.core.timectx.now_in_bot_tz", return_value=now):
        dry = sm.prune(dry_run=True)
        assert dry["photos_deleted"] == 1
        assert os.path.isfile(unpinned["path"])
        assert os.path.isfile(pinned["path"])

        real = sm.prune(dry_run=False)
        assert real["photos_deleted"] == 1
        assert not os.path.isfile(unpinned["path"])
        assert os.path.isfile(pinned["path"])
        assert len(PhotoAlbum().list_pinned()) == 1


# ── BUG-017: Windows os.replace PermissionError Retry, Atomicity & Thread Safety ──


def test_windows_atomic_replace_retries_and_concurrent_stores_safe(isolated_home: Path) -> None:
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src, dst):
        calls["count"] += 1
        if calls["count"] % 2 == 1:
            raise PermissionError("WinError 5: file locked by AV/reader")
        return real_replace(src, dst)

    with patch("herandhim.core.jsonl_utils.os.replace", side_effect=flaky_replace), \
         patch("herandhim.core.jsonl_utils.time.sleep"):
        # Proactive drafts, PresenceStore, LifeSim, LifeWorld, CoExperience, ThoughtOfYou, VoiceSurprise, PhotoAlbum, LinePushQuota
        save_proactive_drafts([
            ProactiveCandidate(id="d1", source="wishlist", topic="ชาไทย", prompt_hint="ชาไทย", priority=70),
        ])
        assert len(load_proactive_drafts()) == 1

        UserPresenceStore().record_user_activity("line:Uwin")
        assert UserPresenceStore().get_ignore_streak("line:Uwin") == 0

        plan = life_sim.parse_llm_plan_output(
            json.dumps({"slots": [{"start": "09:00", "end": "10:00", "activity": "กินข้าว", "availability": "free"}]}),
            date_str=timectx.now_in_bot_tz().date().isoformat(),
        )
        jp, _ = life_sim.save_structured_plan(plan, lang="th")
        assert jp.is_file()

        MiniArcStore().create_arc("ลองทำขนมปัง", stage_note="นวดแป้ง")
        assert len(MiniArcStore().list_open()) == 1

        CoExperienceStore().start_focus("line:Uwin", title="อ่านสไลด์")
        assert CoExperienceStore().get_active("line:Uwin") is not None

        VoiceSurpriseLedger().record_sent("line:Uwin", reason="birthday", now_ts=1234.0)
        assert not VoiceSurpriseLedger().can_send("line:Uwin", cooldown_hours=24.0, now_ts=1300.0)

        q = LinePushQuota(monthly_cap=10)
        assert q.consume(1) is True
        assert q.status()["used"] == 1

    # Concurrent MiniArcStore mutations must not drop arcs
    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            MiniArcStore().create_arc(f"โปรเจกต์ที่ {idx}", stage_note=f"โน้ต {idx}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(MiniArcStore().list_open()) == 3  # max open cap honored without lost/corrupt file


# ── BUG-018: server.py Timezone Detection & reload_runtime_settings ────────────


def test_server_timezone_and_hot_reload_updates_all_scheduler_jobs(isolated_home: Path) -> None:
    _write_cfg({
        "persona": {"timezone": "Asia/Bangkok"},
        "proactive": {"enabled": True, "chatId": 123},
        "selfie": {"enabled": False},
        "memory": {"overnightConsolidation": True, "overnightHour": 3},
    })
    assert server._detect_local_timezone() == "Asia/Bangkok"

    async def _run() -> None:
        sched = AsyncIOScheduler(timezone="Asia/Bangkok")
        sched.start()
        prov1 = _fake_provider("p1")
        prov2 = _fake_provider("p2")
        sm = MagicMock()
        sm._store = None
        sm.list_sessions.return_value = []
        pm = ProactiveMessenger(session_manager=sm, telegram_bot=SimpleNamespace())
        ss = SelfieScheduler(scheduler=sched)

        prev = (
            server._global_scheduler,
            server._cron_scheduler,
            server._session_manager,
            server._proactive_messenger,
            server._selfie_scheduler,
            server._active_provider,
        )
        try:
            server._global_scheduler = sched
            server._cron_scheduler = MagicMock()
            server._session_manager = sm
            server._proactive_messenger = pm
            server._selfie_scheduler = ss
            server._active_provider = prov1

            server.reload_runtime_settings(provider=prov1)
            server.reload_runtime_settings(provider=prov2)

            # All jobs registered without duplicates and daily_planner points to prov2
            job_ids = [j.id for j in sched.get_jobs()]
            assert job_ids.count("daily_planner") == 1
            assert job_ids.count("idle_compaction") == 1
            assert job_ids.count("reflex_diary_check") == 1
            assert sched.get_job("daily_planner").args[0] is prov2
        finally:
            (
                server._global_scheduler,
                server._cron_scheduler,
                server._session_manager,
                server._proactive_messenger,
                server._selfie_scheduler,
                server._active_provider,
            ) = prev
            sched.shutdown(wait=False)

    asyncio.run(_run())
