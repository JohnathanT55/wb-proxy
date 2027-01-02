import os
import re
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_HTML = REPO_ROOT / "app" / "dashboard.html"


class _ScriptExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self._in_script = False
        self._skip_script = False
        self._buf = []
        self._start_line = 0
        self.blocks = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "script":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            script_type = attr_map.get("type", "").strip().lower()
            has_src = "src" in attr_map and bool(attr_map["src"].strip())
            self._in_script = True
            self._skip_script = has_src or (
                bool(script_type)
                and script_type not in ("text/javascript", "application/javascript", "module")
            )
            self._buf = []
            self._start_line = self.getpos()[0]

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self._in_script:
            if not self._skip_script:
                self.blocks.append((self._start_line, "".join(self._buf)))
            self._in_script = False
            self._skip_script = False
            self._buf = []

    def handle_data(self, data):
        if self._in_script and not self._skip_script:
            self._buf.append(data)


def _find_working_node():
    candidates = []
    primary = shutil.which("node")
    if primary:
        candidates.append(primary)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        for name in ("node.exe", "node"):
            cand = os.path.join(entry, name)
            if os.path.isfile(cand) and cand not in candidates:
                candidates.append(cand)
    for cand in candidates:
        try:
            proc = subprocess.run(
                [cand, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                return cand
        except OSError:
            continue
    return None


class TestV240DashboardUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = DASHBOARD_HTML.read_text(encoding="utf-8")

    def test_all_script_blocks_pass_node_syntax_check(self):
        node_bin = _find_working_node()
        self.assertIsNotNone(node_bin, "A working node executable is required to validate <script> blocks")

        parser = _ScriptExtractor()
        parser.feed(self.html)
        parser.close()
        self.assertGreater(len(parser.blocks), 0, "Expected at least one inline <script> block")

        for idx, (start_line, code) in enumerate(parser.blocks, 1):
            if not code.strip():
                continue
            proc = subprocess.run(
                [node_bin, "--check", "-"],
                input=code.encode("utf-8"),
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=(
                    f"<script> block #{idx} starting at line {start_line} failed `node --check -`:\n"
                    f"{proc.stderr.decode('utf-8', 'replace')}"
                ),
            )

    def test_poll_login_race_guard_symbols_and_structure(self):
        for symbol in (
            "_loginPollGen",
            "_loginPollInFlight",
            "_loginPollDoneStates",
            "_LOGIN_POLL_DONE_TTL_MS",
            "async function pollLogin(",
        ):
            self.assertIn(symbol, self.html, msg=f"Missing login poll race guard symbol: {symbol}")

        # Verify 60-second dedup TTL is configured
        self.assertRegex(
            self.html,
            r"_LOGIN_POLL_DONE_TTL_MS\s*=\s*60000\b",
            msg="Expected 60s (60000 ms) TTL for _loginPollDoneStates",
        )

        # Verify _loginPollInFlight is cleared in a finally block inside pollLogin
        poll_match = re.search(
            r"async function pollLogin\b.*?\n\}\n",
            self.html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(poll_match, "Could not locate pollLogin function body")
        poll_body = poll_match.group(0)
        self.assertIn("if(_loginPollInFlight) return;", poll_body)
        self.assertIn("_loginPollInFlight = true;", poll_body)
        self.assertRegex(
            poll_body,
            r"finally\s*\{\s*_loginPollInFlight\s*=\s*false;\s*\}",
            msg="_loginPollInFlight must be cleared cleanly in finally",
        )
        self.assertIn("_isLoginStateDone(state)", poll_body)
        self.assertIn("_markLoginStateDone(state)", poll_body)

        # Verify _loginPollGen is incremented on close and restart/start
        close_match = re.search(r"function closeLogin\s*\(\)\s*\{.*?\n\}", self.html, flags=re.DOTALL)
        self.assertIsNotNone(close_match, "Could not locate closeLogin function")
        self.assertIn("_loginPollGen++", close_match.group(0))

        start_match = re.search(
            r"async function triggerLoginForSelectedRealm\s*\(\)\s*\{.*?\n\}",
            self.html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(start_match, "Could not locate triggerLoginForSelectedRealm function")
        self.assertIn("++_loginPollGen", start_match.group(0))

    def test_poll_login_race_guard_behavior_in_node(self):
        node_bin = _find_working_node()
        self.assertIsNotNone(node_bin, "A working node executable is required for behavioral test")

        # Extract login helper block from `let loginState` through end of `pollLogin`
        block_match = re.search(
            r"(let loginState = null.*?async function pollLogin\(expectedGen\)\{.*?\n\})",
            self.html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(block_match, "Could not extract login polling JS block")
        login_js = block_match.group(1)

        harness = r"""
const assert = require('assert');
const elements = {};
global.document = {
  getElementById(id) {
    if (!elements[id]) elements[id] = { className: '', textContent: '', innerHTML: '', style: {}, classList: { add(){}, remove(){} } };
    return elements[id];
  },
  querySelector() { return { value: 'cn' }; }
};
global.window = { VIEW_REALM: 'cn' };
global.esc = s => String(s || '');
global.toast = () => {};
global.taskActive = () => false;
let loadAccountsCount = 0;
global.loadAccounts = async () => { loadAccountsCount++; };
global.offerCnTasksAfterImport = async () => {};
const cancelled = [];
global.postJSON = async (url, body) => {
  if (url === '/accounts/login/cancel') { cancelled.push(body.state); return { ok: true }; }
  return { ok: true };
};

let pollCalls = 0;
let resolvers = [];
global.getJSON = (url) => {
  pollCalls++;
  return new Promise(resolve => resolvers.push({ url, resolve }));
};

""" + login_js + r"""

(async () => {
  // 1. Overlapping ticks must NOT send concurrent requests
  loginState = 'state-abc';
  const gen1 = _loginPollGen;
  const p1 = pollLogin(gen1);
  const p2 = pollLogin(gen1);
  assert.strictEqual(pollCalls, 1, 'Expected concurrent pollLogin call to be blocked by _loginPollInFlight');
  assert.strictEqual(_loginPollInFlight, true);

  // Resolve first poll as ok -> marks state done, clears loginState, releases _loginPollInFlight in finally
  resolvers.shift().resolve({ status: 'ok', account: { nickname: 'tester', uid: 'u1', realm: 'intl' } });
  await Promise.all([p1, p2]);
  assert.strictEqual(_loginPollInFlight, false, '_loginPollInFlight must be false after finally');
  assert.strictEqual(loginState, null);
  assert.strictEqual(loadAccountsCount, 1);

  // 2. Repeated poll for the same state within 60s must be deduplicated
  loginState = 'state-abc';
  await pollLogin(_loginPollGen);
  assert.strictEqual(pollCalls, 1, 'Completed state within 60s must not trigger another poll request');

  // 3. Closing modal increments _loginPollGen and discards stale in-flight response
  loginState = 'state-xyz';
  const genBeforeClose = _loginPollGen;
  const p3 = pollLogin(genBeforeClose);
  assert.strictEqual(pollCalls, 2);
  closeLogin();
  assert.ok(_loginPollGen > genBeforeClose, 'closeLogin must increment _loginPollGen');
  resolvers.shift().resolve({ status: 'ok', account: { nickname: 'stale', uid: 'u2', realm: 'intl' } });
  await p3;
  assert.strictEqual(_loginPollInFlight, false, '_loginPollInFlight must clear even on stale response');
  assert.strictEqual(loadAccountsCount, 1, 'Stale response after closeLogin must not trigger loadAccounts');
  if (_loginCloseTimer) clearTimeout(_loginCloseTimer);
  console.log('POLL_GUARD_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""

        proc = subprocess.run(
            [node_bin, "-"],
            input=harness.encode("utf-8"),
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"Node behavioral test failed:\n{proc.stderr.decode('utf-8', 'replace')}",
        )
        self.assertIn("POLL_GUARD_OK", proc.stdout.decode("utf-8", "replace"))

    def test_activity_campaigns_button_and_handler(self):
        # Exactly one button with id="btnActivityCampaigns"
        id_matches = re.findall(r'\bid="btnActivityCampaigns"', self.html)
        self.assertEqual(len(id_matches), 1, f"Expected exactly 1 btnActivityCampaigns, found {len(id_matches)}")

        # Button sits right next to Night Task button inside 国内版每日福利
        self.assertRegex(
            self.html,
            r'id="btnRunNightTask"[^>]*>夜猫子任务</button>\s*'
            r'<button[^>]*\bid="btnActivityCampaigns"[^>]*\bonclick="runActivityCampaigns\(this\)"[^>]*>活动中心与抽奖</button>',
            msg="Expected btnActivityCampaigns right next to btnRunNightTask in 国内版每日福利",
        )

        # Handler implementation calls POST /tasks/campaigns with selected CN uid or {}
        fn_match = re.search(
            r"async function runActivityCampaigns\s*\([^)]*\)\s*\{.*?\n\}",
            self.html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(fn_match, "Missing async function runActivityCampaigns")
        fn_body = fn_match.group(0)
        self.assertIn('"/tasks/campaigns"', fn_body)
        self.assertIn("taskUidForRequest(", fn_body)
        self.assertIn("total_claimed", fn_body)
        self.assertIn("d.msg", fn_body)
        self.assertIn("btn.disabled = true", fn_body)
        self.assertIn("btn.disabled = false", fn_body)
        self.assertIn("toast(", fn_body)

    def test_activity_campaigns_behavior_in_node(self):
        node_bin = _find_working_node()
        self.assertIsNotNone(node_bin, "A working node executable is required for behavioral test")

        uid_fn_match = re.search(
            r"(function taskUidForRequest\s*\([^)]*\)\s*\{.*?\n\})",
            self.html,
            flags=re.DOTALL,
        )
        fn_match = re.search(
            r"(async function runActivityCampaigns\s*\([^)]*\)\s*\{.*?\n\})",
            self.html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(uid_fn_match, "Could not extract taskUidForRequest")
        self.assertIsNotNone(fn_match, "Could not extract runActivityCampaigns")

        harness = r"""
const assert = require('assert');
let CURRENT_GROWTH_UID = 'all';
const calls = [];
const toasts = [];
let loadAccountsCalls = 0;
let loadGrowthTasksCalls = 0;
global.loadAccounts = async () => { loadAccountsCalls++; };
global.loadGrowthTasks = async () => { loadGrowthTasksCalls++; };
global.toast = (msg, kind) => { toasts.push({ msg, kind }); };

let nextHandler = null;
global.postJSON = async (url, payload) => {
  calls.push({ url, payload });
  return nextHandler(url, payload);
};

""" + uid_fn_match.group(1) + "\n" + fn_match.group(1) + r"""

(async () => {
  const btn = { disabled: false, textContent: '活动中心与抽奖' };

  // 1. Batch mode ('all') -> sends {} and disables button while running
  nextHandler = async () => {
    assert.strictEqual(btn.disabled, true, 'Button must be disabled while request is in flight');
    return { ok: true, results: [], total_claimed: 3, msg: '活动中心完成' };
  };
  const ok1 = await runActivityCampaigns(btn);
  assert.strictEqual(ok1, true);
  assert.strictEqual(btn.disabled, false);
  assert.strictEqual(btn.textContent, '活动中心与抽奖');
  assert.strictEqual(calls[0].url, '/tasks/campaigns');
  assert.deepStrictEqual(calls[0].payload, {});
  assert.strictEqual(toasts[0].kind, 'ok');
  assert.ok(toasts[0].msg.includes('活动中心完成') && toasts[0].msg.includes('3'));

  // 2. Single CN account selected -> sends { uid }
  CURRENT_GROWTH_UID = 'cn-acct-001';
  nextHandler = async () => ({ ok: true, results: [{ uid: 'cn-acct-001' }], total_claimed: 2, msg: '已领取 2 项奖励' });
  const ok2 = await runActivityCampaigns(btn);
  assert.strictEqual(ok2, true);
  assert.deepStrictEqual(calls[1].payload, { uid: 'cn-acct-001' });
  assert.strictEqual(toasts[1].msg, '已领取 2 项奖励');

  // 3. Error path -> re-enables button and shows bad toast
  nextHandler = async () => { throw new Error('network boom'); };
  const ok3 = await runActivityCampaigns(btn);
  assert.strictEqual(ok3, false);
  assert.strictEqual(btn.disabled, false);
  assert.strictEqual(btn.textContent, '活动中心与抽奖');
  assert.strictEqual(toasts[2].kind, 'bad');
  assert.ok(toasts[2].msg.includes('network boom'));
  assert.strictEqual(loadAccountsCalls, 2);
  assert.strictEqual(loadGrowthTasksCalls, 2);
  console.log('CAMPAIGNS_UI_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""

        proc = subprocess.run(
            [node_bin, "-"],
            input=harness.encode("utf-8"),
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"Node campaigns behavioral test failed:\n{proc.stderr.decode('utf-8', 'replace')}",
        )
        self.assertIn("CAMPAIGNS_UI_OK", proc.stdout.decode("utf-8", "replace"))

    def test_no_accidental_secrets_or_personal_info_leaked(self):
        forbidden_patterns = [
            re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9_.-]+"),
            re.compile(r"/mnt/user/" + r"appdata", re.IGNORECASE),
            re.compile(r"unraid" + r"\.local", re.IGNORECASE),
            re.compile(r"ssh-config-" + r"unraid", re.IGNORECASE),
            re.compile(r"[A-Za-z0-9._%+-]+@gmail\.com", re.IGNORECASE),
            re.compile(r"webui-[A-Za-z0-9_-]{24,}"),
            re.compile(r"sk-[A-Za-z0-9]{24,}"),
        ]
        for pat in forbidden_patterns:
            m = pat.search(self.html)
            self.assertIsNone(
                m,
                msg=f"Potential secret/personal info matched pattern {pat.pattern}: {m.group(0) if m else ''}",
            )


if __name__ == "__main__":
    unittest.main()
