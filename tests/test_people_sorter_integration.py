"""Интеграционные, security и регрессионные тесты модуля сортировки по людям (/api/people/*) в yadisk_backup."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

pytest.importorskip("sorter.webapp.manager")  # нужны библиотеки распознавания лиц (extra people)

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

import webapp.paths
import webapp.people as people_mod
import webui
from sorter.clustering import find_age_bridge_candidates, rebuild_person_prototypes
from sorter.state import SorterState
from sorter.utils import validate_dir_safe
from sorter.vision import FakeFaceDetector, FakeFaceEmbedder, VisionEngine


def _client() -> TestClient:
    return TestClient(webui.app, headers={"Host": "localhost:8000"})


def _make_portrait(path: Path, color: tuple[int, int, int], dt: str) -> None:
    img = Image.new("RGB", (240, 240), (240, 240, 240))
    for x in range(60, 180):
        for y in range(60, 180):
            img.putpixel((x, y), color)
    exif = img.getexif()
    exif[0x9003] = dt
    img.save(path, format="JPEG", quality=92, exif=exif)


def test_people_security_extra_forbid_crop_ads_and_unc(tmp_path: Path) -> None:
    c = _client()
    # Чужие поля отклоняются (ConfigDict extra='forbid')
    assert c.post("/api/people/age-bridges/decision", json={
        "person_a_id": 1, "person_b_id": 2, "decision": "merge", "name": "Злата",
    }).status_code == 422
    assert c.post("/api/people/settings", json={"bogus": 1}).status_code == 422

    # UNC / Windows extended namespace bypasses отклоняются
    for bad in (
        r"\\?\unc\evil\share",
        r"\\?\GLOBALROOT\Device\Mup\evil\share",
        r"\\??\C:\Users",
        r"\\.\pipe\test",
    ):
        try:
            validate_dir_safe(bad)
            raise AssertionError(f"Expected ValueError for {bad}")
        except ValueError:
            pass
        assert c.post("/api/people/settings", json={"source_dir": bad}).status_code == 400

    # Проверка блокировки path traversal и NTFS ADS ':' в /api/people/faces/{id}/crop
    with SorterState(webapp.paths.PEOPLE_DB_FILE) as st:
        mid, _ = st.upsert_media_file(
            local_path=str(tmp_path / "p.jpg"),
            rel_path="p.jpg",
            source_root=str(tmp_path),
            media_kind="photo",
            size=100,
            mtime_ns=1_700_000_000_000_000_000,
            shot_ts=1_700_000_000.0,
            date_source="exif",
            thumb_rel_path="../people_sorter.db",
        )
        v = np.zeros(512, dtype=np.float32)
        v[0] = 1.0
        fids = st.replace_faces_for_media(
            mid,
            [
                {
                    "frame_ms": 0,
                    "bbox": [10, 10, 100, 100],
                    "kps": [[30, 40]] * 5,
                    "det_score": 0.99,
                    "quality_score": 0.9,
                    "embedding": v,
                    "crop_rel_path": "sub/evil.jpg:ads",
                }
            ],
        )
    assert c.get(f"/api/people/faces/{fids[0]}/crop").status_code == 404
    assert c.get(f"/api/people/media/{mid}/thumb").status_code == 404


def test_people_full_4_step_workflow_inside_yadisk_backup(
    tmp_path: Path, monkeypatch
) -> None:
    src = tmp_path / "archive"
    dst = tmp_path / "sorted"
    src.mkdir()
    _make_portrait(src / "z1.jpg", (210, 80, 80), "2020:07:10 12:00:00")
    _make_portrait(src / "z2.jpg", (212, 82, 80), "2020:08:11 12:00:00")
    _make_portrait(src / "m1.jpg", (60, 140, 210), "2023:05:15 10:00:00")

    monkeypatch.setattr(
        people_mod.manager,
        "_engine_factory",
        lambda _pack, _gpu: VisionEngine(
            FakeFaceDetector(),
            FakeFaceEmbedder(),
            crops_dir=webapp.paths.PEOPLE_CROPS_DIR,
            thumbs_dir=webapp.paths.PEOPLE_THUMBS_DIR,
        ),
    )

    c = _client()
    # Шаг 1: Сканирование + поиск лиц + кластеризация
    r_scan = c.post(
        "/api/people/scan/start",
        json={"source_dir": str(src), "recluster": True, "model_pack": "buffalo_l", "prefer_gpu": False},
    )
    assert r_scan.status_code == 200
    for _ in range(100):
        st_data = c.get("/api/people/status").json()
        if not st_data["running"]:
            break
        time.sleep(0.05)
    assert st_data["phase"] == "done"
    assert st_data["config"]["model_pack"] == "buffalo_l"
    assert st_data["config"]["prefer_gpu"] is False
    assert st_data["stats"]["media_total"] == 3
    assert st_data["stats"]["faces_active"] >= 3

    # Шаг 2: Именование, прототипы в /faces, кроп, Undo
    persons = c.get("/api/people/persons").json()["items"]
    assert len(persons) >= 1
    pid = persons[0]["id"]
    cover_fid = persons[0]["cover_face_id"]
    assert c.get(f"/api/people/faces/{cover_fid}/crop").status_code == 200

    r_ren = c.patch(f"/api/people/persons/{pid}", json={"name": "Злата", "birth_year": 2019})
    assert r_ren.status_code == 200
    r_faces = c.get(f"/api/people/persons/{pid}/faces")
    assert r_faces.status_code == 200
    assert "prototypes" in r_faces.json()["person"]
    assert "local_path" not in r_faces.json()["items"][0]

    # Шаг 3: Dry-Run предпросмотр с возрастом ребёнка
    r_plan = c.post(
        "/api/people/plan/preview",
        json={
            "source_dir": str(src),
            "target_dir": str(dst),
            "mode": "hardlink",
            "include_child_age": True,
        },
    )
    assert r_plan.status_code == 200
    plan = r_plan.json()
    assert plan["total_ops"] >= 3
    assert plan["enough_space"] is True

    # Шаг 4: Сортировка Hardlink + история запусков + полный Откат
    r_sort = c.post(
        "/api/people/sort/start",
        json={"source_dir": str(src), "target_dir": str(dst), "mode": "hardlink"},
    )
    assert r_sort.status_code == 200
    for _ in range(100):
        st_data = c.get("/api/people/status").json()
        if not st_data["running"]:
            break
        time.sleep(0.05)
    assert st_data["phase"] == "done"

    runs = c.get("/api/people/runs").json()["items"]
    assert len(runs) == 1
    assert runs[0]["status"] == "completed"
    assert runs[0]["pending_ops"] == 0
    assert runs[0]["rolled_back_ops"] == 0
    run_id = runs[0]["id"]

    # Откат
    r_rb = c.post(f"/api/people/runs/{run_id}/rollback", json={})
    assert r_rb.status_code == 200
    for _ in range(100):
        st_data = c.get("/api/people/status").json()
        if not st_data["running"]:
            break
        time.sleep(0.05)
    assert st_data["phase"] == "done"

    runs_after = c.get("/api/people/runs").json()["items"]
    assert runs_after[0]["status"] == "rolled_back"
    # Повторный resume откатанного запуска должен быть отклонён (HIGH-8)
    assert c.post(f"/api/people/runs/{run_id}/resume", json={}).status_code == 400
    # Оригиналы не тронуты
    assert (src / "z1.jpg").exists() and (src / "z2.jpg").exists()


def test_age_bridge_premerge_birth_year_validation_and_undo_after_recluster(tmp_path: Path) -> None:
    rng = np.random.default_rng(11)

    def unit(v: np.ndarray) -> np.ndarray:
        return (v / np.linalg.norm(v)).astype(np.float32)

    base = unit(rng.standard_normal(512))
    ortho = rng.standard_normal(512)
    ortho -= np.dot(ortho, base) * base
    later = unit(0.55 * base + np.sqrt(1.0 - 0.55**2) * unit(ortho))

    with SorterState(webapp.paths.PEOPLE_DB_FILE) as st:
        m1, _ = st.upsert_media_file(
            local_path=str(tmp_path / "a.jpg"), rel_path="a.jpg", source_root=str(tmp_path),
            media_kind="photo", size=100, mtime_ns=1, shot_ts=1_590_000_000.0, date_source="exif",
        )
        m2, _ = st.upsert_media_file(
            local_path=str(tmp_path / "b.jpg"), rel_path="b.jpg", source_root=str(tmp_path),
            media_kind="photo", size=100, mtime_ns=2, shot_ts=1_685_000_000.0, date_source="exif",
        )
        f1 = st.replace_faces_for_media(m1, [{
            "frame_ms": 0, "bbox": [0, 0, 100, 100], "kps": [[10, 10]] * 5,
            "det_score": 0.99, "quality_score": 0.9, "est_age": 2.0, "est_gender": 0, "embedding": base,
        }])[0]
        f2 = st.replace_faces_for_media(m2, [{
            "frame_ms": 0, "bbox": [0, 0, 100, 100], "kps": [[10, 10]] * 5,
            "det_score": 0.99, "quality_score": 0.9, "est_age": 5.0, "est_gender": 0, "embedding": later,
        }])[0]
        p1 = st.create_person(name="Злата", birth_year=2018, is_named=True)
        p2 = st.create_person(name="", is_named=False)
        st.set_face_assignments([(f1, 1, p1, 0.99, "cluster"), (f2, 2, p2, 0.99, "cluster")])
        rebuild_person_prototypes(st)
        assert len(find_age_bridge_candidates(st)) >= 1

    c = _client()
    # Неверный birth_year отклоняется ДО слияния (p2 остаётся цел!)
    bad = c.post(
        "/api/people/age-bridges/decision",
        json={
            "person_a_id": p1,
            "person_b_id": p2,
            "decision": "merge",
            "merged_name": "Злата",
            "birth_year": 1800,
        },
    )
    assert bad.status_code == 400
    assert len(c.get("/api/people/persons").json()["items"]) == 2

    # Валидное слияние с merged_name проходит и не создаёт дубль-запись «Переименование» в Undo
    ok = c.post(
        "/api/people/age-bridges/decision",
        json={
            "person_a_id": p1,
            "person_b_id": p2,
            "decision": "merge",
            "merged_name": "Злата",
            "birth_year": 2018,
        },
    )
    assert ok.status_code == 200
    items = c.get("/api/people/persons").json()["items"]
    assert len(items) == 1
    assert items[0]["name"] == "Злата"
    assert items[0]["face_count"] == 2
    last_undo = c.get("/api/people/status").json()["last_undo"]
    assert last_undo is not None
    assert last_undo["action_type"] == "merge"


def test_people_degraded_mode_when_optional_deps_missing(monkeypatch) -> None:
    """Если extra people не установился (старая macOS / 32-bit Windows), webui продолжает работать,
    /api/people/status спокойно сообщает available=False, а запускающие ручки возвращают 503."""
    monkeypatch.setattr(people_mod, "PEOPLE_AVAILABLE", False)
    monkeypatch.setattr(
        people_mod,
        "PEOPLE_UNAVAILABLE_REASON",
        "Сортировка по людям недоступна: нет onnxruntime",
    )
    c = _client()

    st = c.get("/api/people/status")
    assert st.status_code == 200
    body = st.json()
    assert body["available"] is False
    assert "onnxruntime" in body["unavailable_reason"]
    assert body["running"] is False

    assert c.get("/api/people/persons").json() == {"items": []}
    assert c.get("/api/people/age-bridges").json() == {"items": []}
    assert c.get("/api/people/runs").json() == {"items": []}

    for method, url, payload in (
        ("post", "/api/people/scan/start", {}),
        ("post", "/api/people/cluster/run", {}),
        ("post", "/api/people/settings", {"source_dir": ""}),
        ("post", "/api/people/sort/start", {}),
        ("post", "/api/people/plan/preview", {}),
    ):
        resp = getattr(c, method)(url, json=payload)
        assert resp.status_code == 503, (url, resp.status_code, resp.text)
        assert "onnxruntime" in resp.json()["detail"]


def test_sorter_manager_frozen_config_order_cancelled_rollback_and_single_model_verify(
    tmp_path: Path, monkeypatch
) -> None:
    """M12 & координация: frozen_check под _lock, порядок save_config, частичный % отката, без двойной SHA-256."""
    import threading

    from sorter.organizer import SortOptions, build_sort_plan, execute_sort_plan
    from sorter.vision.models import ModelPackPaths
    from sorter.webapp import config as sorter_cfg, manager as sorter_mgr
    from webapp.tasks import tm

    src1 = tmp_path / "src1"
    src2 = tmp_path / "src2"
    dst = tmp_path / "dst"
    src1.mkdir()
    src2.mkdir()
    _make_portrait(src1 / "a.jpg", (200, 60, 60), "2023:05:01 12:00:00")

    # 1. frozen_check блокирует запуск под _lock
    tm.freeze("Идёт обновление программы")
    try:
        with pytest.raises(sorter_mgr.TaskBusyError, match="обновление"):
            sorter_mgr.manager.start_scan(str(src1))
        with pytest.raises(sorter_mgr.TaskBusyError, match="обновление"):
            sorter_mgr.manager.start_cluster()
    finally:
        tm.unfreeze()

    # 2. Конкурентный start_scan при занятом менеджере НЕ перезаписывает конфиг
    sorter_cfg.save_config({"source_dir": str(src1), "model_pack": "antelopev2"})
    gate = threading.Event()
    started = threading.Event()

    def _blocking_factory(_pack: str, _gpu: bool) -> VisionEngine:
        started.set()
        gate.wait(timeout=5.0)
        return VisionEngine(
            FakeFaceDetector(),
            FakeFaceEmbedder(),
            crops_dir=webapp.paths.PEOPLE_CROPS_DIR,
            thumbs_dir=webapp.paths.PEOPLE_THUMBS_DIR,
        )

    mgr = sorter_mgr.TaskManager(engine_factory=_blocking_factory)
    try:
        mgr.start_scan(str(src1), recluster=False)
        assert started.wait(timeout=5.0)
        with pytest.raises(sorter_mgr.TaskBusyError):
            mgr.start_scan(str(src2), model_pack="buffalo_l")
        # Конфиг остался от первого скана, второй не успел его переписать
        cfg_now = sorter_cfg.get_config()
        assert cfg_now["source_dir"] == str(src1)
        assert cfg_now["model_pack"] == "antelopev2"
    finally:
        gate.set()
        mgr.wait(timeout=5.0)

    # 3. Прерванный откат сохраняет реальный частичный процент (не 100%)
    for i in range(3):
        _make_portrait(src2 / f"p{i}.jpg", (100 + i * 20, 80, 180), f"2023:06:0{i + 1} 12:00:00")
    with SorterState(webapp.paths.PEOPLE_DB_FILE) as st:
        st.clear_all()
        for i in range(3):
            p = src2 / f"p{i}.jpg"
            stat_res = p.stat()
            st.upsert_media_file(
                local_path=str(p),
                rel_path=p.name,
                source_root=str(src2),
                media_kind="photo",
                size=stat_res.st_size,
                mtime_ns=stat_res.st_mtime_ns,
                shot_ts=1_685_600_000.0 + i * 86400,
                date_source="exif",
                scan_status="scanned",
            )
        plan = build_sort_plan(st, SortOptions(source_dir=str(src2), target_dir=str(dst), mode="copy"))
        exec_res = execute_sort_plan(st, plan)
        assert exec_res.done_ops == 3

    rb_mgr = sorter_mgr.TaskManager()
    real_rb = sorter_mgr.rollback_sort_run

    def _cancel_after_first(state, run_id, *, stop_event=None, progress_cb=None, **kwargs):
        def _wrapped_cb(ev):
            if progress_cb is not None:
                progress_cb(ev)
            if int(ev.get("processed", 0)) >= 1 and stop_event is not None:
                stop_event.set()

        return real_rb(state, run_id, stop_event=stop_event, progress_cb=_wrapped_cb, **kwargs)

    monkeypatch.setattr(sorter_mgr, "rollback_sort_run", _cancel_after_first)
    rb_mgr.start_rollback(exec_res.run_id)
    assert rb_mgr.wait(timeout=5.0)
    st_after = rb_mgr.status_dict()
    assert st_after["phase"] == "cancelled"
    assert st_after["progress"]["done"] == 1
    assert st_after["progress"]["total"] == 3
    assert st_after["progress"]["percent"] < 100.0

    # 4. ensure_model_pack не вызывается повторно внутри VisionEngine.from_model_pack
    ensure_calls: list[str] = []
    passed_pack_paths: list[object] = []
    fake_pack = ModelPackPaths(
        pack_name="antelopev2",
        pack_dir=tmp_path / ".models" / "antelopev2",
        detector_path=tmp_path / "det.onnx",
        embedder_path=tmp_path / "emb.onnx",
        genderage_path=tmp_path / "ga.onnx",
    )

    def _fake_ensure(pack_name: str, **_kw: object) -> ModelPackPaths:
        ensure_calls.append(pack_name)
        return fake_pack

    def _fake_from_model_pack(cls, pack_name: str = "antelopev2", **kw: object) -> VisionEngine:
        passed_pack_paths.append(kw.get("pack_paths"))
        return VisionEngine(
            FakeFaceDetector(),
            FakeFaceEmbedder(),
            crops_dir=webapp.paths.PEOPLE_CROPS_DIR,
            thumbs_dir=webapp.paths.PEOPLE_THUMBS_DIR,
        )

    monkeypatch.setattr(sorter_mgr, "is_model_pack_ready", lambda _p: False)
    monkeypatch.setattr(sorter_mgr, "ensure_model_pack", _fake_ensure)
    monkeypatch.setattr(VisionEngine, "from_model_pack", classmethod(_fake_from_model_pack))

    with SorterState(webapp.paths.PEOPLE_DB_FILE) as st:
        st.clear_all()
    dl_mgr = sorter_mgr.TaskManager()
    dl_mgr.start_scan(str(src1), recluster=False, model_pack="antelopev2")
    assert dl_mgr.wait(timeout=5.0)
    assert ensure_calls == ["antelopev2"]
    assert passed_pack_paths == [fake_pack]
