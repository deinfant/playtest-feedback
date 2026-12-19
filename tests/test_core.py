"""End-to-end verification tests for Playtest Feedback Recorder."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from feedback_recorder.config import RecorderConfig, RobloxConfig, load_config  # noqa: E402
from feedback_recorder.media_processor import _has_audio_stream  # noqa: E402
from feedback_recorder.ram_guard import get_memory_snapshot  # noqa: E402
from feedback_recorder.roblox_state import RobloxTelemetryServer, collect_project_state  # noqa: E402
from feedback_recorder.session_exporter import export_session  # noqa: E402
from feedback_recorder.session_model import PlaytestSession, SessionMarker  # noqa: E402
from feedback_recorder.session_recorder import ContinuousMicWriter, SessionRecorder  # noqa: E402
from feedback_recorder.timeline_review import FastFrameReader  # noqa: E402
from feedback_recorder.tone import classify_tone  # noqa: E402
from feedback_recorder.voice_trigger import StreamingSileroVAD  # noqa: E402
from feedback_recorder.window_router import RoutedProject, WindowInfo, route_project  # noqa: E402


class TestFeedbackRecorder(unittest.TestCase):
    def test_tone_classifier(self):
        self.assertEqual(classify_tone("the raft is stuck on this house")[0], "problem")
        self.assertEqual(classify_tone("love this lighting, feels really clean")[0], "praise")
        self.assertEqual(classify_tone("what if we add a lantern near the ferry")[0], "idea")
        self.assertEqual(classify_tone("why did I die there?")[0], "question")
        self.assertEqual(classify_tone("")[0], "silent")

    def test_window_router_wanderjahre(self):
        cfg = load_config(ROOT / "config.toml")
        fake_win = WindowInfo(hwnd=1, title="12042026_1 - Roblox Studio", pid=123, process_name="RobloxStudioBeta.exe")
        routed = route_project(cfg, window=fake_win, fallback_window_scan=False)
        self.assertEqual(routed.name, "wanderjahre")
        self.assertTrue(str(routed.inbox_dir).lower().endswith(r"wanderjahre\feedback\inbox"))

    def test_ram_snapshot(self):
        snap = get_memory_snapshot()
        self.assertGreater(snap.total_phys_gb, 4.0)
        self.assertGreater(snap.avail_phys_gb, 0.1)

    def test_silero_vad_onnx_streaming(self):
        vad = StreamingSileroVAD()
        silence = np.zeros(512, dtype=np.float32)
        p = vad.prob(silence)
        self.assertGreaterEqual(p, 0.0)
        self.assertLessEqual(p, 0.2)

    def test_roblox_telemetry_server_localhost(self):
        cfg = RobloxConfig(telemetry_enabled=True, telemetry_port=34889, telemetry_stale_sec=10.0)
        srv = RobloxTelemetryServer(cfg)
        srv.start()
        try:
            payload = {
                "project": "wanderjahre",
                "JourneyStop": "Riverford",
                "JourneyYears": 4,
                "Area": "FerryDock",
                "Health": "85/100",
                "Class": "Mage",
                "Position": "(12.3, 4.0, -58.2)",
                "Goal": "Cross the river before dusk",
                "logs": ["[MessageOutput] Raft spawned"],
                "recent_events": [{"t": 10.2, "kind": "stop_changed", "detail": "JourneyStop = Riverford"}],
            }
            req = urllib.request.Request(
                "http://localhost:34889/telemetry",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)

            routed = RoutedProject(
                name="wanderjahre",
                root_path=ROOT,
                inbox_dir=ROOT,
                state_script="",
                matched_by="window:12042026_1",
                window=WindowInfo(1, "12042026_1 - Roblox Studio", 1, "RobloxStudioBeta.exe"),
            )
            st = collect_project_state(routed, srv, stale_sec=10.0)
            self.assertEqual(st["roblox"]["JourneyStop"], "Riverford")
            self.assertEqual(st["roblox"]["Goal"], "Cross the river before dusk")
            self.assertTrue(srv.is_studio_connected)

            # Verify bidirectional pause -> ack -> long-poll wait-resume -> resume flow
            import threading

            wait_result = {}

            def fake_plugin_pause_cycle():
                # Poll /command until pause requested
                for _ in range(20):
                    with urllib.request.urlopen("http://localhost:34889/command", timeout=2) as r:
                        cmd = json.loads(r.read().decode("utf-8"))
                    if cmd.get("paused"):
                        break
                    time.sleep(0.05)
                # Ack paused
                ack_req = urllib.request.Request(
                    "http://localhost:34889/ack",
                    data=json.dumps({"state": "paused"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(ack_req, timeout=2).read()
                # Block on /wait-resume until resume is requested
                with urllib.request.urlopen("http://localhost:34889/wait-resume", timeout=5) as r:
                    wait_result.update(json.loads(r.read().decode("utf-8")))
                ack2 = urllib.request.Request(
                    "http://localhost:34889/ack",
                    data=json.dumps({"state": "running"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(ack2, timeout=2).read()

            th = threading.Thread(target=fake_plugin_pause_cycle, daemon=True)
            th.start()
            self.assertTrue(srv.request_pause(wait_ack_sec=2.0))
            self.assertTrue(srv.request_resume(wait_ack_sec=2.0))
            th.join(timeout=3.0)
            self.assertEqual(wait_result.get("paused"), False)
        finally:
            srv.stop()

    def test_session_record_pyav_playback_and_export(self):
        rcfg = RecorderConfig(backend="ffmpeg", fps=30, encoder="auto")
        rec = SessionRecorder(rcfg)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = tmp / "session_test"
            vpath = sdir / "session.mkv"
            mpath = sdir / "mic.wav"
            inbox = tmp / "proj" / "feedback" / "inbox"

            mw = ContinuousMicWriter(mpath, sample_rate=16000)
            mw.open()
            mode = rec.start(vpath)
            self.assertTrue(rec.is_recording)
            # Record ~3 seconds of live desktop + synthetic mic tone
            tone_chunk = (0.15 * np.sin(2 * np.pi * 440 * np.linspace(0, 0.1, 1600))).astype(np.float32)
            for _ in range(30):
                mw.write_chunk(tone_chunk)
                time.sleep(0.1)
            mw.close()
            dur = rec.stop()
            self.assertFalse(rec.is_recording)
            self.assertGreater(dur, 1.5)
            self.assertTrue(vpath.exists())

            # Verify PyAV keyframe index + async non-blocking scrub + fast cache
            reader = FastFrameReader(vpath, max_w=640, max_h=360)
            # Wait briefly for background keyframe index to populate
            for _ in range(30):
                if reader.get_instant_preview(1.2) is not None:
                    break
                time.sleep(0.05)
            t_inst = time.perf_counter()
            inst_img = reader.get_instant_preview(1.2)
            inst_ms = (time.perf_counter() - t_inst) * 1000.0
            self.assertIsNotNone(inst_img)
            self.assertLess(inst_ms, 5.0, f"Instant keyframe preview too slow: {inst_ms:.2f}ms")

            # Verify async background decode returns exact frame without blocking UI
            reader.request_async(1.4)
            got = None
            for _ in range(40):
                got = reader.pop_ready_frame()
                if got is not None:
                    break
                time.sleep(0.025)
            self.assertIsNotNone(got)
            self.assertFalse(got[2])  # not a playback frame

            # Verify real-time sequential playback mode pushes smooth forward frames
            reader.start_playback(0.2)
            play_times = []
            deadline = time.time() + 1.5
            while time.time() < deadline and len(play_times) < 3:
                fr = reader.pop_ready_frame()
                if fr is not None and fr[2]:
                    play_times.append(fr[0])
                time.sleep(0.015)
            reader.stop_playback()
            self.assertGreaterEqual(len(play_times), 2, f"Expected sequential playback frames, got {play_times}")
            self.assertGreater(play_times[-1], play_times[0])
            reader.close()

            # Build session with 2 kept markers (1 circled + note, 1 bare mark) + 1 unkept auto event
            sess = PlaytestSession(
                session_id="2026-12-18_23-10-00",
                session_dir=sdir,
                video_path=vpath,
                mic_wav_path=mpath,
                project_name="proj",
                project_root=tmp / "proj",
                inbox_dir=inbox,
                matched_by="window:proj",
                window_title="proj - Roblox Studio",
                started_at="2026-12-18T23:10:00",
                duration_sec=dur,
                video_mode=mode,
            )
            m1 = SessionMarker.create(
                time_sec=1.2,
                pre_roll_sec=1.0,
                post_roll_sec=0.8,
                source="voice",
                text="the hitbox on this bridge feels off",
                tone="problem",
                keep=True,
                state={"roblox": {"JourneyStop": "Riverford", "Health": "80/100"}},
            )
            m1.strokes = [[[0.3, 0.3], [0.5, 0.3], [0.5, 0.5], [0.3, 0.5], [0.3, 0.3]]]
            m2 = SessionMarker.create(time_sec=2.0, pre_roll_sec=0.8, post_roll_sec=0.8, source="button", text="", keep=True)
            m3 = SessionMarker.create(time_sec=0.8, source="auto_event", text="stop_changed", keep=False, event_label="stop_changed")
            sess.add_marker(m1)
            sess.add_marker(m2)
            sess.add_marker(m3)
            sess.clamp_markers_to_duration()
            sess.save()

            # Round-trip load from session.json
            reloaded = PlaytestSession.load(sdir)
            self.assertEqual(len(reloaded.markers), 3)

            # Single-clip auto-cropped export + auto cleanup of raw MKV
            t_exp = time.perf_counter()
            dirs, dig = export_session(load_config(ROOT / "config.example.toml"), reloaded, keep_raw_video=False)
            exp_ms = (time.perf_counter() - t_exp) * 1000.0
            self.assertEqual(len(dirs), 1)
            self.assertIsNotNone(dig)
            self.assertTrue(dig.exists())
            self.assertFalse(vpath.exists())  # raw session.mkv cleaned up after export
            self.assertFalse(mpath.exists())  # raw mic.wav cleaned up after export
            # Verify single exported session folder has session.mp4 + audio + markers.json + note.md + annotated frame
            out_dir = dirs[0]
            self.assertTrue((out_dir / "session.mp4").exists())
            self.assertTrue(_has_audio_stream(out_dir / "session.mp4"))
            self.assertTrue((out_dir / "markers.json").exists())
            self.assertTrue((out_dir / "note.md").exists())
            manifest = json.loads((out_dir / "markers.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["pois"]), 2)
            self.assertTrue(any((out_dir / "frames").glob("*_focus.jpg")))
            self.assertTrue(any((out_dir / "frames").glob("*_annotated.png")))
            self.assertLess(exp_ms, 5000.0, f"Export took too long: {exp_ms:.0f}ms")


if __name__ == "__main__":
    unittest.main()
