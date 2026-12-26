"""先生画面の参加と案内をDOM境界で確認する。"""

from tests.teacher_page import run_teacher_script


def test_teacher_preserves_qr_and_url_on_transient_poll_error_and_recovers():
    run_teacher_script([
        {"status": 200, "body": {
            "code": "4831", "teacher_code": "064831", "join_url": "http://10.53.64.130:8000/?code=4831",
        }},
        {"status": 503, "body": {"detail": "接続先が消失しました。再起動してください。"}},
        {"status": 200, "body": {
            "code": "4831", "teacher_code": "064831", "join_url": "http://10.53.64.130:8000/?code=4831",
        }},
    ], r'''
  elements.get("page-error").textContent = "別の先生タブに接続を引き継ぎました。";
  elements.get("page-error").hidden = false;
  await sandbox.refreshJoinInfo();
  assert.equal(elements.get("page-error").hidden, false);
  assert.equal(elements.get("qr").textContent, "http://10.53.64.130:8000/?code=4831");
  assert.equal(elements.get("join-url").textContent, elements.get("qr").textContent);
  assert.equal(elements.get("join-code").textContent, "4831");
  assert.equal(elements.get("join-code-live").textContent, "4831");
  await sandbox.refreshJoinInfo();
  assert.equal(elements.get("qr").textContent, "http://10.53.64.130:8000/?code=4831");
  assert.equal(elements.get("join-url").textContent, "http://10.53.64.130:8000/?code=4831");
  assert.equal(elements.get("join-code").textContent, "4831");
  assert.equal(elements.get("join-code-live").textContent, "4831");
  assert.equal(elements.get("local-teacher-code-panel").hidden, false);
  assert.equal(elements.get("network-error").hidden, false);
  assert.match(elements.get("network-error").textContent, /再起動/);
  await sandbox.refreshJoinInfo();
  assert.equal(elements.get("network-error").hidden, true);
  assert.equal(elements.get("join-code").textContent, "4831");
''')


def test_remote_teacher_refreshes_student_qr_only_after_join_and_keeps_it_on_503():
    run_teacher_script([
        {"status": 200, "body": {"student_url": "http://192.168.5.25:18080/"}},
        {"status": 503, "body": {"detail": "ネットワーク確認中"}},
        {"status": 200, "body": {"student_url": "http://192.168.5.31:18080/"}},
        {"status": 200, "body": {"student_url": "http://192.168.5.42:18080/"}},
    ], r'''
  await sandbox.init();
  function checkGuide(url) {
    assert.equal(elements.get("qr").textContent, url);
    assert.equal(elements.get("join-url").textContent, url);
  }
  checkGuide("");
  elements.get("teacher-code").value = "064831";
  elements.get("teacher-join-form").dispatchEvent(new Event("submit", {cancelable: true}));
  const socket = sockets[0];
  socket.dispatchEvent(new Event("open"));
  const original = "http://192.168.5.25:18080/?code=0831";
  socket.emit({type: "joined", session_state: "live", join_code: "0831", join_url: original});
  checkGuide(original);
  await sandbox.refreshJoinInfo();
  checkGuide(original);
  assert.equal(elements.get("network-error").hidden, false);
  await sandbox.refreshJoinInfo();
  checkGuide("http://192.168.5.31:18080/?code=0831");
  assert.equal(elements.get("join-code-live").textContent, "0831");
  assert.equal(elements.get("network-error").hidden, true);
  socket.close();
  await sandbox.refreshJoinInfo();
  checkGuide("http://192.168.5.31:18080/?code=0831");
''')


def test_remote_teacher_keeps_unchanged_guide_nodes_and_updates_after_rejoin():
    initial = {"status": 200, "body": {"student_url": "http://classroom.test:18080/"}}
    moved = {"status": 200, "body": {"student_url": "http://new.test:18080/"}}
    run_teacher_script([initial, initial, initial, moved, moved, moved], r'''
  await sandbox.init();
  elements.get("teacher-code").value = "064831";
  elements.get("teacher-join-form").dispatchEvent(new Event("submit", {cancelable: true}));
  const socket = sockets[0];
  socket.dispatchEvent(new Event("open"));
  socket.emit({type: "joined", session_state: "live", join_code: "0831",
    join_url: "http://classroom.test:18080/?code=0831"});
  const writes = [];
  for (const id of ["join-code", "join-code-live", "join-url", "qr"]) {
    const el = elements.get(id);
    let value = el.textContent;
    Object.defineProperty(el, "textContent", {
      get() { return value; },
      set(text) { writes.push(id); value = text; }
    });
  }
  await sandbox.refreshJoinInfo();
  await sandbox.refreshJoinInfo();
  assert.deepEqual(writes, []);
  await sandbox.refreshJoinInfo();
  assert.equal(elements.get("qr").textContent, "http://new.test:18080/?code=0831");
  assert.equal(elements.get("join-url").textContent, elements.get("qr").textContent);
  writes.length = 0;
  await sandbox.refreshJoinInfo();
  assert.deepEqual(writes, []);
  socket.emit({type: "joined", session_state: "live", join_code: "0921"});
  await sandbox.refreshJoinInfo();
  assert.equal(elements.get("qr").textContent, "http://new.test:18080/?code=0921");
  assert.equal(elements.get("join-code-live").textContent, "0921");
''')


def test_teacher_init_retries_when_initial_teacher_info_fails():
    run_teacher_script([
        {"status": 503, "body": {"detail": "ネットワーク確認中"}},
        {"status": 200, "body": {
            "code": "4831", "teacher_code": "064831", "join_url": "http://10.53.64.130:8000/?code=4831",
        }},
    ], r'''
  await sandbox.init();
  assert.equal(elements.get("network-error").hidden, false);
  assert.equal(sockets.length, 0);
  const retry = timers.find(timer => timer.delay === 2000);
  assert.ok(retry, "expected 2000ms startup retry timer");
  await retry.fn();
  assert.equal(elements.get("network-error").hidden, true);
  assert.equal(elements.get("join-code").textContent, "4831");
  assert.equal(elements.get("qr").textContent, "http://10.53.64.130:8000/?code=4831");
  assert.equal(sockets.length, 1);
  assert.ok(timers.some(timer => timer.delay === 5000), "expected 5000ms poll timer after recovery");
  // Controls were bound unconditionally in init() even though first fetch failed
  const toggle = elements.get("toggle-local-teacher-code");
  toggle.dispatchEvent(new Event("click"));
  assert.equal(elements.get("local-teacher-code").textContent, "064831");
''')


def test_local_teacher_code_is_masked_and_can_be_revealed():
    run_teacher_script([
        {"status": 200, "body": {
            "code": "4831", "teacher_code": "064831", "join_url": "http://lan.test/?code=4831",
        }},
        {"status": 200, "body": {"code": "4831", "join_url": "http://lan.test/?code=4831"}},
    ], r'''
  await sandbox.init();
  const panel = elements.get("local-teacher-code-panel");
  const display = elements.get("local-teacher-code");
  const toggle = elements.get("toggle-local-teacher-code");
  assert.equal(panel.hidden, false);
  assert.equal(display.textContent, "••••••");
  toggle.dispatchEvent(new Event("click"));
  assert.equal(display.textContent, "064831");
  toggle.dispatchEvent(new Event("click"));
  assert.equal(display.textContent, "••••••");
  toggle.dispatchEvent(new Event("click"));
  await sandbox.refreshJoinInfo();
  assert.equal(panel.hidden, true);
  assert.equal(display.textContent, "••••••");
''')


def test_other_device_can_retry_teacher_join_without_losing_student_qr():
    run_teacher_script([
        {"status": 200, "body": {"code": "4831", "join_url": "http://lan.test/?code=4831"}},
    ], r'''
  await sandbox.init();
  const form = elements.get("teacher-join-form");
  const input = elements.get("teacher-code");
  const error = elements.get("teacher-join-error");
  assert.equal(form.hidden, false);
  assert.equal(elements.get("local-teacher-code-panel").hidden, true);
  assert.equal(sockets.length, 0);
  for (const [code, reason, message] of [
    ["000000", "bad_code", /先生コードが違います/],
    ["000001", "rate_limited", /一時的に制限/],
  ]) {
    input.value = code;
    form.dispatchEvent(new Event("submit", {cancelable: true}));
    const socket = sockets.at(-1);
    socket.dispatchEvent(new Event("open"));
    assert.deepEqual(sent.at(-1), {type: "join", role: "teacher", code});
    socket.emit({type: "join_rejected", reason});
    assert.equal(form.hidden, false);
    assert.equal(input.disabled, false);
    assert.equal(error.hidden, false);
    assert.match(error.textContent, message);
  }
  input.value = "064831";
  form.dispatchEvent(new Event("submit", {cancelable: true}));
  const socket = sockets.at(-1);
  socket.dispatchEvent(new Event("open"));
  assert.deepEqual(sent.at(-1), {type: "join", role: "teacher", code: "064831"});
  socket.emit({type: "joined", session_state: "idle"});
  assert.equal(form.hidden, true);
  assert.equal(elements.get("qr").textContent, "http://lan.test/?code=4831");
  assert.equal(elements.get("join-code").textContent, "4831");
''')


def test_teacher_reconnects_with_the_accepted_code_after_join_info_changes():
    run_teacher_script([
        {"status": 200, "body": {
            "code": "4831", "teacher_code": "064831", "join_url": "http://lan.test/?code=4831",
        }},
        {"status": 200, "body": {
            "code": "4832", "teacher_code": "106483", "join_url": "http://lan.test/?code=4832",
        }},
    ], r'''
  await sandbox.init();
  const first = sockets[0];
  first.dispatchEvent(new Event("open"));
  first.emit({type: "joined", session_state: "idle"});
  await timers.shift().fn();
  assert.equal(elements.get("join-code").textContent, "4832");
  assert.equal(elements.get("join-code-live").textContent, "4832");
  assert.equal(elements.get("join-url").textContent, "http://lan.test/?code=4832");
  assert.equal(elements.get("teacher-code").value, "");
  first.close();
  timers.find(timer => timer.delay === 2000).fn();
  const second = sockets[1];
  second.dispatchEvent(new Event("open"));
  assert.deepEqual(sent, Array(2).fill({type: "join", role: "teacher", code: "064831"}));
  second.emit({type: "join_rejected", reason: "bad_code"});
  assert.equal(elements.get("teacher-join-form").hidden, false);
  assert.match(elements.get("teacher-join-error").textContent, /先生コードが違います/);
  assert.equal(elements.get("start-btn").disabled, true);
  assert.equal(timers.filter(timer => timer.delay === 2000).length, 1);
''')
