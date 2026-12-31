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


class TestV230DashboardUI(unittest.TestCase):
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

    def test_required_v230_ui_ids_and_handlers_present(self):
        required_ids = [
            "probeRealm",
            "probeModel",
            "probeResultBox",
            "diagPreviewBox",
            "notifyRiskAlerts",
            "notifyDigestEnabled",
            "notifyDigestHour",
            "notifyDigestMinute",
            "notifyTgEnabled",
            "notifyTgToken",
            "notifyTgChatId",
            "notifyBarkEnabled",
            "notifyBarkUrl",
            "notifyWhEnabled",
            "notifyWhUrl",
            "notifyWhToken",
            "notifyStatusText",
        ]
        for el_id in required_ids:
            matches = re.findall(rf'\bid="{re.escape(el_id)}"', self.html)
            self.assertEqual(
                len(matches),
                1,
                msg=f'Expected exactly one element with id="{el_id}", found {len(matches)}',
            )

        required_handlers = [
            "runModelProbe(",
            "copyDiagnosticsSummary(",
            "loadNotifyConfig(",
            "saveNotifyConfig(",
            "testNotifySend(",
            "runDailyDigestNow(",
        ]
        for handler in required_handlers:
            self.assertIn(handler, self.html, msg=f"Missing UI handler/function: {handler}")

        # Probe realm options and default placeholder
        self.assertIn('value="auto"', self.html)
        self.assertIn('value="cn"', self.html)
        self.assertIn('value="intl"', self.html)
        self.assertIn('placeholder="deepseek-v4.1-flash"', self.html)
        self.assertIn("navigator.clipboard", self.html)

    def test_required_v230_endpoint_calls_present(self):
        required_endpoints = [
            "/models/probe",
            "/diagnostics/summary",
            "/notify/config",
            "/notify/test",
            "/notify/digest/run",
        ]
        for ep in required_endpoints:
            self.assertIn(ep, self.html, msg=f"Missing backend endpoint call: {ep}")

    def test_frozen_and_expiring_credits_ui_present(self):
        self.assertIn("cred.frozen", self.html)
        self.assertIn("credit-frozen-pill", self.html)
        self.assertIn("冻结 ", self.html)
        self.assertIn("credit-expiring-soon", self.html)
        self.assertIn("expiring_today", self.html)
        self.assertIn("earliest_expiring", self.html)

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
