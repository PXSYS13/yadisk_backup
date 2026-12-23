"""Юнит-тесты планировщика, исполнителя и безопасного отката сортировки."""

from __future__ import annotations

import calendar
import errno
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("sorter.webapp.manager")  # нужны библиотеки распознавания лиц (extra people)

import numpy as np

from sorter.organizer import (
    SortOptions,
    build_sort_plan,
    check_hardlink_support,
    execute_sort_plan,
    executor as executor_mod,
    planner as planner_mod,
    resume_sort_run,
    rollback_sort_run,
)
from sorter.state import SorterState
from sorter.utils import compute_partial_hash, compute_sha256, real_ts


def _ts(year: int, month: int, day: int = 15, hour: int = 12) -> float:
    return float(calendar.timegm((year, month, day, hour, 0, 0)))


def _unit_vec(index: int) -> np.ndarray:
    v = np.zeros(512, dtype=np.float32)
    v[index % 512] = 1.0
    return v


def _add_media(
    state: SorterState,
    source_dir: Path,
    rel_path: str,
    content: bytes,
    *,
    media_kind: str = "photo",
    shot_ts: float | None = None,
    duration_sec: float | None = None,
    scan_status: str = "scanned",
) -> tuple[int, Path]:
    full = source_dir / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_bytes(content)
    st = full.stat()
    mid, _ = state.upsert_media_file(
        local_path=str(full),
        rel_path=rel_path,
        source_root=str(source_dir),
        media_kind=media_kind,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        partial_hash=compute_partial_hash(str(full)),
        shot_ts=shot_ts,
        date_source="exif" if shot_ts is not None else "unknown",
        duration_sec=duration_sec,
        scan_status=scan_status,
    )
    return mid, full


def _add_faces(
    state: SorterState,
    media_id: int,
    specs: list[dict[str, Any]],
) -> list[int]:
    faces_payload: list[dict[str, Any]] = []
    for i, sp in enumerate(specs):
        faces_payload.append(
            {
                "frame_ms": int(sp.get("frame_ms", 0)),
                "bbox": sp.get("bbox", [10 + i * 50, 10, 60 + i * 50, 60]),
                "kps": [[20, 20]] * 5,
                "det_score": float(sp.get("det_score", 0.95)),
                "quality_score": float(sp.get("quality_score", 0.85)),
                "est_age": sp.get("est_age"),
                "est_gender": sp.get("est_gender"),
                "embedding": _unit_vec(i),
                "person_id": sp.get("person_id"),
                "assign_confidence": float(sp.get("assign_confidence", 0.95)),
                "assign_source": str(sp.get("assign_source", "cluster")),
                "is_rejected": bool(sp.get("is_rejected", False)),
            }
        )
    return state.replace_faces_for_media(media_id, faces_payload)


def test_sort_options_roundtrip_and_validation() -> None:
    opts = SortOptions(
        source_dir="C:/src",
        target_dir="C:/dst",
        mode="copy",
        tree_layout="dual",
        include_child_age=False,
        group_policy="shared_folder",
        no_faces_policy="skip",
        unnamed_policy="skip",
        skip_ignored=False,
        preserve_dates=False,
        video_min_frames=3,
        video_single_sharp_conf=0.7,
    )
    restored = SortOptions.from_dict(opts.to_dict())
    assert restored == opts

    with pytest.raises(ValueError):
        SortOptions(source_dir="C:/src", target_dir="C:/dst", mode="symlink")  # type: ignore[arg-type]


def test_plan_people_first_child_age_and_nodate(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True, priority=10)
        mama = st.create_person(name="Мама", birth_year=1990, is_named=True, priority=20)

        m_4y, _ = _add_media(st, src, "z_4y.jpg", b"z4", shot_ts=_ts(2023, 7, 15))
        m_0y, _ = _add_media(st, src, "z_0y.jpg", b"z0", shot_ts=_ts(2019, 3, 10))
        m_1y, _ = _add_media(st, src, "z_1y.jpg", b"z1", shot_ts=_ts(2020, 1, 5))
        m_nodate, _ = _add_media(st, src, "z_nodate.jpg", b"zn", shot_ts=None)
        m_adult, _ = _add_media(st, src, "mama.jpg", b"mm", shot_ts=_ts(2023, 7, 15))

        for mid in (m_4y, m_0y, m_1y, m_nodate):
            _add_faces(st, mid, [{"person_id": zlata}])
        _add_faces(st, m_adult, [{"person_id": mama}])

        plan = build_sort_plan(
            st,
            SortOptions(source_dir=str(src), target_dir=str(dst), include_child_age=True),
        )
        rel_by_media = {op.media_id: op.rel_dst for op in plan.ops}

        assert rel_by_media[m_4y] == "Люди/Злата/2023 (4 года)/07 Июль/z_4y.jpg"
        assert rel_by_media[m_0y] == "Люди/Злата/2019 (до 1 года)/03 Март/z_0y.jpg"
        assert rel_by_media[m_1y] == "Люди/Злата/2020 (1 год)/01 Январь/z_1y.jpg"
        assert rel_by_media[m_nodate] == "Люди/Злата/Без_даты/z_nodate.jpg"
        assert rel_by_media[m_adult] == "Люди/Мама/2023/07 Июль/mama.jpg"

        summary = plan.to_summary_dict()
        assert summary["total_ops"] == 5
        assert summary["unique_media"] == 5
        assert summary["summary_by_category"]["person"] == 5
        assert summary["tree_preview"]["count"] == 5
        assert summary["tree_preview"]["children"][0]["name"] == "Люди"

        # Без возраста ребёнка
        plan_no_age = build_sort_plan(
            st,
            SortOptions(source_dir=str(src), target_dir=str(dst), include_child_age=False),
        )
        rel_no_age = {op.media_id: op.rel_dst for op in plan_no_age.ops}
        assert rel_no_age[m_4y] == "Люди/Злата/2023/07 Июль/z_4y.jpg"


def test_plan_dual_and_group_policies(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True, priority=5)
        mama = st.create_person(name="Мама", birth_year=1990, is_named=True, priority=20)
        mid, _ = _add_media(st, src, "family.jpg", b"family", shot_ts=_ts(2023, 7, 15))
        _add_faces(st, mid, [{"person_id": mama}, {"person_id": zlata}])

        # each_person + dual
        plan_dual = build_sort_plan(
            st,
            SortOptions(
                source_dir=str(src),
                target_dir=str(dst),
                tree_layout="dual",
                group_policy="each_person",
            ),
        )
        rels = [op.rel_dst for op in plan_dual.ops]
        assert rels == [
            "Люди/Злата/2023 (4 года)/07 Июль/family.jpg",
            "Люди/Мама/2023/07 Июль/family.jpg",
            "По датам/2023/07 Июль/family.jpg",
        ]
        assert plan_dual.summary_by_category["person"] == 2
        assert plan_dual.summary_by_category["by_date"] == 1

        # shared_folder
        plan_shared = build_sort_plan(
            st,
            SortOptions(
                source_dir=str(src),
                target_dir=str(dst),
                tree_layout="people_first",
                group_policy="shared_folder",
            ),
        )
        assert len(plan_shared.ops) == 1
        assert plan_shared.ops[0].category == "shared"
        assert plan_shared.ops[0].rel_dst == "Совместные/2023/07 Июль/family.jpg"

        # priority (выигрывает меньший priority: Злата=5 < Мама=20)
        plan_prio = build_sort_plan(
            st,
            SortOptions(
                source_dir=str(src),
                target_dir=str(dst),
                tree_layout="people_first",
                group_policy="priority",
            ),
        )
        assert len(plan_prio.ops) == 1
        assert plan_prio.ops[0].person_id == zlata
        assert plan_prio.ops[0].rel_dst == "Люди/Злата/2023 (4 года)/07 Июль/family.jpg"


def test_plan_no_faces_unnamed_and_ignored(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)
        unnamed = st.create_person(name="", is_named=False)
        ignored = st.create_person(name="Прохожий", is_named=True, is_ignored=True)

        m_nofaces, _ = _add_media(st, src, "landscape.jpg", b"land", shot_ts=_ts(2023, 8, 1))
        m_rejected, _ = _add_media(st, src, "false_det.jpg", b"rej", shot_ts=_ts(2023, 8, 2))
        m_unnamed, _ = _add_media(st, src, "who.jpg", b"who", shot_ts=_ts(2023, 8, 3))
        m_ignored_only, _ = _add_media(st, src, "stranger.jpg", b"ign", shot_ts=_ts(2023, 8, 4))
        m_mixed, _ = _add_media(st, src, "with_stranger.jpg", b"mix", shot_ts=_ts(2023, 8, 5))

        _add_faces(st, m_rejected, [{"person_id": zlata, "is_rejected": True}])
        _add_faces(st, m_unnamed, [{"person_id": unnamed}])
        _add_faces(st, m_ignored_only, [{"person_id": ignored}])
        _add_faces(st, m_mixed, [{"person_id": zlata}, {"person_id": ignored}])

        plan = build_sort_plan(
            st,
            SortOptions(
                source_dir=str(src),
                target_dir=str(dst),
                no_faces_policy="folder",
                unnamed_policy="folder",
                skip_ignored=True,
            ),
        )
        by_mid = {op.media_id: op for op in plan.ops}
        assert by_mid[m_nofaces].rel_dst == "Без_лиц/2023/08 Август/landscape.jpg"
        assert by_mid[m_rejected].rel_dst == "Без_лиц/2023/08 Август/false_det.jpg"
        assert by_mid[m_unnamed].rel_dst == "Нераспознанные/2023/08 Август/who.jpg"
        assert m_ignored_only not in by_mid
        assert by_mid[m_mixed].rel_dst == "Люди/Злата/2023 (4 года)/08 Август/with_stranger.jpg"

        # skip policies
        plan_skip = build_sort_plan(
            st,
            SortOptions(
                source_dir=str(src),
                target_dir=str(dst),
                no_faces_policy="skip",
                unnamed_policy="skip",
                skip_ignored=True,
            ),
        )
        assert [op.media_id for op in plan_skip.ops] == [m_mixed]


def test_plan_video_attribution_guard(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)

        # 1) Длинное видео с 1 кадром (cluster) -> не атрибутируется Злате
        v_one_frame, _ = _add_media(
            st, src, "long_one.mp4", b"v1", media_kind="video", shot_ts=_ts(2023, 7, 1), duration_sec=12.0
        )
        _add_faces(
            st,
            v_one_frame,
            [{"frame_ms": 1000, "person_id": zlata, "quality_score": 0.9, "assign_confidence": 0.9}],
        )

        # 2) Длинное видео с 2 разными кадрами -> атрибутируется Злате
        v_two_frames, _ = _add_media(
            st, src, "long_two.mp4", b"v2", media_kind="video", shot_ts=_ts(2023, 7, 2), duration_sec=12.0
        )
        _add_faces(
            st,
            v_two_frames,
            [
                {"frame_ms": 1000, "person_id": zlata, "quality_score": 0.5, "assign_confidence": 0.5},
                {"frame_ms": 3000, "person_id": zlata, "quality_score": 0.5, "assign_confidence": 0.5},
            ],
        )

        # 3) Длинное видео с 1 кадром, но подтверждено пользователем (assign_source='user') -> проходит
        v_user, _ = _add_media(
            st, src, "long_user.mp4", b"v3", media_kind="video", shot_ts=_ts(2023, 7, 3), duration_sec=20.0
        )
        _add_faces(
            st,
            v_user,
            [{"frame_ms": 500, "person_id": zlata, "assign_source": "user", "quality_score": 0.3}],
        )

        # 4) Короткое видео (<= 3.5 сек) с 1 чётким и уверенным лицом -> проходит
        v_short_ok, _ = _add_media(
            st, src, "short_ok.mp4", b"v4", media_kind="video", shot_ts=_ts(2023, 7, 4), duration_sec=2.8
        )
        _add_faces(
            st,
            v_short_ok,
            [{"frame_ms": 0, "person_id": zlata, "quality_score": 0.72, "assign_confidence": 0.68}],
        )

        # 5) Короткое видео с мыльным лицом (quality < 0.60) -> не проходит
        v_short_blur, _ = _add_media(
            st, src, "short_blur.mp4", b"v5", media_kind="video", shot_ts=_ts(2023, 7, 5), duration_sec=2.0
        )
        _add_faces(
            st,
            v_short_blur,
            [{"frame_ms": 0, "person_id": zlata, "quality_score": 0.45, "assign_confidence": 0.85}],
        )

        plan = build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(dst)))
        by_mid = {op.media_id: op for op in plan.ops}

        assert by_mid[v_one_frame].category == "unnamed"
        assert by_mid[v_two_frames].category == "person"
        assert by_mid[v_two_frames].person_id == zlata
        assert by_mid[v_user].category == "person"
        assert by_mid[v_short_ok].category == "person"
        assert by_mid[v_short_blur].category == "unnamed"


def test_plan_collisions_and_overlap_rejection(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)
        m1, _ = _add_media(st, src, "a/IMG_0001.jpg", b"one", shot_ts=_ts(2023, 7, 10))
        m2, _ = _add_media(st, src, "b/IMG_0001.jpg", b"two", shot_ts=_ts(2023, 7, 11))
        _add_faces(st, m1, [{"person_id": zlata}])
        _add_faces(st, m2, [{"person_id": zlata}])

        # Создаём уже существующий файл на диске в целевой папке
        existing = dst / "Люди" / "Злата" / "2023 (4 года)" / "07 Июль" / "IMG_0001.jpg"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_bytes(b"already_there")

        plan = build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(dst)))
        rels = [op.rel_dst for op in plan.ops]
        assert rels == [
            "Люди/Злата/2023 (4 года)/07 Июль/IMG_0001_2.jpg",
            "Люди/Злата/2023 (4 года)/07 Июль/IMG_0001_3.jpg",
        ]

        # Защита от пересечения source и target
        with pytest.raises(ValueError):
            build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(src)))
        with pytest.raises(ValueError):
            build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(src / "sub_out")))
        with pytest.raises(ValueError):
            build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(tmp_path)))


def test_plan_move_multi_dest_ordering_and_hardlink_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        p1 = st.create_person(name="Злата", birth_year=2019, is_named=True, priority=1)
        p2 = st.create_person(name="Мама", is_named=True, priority=2)
        mid, _ = _add_media(st, src, "group.jpg", b"x" * 2048, shot_ts=_ts(2023, 7, 15))
        _add_faces(st, mid, [{"person_id": p1}, {"person_id": p2}])

        # 1) На том же диске с поддержкой hardlink: первые 2 -> hardlink, последний -> move
        plan_move = build_sort_plan(
            st,
            SortOptions(
                source_dir=str(src),
                target_dir=str(dst),
                mode="move",
                tree_layout="dual",
                group_policy="each_person",
            ),
        )
        assert [op.op_type for op in plan_move.ops] == ["hardlink", "hardlink", "move"]

        # 2) Симуляция FAT32 / exFAT -> fallback для hardlink в copy, а для move первые 2 -> copy
        monkeypatch.setattr(planner_mod, "_get_windows_filesystem_name", lambda _p: "exFAT")
        supported, reason = check_hardlink_support(str(src), str(dst))
        assert supported is False
        assert reason is not None and "exFAT" in reason

        plan_hl_fallback = build_sort_plan(
            st, SortOptions(source_dir=str(src), target_dir=str(dst), mode="hardlink")
        )
        assert plan_hl_fallback.effective_mode == "copy"
        assert plan_hl_fallback.hardlink_supported is False
        assert plan_hl_fallback.mode_fallback_reason is not None
        assert plan_hl_fallback.required_bytes == 2048 * 2

        plan_move_no_hl = build_sort_plan(
            st,
            SortOptions(
                source_dir=str(src),
                target_dir=str(dst),
                mode="move",
                tree_layout="dual",
                group_policy="each_person",
            ),
        )
        assert [op.op_type for op in plan_move_no_hl.ops] == ["copy", "copy", "move"]


def test_execute_hardlink_and_full_rollback(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    payload_1 = b"photo-bytes-zlata-2023" * 50
    payload_2 = b"photo-bytes-group-2023" * 40

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True, priority=1)
        mama = st.create_person(name="Мама", is_named=True, priority=2)
        m1, f1 = _add_media(st, src, "solo.jpg", payload_1, shot_ts=_ts(2023, 7, 15))
        m2, f2 = _add_media(st, src, "both.jpg", payload_2, shot_ts=_ts(2023, 7, 16))
        _add_faces(st, m1, [{"person_id": zlata}])
        _add_faces(st, m2, [{"person_id": zlata}, {"person_id": mama}])

        plan = build_sort_plan(
            st, SortOptions(source_dir=str(src), target_dir=str(dst), mode="hardlink")
        )
        assert plan.effective_mode == "hardlink"
        assert plan.required_bytes == 0
        assert len(plan.ops) == 3

        res = execute_sort_plan(st, plan)
        assert res.status == "completed"
        assert res.done_ops == 3
        assert res.failed_ops == 0

        # Проверяем тот же inode и нетронутость исходников
        for op in plan.ops:
            src_st = os.stat(op.src_path)
            dst_st = os.stat(op.dst_path)
            assert src_st.st_ino == dst_st.st_ino
            assert src_st.st_dev == dst_st.st_dev
        assert f1.read_bytes() == payload_1
        assert f2.read_bytes() == payload_2

        # Полный откат: 0 остаточных файлов и пустых папок в target_dir, исходники целы
        rb = rollback_sort_run(st, res.run_id)
        assert rb.status == "rolled_back"
        assert rb.reverted == 3
        assert rb.skipped_modified == 0
        assert rb.failed == 0
        assert rb.removed_dirs > 0
        assert list(dst.rglob("*")) == []
        assert f1.exists() and f1.read_bytes() == payload_1
        assert f2.exists() and f2.read_bytes() == payload_2


def test_rollback_hardlink_never_deletes_last_copy_if_source_missing(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)
        mid, src_file = _add_media(st, src, "precious.jpg", b"precious-data", shot_ts=_ts(2023, 7, 1))
        _add_faces(st, mid, [{"person_id": zlata}])

        plan = build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(dst), mode="hardlink"))
        res = execute_sort_plan(st, plan)
        dst_file = Path(plan.ops[0].dst_path)

        # Пользователь случайно удалил исходник -> откат НЕ смеет удалять последнюю копию
        src_file.unlink()

        rb = rollback_sort_run(st, res.run_id)
        assert rb.status == "partial"
        assert rb.reverted == 0
        assert rb.skipped_modified == 1
        assert dst_file.exists()
        assert dst_file.read_bytes() == b"precious-data"


def test_execute_copy_preserves_dates_and_rollback_skips_modified(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    shot_ts = _ts(2022, 6, 15, 14)
    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)
        m1, f1 = _add_media(st, src, "keep_clean.jpg", b"clean-bytes-123", shot_ts=shot_ts)
        m2, f2 = _add_media(st, src, "will_edit.jpg", b"original-bytes-456", shot_ts=shot_ts)
        _add_faces(st, m1, [{"person_id": zlata}])
        _add_faces(st, m2, [{"person_id": zlata}])

        plan = build_sort_plan(
            st,
            SortOptions(source_dir=str(src), target_dir=str(dst), mode="copy", preserve_dates=True),
        )
        res = execute_sort_plan(st, plan)
        assert res.status == "completed"
        assert res.done_ops == 2

        dst_by_mid = {op.media_id: Path(op.dst_path) for op in plan.ops}
        dst_clean = dst_by_mid[m1]
        dst_edited = dst_by_mid[m2]

        # Проверяем SHA-256 и дату изменения файла и родительской папки
        assert compute_sha256(str(dst_clean)) == compute_sha256(str(f1))
        assert abs(dst_clean.stat().st_mtime - real_ts(shot_ts, "exif")) < 2.0
        assert abs(dst_clean.parent.stat().st_mtime - real_ts(shot_ts, "exif")) < 2.0

        # Пользователь отредактировал второй скопированный файл
        dst_edited.write_bytes(b"user-edited-version-must-survive")

        rb = rollback_sort_run(st, res.run_id)
        assert rb.status == "partial"
        assert rb.reverted == 1
        assert rb.skipped_modified == 1
        assert rb.failed == 0
        assert not dst_clean.exists()
        assert dst_edited.exists()
        assert dst_edited.read_bytes() == b"user-edited-version-must-survive"
        assert f1.read_bytes() == b"clean-bytes-123"
        assert f2.read_bytes() == b"original-bytes-456"


def test_execute_hardlink_runtime_fallback_to_copy_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)
        mid, src_file = _add_media(st, src, "fallback.jpg", b"fallback-payload", shot_ts=_ts(2023, 5, 1))
        _add_faces(st, mid, [{"person_id": zlata}])

        plan = build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(dst), mode="hardlink"))

        def _fail_link(_s: str, _d: str) -> None:
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        monkeypatch.setattr(os, "link", _fail_link)

        res = execute_sort_plan(st, plan)
        assert res.status == "completed"
        assert res.done_ops == 1
        dst_file = Path(plan.ops[0].dst_path)
        assert dst_file.exists()
        assert dst_file.read_bytes() == b"fallback-payload"
        assert os.stat(src_file).st_ino != os.stat(dst_file).st_ino

        rb = rollback_sort_run(st, res.run_id)
        assert rb.status == "rolled_back"
        assert rb.reverted == 1
        assert not dst_file.exists()
        assert list(dst.rglob("*")) == []
        assert src_file.read_bytes() == b"fallback-payload"


def test_execute_move_guard_multi_dest_and_rollback_restore(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    raw_solo = b"solo-move-content" * 30
    raw_group = b"group-move-content" * 30

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True, priority=1)
        mama = st.create_person(name="Мама", is_named=True, priority=2)
        m1, f1 = _add_media(st, src, "sub/solo.jpg", raw_solo, shot_ts=_ts(2023, 7, 10))
        m2, f2 = _add_media(st, src, "sub/group.jpg", raw_group, shot_ts=_ts(2023, 7, 11))
        _add_faces(st, m1, [{"person_id": zlata}])
        _add_faces(st, m2, [{"person_id": zlata}, {"person_id": mama}])

        sha1 = compute_sha256(str(f1))
        sha2 = compute_sha256(str(f2))

        plan = build_sort_plan(
            st,
            SortOptions(source_dir=str(src), target_dir=str(dst), mode="move", group_policy="each_person"),
        )

        # Без allow_move=True перемещение запрещено и файлы не тронуты
        with pytest.raises(ValueError):
            execute_sort_plan(st, plan, allow_move=False)
        assert f1.exists() and f2.exists()

        # С allow_move=True перемещение выполняется
        res = execute_sort_plan(st, plan, allow_move=True)
        assert res.status == "completed"
        assert res.done_ops == 3
        assert not f1.exists()
        assert not f2.exists()
        for op in plan.ops:
            assert Path(op.dst_path).exists()

        # Откат возвращает исходные файлы по точным прежним путям и удаляет все пустые папки
        rb = rollback_sort_run(st, res.run_id)
        assert rb.status == "rolled_back"
        assert rb.reverted == 3
        assert rb.skipped_modified == 0
        assert rb.failed == 0
        assert f1.exists() and compute_sha256(str(f1)) == sha1
        assert f2.exists() and compute_sha256(str(f2)) == sha2
        assert list(dst.rglob("*")) == []


def test_execute_refuses_insufficient_space(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)
        mid, _ = _add_media(st, src, "big.jpg", b"0123456789", shot_ts=_ts(2023, 7, 1))
        _add_faces(st, mid, [{"person_id": zlata}])

        plan = build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(dst), mode="copy"))
        plan.enough_space = False
        plan.free_bytes = 512

        with pytest.raises(RuntimeError, match="Недостаточно свободного места"):
            execute_sort_plan(st, plan)


def test_resume_sort_run_after_cancellation(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)
        for i in range(3):
            mid, _ = _add_media(
                st, src, f"img_{i}.jpg", f"payload-{i}".encode("utf-8"), shot_ts=_ts(2023, 7, i + 1)
            )
            _add_faces(st, mid, [{"person_id": zlata}])

        plan = build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(dst), mode="copy"))
        stop_ev = threading.Event()

        def _stop_after_first(info: dict[str, Any]) -> None:
            if info["processed"] >= 1:
                stop_ev.set()

        res_partial = execute_sort_plan(st, plan, stop_event=stop_ev, progress_cb=_stop_after_first)
        assert res_partial.status == "cancelled"
        assert res_partial.done_ops == 1
        assert res_partial.total_ops == 3

        pending_before = st.list_run_operations(res_partial.run_id, status="pending")
        assert len(pending_before) == 2

        # Продолжаем прерванный запуск
        res_final = resume_sort_run(st, res_partial.run_id)
        assert res_final.status == "completed"
        assert res_final.done_ops == 3
        assert res_final.failed_ops == 0
        assert st.list_run_operations(res_partial.run_id, status="pending") == []
        for op in plan.ops:
            assert Path(op.dst_path).exists()


def test_cross_volume_rollback_cleans_up_src_when_dst_unlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M13: при сбое os.unlink(dst) в межтомовом откате восстановленный дубликат src убирается для чистого повтора."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    raw = b"cross-vol-move-data" * 40
    with SorterState(tmp_path / "state.db") as st:
        zlata = st.create_person(name="Злата", birth_year=2019, is_named=True)
        mid, src_file = _add_media(st, src, "pic.jpg", raw, shot_ts=_ts(2023, 7, 10))
        _add_faces(st, mid, [{"person_id": zlata}])
        orig_sha = compute_sha256(str(src_file))

        plan = build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(dst), mode="move"))
        res = execute_sort_plan(st, plan, allow_move=True)
        dst_file = Path(plan.ops[0].dst_path)
        assert dst_file.exists() and not src_file.exists()

        real_replace = os.replace
        real_unlink = os.unlink

        def _force_exdev(s: str, d: str) -> None:
            if Path(s) == dst_file and Path(d) == src_file:
                raise OSError(errno.EXDEV, "Cross-device link")
            real_replace(s, d)

        def _fail_dst_unlink(p: str) -> None:
            if Path(p) == dst_file:
                raise PermissionError("file locked by explorer")
            real_unlink(p)

        monkeypatch.setattr(os, "replace", _force_exdev)
        monkeypatch.setattr(os, "unlink", _fail_dst_unlink)

        rb1 = rollback_sort_run(st, res.run_id)
        assert rb1.status == "partial"
        assert rb1.failed == 1
        assert dst_file.exists()
        # Дубликат src удалён, чтобы следующий повтор отката не упёрся в 'файл уже существует'
        assert not src_file.exists()

        monkeypatch.setattr(os, "unlink", real_unlink)
        rb2 = rollback_sort_run(st, res.run_id)
        assert rb2.status == "rolled_back"
        assert rb2.reverted == 1
        assert src_file.exists() and compute_sha256(str(src_file)) == orig_sha
        assert not dst_file.exists()


# ---------------------------------------------------------------------------
# Сбои диска, повторные запуски и точный возврат: файлы не теряются и не двоятся
# ---------------------------------------------------------------------------


class _PowerCut(BaseException):
    """Программу закрыли посреди работы: обычные обработчики ошибок этого не ловят."""


def _library(tmp_path: Path, count: int = 3) -> tuple[SorterState, Path, Path, list[Path]]:
    """База с фото одного человека, исходная и целевая папки, сами файлы."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    st = SorterState(tmp_path / "people.db")
    person = st.create_person(name="Злата", is_named=True)
    files = []
    for i in range(count):
        mid, path = _add_media(
            st, src, f"p{i}.jpg", f"фото {i} ".encode() * 300, shot_ts=_ts(2023, 7, i + 1)
        )
        _add_faces(st, mid, [{"person_id": person}])
        files.append(path)
    return st, src, dst, files


def _plan(st: SorterState, src: Path, dst: Path, mode: str, **options: Any) -> Any:
    return build_sort_plan(
        st, SortOptions(source_dir=str(src), target_dir=str(dst), mode=mode, **options)
    )


def _contents(folder: Path) -> list[bytes]:
    return sorted(p.read_bytes() for p in folder.rglob("*") if p.is_file())


def _inside(path: Any, folder: Path) -> bool:
    return f"{folder}{os.sep}" in os.fspath(path)


def _rename_folder(old: Path, new: Path) -> None:
    for _ in range(50):
        try:
            old.rename(new)
            return
        except PermissionError:  # Windows: антивирус ещё смотрит новые файлы
            time.sleep(0.1)
    old.rename(new)


def _separate_drives(monkeypatch: pytest.MonkeyPatch, src: Path, dst: Path) -> None:
    """Папки будто на разных дисках: переименовать файл из одной в другую нельзя."""
    real_replace = os.replace

    def _replace(a: Any, b: Any) -> None:
        if (_inside(a, src) and _inside(b, dst)) or (_inside(a, dst) and _inside(b, src)):
            raise OSError(errno.EXDEV, "Cross-device link")
        real_replace(a, b)

    monkeypatch.setattr(os, "replace", _replace)


def _cut_power_at_done(monkeypatch: pytest.MonkeyPatch, st: SorterState, op_number: int) -> None:
    """Сбой после самой операции, но до записи «готово» в журнал."""
    real_update = st.update_operation_status
    done = iter(range(1, 1000))

    def _update(op_id: int, status: str, **kwargs: Any) -> None:
        if status == "done" and next(done) == op_number:
            raise _PowerCut
        real_update(op_id, status, **kwargs)

    monkeypatch.setattr(st, "update_operation_status", _update)


def test_move_between_drives_keeps_the_copy_if_the_original_is_already_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сетевой диск удалил исходник, но вернул ошибку: копия — уже единственная, её нельзя «прибрать»."""
    st, src, dst, files = _library(tmp_path, 1)
    content = files[0].read_bytes()
    _separate_drives(monkeypatch, src, dst)
    real_unlink = os.unlink

    def _unlink(path: Any, **kwargs: Any) -> None:
        real_unlink(path, **kwargs)
        if _inside(path, src):
            raise PermissionError("сеть пропала на середине удаления")

    monkeypatch.setattr(os, "unlink", _unlink)
    with st:
        res = execute_sort_plan(st, _plan(st, src, dst, "move"), allow_move=True)

    assert _contents(dst) == [content]
    assert (res.status, res.done_ops) == ("completed", 1)


@pytest.mark.parametrize("unplugged", ["src", "dst"])
@pytest.mark.parametrize("mode", ["copy", "move"])
def test_sort_continues_after_the_drive_is_plugged_back(tmp_path: Path, mode: str, unplugged: str) -> None:
    """Диск выдернули: оставшиеся файлы ждут продолжения, а не числятся ошибками."""
    st, src, dst, files = _library(tmp_path, 4)
    contents = _contents(src)
    drive, away = {"src": src, "dst": dst}[unplugged], tmp_path / "away"

    def _unplug(info: dict[str, Any]) -> None:
        if info["processed"] == 1:
            _rename_folder(drive, away)
            drive.write_bytes(b"")  # чтобы программа не создала папку заново

    with st:
        with pytest.raises(RuntimeError, match="диск отключён"):
            execute_sort_plan(st, _plan(st, src, dst, mode), allow_move=True, progress_cb=_unplug)
        run_id = int(st.list_sort_runs()[0]["id"])
        assert len(st.list_run_operations(run_id, status="pending")) == 3

        drive.unlink()
        _rename_folder(away, drive)
        res = resume_sort_run(st, run_id, allow_move=True)
    assert (res.status, res.done_ops, res.failed_ops) == ("completed", 4, 0)
    assert _contents(dst) == contents
    assert _contents(src) == ([] if mode == "move" else contents)


@pytest.mark.parametrize("mode", ["hardlink", "copy", "move"])
def test_rollback_does_not_claim_success_when_the_target_drive_is_gone(tmp_path: Path, mode: str) -> None:
    """Нет папки — не значит «файлы уже убраны»: иначе кнопка отката исчезла бы навсегда."""
    st, src, dst, _files = _library(tmp_path, 4)
    contents, away = _contents(src), tmp_path / "away"

    def _unplug(info: dict[str, Any]) -> None:
        if info["processed"] == 1:
            _rename_folder(dst, away)

    with st:
        run_id = execute_sort_plan(st, _plan(st, src, dst, mode), allow_move=True).run_id
        with pytest.raises(RuntimeError, match="диск отключён"):
            rollback_sort_run(st, run_id, progress_cb=_unplug)
        assert len(st.list_run_operations(run_id, status="done")) == 3

        _rename_folder(away, dst)
        res = rollback_sort_run(st, run_id)
    assert (res.status, res.reverted, res.failed) == ("rolled_back", 3, 0)
    assert _contents(src) == contents
    assert _contents(dst) == []


@pytest.mark.parametrize("then", ["resume", "rollback"])
@pytest.mark.parametrize("mode", ["hardlink", "copy", "move", "move to another drive"])
def test_crash_right_after_an_operation_loses_and_doubles_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, then: str
) -> None:
    """Файл уже на новом месте, а в журнале этого нет: и продолжение, и откат должны это понять."""
    st, src, dst, _files = _library(tmp_path, 3)
    contents = _contents(src)
    if " " in mode:
        mode = "move"
        _separate_drives(monkeypatch, src, dst)
    plan = _plan(st, src, dst, mode)
    with st:
        with monkeypatch.context() as crash:
            _cut_power_at_done(crash, st, 2)
            with pytest.raises(_PowerCut):
                execute_sort_plan(st, plan, allow_move=True)
        run_id = int(st.list_sort_runs()[0]["id"])
        # Недописанная копия, на которой программу могли закрыть
        part = Path(plan.ops[1].dst_path).parent / ".sorter.abcd1234.part"
        part.write_bytes(b"half")

        if then == "resume":
            res = resume_sort_run(st, run_id, allow_move=True)
            assert (res.status, res.done_ops, res.failed_ops) == ("completed", 3, 0)
            assert _contents(dst) == contents
            assert _contents(src) == ([] if mode == "move" else contents)
        else:
            rb = rollback_sort_run(st, run_id)
            assert (rb.status, rb.reverted, rb.failed) == ("rolled_back", 2, 0)
            assert _contents(src) == contents
            assert list(dst.rglob("*")) == []


def test_move_between_drives_interrupted_before_removing_the_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Копия готова, исходник ещё не удалён: файл должен остаться ровно один."""
    st, src, dst, files = _library(tmp_path, 2)
    contents = _contents(src)
    _separate_drives(monkeypatch, src, dst)
    plan = _plan(st, src, dst, "move")
    stop = threading.Event()
    with st:
        run_id = execute_sort_plan(
            st, plan, allow_move=True, stop_event=stop, progress_cb=lambda _info: stop.set()
        ).run_id
        Path(plan.ops[1].dst_path).write_bytes(files[1].read_bytes())

        res = resume_sort_run(st, run_id, allow_move=True)
        assert (res.done_ops, res.failed_ops) == (2, 0)
        assert (_contents(src), _contents(dst)) == ([], contents)

        # То же на обратном пути: откат вернул файл и прервался, не убрав его из целевой папки
        files[1].write_bytes(Path(plan.ops[1].dst_path).read_bytes())
        (src / ".sorter.abcd1234.part").write_bytes(b"half")
        rb = rollback_sort_run(st, run_id)
    assert (rb.status, rb.reverted) == ("rolled_back", 2)
    assert (_contents(src), _contents(dst)) == (contents, [])


def test_move_between_drives_flushes_the_copy_before_removing_the_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Питание может пропасть сразу после удаления: копия к этому моменту обязана быть на диске."""
    st, src, dst, _files = _library(tmp_path, 1)
    _separate_drives(monkeypatch, src, dst)
    steps: list[str] = []
    real_fsync, real_unlink = os.fsync, os.unlink

    def _fsync(fd: int) -> None:
        steps.append("на диск")
        real_fsync(fd)

    def _unlink(path: Any, **kwargs: Any) -> None:
        steps.append("удаление")
        real_unlink(path, **kwargs)

    with st:
        plan = _plan(st, src, dst, "move")
        monkeypatch.setattr(os, "fsync", _fsync)
        monkeypatch.setattr(os, "unlink", _unlink)
        run_id = execute_sort_plan(st, plan, allow_move=True).run_id
        assert steps == ["на диск", "удаление"]
        steps.clear()
        assert rollback_sort_run(st, run_id).status == "rolled_back"
        assert steps == ["на диск", "удаление"]


@pytest.mark.parametrize("two_drives", [False, True])
def test_rollback_of_a_move_returns_the_original_file_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, two_drives: bool
) -> None:
    st, src, dst, files = _library(tmp_path, 2)
    if two_drives:
        _separate_drives(monkeypatch, src, dst)
    for i, path in enumerate(files):  # фото скопировали с телефона позже, чем сняли
        os.utime(path, (_ts(2024, 2, i + 1), _ts(2024, 2, i + 1)))
    before = [path.stat().st_mtime_ns for path in files]
    with st:
        plan = _plan(st, src, dst, "move")
        run_id = execute_sort_plan(st, plan, allow_move=True).run_id
        assert [Path(op.dst_path).stat().st_mtime_ns for op in plan.ops] != before
        # Запуск прошлой версии: даты в журнале нет, но её помнит прошлое сканирование
        conn = st._get_conn()
        conn.execute("UPDATE media_files SET mtime_ns = ? WHERE local_path = ?", (before[1], str(files[1])))
        conn.execute("UPDATE run_operations SET src_mtime_ns = 0 WHERE src_path = ?", (str(files[1]),))
        assert rollback_sort_run(st, run_id).status == "rolled_back"
    assert [path.stat().st_mtime_ns for path in files] == before


@pytest.mark.parametrize("mode", ["hardlink", "copy"])
def test_sorting_again_adds_only_new_files(tmp_path: Path, mode: str) -> None:
    st, src, dst, _files = _library(tmp_path, 3)
    with st:
        execute_sort_plan(st, _plan(st, src, dst, mode))
        again = _plan(st, src, dst, mode)
        assert again.ops == []
        assert any("Уже разложены" in w and w.endswith(": 3") for w in again.warnings)

        person = int(st.list_persons()[0]["id"])
        mid, _path = _add_media(st, src, "new.jpg", b"new photo", shot_ts=_ts(2023, 7, 9))
        _add_faces(st, mid, [{"person_id": person}])
        # Другое фото с тем же именем и размером — не то же самое: ему нужен свой номер
        clash, _path = _add_media(st, src, "sub/p0.jpg", "фото 9 ".encode() * 300, shot_ts=_ts(2023, 7, 1))
        _add_faces(st, clash, [{"person_id": person}])
        plan = _plan(st, src, dst, mode)
        assert sorted(Path(op.dst_path).name for op in plan.ops) == ["new.jpg", "p0_2.jpg"]
        execute_sort_plan(st, plan)
    assert _contents(dst) == _contents(src)


def test_moved_files_are_reported_in_batches_and_again_after_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """База скачивания должна узнать о новых местах, даже если программу закрыли на середине."""
    st, src, dst, files = _library(tmp_path, 4)
    known: dict[str, str] = {str(path): str(path) for path in files}  # файл → где он, по мнению базы
    calls: list[int] = []

    def _save(pairs: list[tuple[str, str]]) -> bool:
        calls.append(len(pairs))
        for old, new in pairs:
            for name, place in known.items():
                if place == old:
                    known[name] = new
        return True

    with st:
        plan = _plan(st, src, dst, "move")
        new_places = {op.src_path: op.dst_path for op in plan.ops}
        with monkeypatch.context() as crash:
            _cut_power_at_done(crash, st, 4)
            crash.setattr(executor_mod.MovedPairs, "MIN_PAUSE_SEC", 0.0)
            crash.setattr(executor_mod, "time", SimpleNamespace(monotonic=lambda: 0.0))
            with pytest.raises(_PowerCut):
                execute_sort_plan(st, plan, allow_move=True, moved_cb=_save)
        assert calls == [1, 1, 1]  # по ходу дела, а не один раз в самом конце
        run_id = int(st.list_sort_runs()[0]["id"])

        known.update({str(path): str(path) for path in files})  # последняя порция не успела записаться
        resume_sort_run(st, run_id, allow_move=True, moved_cb=_save)
        assert known == new_places

        rollback_sort_run(st, run_id, moved_cb=_save)
        assert known == {str(path): str(path) for path in files}


def test_reporting_moved_files_takes_a_small_share_of_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Одна запись читает базу скачивания целиком, на больших архивах это десятые доли секунды."""
    clock, saves = [0.0], []

    def _slow_save(pairs: list[tuple[str, str]]) -> bool:
        clock[0] += 0.5
        saves.append(len(pairs))
        return True

    monkeypatch.setattr(executor_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    moved = executor_mod.MovedPairs(_slow_save)
    for i in range(10_000):
        clock[0] += 0.01
        moved.add(f"old{i}", f"new{i}")
    moved.flush()
    assert sum(saves) == 10_000
    assert len(saves) > 5 and len(saves) * 0.5 < clock[0] * 0.07


def test_locked_download_database_does_not_stop_the_move(tmp_path: Path) -> None:
    st, src, dst, _files = _library(tmp_path, 3)
    contents = _contents(src)

    def _locked(_pairs: list[tuple[str, str]]) -> bool:
        raise OSError("database is locked")

    with st:
        copied = execute_sort_plan(st, _plan(st, src, tmp_path / "copies", "copy"), moved_cb=_locked)
        assert (copied.done_ops, copied.warnings) == (3, [])  # при копировании места не меняются
        res = execute_sort_plan(st, _plan(st, src, dst, "move"), allow_move=True, moved_cb=_locked)
    assert (res.status, res.done_ops) == ("completed", 3)
    assert _contents(dst) == contents
    assert any("новые места файлов (3)" in w for w in res.warnings)


@pytest.mark.parametrize("mode", ["hardlink", "move"])
def test_plan_switches_to_copying_when_the_drive_refuses_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """exFAT на macOS и Linux виден только по отказу: место на диске нужно посчитать до начала."""
    st, src, dst, files = _library(tmp_path, 2)
    size = sum(path.stat().st_size for path in files)
    dst.mkdir()

    def _no_links(_src: Any, _dst: Any, **_kwargs: Any) -> None:
        raise OSError(errno.EPERM, "Operation not permitted")

    with st:
        st.create_person(name="Мама", is_named=True)
        both = [{"person_id": int(p["id"])} for p in st.list_persons()]
        for row in st.list_media():
            _add_faces(st, int(row["id"]), both)
        plan = _plan(st, src, dst, mode)
        assert plan.required_bytes == 0
        monkeypatch.setattr(os, "link", _no_links)
        with monkeypatch.context() as full_drive:
            full_drive.setattr(planner_mod.shutil, "disk_usage", lambda _p: SimpleNamespace(free=10**7))
            with pytest.raises(RuntimeError, match="Недостаточно свободного места"):
                execute_sort_plan(st, plan, allow_move=True)
        assert st.list_sort_runs() == [] and list(dst.iterdir()) == []

        plan = _plan(st, src, dst, mode)
        res = execute_sort_plan(st, plan, allow_move=True)
    copies = 1 if mode == "move" else 2  # последним при переносе уходит сам файл
    assert plan.required_bytes == size * copies
    assert (res.status, res.done_ops, res.effective_mode) == (
        "completed", 4, "move" if mode == "move" else "copy",
    )
    assert sum("Жёсткие ссылки" in w for w in res.warnings) == 1
    assert len(_contents(dst)) == 4


def test_one_refused_link_does_not_switch_the_whole_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Чужой файл или файл с тысячей ссылок — случай одного файла: копируется только он."""
    st, src, dst, files = _library(tmp_path, 3)
    real_link = os.link

    def _link(a: Any, b: Any, **kwargs: Any) -> None:
        if os.path.basename(a) == files[0].name:
            raise OSError(errno.EMLINK, "Too many links")
        real_link(a, b, **kwargs)

    monkeypatch.setattr(os, "link", _link)
    with st:
        plan = _plan(st, src, dst, "hardlink")
        res = execute_sort_plan(st, plan)
        assert (res.status, res.effective_mode, res.fallback_copy_ops) == ("completed", "hardlink", 1)
        same = [os.path.samefile(op.src_path, op.dst_path) for op in plan.ops]
        assert same == [False, True, True]
        assert rollback_sort_run(st, res.run_id).status == "rolled_back"
    assert list(dst.rglob("*")) == []


def test_hardlinks_do_not_read_the_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ссылка — тот же файл: терабайт фото незачем читать ради контрольных сумм."""
    st, src, dst, files = _library(tmp_path, 3)
    read: list[str] = []
    monkeypatch.setattr(
        executor_mod, "compute_sha256", lambda path, **_kw: read.append(path) or compute_sha256(path)
    )
    with st:
        plan = _plan(st, src, dst, "hardlink")
        res = execute_sort_plan(st, plan)
        assert (res.status, read) == ("completed", [])

        # Пересохранённый исходник рвёт ссылку: копию можно убрать, только если содержимое то же
        for path, content in ((files[0], files[0].read_bytes()), (files[1], b"edited")):
            path.unlink()
            path.write_bytes(content)
        rb = rollback_sort_run(st, res.run_id)
    assert (rb.status, rb.reverted, rb.skipped_modified) == ("partial", 2, 1)
    assert [Path(op.dst_path).exists() for op in plan.ops] == [False, True, False]


def test_copies_keep_permissions_and_date_of_the_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Временный файл создаётся «только для владельца»: другие пользователи Mac и NAS не открыли бы фото."""
    st, src, dst, files = _library(tmp_path, 1)
    os.chmod(files[0], 0o644)
    os.utime(files[0], (_ts(2020, 5), _ts(2020, 5)))
    modes: list[int] = []
    real_chmod = os.chmod

    def _chmod(path: Any, mode: int, **kwargs: Any) -> None:
        modes.append(mode)
        real_chmod(path, mode, **kwargs)

    monkeypatch.setattr(executor_mod, "IS_WINDOWS", False, raising=False)
    monkeypatch.setattr(os, "chmod", _chmod)
    with st:
        plan = _plan(st, src, dst, "copy", preserve_dates=False)
        execute_sort_plan(st, plan)
    copy = Path(plan.ops[0].dst_path)
    assert modes == [stat.S_IMODE(files[0].stat().st_mode)]
    assert stat.S_IMODE(copy.stat().st_mode) == stat.S_IMODE(files[0].stat().st_mode)
    assert copy.stat().st_mtime == _ts(2020, 5)


def test_long_equal_names_get_different_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Номер у длинного имени обрезался, и подбор свободной папки шёл бесконечно."""
    long_name = "Anna Preobrazhenskaya " * 6  # 132 байта, а на имя папки отведено 120
    calls = iter(range(1000))
    real_sanitize = planner_mod.sanitize_segment

    def _limited(*args: Any, **kwargs: Any) -> str:
        assert next(calls, None) is not None, "подбор имени папки зациклился"
        return real_sanitize(*args, **kwargs)

    monkeypatch.setattr(planner_mod, "sanitize_segment", _limited)
    src = tmp_path / "src"
    src.mkdir()
    with SorterState(tmp_path / "people.db") as st:
        for i in range(3):
            person = st.create_person(name=f"{long_name}{i}", is_named=True)
            mid, _path = _add_media(st, src, f"p{i}.jpg", b"x%d" % i, shot_ts=_ts(2023, 7))
            _add_faces(st, mid, [{"person_id": person}])
        plan = _plan(st, src, tmp_path / "dst", "copy")
    folders = {op.rel_dst.split("/")[1] for op in plan.ops}
    assert len(folders) == 3
    assert all(len(name.encode()) <= 120 for name in folders)


def test_failed_copy_still_blocks_the_move_after_index_reset(tmp_path: Path) -> None:
    """Общее фото не скопировалось одному из двоих: переносить его нельзя и после «Сбросить индекс»."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    stop = threading.Event()
    with SorterState(tmp_path / "people.db") as st:
        people = [st.create_person(name=name, is_named=True) for name in ("Злата", "Мама")]
        mid, photo = _add_media(st, src, "both.jpg", b"together", shot_ts=_ts(2023, 7))
        _add_faces(st, mid, [{"person_id": pid} for pid in people])
        plan = _plan(st, src, dst, "move")
        taken = Path(plan.ops[0].dst_path)
        taken.parent.mkdir(parents=True)
        taken.write_bytes(b"other file")
        first = execute_sort_plan(
            st, plan, allow_move=True, stop_event=stop, progress_cb=lambda _info: stop.set()
        )
        assert (first.failed_ops, first.total_ops) == (1, 2)

        st.clear_all()
        res = resume_sort_run(st, first.run_id, allow_move=True)
        assert (res.done_ops, res.failed_ops) == (0, 2)
        assert rollback_sort_run(st, first.run_id).reverted == 0
    assert photo.read_bytes() == b"together"
    assert taken.read_bytes() == b"other file"


_TIME_ZONE_SCRIPT = """
import calendar, json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from sorter.organizer import SortOptions, build_sort_plan, execute_sort_plan
from sorter.state import SorterState

root = Path(sys.argv[2])
src = root / "src"
src.mkdir()
moment = calendar.timegm((2023, 12, 31, 21, 30, 0))
wall = calendar.timegm((2024, 1, 1, 0, 30, 0))
with SorterState(root / "people.db") as st:
    for name, kind, ts, source in (
        ("camera.jpg", "photo", wall, "exif"),
        ("IMG_20240101_003000.jpg", "photo", wall, "filename"),
        ("clip.mp4", "video", moment, "mvhd"),
        ("plain.jpg", "photo", moment, "mtime"),
    ):
        path = src / name
        path.write_bytes(name.encode())
        info = path.stat()
        st.upsert_media_file(
            local_path=str(path), rel_path=name, source_root=str(src), media_kind=kind,
            size=info.st_size, mtime_ns=info.st_mtime_ns, shot_ts=float(ts), date_source=source,
            scan_status="scanned",
        )
    plan = build_sort_plan(st, SortOptions(source_dir=str(src), target_dir=str(root / "dst"), mode="copy"))
    execute_sort_plan(st, plan)
print(json.dumps([[op.rel_dst.split("/")[1:], os.stat(op.dst_path).st_mtime - moment] for op in plan.ops]))
"""


def test_new_year_photos_keep_local_date_and_real_time(tmp_path: Path) -> None:
    """Снято в Москве 1 января в 00:30: папка — январь у всех файлов, дата файла — тот самый момент."""
    out = subprocess.run(
        [sys.executable, "-c", _TIME_ZONE_SCRIPT, str(Path(__file__).resolve().parent.parent), str(tmp_path)],
        env={**os.environ, "TZ": "MSK-3", "PYTHONIOENCODING": "utf-8"},
        capture_output=True, text=True, encoding="utf-8", timeout=120, check=True,
    ).stdout
    rows = json.loads(out)
    assert [parts[:2] for parts, _shift in rows] == [["2024", "01 Январь"]] * 4
    assert all(abs(shift) < 2 for _parts, shift in rows), rows
