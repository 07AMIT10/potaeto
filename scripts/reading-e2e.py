#!/usr/bin/env python3
"""Real-file API E2E for Kindle <-> audiobook sync.

Run against the real Sapiens AZW3/m4b and the synthetic Kindle sidecar. It
exercises the HTTP API, the player command queue, the multipart PoSync contract,
and the audio->Kindle sidecar patch. It never touches a mounted Kindle.

Example:
  PYTHONPATH=apps/orchestrator apps/orchestrator/.venv/bin/python \
    scripts/reading-e2e.py \
      --azw3 "/path/to/Sapiens.azw3" \
      --audio "/path/to/Sapiens.m4b" \
      --be-azw3 "/path/to/Be Obsessed.azw3" \
      --annotation /tmp/kindle/annotation_... \
      --sidecar /tmp/kindle/Sapiens.azw3f \
      --anchors /tmp/opencode/sapiens-anchors.json \
      --kindleunpack /path/to/kindleunpack.py
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_DB = "/tmp/opencode/reading-e2e/e2e.db"
DEFAULT_OUT = "/tmp/opencode/reading-e2e"
SAPIENS_DURATION = 55122.92


def check(results: list[tuple[str, bool, str]], name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(("PASS" if ok else "FAIL") + f"  {name}" + (f"  [{detail}]" if detail else ""))


def approx(value, expected, tol=1.5) -> bool:
    try:
        return abs(float(value) - float(expected)) <= tol
    except (TypeError, ValueError):
        return False


def seed_work(db, user_id: str, title: str, author: str, audio: str | None, duration: float):
    from app.modules.library.repo import AssetRepo, RecordingRepo, WorkRepo

    work_id = WorkRepo(db).create(title=title, author=author, user_id=user_id)
    if audio is None:
        return work_id, None, None
    recording_id = RecordingRepo(db).create(work_id, source="personal", title=title)
    asset_id = AssetRepo(db).upsert(
        recording_id,
        source_kind="local",
        source_ref=str(Path(audio).resolve()),
        mime_type="audio/mp4",
        bytes=Path(audio).stat().st_size,
        duration_seconds=duration,
        status="ready",
    )
    WorkRepo(db).update(work_id, {"total_seconds": duration, "chapter_count": 1})
    return work_id, recording_id, asset_id


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--azw3", required=True)
    parser.add_argument("--audio", required=True)
    parser.add_argument("--be-azw3", required=True)
    parser.add_argument("--annotation", required=True)
    parser.add_argument("--sidecar", required=True)
    parser.add_argument("--anchors")
    parser.add_argument("--kindleunpack", default=os.environ.get("POTAETO_KINDLEUNPACK", ""))
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--out", default=DEFAULT_OUT)
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    db_path = Path(args.db)
    if db_path.exists():
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    reading_root = out / "reading-root"
    library_root = out / "library-root"
    for path in (reading_root, library_root):
        shutil.rmtree(path, ignore_errors=True)
        path.mkdir(parents=True, exist_ok=True)

    scan_roots = {str(Path(args.azw3).resolve().parent), str(Path(args.be_azw3).resolve().parent)}
    os.environ.update(
        {
            "POTAETO_DB_PATH": str(db_path),
            "POTAETO_COOKIE_SECURE": "0",
            "POTAETO_ARDUINO_PORT": "/nonexistent/arduino",
            "POTAETO_SCHEDULER_ENABLED": "0",
            "POTAETO_LIBRARY_ENABLED": "1",
            "POTAETO_LIBRARY_WORKER": "0",
            "POTAETO_LIBRARY_DIR": str(library_root),
            "POTAETO_LIBRARY_SCAN_ROOTS": os.pathsep.join(sorted(scan_roots)),
            "POTAETO_MEDIA_TICKET_SECRET": "reading-e2e-secret",
            "POTAETO_READING_ENABLED": "1",
            "POTAETO_READING_ROOT": str(reading_root),
            "POTAETO_READING_SCAN_ROOTS": os.pathsep.join(sorted(scan_roots)),
            "POTAETO_READING_SYNC_SECRET": "reading-e2e-sync-secret",
        }
    )
    if args.kindleunpack:
        os.environ["POTAETO_KINDLEUNPACK"] = args.kindleunpack

    from fastapi.testclient import TestClient

    from app.auth.pairing import PairingService
    from app.config import Settings
    from app.main import create_app
    from app.modules.library.reading.kindle import read_azw3f_bytes

    app = create_app(Settings(db_path=str(db_path), cookie_secure=False))
    results: list[tuple[str, bool, str]] = []

    def pair(user_id: str, name: str):
        db = app.state.db
        code = PairingService(db).create_code(user_id)
        response = client.post("/v1/auth/pair", json={"code": code, "device_name": name})
        return response, response.json().get("token"), response.json().get("device_id")

    with TestClient(app) as client:
        db = app.state.db
        pair_resp, token, device_id = pair("u_e2e", "e2e-device")
        check(results, "pair user A", pair_resp.status_code == 200, str(pair_resp.status_code))
        headers = {"Authorization": f"Bearer {token}"}
        pair2_resp, token2, device_id2 = pair("u_e2e_2", "e2e-device-2")
        headers2 = {"Authorization": f"Bearer {token2}"}
        check(results, "pair user B", pair2_resp.status_code == 200, str(pair2_resp.status_code))

        sapiens_work, sapiens_rec, sapiens_asset = seed_work(
            db, "u_e2e", "Sapiens", "Yuval Noah Harari", args.audio, SAPIENS_DURATION
        )
        be_work, _, _ = seed_work(
            db, "u_e2e", "Be Obsessed or Be Average", "Grant Cardone", None, 0
        )

        resp = client.post(
            f"/v1/reading/works/{sapiens_work}/text",
            json={"path": str(Path(args.azw3).resolve())},
            headers=headers,
        )
        check(results, "import Sapiens AZW3", resp.status_code == 201, resp.text[:180])
        resp = client.post(
            f"/v1/reading/works/{be_work}/text",
            json={"path": str(Path(args.be_azw3).resolve())},
            headers=headers,
        )
        check(results, "import Be Obsessed AZW3", resp.status_code == 201, resp.text[:180])

        anchors = []
        audio_end = SAPIENS_DURATION
        if args.anchors:
            raw_anchors = json.loads(Path(args.anchors).read_text("utf-8"))
            if isinstance(raw_anchors, list):
                anchors = raw_anchors
            elif isinstance(raw_anchors, dict):
                anchors = list(raw_anchors.get("anchors") or [])
                if raw_anchors.get("audio_end_seconds") is not None:
                    audio_end = float(raw_anchors["audio_end_seconds"])
            resp = client.put(
                f"/v1/reading/works/{sapiens_work}/anchors",
                json={"anchors": anchors, "audio_end_seconds": audio_end},
                headers=headers,
            )
            check(results, "set Sapiens anchors", resp.status_code == 200, resp.text[:180])

        # Synthetic Kindle position: lpr 15556, Chapter 1, page 4.
        resp = client.post(
            f"/v1/reading/works/{sapiens_work}/kindle",
            json={"lpr": 15556, "captured_at": "2026-11-22T21:21:21Z"},
            headers=headers,
        )
        check(results, "ingest Kindle lpr 15556", resp.status_code == 200, resp.text[:180])
        status = client.get(f"/v1/reading/works/{sapiens_work}/status", headers=headers).json()
        (out / "status.json").write_text(json.dumps(status, indent=2), "utf-8")
        mapped = status.get("mapped") or {}
        check(
            results,
            "status maps lpr to Chapter 1 audio 210.22s",
            approx(mapped.get("mapped_audio_seconds"), 210.22, 2.0)
            and "Biologists classify" in (mapped.get("paragraph_text") or ""),
            json.dumps({k: mapped.get(k) for k in ("chapter_title", "mapped_audio_seconds", "recall_seconds", "audio_seconds")}),
        )
        check(
            results,
            "status recall ~62.5s and play-from ~147.7s",
            approx(mapped.get("recall_seconds"), 62.511, 2.0)
            and approx(mapped.get("audio_seconds"), 147.709, 2.0),
            json.dumps({k: mapped.get(k) for k in ("recall_seconds", "audio_seconds")}),
        )

        # Heartbeat, then play from the Kindle position.
        hb = client.put("/v1/library/player", json={"device_id": device_id}, headers=headers)
        check(results, "player heartbeat", hb.status_code == 200, hb.text[:180])
        play = client.post(
            f"/v1/reading/works/{sapiens_work}/play", json={"recall": True}, headers=headers
        )
        body = play.json() if play.headers.get("content-type", "").startswith("application/json") else {}
        check(
            results,
            "reading_play enqueues a play at ~147.7s",
            play.status_code == 200
            and body.get("status") == "queued"
            and approx(body.get("audio_seconds"), 147.709, 2.0),
            play.text[:240],
        )
        row = db.execute(
            "SELECT action, position_seconds, status, work_id FROM playback_commands "
            "WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
            ("u_e2e",),
        ).fetchone()
        check(
            results,
            "command queue row is a pending play at the expected position",
            row is not None
            and row["action"] == "play"
            and row["status"] == "pending"
            and row["work_id"] == sapiens_work
            and approx(row["position_seconds"], 147.709, 2.0),
            dict(row) if row is not None else "no row",
        )

        # Audio advanced to 400s; the return trip must patch the sidecar.
        audio = client.post(
            f"/v1/reading/works/{sapiens_work}/audio",
            json={"audio_seconds": 400},
            headers=headers,
        )
        check(results, "ingest audio 400s", audio.status_code == 200, audio.text[:180])
        to_kindle = client.post(
            f"/v1/reading/works/{sapiens_work}/to-kindle",
            json={"audio_seconds": 400},
            headers=headers,
        ).json()
        expected_lpr = to_kindle.get("lpr")
        check(
            results,
            "to-kindle returns a paragraph-snapped lpr",
            to_kindle.get("ok") is True and isinstance(expected_lpr, int) and expected_lpr > 15556,
            json.dumps({k: to_kindle.get(k) for k in ("lpr", "percent", "chapter_title", "audio_seconds")}),
        )
        if to_kindle.get("sidecar_b64"):
            patched = base64.b64decode(to_kindle["sidecar_b64"])
            (out / "to-kindle.azw3f").write_bytes(patched)
            parsed = read_azw3f_bytes(patched)
            check(
                results,
                "to-kindle sidecar re-parses at the expected lpr",
                int(parsed["lpr"]) == expected_lpr,
                f"{parsed['lpr']} vs {expected_lpr}",
            )

        annotation_bytes = Path(args.annotation).read_bytes()
        sidecar_bytes = Path(args.sidecar).read_bytes()
        sync = client.post(
            "/v1/reading/kindle/sync",
            headers=headers,
            data={"work_id": sapiens_work},
            files={
                "annotation": ("annotation.txt", annotation_bytes, "text/plain"),
                "sidecar": ("sidecar.azw3f", sidecar_bytes, "application/octet-stream"),
            },
        )
        sync_body = sync.json() if sync.headers.get("content-type", "").startswith("application/json") else {}
        check(
            results,
            "multipart PoSync returns action=write",
            sync.status_code == 200
            and sync_body.get("action") == "write"
            and isinstance(sync_body.get("sidecar_url"), str)
            and isinstance(sync_body.get("annotation_url"), str),
            sync.text[:240],
        )
        (out / "posync.json").write_text(json.dumps(sync_body, indent=2), "utf-8")
        if sync_body.get("sidecar_url"):
            path = urlsplit(sync_body["sidecar_url"]).path
            downloaded = client.get(path, headers=headers)
            check(results, "download patched sidecar URL", downloaded.status_code == 200, str(downloaded.status_code))
            if downloaded.status_code == 200:
                parsed = read_azw3f_bytes(downloaded.content)
                (out / "posync.azw3f").write_bytes(downloaded.content)
                check(
                    results,
                    "downloaded sidecar lpr matches the response",
                    int(parsed["lpr"]) == int(sync_body.get("lpr")),
                    f"{parsed['lpr']} vs {sync_body.get('lpr')}",
                )

        # Library progress fallback: no reading audio row, only listening_progress.
        db.execute(
            "DELETE FROM reading_progress WHERE user_id=? AND work_id=? AND source='audio'",
            ("u_e2e", sapiens_work),
        )
        now = "2026-11-23T04:00:00Z"
        db.execute(
            "INSERT INTO listening_progress (id,user_id,work_id,asset_id,position_seconds,"
            "duration_seconds,finished,device_id,client_updated_at,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,0,?,?,?,?)",
            ("lp_e2e", "u_e2e", sapiens_work, sapiens_asset, 500.0, SAPIENS_DURATION, device_id, now, now, now),
        )
        db.commit()
        status2 = client.get(f"/v1/reading/works/{sapiens_work}/status", headers=headers).json()
        audio2 = status2.get("audio") or {}
        check(
            results,
            "library listening_progress drives effective audio 500s",
            approx(audio2.get("position_seconds"), 500.0, 0.5),
            json.dumps({k: audio2.get(k) for k in ("position_seconds", "source", "device_id")}),
        )
        sync2 = client.post(
            "/v1/reading/kindle/sync",
            headers=headers,
            data={"work_id": sapiens_work},
            files={
                "annotation": ("annotation.txt", annotation_bytes, "text/plain"),
                "sidecar": ("sidecar.azw3f", sidecar_bytes, "application/octet-stream"),
            },
        )
        body2 = sync2.json() if sync2.headers.get("content-type", "").startswith("application/json") else {}
        check(
            results,
            "PoSync sees the phone library position and writes",
            sync2.status_code == 200 and body2.get("action") == "write",
            sync2.text[:240],
        )

        # Be Obsessed: Kindle text but no audio.
        be_kindle = client.post(
            f"/v1/reading/works/{be_work}/kindle",
            json={"lpr": 10000, "captured_at": "2026-11-23T03:00:00Z"},
            headers=headers,
        )
        check(results, "Be Obsessed stores Kindle progress", be_kindle.status_code == 200, be_kindle.text[:180])
        be_status = client.get(f"/v1/reading/works/{be_work}/status", headers=headers).json()
        be_mapped = be_status.get("mapped") or {}
        check(
            results,
            "Be Obsessed status has text but no audio",
            bool(be_mapped.get("chapter_title") or be_status.get("kindle")),
            json.dumps({k: be_status.get(k) for k in ("message",)}),
        )
        be_play = client.post(
            f"/v1/reading/works/{be_work}/play", json={"recall": True}, headers=headers
        )
        check(
            results,
            "Be Obsessed play returns no_audio (409)",
            be_play.status_code == 409,
            be_play.text[:180],
        )

        # Isolation.
        foreign = client.get(f"/v1/reading/works/{sapiens_work}/status", headers=headers2)
        check(results, "user B cannot read user A's reading status", foreign.status_code == 404, str(foreign.status_code))
        foreign_play = client.post(
            f"/v1/reading/works/{sapiens_work}/play", json={"recall": True}, headers=headers2
        )
        check(results, "user B cannot play user A's work", foreign_play.status_code == 404, str(foreign_play.status_code))

    failed = [row for row in results if not row[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED:")
        for name, _, detail in failed:
            print(f"  - {name}: {detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
