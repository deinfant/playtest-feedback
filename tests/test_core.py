"""End-to-end verification tests for Playtest Feedback Recorder."""

from __future__ import annotations

import json
import subprocess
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
from feedback_recorder.digest import generate_digest  # noqa: E402
from feedback_recorder.ffmpeg_buffer import FfmpegRingBuffer  # noqa: E402
from feedback_recorder.item_filer import append_annotation_to_note, file_feedback_item  # noqa: E402
from feedback_recorder.media_processor import WordTimestamp, _has_audio_stream, find_ffmpeg, probe_duration  # noqa: E402
from feedback_recorder.ram_guard import get_memory_snapshot  # noqa: E402
from feedback_recorder.roblox_state import RobloxTelemetryServer, collect_project_state  # noqa: E402
from feedback_recorder.session_exporter import export_session  # noqa: E402
from feedback_recorder.session_model import PlaytestSession, SessionMarker  # noqa: E402
from feedback_recorder.session_recorder import ContinuousMicWriter, SessionRecorder  # noqa: E402
from feedback_recorder.timeline_review import FastFrameReader  # noqa: E402
from feedback_recorder.tone import classify_tone  # noqa: E402
from feedback_recorder.voice_trigger import StreamingSileroVAD, TranscriptResult, write_wav  # noqa: E402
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

    def test_portable_example_config_and_typed_note_modal_filing(self):
        cfg = load_config(ROOT / "config.example.toml")
        self.assertFalse(cfg.hotkeys.enabled)
        self.assertTrue(cfg.ui.show_pill_buttons)
        self.assertTrue(cfg.roblox.auto_pause_on_note)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            from PIL import Image

            shot = tmp / "cap.jpg"
            ann = tmp / "ann.png"
            Image.new("RGB", (320, 180), (40, 80, 120)).save(shot)
            Image.new("RGB", (320, 180), (200, 40, 60)).save(ann)

            inbox = tmp / "proj" / "feedback" / "inbox"
            proj = RoutedProject("proj", tmp / "proj", inbox, "", "window:proj", WindowInfo(1, "proj", 1, "app.exe"))
            filed = file_feedback_item(
                cfg=cfg,
                project=proj,
                raw_replay_path=None,
                replay_saved_at=time.time(),
                speech_started_at=time.time(),
                transcript=None,
                state={},
                is_silent=False,
                typed_text="This collision box sticks out too far",
                tone_override="problem",
                extra_capture_frame=shot,
                annotated_source_path=ann,
            )
            self.assertEqual(filed.tone, "problem")
            self.assertTrue((filed.item_dir / "frames" / "00_capture.jpg").exists())
            self.assertTrue((filed.item_dir / "frames" / "annotated.png").exists())
            note = (filed.item_dir / "note.md").read_text(encoding="utf-8")
            self.assertIn("This collision box sticks out too far", note)
            self.assertIn("annotated.png", note)

    def test_ffmpeg_ring_buffer_live_capture_and_mic_mux(self):
        rcfg = RecorderConfig(backend="ffmpeg", fps=30, buffer_sec=12, segment_sec=2, encoder="auto")
        buf = FfmpegRingBuffer(rcfg)
        try:
            buf.ensure_ready()
            self.assertTrue(buf.is_replay_buffer_active())
            time.sleep(3.2)
            res = buf.save_replay()
            self.assertTrue(res.path.exists())
            self.assertGreater(probe_duration(res.path), 1.0)

            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                mic_wav = tmp / "mic.wav"
                t = np.linspace(0, 1.2, int(16000 * 1.2), dtype=np.float32)
                write_wav(mic_wav, 0.2 * np.sin(2 * np.pi * 440 * t), sample_rate=16000)

                cfg = load_config(ROOT / "config.example.toml")
                cfg.general.pre_roll_sec = 3.0
                proj = RoutedProject("testproj", tmp, tmp / "inbox", "", "window:test", WindowInfo(1, "test", 1, "x.exe"))
                filed = file_feedback_item(
                    cfg=cfg,
                    project=proj,
                    raw_replay_path=res.path,
                    replay_saved_at=res.saved_at,
                    speech_started_at=res.saved_at - 1.5,
                    transcript=TranscriptResult("look at this", [WordTimestamp("this", 0.6, 0.9)], "en", 0.05, 1.2, True),
                    state={},
                    mic_wav=mic_wav,
                    cleanup_raw_replay=True,
                )
                self.assertTrue(filed.clip_path is not None and filed.clip_path.exists())
                self.assertTrue(_has_audio_stream(filed.clip_path))
                self.assertFalse(res.path.exists())  # cleaned up temp ring replay
        finally:
            buf.shutdown()
            self.assertFalse(buf.is_replay_buffer_active())

    def test_session_record_pyav_fast_seek_and_parallel_export(self):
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

    def test_end_to_end_item_filing_clip_frames_and_digest(self):
        cfg = load_config(ROOT / "config.toml")
        cfg.general.pre_roll_sec = 4.0
        cfg.general.post_roll_sec = 1.0
        ffmpeg, _ = find_ffmpeg()

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            raw_replay = tmp / "fake_obs_replay.mp4"
            # Generate a 10-second synthetic test video with FFmpeg (fast)
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=duration=10:size=640x360:rate=30",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=10",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(raw_replay),
                ],
                check=True,
            )

            inbox_dir = tmp / "wanderjahre" / "feedback" / "inbox"
            project = RoutedProject(
                name="wanderjahre",
                root_path=tmp / "wanderjahre",
                inbox_dir=inbox_dir,
                state_script="",
                matched_by="window:12042026_1",
                window=WindowInfo(1, "12042026_1 - Roblox Studio", 1, "RobloxStudioBeta.exe"),
            )

            t_save = time.time()
            t_speech_start = t_save - 3.5  # spoke for ~2.5s + 1s tail
            transcript = TranscriptResult(
                text="the raft is stuck on this house right here",
                words=[
                    WordTimestamp("the", 0.0, 0.2),
                    WordTimestamp("raft", 0.2, 0.5),
                    WordTimestamp("is", 0.5, 0.7),
                    WordTimestamp("stuck", 0.7, 1.0),
                    WordTimestamp("on", 1.0, 1.1),
                    WordTimestamp("this", 1.1, 1.4),
                    WordTimestamp("house", 1.4, 1.8),
                    WordTimestamp("right", 1.8, 2.0),
                    WordTimestamp("here", 2.0, 2.3),
                ],
                language="en",
                avg_no_speech_prob=0.05,
                duration_sec=2.5,
                is_valid=True,
            )
            state = {
                "roblox": {
                    "JourneyStop": "Riverford",
                    "JourneyYears": 4,
                    "Area": "FerryDock",
                    "Health": "100/100",
                    "Position": "(12.3, 4.0, -58.2)",
                    "Goal": "Guide the raft across",
                }
            }

            filed = file_feedback_item(
                cfg=cfg,
                project=project,
                raw_replay_path=raw_replay,
                replay_saved_at=t_save,
                speech_started_at=t_speech_start,
                transcript=transcript,
                state=state,
                is_silent=False,
            )

            self.assertTrue((filed.item_dir / "clip.mp4").exists())
            self.assertTrue((filed.item_dir / "transcript.json").exists())
            self.assertTrue((filed.item_dir / "state.json").exists())
            self.assertTrue((filed.item_dir / "note.md").exists())
            self.assertEqual(filed.tone, "problem")
            self.assertGreater(probe_duration(filed.item_dir / "clip.mp4"), 5.0)
            # Expect speech_start frame + at least "this" and "here" deictic frames
            frame_names = [f.filename for f in filed.frames]
            self.assertIn("00_speech_start.jpg", frame_names)
            self.assertTrue(any("this" in n for n in frame_names), f"Missing 'this' frame in {frame_names}")

            # Simulate annotation append (with real file present)
            (filed.item_dir / "frames" / "annotated.png").write_bytes(b"PNG")
            append_annotation_to_note(filed.item_dir, "annotated.png")
            self.assertIn("annotated.png", (filed.item_dir / "note.md").read_text(encoding="utf-8"))

            # Generate digest
            digest_path = generate_digest(inbox_dir)
            self.assertIsNotNone(digest_path)
            digest_txt = digest_path.read_text(encoding="utf-8")
            self.assertIn("Riverford", digest_txt)
            self.assertIn("the raft is stuck on this house right here", digest_txt)


if __name__ == "__main__":
    unittest.main()
