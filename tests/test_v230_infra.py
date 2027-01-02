import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
HYGIENE_SCRIPT = REPO_ROOT / "scripts" / "check_public_hygiene.py"


def _load_hygiene_module():
    spec = importlib.util.spec_from_file_location("check_public_hygiene", HYGIENE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_temp_git_repo(base_dir: Path, extra_files: dict[str, str | bytes] | None = None) -> None:
    (base_dir / "app").mkdir(parents=True, exist_ok=True)
    (base_dir / "docs").mkdir(parents=True, exist_ok=True)
    (base_dir / "app" / "native_modalities.json").write_text(
        json.dumps({"models": {"demo": {"chat": True}}}),
        encoding="utf-8",
    )
    (base_dir / "docs" / "upstream-baseline.json").write_text(
        json.dumps({"repo": "example/upstream", "last_tag": "v1.0.0"}),
        encoding="utf-8",
    )
    (base_dir / "app" / "dashboard.html").write_text(
        "<!doctype html><html><body><script>const ok = 1 + 1;</script></body></html>\n",
        encoding="utf-8",
    )
    if extra_files:
        for rel, content in extra_files.items():
            target = base_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")

    subprocess.run(["git", "init", "-q"], cwd=base_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=base_dir, check=True)


class TestDockerfileV230(unittest.TestCase):
    def test_no_empty_env_api_key_and_version_bumped(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        m = re.search(r"(?m)^ARG\s+WB_VERSION=([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z._-]+)?)\s*$", dockerfile)
        self.assertIsNotNone(m, "Dockerfile must define SemVer ARG WB_VERSION")
        parts = tuple(int(p) for p in m.group(1).split("-")[0].split("."))
        self.assertGreaterEqual(parts, (2, 3, 0))
        wb_proxy_src = (REPO_ROOT / "app" / "wb_proxy.py").read_text(encoding="utf-8")
        bm = re.search(r'(?m)^BASE_VERSION\s*=\s*"([^"]+)"', wb_proxy_src)
        self.assertIsNotNone(bm)
        self.assertEqual(m.group(1), bm.group(1))
        self.assertNotRegex(dockerfile, r"(?m)^\s*(?:ENV|ARG)\b.*\bAPI_KEY\s*=")
        self.assertNotRegex(dockerfile, r"(?m)^\s*API_KEY\s*=")
        self.assertIn("WB_VERSION=${WB_VERSION}", dockerfile)


class TestComposeExampleV230(unittest.TestCase):
    def test_compose_has_ghcr_image_and_panel_password_comment(self):
        compose = (REPO_ROOT / "compose.example.yaml").read_text(encoding="utf-8")
        self.assertIn("image: ghcr.io/johnathant55/wb-proxy:latest", compose)
        self.assertIn('# PANEL_PASSWORD: "change-me-on-first-boot"', compose)
        self.assertIn('API_KEY: "${WB_API_KEY:-change-me-to-a-strong-random-key}"', compose)
        # Local build section stays commented out by default
        self.assertNotRegex(compose, r"(?m)^\s*build:\s*$")


class TestReadmeAndWorkflowV230(unittest.TestCase):
    def test_readme_quickstart_leads_with_ghcr_prebuilt_image(self):
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        start = readme.index("## 快速开始")
        end = readme.index("## 如何接入常见 AI 客户端")
        quickstart = readme[start:end]

        self.assertIn("ghcr.io/johnathant55/wb-proxy:latest", quickstart)
        self.assertIn("compose.example.yaml", quickstart)
        self.assertIn("docker compose up -d", quickstart)
        # Pulling prebuilt image appears before any local --build note
        self.assertLess(
            quickstart.index("docker compose up -d\n"),
            quickstart.index("docker compose up -d --build"),
        )

    def test_workflow_runs_hygiene_after_unittest(self):
        wf = (REPO_ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8")
        unittest_pos = wf.index("python3 -m unittest discover -s tests -v")
        hygiene_pos = wf.index("python3 scripts/check_public_hygiene.py")
        self.assertLess(unittest_pos, hygiene_pos)
        self.assertIn("actions/setup-node", wf)


class TestPublicHygieneScript(unittest.TestCase):
    def test_real_repo_passes_hygiene_cli(self):
        proc = subprocess.run(
            [sys.executable, str(HYGIENE_SCRIPT)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )

    def test_clean_temp_repo_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(
                root,
                extra_files={
                    "docs/example.md": (
                        'Placeholder doc path C:/Users/admin/.ssh/id_rsa and '
                        'short key webui-short123.\n'
                    ),
                    # Binary and app/bin files should be excluded from text leak scans
                    "app/bin/tool": b"\x7fELF" + ("unraid" + ".local").encode("ascii"),
                    "docs/images/demo.png": b"\x89PNG\r\n\x1a\n" + ("unraid" + ".local").encode("ascii"),
                },
            )
            proc = subprocess.run(
                [sys.executable, str(HYGIENE_SCRIPT), "--root", str(root), "--allow-no-node"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )

    def test_synthetic_leaks_are_caught(self):
        synthetic_cases = {
            "win_user_path": "notes=" + "C:\\Users\\" + "24" + "126\\secret.txt\n",
            "posix_user_path": "notes=" + "/Users/" + "24" + "126/secret.txt\n",
            "unraid_host": "host=" + "unraid" + ".local\n",
            "ssh_alias": "cfg=" + "ssh-" + "config-" + "unraid\n",
            "appdata": "dir=" + "/mnt/" + "user/" + "appdata/wb-proxy\n",
            "uid_1": "uid=" + "0c9f" + "641f-1111-2222-3333-444455556666\n",
            "uid_2": "uid=" + "e718" + "a967deadbeef\n",
            "uid_3": "uid=" + "fa7f" + "8364-aaaa\n",
            "gmail": "contact=private.owner@" + "gmail" + ".com\n",
            "webui_key": "API_KEY=" + "webui-" + "AbCdEf0123456789XyZ123\n",
        }
        for label, payload in synthetic_cases.items():
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _init_temp_git_repo(root, extra_files={"leak.txt": payload})
                    proc = subprocess.run(
                        [sys.executable, str(HYGIENE_SCRIPT), "--root", str(root), "--allow-no-node"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                    )
                    self.assertEqual(
                        proc.returncode,
                        1,
                        msg=f"Expected leak failure for {label}; stdout={proc.stdout} stderr={proc.stderr}",
                    )
                    self.assertIn("leak.txt:1:", proc.stderr)

    def test_invalid_json_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            (root / "app" / "native_modalities.json").write_text("{broken json", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(HYGIENE_SCRIPT), "--root", str(root), "--allow-no-node"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("JSON invalid", proc.stderr)

    def test_dashboard_js_syntax_error_and_allow_no_node(self):
        mod = _load_hygiene_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            (root / "app" / "dashboard.html").write_text(
                "<!doctype html><script>function broken( { return 1;</script>",
                encoding="utf-8",
            )
            # Without node: fails by default, skips only when allow_no_node=True
            with mock.patch.object(mod, "find_working_node", return_value=None):
                errs_strict, count_strict, skipped_strict = mod.check_dashboard_scripts(
                    root, allow_no_node=False
                )
                self.assertEqual(count_strict, 1)
                self.assertFalse(skipped_strict)
                self.assertTrue(errs_strict)

                errs_skip, count_skip, skipped_skip = mod.check_dashboard_scripts(
                    root, allow_no_node=True
                )
                self.assertEqual(count_skip, 1)
                self.assertTrue(skipped_skip)
                self.assertEqual(errs_skip, [])

            # With real node (if available on this host), broken JS must fail
            node_bin = mod.find_working_node()
            if node_bin:
                errs, count, skipped = mod.check_dashboard_scripts(
                    root, allow_no_node=False, node_bin=node_bin
                )
                self.assertEqual(count, 1)
                self.assertFalse(skipped)
                self.assertTrue(any("JS syntax error" in e for e in errs))


if __name__ == "__main__":
    unittest.main()
