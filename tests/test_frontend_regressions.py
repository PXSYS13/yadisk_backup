"""Ошибки интерфейса, которые уже случались: каждая проверка держит одну или несколько близких.

Настоящая страница со всеми скриптами открывается в node (tests/minidom.js), а сценарий делает то же,
что человек: открывает раздел, нажимает, печатает, ждёт. Ответы программы сценарий подставляет сам:
ошибку, долгий ответ, новый список. Браузер не нужен, поэтому внешний вид здесь не проверяется.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import state
import supporters
import verify
import webapp.access
import webapp.paths
import webapp.rescue
import webui

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js не установлен")

MINIDOM = Path(__file__).resolve().parent / "minidom.js"
_PLAY = """
const { open: launch, fail } = require(process.env.MINIDOM);
const d = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const pages = [];
const open = async (o) => { const p = await launch(o); pages.push(p); return p; };
// Ответ, который сценарий отдаст, когда сам решит: slow.answer(данные)
const slow = () => { const f = () => new Promise((r) => { f.answer = r; }); return f; };
(async () => {
  const out = {};
  SCENARIO
  for (const p of pages) if (p.errors.length) throw new Error(p.errors.join('\\n'));
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""


def play(scenario: str, **data) -> dict:
    """Выполнить сценарий на странице программы; data видны в нём как d, ответ — то, что он сложил в out."""
    res = subprocess.run(["node", "-e", _PLAY.replace("SCENARIO", scenario)], input=json.dumps(data), text=True,
                         capture_output=True, encoding="utf-8", timeout=30, env={**os.environ, "MINIDOM": str(MINIDOM)})
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.replace("\u00a0", " "))


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: {"ok": False, "msg": "Токен не задан"})
    return TestClient(webui.app, headers={"Host": "localhost:8000"})


@pytest.fixture
def demo(client, monkeypatch):
    """Статус программы в нужном состоянии. Пометка «демо» снята: с ней кнопки ничего не делают."""
    monkeypatch.setenv("YADISK_DEMO", "1")
    return lambda name: {**client.get(f"/api/status?demo={name}").json(), "demo": None}


def with_files(status: dict, source: str = "disk", **files) -> dict:
    """Тот же статус с другими счётчиками файлов у одной части."""
    status = copy.deepcopy(status)
    status["rescue"]["sources"][source]["files"].update(files)
    return status


# ── «Готово» и «всё в порядке» — только когда скачано действительно всё ──

def test_file_check_does_not_call_an_unfinished_backup_safe(demo):
    # Проверяется только скачанное, а по словам «всё в порядке» люди решали, что Корзину Яндекса можно чистить
    summary = verify.summary_line({"checked": 28, "ok": 28, "missing": 0, "size": 0, "md5": 0, "unreadable": 0,
                                   "no_md5": 0, "unchecked": 0, "bytes": 1, "bad_bytes": 0, "missing_bytes": 0,
                                   "damaged_bytes": 0, "all_missing": False, "seconds": 3, "examples": {}})
    task = {"kind": "disk_verify", "running": False, "finished_at": 1, "exit_code": 0, "was_stopped": False, "log_tail": [summary]}
    done = demo("done")
    done["tasks"] = {**done["tasks"], "disk": task}
    out = play("""
      for (const [name, status] of Object.entries(d.status)) {
        out[name] = (await open({ hash: '#/details/disk', status })).text('#det-verify');
      }
    """, status={"all": done, "waiting": with_files(done, done=28, deferred=5), "not_chosen": with_files(done, done=28, excluded=7)})
    assert "Проверено 28 файлов — всё в порядке" in out["all"] and "не скачано" not in out["all"]
    for name, left in (("waiting", "5 файлов"), ("not_chosen", "7 файлов")):
        assert "скачанное в порядке" in out[name] and "всё в порядке" not in out[name], name
        assert f"Ещё не скачано: {left}" in out[name] and "не очищайте Корзину" in out[name], name
        assert "Поддержать" not in out[name], name


def test_forgotten_unlim_is_not_called_saved(client, monkeypatch, tmp_path):
    # Диск скачан, а в неподключённом Безлимите 69 ГБ фото: раньше Главная писала «все файлы сохранены»
    token = {"ok": True, "login": "x", "account": {"photo_unlim": 69 * 2**30, "login": "x", "used": 1, "total": 2}}
    monkeypatch.setattr(webapp.access, "check_token", lambda tok: token)
    monkeypatch.setattr(webapp.access, "token_snapshot", lambda tok: token)
    with state.State(str(webapp.paths.DB_FILE)) as st:
        conn = st._conn()
        conn.executemany("INSERT INTO files(remote_path, size, status, local_path) VALUES (?, 1000, 'downloaded', ?)",
                         [(f"disk:/Фото/{i}.jpg", str(tmp_path / f"{i}.jpg")) for i in range(5)])
        conn.commit()
    run = webapp.rescue.Rescue()
    run.state, run.started_at, run.finished_at = "done", 1000.0, 2000.0
    run.branches["disk"].state = "done"
    monkeypatch.setattr(webapp.rescue, "rescue", run)
    status = client.get("/api/status").json()
    assert status["rescue"]["summary"]["unlim_left_bytes"] == 69 * 2**30
    out = play("""
      const page = await open({ status: d.status });
      for (const id of ['headline', 'actions', 'visual', 'safety']) out[id] = page.text(`#home-${id}`);
      const before = { state: 'running', started_at: 1000 };
      out.notice = page.App.notifyMoment(before, d.status.rescue).title;
    """, status=status)
    assert "В Безлимите ещё 69,0 ГБ" in out["headline"] and "Подключить Безлимит" in out["actions"]
    assert "все файлы сохранены" not in (out["visual"] + out["notice"]).lower()
    assert "Не удаляйте файлы с Диска" in out["safety"]
    monkeypatch.setenv("BACKUP_SOURCES", "disk")  # Безлимит выключили сами — напоминать не о чем
    assert client.get("/api/status").json()["rescue"]["summary"]["unlim_left_bytes"] == 0


def test_paused_program_does_not_promise_to_retry_by_itself(demo):
    # На паузе никто ничего не повторяет: файлы ждут, пока человек не нажмёт «Продолжить»
    running = with_files(demo("downloading"), deferred=40)
    running["rescue"]["sources"]["disk"]["storage_hosts_down"] = 3
    running["rescue"]["next_retry_at"] = None
    paused = copy.deepcopy(running)
    paused["rescue"].update(state="stopped", running=False)
    paused["rescue"]["sources"]["disk"]["state"] = "stopped"
    out = play("""
      for (const name of ['running', 'paused']) {
        const page = await open({ status: d[name], routes: { 'GET /api/disk/failed': () => d.problems } });
        const home = page.text('#home-stats');
        await page.go('#/details/disk');
        out[name] = [home, page.text('#det-hosts'), page.text('#screen-details')];
      }
    """, running=running, paused=paused, problems=PROBLEMS)
    assert "программа повторит сама" in out["running"][0] and "повторяет их сама" in out["running"][1]
    assert "повторю после «Продолжить»" in out["paused"][0] and "повторит сама" not in out["paused"][0]
    assert "когда вы продолжите скачивание" in out["paused"][1]
    assert out["paused"][2].count("повторяет сама") == out["paused"][2].count("повторяет сама, пока идёт скачивание") == 2


def test_percent_and_postcard_do_not_round_up_to_finished(demo):
    # 9 995 из 10 000 с пятью ошибками — это 99%, а не 100%. Открытка года не обещает, что сохранено всё
    upload = {"ok": True, "running": False, "mode": "idle", "config": {}, "cookies": {"ok": True}, "events": [],
              "live": {"phase": "done"}, "stats": {"media_files": 10_000, "uploaded": 9_995, "failed": 5}}
    year = {"year": 2026, "total_files": 20, "total_bytes_text": "20 КБ", "people": {"named": 2, "faces": 1342}}
    out = play("""
      const page = await open({ hash: '#/upload', status: d.status, routes: { 'GET /api/upload/status': () => d.upload } });
      out.percent = page.text('#up-progress-pct');
      const drawn = [];
      const ctx = new Proxy({}, { get: (_, k) => (k === 'fillText' ? (s) => drawn.push(s) : k === 'measureText' ? () => ({ width: 10 })
        : () => ({ addColorStop() {} })), set: () => true });
      page.App.yearSummary.renderPostcardCanvas({ width: 1080, height: 1350, getContext: () => ctx }, d.year);
      out.card = drawn.join(' | ');
      out.share = page.App.yearSummary.buildShareText(d.year);
      out.initials = page.App.initials('😀 Иван');
    """, status=demo("done"), upload=upload, year=year)
    assert out["percent"] == "99%"
    assert "Копия на своём компьютере" in out["card"] and "Все файлы сохранены" not in out["card"]
    assert "(1 342 лица)" in out["share"]
    assert out["initials"] == "😀И"  # половина эмодзи рисовалась бы ромбиком с вопросом


def test_upload_screen_tells_partial_result_from_success(demo):
    # Загружено не всё — жёлтое сообщение, а не зелёное «готово» и не красная «ошибка»
    def status(running, exit_code=None, message="", phase="uploading", pause=0):
        return {"ok": True, "running": running, "mode": "upload", "config": {"source_dir": "D:/Фото"}, "cookies": {"ok": True},
                "events": [], "message": message, "exit_code": exit_code, "live": {"phase": phase, "cooldown_sec": pause},
                "stats": {"media_files": 10, "uploaded": 4, "skipped_remote": 3, "pending": 2, "failed": 1, "skipped_unsupported": 2}}
    files = {"items": [{"rel_path": name, "media_kind": kind, "size": 1, "status": "uploaded"}
                       for name, kind in (("a.jpg", "photo"), ("b.mp4", "video"), ("c.pdf", None))], "total": 3}
    out = play("""
      let now = d.states.preflight;
      const page = await open({ hash: '#/upload', status: d.status, routes: {
        'GET /api/upload/status': () => now, 'GET /api/upload/files': () => d.files } });
      const text = () => page.text('#up-phase-text');
      const next = async (name) => { now = d.states[name]; await page.tick(2000); return text(); };
      out.preflight = text();
      out.paused = await next('paused');
      out.partial = await next('partial');
      out.toast = [page.$('#toast').className, page.toast()];
      out.stats = page.text('#up-kpis');
      out.rows = page.text('#up-files-tbody');
    """, status=demo("done"), files=files, states={
        "preflight": status(True, phase="preflight", message="Старое сообщение"),
        "paused": status(True, pause=35),
        "partial": status(False, 1, "Загружено 4 файла (не загружено — ошибок: 1)", "done"),
    })
    assert out["preflight"] == "Проверка доступа к Безлимиту"  # во время работы — что идёт сейчас, а не прошлый итог
    assert out["paused"] == "Пауза 35 с — Яндекс просит подождать"
    assert out["partial"] == "Загружено 4 файла (не загружено — ошибок: 1)"
    assert "warn" in out["toast"][0] and "Загружено 4 файла" in out["toast"][1]
    assert "Уже в Безлимите 3 не подошло: 2" in " ".join(out["stats"].split())
    assert [out["rows"].count(kind) for kind in ("Фото", "Видео", "—")] == [1, 1, 1]


def test_autostart_switch_shows_what_the_system_says(demo):
    out = play("""
      let state = { supported: true, enabled: false, blocked: false };
      const asked = [];
      const routes = { 'GET /api/autostart': () => state, 'POST /api/autostart': (_, body) => {
        asked.push(body.enabled); return state.fail ? fail(500, 'нет прав на папку') : (state = { ...state, enabled: body.enabled, blocked: body.enabled }); } };
      const page = await open({ hash: '#/settings', status: d.status, routes });
      const box = '[data-field="opt-autostart"]';
      const look = () => [page.$(box).checked, page.text('#set-autostart-hint')];
      out.off = look();
      await page.click(box);
      out.on = look();
      state = { ...state, fail: true };
      await page.click(box);
      out.failed = [...look(), page.toast()];
      out.asked = asked;
      state = { supported: false, enabled: false, blocked: false };
      await page.go('#/home');
      await page.go('#/settings');
      out.unsupported = page.text('#set-autostart');
    """, status=demo("done"))
    assert out["off"] == [False, ""]
    # Ярлык создан, но в Диспетчере задач автозагрузка выключена: переключатель один этого не исправит
    assert out["on"][0] is True and "в Диспетчере задач" in out["on"][1]
    assert out["failed"][0] is True and out["failed"][2] == "нет прав на папку"  # не вышло — переключатель вернулся
    assert out["asked"] == [True, False]
    assert out["unsupported"] == ""


# ── «Подробнее»: списки, журнал, просмотр фото ──

def file_row(i: int, status: str, source: str = "disk") -> dict:
    name = f"IMG_{i}.jpg"
    root = "disk:/Фото" if source == "disk" else "/photounlim"
    return {"path": f"{root}/{name}", "display_path": f"/Фото/{name}", "name": name, "dir": "/Фото", "size": 1000,
            "state": status, "state_label": status, "reason": "", "local_path": "x", "downloaded_at": None,
            "preview": False, "trashed": False, "ignored": False, "gone": False}


PROBLEMS = {"items": [file_row(2, "failed")], "reasons": {"Яндекс отказал": 1}, "total": 1, "failed": 1}
FOLDERS = {"path": "disk:/", "complete": 0, "total": 1, "here": None, "more": 0, "folders": [
    {"path": "disk:/Отпуск", "name": "Отпуск", "files": 9, "done": 4, "waiting": 5, "deferred": 0, "failed": 0, "excluded": 0,
     "bytes": 9, "bytes_done": 4, "complete": False, "has_sub": True, "on_disk": True}]}


def file_list(status: str, *rows: dict) -> dict:
    return {"ok": True, "status": status, "counts": {"all": 9, "downloaded": 4, "not_downloaded": 5}, "total": len(rows),
            "page": 1, "pages": 1, "limit": 100, "items": list(rows)}


def test_details_lists_recover_from_an_error_and_do_not_pile_up(demo):
    out = play("""
      const names = Object.keys(d.lists);
      const routes = (make) => Object.fromEntries(names.map((name) => [name, make(name)]));
      // Программа один раз ответила ошибкой: списки загрузятся сами, без ухода с экрана
      let broken = true;
      const calm = await open({ hash: '#/details/disk', status: d.done, routes: routes((name) => () => (broken ? fail(500) : d.lists[name])) });
      const shown = () => ['#det-files-body', '#det-problems', '#det-folders'].map(calm.text);
      out.error = shown();
      broken = false;
      await calm.tick(40000);
      out.after = shown();

      // Список готовится дольше, чем приходит статус, а счётчики растут: второй запрос не уходит, пока нет ответа
      const answers = routes(slow);
      const busy = await open({ hash: '#/details/disk', status: d.running, routes: answers });
      const pass = async (sec) => {
        for (let i = 0; i < sec / 1.5; i += 1) { busy.status.rescue.sources.disk.files.done += 1; await busy.tick(1500); }
        return names.map(busy.count);
      };
      out.unanswered = await pass(90);
      for (const name of names) answers[name].answer(d.lists[name]);
      out.soon = await pass(15);
      out.later = await pass(18);
    """, done=demo("done"), running=demo("downloading"), lists={
        "GET /api/disk/files": file_list("not_downloaded", file_row(1, "queued")),
        "GET /api/disk/failed": PROBLEMS, "GET /api/disk/folder_progress": FOLDERS})
    for text, name in zip(out["error"], ("IMG_1.jpg", "IMG_2.jpg", "Отпуск"), strict=True):
        assert "Ошибка 500" in text and name not in text
    for text, name in zip(out["after"], ("IMG_1.jpg", "IMG_2.jpg", "Отпуск"), strict=True):
        assert name in text and "Ошибка" not in text
    assert (out["unanswered"], out["soon"], out["later"]) == ([1, 1, 1], [1, 1, 1], [2, 2, 2])


def test_link_files_recover_from_an_error_and_do_not_pile_up(demo):
    status = demo("downloading")
    link = {"id": 7, "name": "Альбом", "kind": "dir", "state": "downloading", "status_text": "качается", "listed_at": 1,
            "files": {"total": 500, "done": 10}, "bytes": {}}
    status["links"] = {"running": True, "state": "running", "folder": "D:/x", "items": [link]}
    out = play("""
      const files = slow();
      const page = await open({ hash: '#/links', status: d.status, routes: { 'GET /api/links/files': files } });
      page.App.actions['links-files']({ dataset: { id: '7', name: 'Альбом' } });
      const pass = async (sec) => {
        for (let i = 0; i < sec / 1.5; i += 1) { page.status.links.items[0].files.done += 1; await page.tick(1500); }
        return page.count('GET /api/links/files');
      };
      out.unanswered = await pass(60);
      files.answer(fail(500));
      await page.tick();
      out.error = page.text('#links-files-body');
      page.routes['GET /api/links/files'] = () => d.files;
      await page.tick(20000);
      out.after = page.text('#links-files-body');
      page.routes['GET /api/links/files'] = files;
      await page.click('#links-files-tabs [data-status="downloaded"]');
      out.waiting = page.text('#links-files-body');
    """, status=status, files=file_list("not_downloaded", file_row(1, "queued")))
    assert out["unanswered"] == 1
    assert "Ошибка 500" in out["error"] and "IMG_1.jpg" in out["after"]
    assert out["waiting"] == "Загружаю…"  # а не нескачанные файлы под «Скачанные»


def test_unlim_list_keeps_the_viewer_open_and_never_mixes_filters(demo):
    # Под «Скачанные» стояли нескачанные файлы с галочками для Корзины, а открытое фото закрывалось само
    out = play("""
      const lists = slow();
      const page = await open({ hash: '#/details/unlim', status: d.status, routes: { 'GET /api/unlim/files': lists,
        'GET /api/unlim/clean': () => ({ ok: true, ready: 2, ready_bytes: 1, trashed: 0, trashed_bytes: 0 }) } });
      lists.answer(d.queued);
      await page.tick();
      out.before = page.text('#det-files-body');
      await page.click('#det-files-tabs [data-status="downloaded"]');
      out.waiting = [page.text('#det-files-body'), page.text('#det-clean-bar')];
      lists.answer(d.ready);
      await page.tick();
      out.shown = [page.text('#det-files-body'), page.text('#det-clean-bar')];

      await page.click('[data-action="gallery-open"][data-index="1"]');
      const asked = page.count('GET /api/unlim/files');
      page.routes['GET /api/unlim/files'] = () => d.other;
      for (let i = 0; i < 60; i += 1) { page.status.rescue.sources.unlim.files.done += 1; await page.tick(1500); }
      out.viewer = page.text('#det-viewer-cap');
      out.askedOpen = page.count('GET /api/unlim/files') - asked;
      await page.key('Escape');
      page.status.rescue.sources.unlim.files.done += 1;
      await page.tick(1500);
      out.askedClosed = page.count('GET /api/unlim/files') - asked;
    """, status=demo("downloading"), queued=file_list("not_downloaded", file_row(1, "queued", "unlim")),
        ready=file_list("downloaded", file_row(2, "downloaded", "unlim"), file_row(3, "downloaded", "unlim")),
        other=file_list("downloaded", file_row(8, "downloaded", "unlim")))
    assert "IMG_1.jpg" in out["before"]
    assert out["waiting"][0] == "Загружаю…" and "Отметить все" not in out["waiting"][1]
    assert "IMG_2.jpg" in out["shown"][0] and "IMG_1.jpg" not in out["shown"][0] and "Отметить все" in out["shown"][1]
    assert "IMG_3.jpg" in out["viewer"]
    assert (out["askedOpen"], out["askedClosed"]) == (0, 1)


def test_unlim_cleanup_offers_to_replace_damaged_copies(demo):
    # Чистка нашла копии, которые не совпали с оригиналом: их не трогает и предлагает скачать заново
    summary = {"trashed": 3, "trashed_bytes": 4096, "failed": 0, "skipped": {"md5": 2, "changed": 1, "unreadable": 1}}
    status = demo("done")
    status["pipeline"] = {"running": False}
    status["tasks"]["unlim_collect"] = {
        "kind": "unlim_clean", "running": True, "finished_at": None, "exit_code": None, "was_stopped": False,
        "log_tail": ['clean_progress | {"stage": "list", "found": 1200}']}
    out = play("""
      const asked = [];
      const page = await open({ hash: '#/details/unlim', status: d.status, routes: {
        'GET /api/unlim/clean': () => ({ ok: true, ready: 5, ready_bytes: 9, trashed: 3, trashed_bytes: 4096 }),
        'POST /api/verify/requeue': (q, body) => { asked.push(body); return { ok: true, count: 2, moved: 2, kept: 0 }; } } });
      out.running = page.text('#det-clean');
      Object.assign(page.status.tasks.unlim_collect, { running: false, finished_at: 7, exit_code: 0, log_tail: [`clean_summary | ${JSON.stringify(d.summary)}`] });
      await page.tick(1500);
      out.result = page.text('#det-clean');
      await page.click('#det-clean [data-action="verify-requeue"]');
      out.dialog = page.text('#dialog-root');
      await page.click('[data-dialog-answer="1"]');
      await page.tick(1500);
      out.asked = asked;
      out.after = page.text('#det-clean');
    """, status=status, summary=summary)
    assert "Сначала читаю свежий список Безлимита: 1 200 файлов" in out["running"]
    assert "2 файла — копия на компьютере не совпала с оригиналом" in out["result"]
    assert "Заменить повреждённые (2)" in out["result"] and "Скачать сейчас" not in out["result"]
    assert "Заменить повреждённые: 2 файла?" in out["dialog"] and "«_заменённые»" in out["dialog"]
    assert [(a["source"], a["what"]) for a in out["asked"]] == [("unlim", "damaged")]
    assert "2 файла снова в очереди" in out["after"] and "Скачать сейчас" in out["after"]
    assert "Заменить повреждённые" not in out["after"]


def test_log_selection_and_the_chosen_counter(demo):
    # Журнал выделяют, чтобы скопировать: новая строка не сбрасывает выделение. «Выбрано 500» не открывает «Все 800»
    status = demo("downloading")
    status["tasks"]["disk"] = {"kind": "disk_download", "running": True, "finished_at": None, "exit_code": None,
                               "was_stopped": False, "log_tail": ["12:00:01  первая строка"]}
    out = play("""
      const page = await open({ hash: '#/details/disk', status: d.status });
      const counter = () => page.$$('#det-counters .counter')[0].dataset.action || 'просто число';
      out.counterAll = counter();
      page.status.rescue.sources.disk.files.excluded = 300;
      const log = page.$('#det-log');
      page.$('#det-log-box').open = true;
      await page.tick(1500);
      out.counterPart = counter();
      page.selection = { isCollapsed: false, anchorNode: log };
      page.status.tasks.disk.log_tail.push('12:00:02  вторая строка');
      await page.tick(1500);
      out.copying = log.textContent;
      page.selection = null;
      await page.tick(1500);
      out.after = log.textContent;
    """, status=with_files(status, excluded=0))
    assert "первая строка" in out["copying"] and "вторая строка" not in out["copying"]
    assert "вторая строка" in out["after"]
    assert (out["counterAll"], out["counterPart"]) == ("files-filter", "просто число")


# ── «По людям»: набранное не пропадает, ошибки видны ──

PEOPLE = """
      const people = Array.from({ length: 250 }, (_, i) => ({ id: i + 1, name: '', is_named: false, media_count: 3, face_count: 250 - i }));
      const pairs = [[1, 2], [3, 4]].map(([a, b]) => ({ person_a_id: a, person_b_id: b, score: 0.8, boundary_sim: 0.7 }));
      const sent = [];
      const rename = (id) => (q, body) => { sent.push(body); Object.assign(people[id - 1], body); return { ok: true }; };
      const routes = { 'GET /api/people/status': () => d.people, 'GET /api/people/persons': () => ({ items: people }),
        'GET /api/people/age-bridges': () => ({ items: pairs }), 'GET /api/people/runs': () => ({ items: [] }),
        'PATCH /api/people/persons/1': rename(1), 'PATCH /api/people/persons/3': rename(3) };
      const page = await open({ hash: '#/people', status: d.status, routes });
      const card = (id, sel) => `.ppl-card[data-person-id="${id}"] ${sel}`;
      const refresh = async () => { page.App.People.refreshStudio(); await page.tick(); };
      await page.click('#ppl-tab-2');
"""


@pytest.fixture
def people(client, demo):
    return {"status": demo("done"), "people": client.get("/api/people/status").json()}


def test_faces_wall_keeps_typed_names_focus_and_selection(people):
    out = play(PEOPLE + """
      out.cards = page.$$('.ppl-card').length;
      out.more = page.text('[data-action="ppl-wall-more"]');
      await page.type(card(1, '.ppl-name-input'), 'Маша');
      await page.click(card(3, '[data-action="ppl-toggle-ignore"]'));  // стена рисуется заново
      out.typed = page.$(card(1, '.ppl-name-input')).value;
      await page.type(card(5, '.ppl-birth-input'), '2015');
      await refresh();
      const now = page.doc.activeElement;
      out.focus = [now.className, now.value, (now.closest('.ppl-card') || { dataset: {} }).dataset.personId];

      await page.click(card(1, '[data-action="ppl-save-person"]'));
      out.saved = people[0].name;
      people[0].name = '';  // отменили сохранение: старое набранное не возвращается
      await refresh();
      out.undone = page.$(card(1, '.ppl-name-input')).value;

      // «Не лицо» убирает одно лицо, а отмеченные и имя нового профиля остаются
      let faces = [11, 12, 13].map((id) => ({ id, media_id: id, rel_path: `${id}.jpg` }));
      routes['GET /api/people/persons/1/faces'] = () => ({ person: people[0], items: faces });
      routes['POST /api/people/faces/13/reject'] = () => { faces = faces.slice(0, 2); return { ok: true }; };
      await page.click(card(1, '[data-action="ppl-open-inspector"]'));
      await page.click('[data-action="ppl-insp-toggle-face"][data-face-id="11"]');
      await page.type('#ppl-insp-split-name', 'Петя');
      await page.click('[data-action="ppl-reject-face"][data-face-id="13"]');
      out.faces = [page.$$('.ppl-face-tile').length, page.$$('.ppl-face-tile.selected').length, page.$('#ppl-insp-split-name').value];
    """, **people)
    assert out["cards"] == 200 and "Показать ещё 50" in out["more"]
    assert out["typed"] == "Маша" and out["saved"] == "Маша" and out["undone"] == ""
    assert out["focus"] == ["ppl-birth-input", "2015", "5"]
    assert out["faces"] == [2, 1, "Петя"]


def test_pair_name_survives_a_refresh(people):
    # Пока человек набирал общее имя, список пар обновился: имя пропадало, а на экране вставала другая пара
    out = play(PEOPLE + """
      await page.click('#ppl-subtab-bridges');
      await page.type('#ppl-bridge-name', 'Катя');
      await page.type('#ppl-bridge-birth', '2012');
      pairs.unshift({ person_a_id: 8, person_b_id: 9, score: 0.9, boundary_sim: 0.9 });
      await refresh();
      out.pair = page.text('#ppl-bridge-counter');
      out.typed = [page.$('#ppl-bridge-name').value, page.$('#ppl-bridge-birth').value];
      await page.click('#ppl-bridge-skip-btn');
      out.next = page.$('#ppl-bridge-name').value;
      await page.click('#ppl-bridge-skip-btn');
      await page.click('#ppl-bridge-skip-btn');
      routes['POST /api/people/age-bridges/decision'] = (q, body) => { sent.push(body); pairs.splice(1, 1); return { ok: true }; };
      await page.click('#ppl-bridge-yes-btn');
      out.sent = sent;
      out.left = page.text('#ppl-bridge-counter');
    """, **people)
    assert out["pair"] == "Пара 2 из 3" and out["typed"] == ["Катя", "2012"]
    assert out["next"] == ""
    assert out["sent"] == [{"person_a_id": 1, "person_b_id": 2, "decision": "merge", "merged_name": "Катя", "birth_year": 2012}]
    assert out["left"] == "Пара 2 из 2"


def test_partly_failed_merge_is_explained_and_can_be_repeated(people):
    # Сообщение об ошибке одного профиля тут же закрывалось строкой «Объединено профилей»
    out = play(PEOPLE + """
      routes['POST /api/people/persons/merge'] = (q, body) => {
        if (body.source_person_id === 3) return fail(503, 'База занята');
        people.splice(people.findIndex((p) => p.id === body.source_person_id), 1);
        return { ok: true };
      };
      for (const id of [1, 2, 3]) await page.click(card(id, '.ppl-card-check'));
      await page.click('#ppl-merge-btn');
      out.toast = page.toast();
      out.kind = page.$('#toast').className;
      out.still = page.$$('.ppl-card.selected').map((c) => c.dataset.personId);
      routes['POST /api/people/persons/merge'] = () => ({ ok: true });
      await page.click('#ppl-merge-btn');
      out.again = page.toast();
    """, **people)
    assert "Объединено профилей: 2" in out["toast"] and "Не удалось объединить: 1. База занята" in out["toast"]
    assert out["kind"] == "err" and out["still"] == ["1", "3"]
    assert "Объединено профилей: 2" in out["again"] and "Не удалось" not in out["again"]


def test_failed_people_lists_are_not_shown_as_empty(people):
    # Ошибка списка выглядела как «Профилей пока нет — запустите поиск», журнал навсегда оставался «Загрузка…»
    out = play(PEOPLE + """
      routes['GET /api/people/persons'] = () => fail(500);
      routes['GET /api/people/runs'] = () => fail(500);
      people.length = 0;
      const fresh = await open({ hash: '#/people', status: d.status, routes });
      await fresh.click('#ppl-tab-2');
      out.wall = fresh.text('#ppl-wall-empty');
      await fresh.click('#ppl-tab-4');
      out.runs = fresh.text('#ppl-runs-tbody');
      routes['GET /api/people/runs'] = () => ({ items: [] });
      await fresh.click('#ppl-runs-refresh-btn');
      out.runsAfter = fresh.text('#ppl-runs-tbody');
    """, **people)
    assert "Не получилось загрузить список людей" in out["wall"] and "запустите поиск" not in out["wall"]
    assert "Журнал не загрузился" in out["runs"] and "«Обновить»" in out["runs"]
    assert "ещё не было" in out["runsAfter"]


def test_plan_is_dropped_only_when_rules_changed_while_it_was_counted(people):
    out = play(PEOPLE + """
      const plan = slow();
      // Как настоящий сервер: сохраняет правила, а путь приводит к виду Windows
      routes['POST /api/people/settings'] = (q, body) => {
        Object.assign(d.people.config, body, { target_dir: body.target_dir.replace(/\\//g, '\\\\') });
        return { ok: true, config: d.people.config };
      };
      routes['POST /api/people/plan/preview'] = plan;
      const ready = { ok: true, total_ops: 42, items: [], categories: {}, tree: [] };
      await page.type('#ppl-src', 'D:/Фото');
      await page.click('#ppl-tab-3');
      await page.type('#ppl-dst', 'D:/Люди');
      const button = page.$('#ppl-preview-btn');
      out.button = page.text('#ppl-preview-btn');
      await page.click(button);
      page.$('#ppl-opt-mode').value = 'copy';
      page.$('#ppl-opt-mode').dispatchEvent({ type: 'change', bubbles: true });
      plan.answer(ready);
      await page.tick();
      out.stale = [page.toast(), page.text('#ppl-badge-3')];
      // Долгий счёт без правок: папка в поле не пропадает (раньше возвращалась прошлая), план принимается
      await page.type('#ppl-dst', 'D:/Семья');
      await page.click(button);
      out.field = [];
      for (let i = 0; i < 8; i += 1) { await page.tick(1500); out.field.push(page.$('#ppl-dst').value); }
      plan.answer(ready);
      await page.tick();
      out.fresh = page.text('#ppl-badge-3');
    """, **people)
    assert "вы поменяли правила" in out["stale"][0] and out["stale"][1] == ""
    named = out["stale"][0].partition("«")[2].partition("»")[0]
    assert named and out["button"].startswith(named)  # в подсказке — настоящее название кнопки
    assert set(out["field"]) == {"D:\\Семья"}
    assert out["fresh"] == "42"


# ── Ядро: адреса, ответы программы, настройка ──

def test_program_failure_does_not_blame_the_key(demo):
    # Программа ответила ошибкой 500, а человек читал «Ключ не подошёл» и получал новый
    out = play("""
      const page = await open({ hash: '#/settings', status: d.status, routes: { 'POST /api/config/token/check': () => fail(500) } });
      await page.click('[data-action="toggle-form"][data-form-kind="token"]');
      await page.type('[data-field="token-input"]', 'y0_good');
      await page.click('[data-action="token-save"]');
      out.crash = page.toast();
      page.routes['POST /api/config/token/check'] = () => ({ ok: false, msg: 'Яндекс не принял ключ' });
      await page.click('[data-action="token-save"]');
      out.bad = page.toast();
      out.saved = page.count('POST /api/config/token');
    """, status=demo("done"))
    assert "Ключ не подошёл" not in out["crash"] and "Ошибка 500" in out["crash"]
    assert "Ключ не подошёл" in out["bad"] and out["saved"] == 0


def test_hung_program_and_strange_addresses(demo):
    out = play("""
      // Программа зависла: ответа нет, а страница и дальше показывала «Файлы скачиваются»
      const page = await open({ status: d.status });
      const hung = slow();
      page.routes['GET /api/status'] = hung;
      await page.tick(60000);
      out.hung = page.text('#home-headline');
      hung.answer(d.status);
      await page.tick();
      out.back = page.text('#home-headline');
      // Адрес, совпавший со служебным именем, открывал пустую страницу
      const odd = await open({ hash: '#/constructor', status: d.status });
      out.odd = [odd.App.state.route, odd.text('#home-headline')];
    """, status=demo("downloading"))
    assert out["hung"] == "Программа не отвечает"
    assert out["back"] == out["odd"][1] != "" and out["odd"][0] == "home"


def test_setup_opened_by_address_waits_for_the_first_status(demo):
    # F5 на втором шаге: пока статуса нет, шаги считались несделанными, и человек вводил ключ заново
    status = demo("ready")
    status["config"]["download_dir_set"] = False
    out = play("""
      const first = slow();
      const page = await open({ hash: '#/setup', routes: { 'GET /api/status': first } });
      first.answer(d.status);
      await page.tick();
      out.step = page.text('#setup-step');
      out.done = page.$$('#setup-stepper .done').length;
    """, status=status)
    assert "Шаг 2. Папка для файлов" in out["step"] and out["done"] >= 1


# ── «Нас поддерживают»: честно, откуда список ──

def test_supporters_say_where_the_list_came_from(demo, monkeypatch, tmp_path):
    local = tmp_path / "supporters.json"
    local.write_text(json.dumps({"updated": "2026-03-01", "supporters": [{"name": "Местный"}]}), encoding="utf-8")
    monkeypatch.setattr(supporters, "LOCAL_FILE", local)
    monkeypatch.setattr(supporters, "_cache", None)
    remote = [supporters.normalize({"updated": "2026-03-10", "supporters": [{"name": "С GitHub"}]}), None]
    monkeypatch.setattr(supporters, "fetch_remote", lambda url=None: remote.pop(0) if remote else None)
    monkeypatch.setattr(supporters.time, "time", lambda: 1_773_133_200.0)
    fresh = supporters.get_supporters(now=0)
    stale = supporters.get_supporters(now=supporters.CACHE_SEC + 1)
    monkeypatch.setattr(supporters, "_cache", None)
    bundled = supporters.get_supporters(now=0)
    assert (fresh["stale"], stale["stale"], bundled["stale"]) == (False, True, True)
    assert stale["received_at"] == fresh["received_at"] == 1_773_133_200 and bundled["received_at"] is None

    out = play("""
      for (const name of ['fresh', 'stale', 'bundled']) {
        const page = await open({ hash: '#/support', status: d.status, now: 1773133200000 + 40 * 60000,
          routes: { 'GET /api/supporters': () => ({ ok: true, people: 1, top: [], ...d[name] }) } });
        await page.click('#support-refresh');
        out[name] = [page.toast(), page.$('#toast').className];
      }
    """, status=demo("done"), fresh=fresh, stale=stale, bundled=bundled)
    assert out["fresh"] == ["Список поддержавших обновлён", "ok"]
    assert out["stale"] == ["GitHub не ответил — показан прежний список, получен 40 мин назад", "warn"]
    assert out["bundled"][0].startswith("GitHub не ответил — показан список из программы, обновлён") and out["bundled"][1] == "warn"
