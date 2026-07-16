import os
import tempfile
import unittest
from pathlib import Path

from cli.commands import handle_command
from cli.config import ConfigError, find_project_root, load_app_config
from state.session import SessionState


class ConfigTests(unittest.TestCase):
    def test_load_config_applies_yaml_then_environment_precedence(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, ".git").mkdir()
            config_dir = Path(root, ".mini_claude_code")
            config_dir.mkdir()
            Path(config_dir, "config.yaml").write_text(
                "\n".join([
                    "provider: deepseek",
                    "base_url: https://file.example/v1",
                    "model: deepseek-v4-pro",
                    "max_turns: 12",
                    "verify_ssl: false",
                    "auto_compact_enabled: false",
                    "trace_enabled: false",
                    "trace_level: warning",
                ]),
                encoding="utf-8",
            )
            env = {
                "DEEPSEEK_API_KEY": "test-key",
                "DEEPSEEK_BASE_URL": "https://env.example/v1",
                "DEEPSEEK_MODEL": "deepseek-v4-flash",
                "MAX_TURNS": "7",
                "MINI_CLAUDE_CODE_VERIFY_SSL": "true",
            }

            config = load_app_config(cwd=root, environ=env)

            self.assertEqual(config.api_key, "test-key")
            self.assertEqual(config.base_url, "https://env.example/v1")
            self.assertEqual(config.model, "deepseek-v4-flash")
            self.assertEqual(config.max_turns, 7)
            self.assertTrue(config.verify_ssl)
            self.assertFalse(config.auto_compact_enabled)
            self.assertFalse(config.trace_enabled)
            self.assertEqual(config.trace_level, "warning")
            self.assertTrue(os.path.samefile(
                config.config_path,
                Path(config_dir, "config.yaml"),
            ))

    def test_load_config_requires_environment_api_key(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ConfigError, "DEEPSEEK_API_KEY"):
                load_app_config(cwd=root, environ={})

    def test_load_config_defaults_to_ssl_verification(self):
        with tempfile.TemporaryDirectory() as root:
            config = load_app_config(
                cwd=root,
                environ={"DEEPSEEK_API_KEY": "key"},
            )

            self.assertTrue(config.verify_ssl)
            self.assertTrue(config.trace_enabled)
            self.assertEqual(config.trace_level, "info")

    def test_trace_environment_overrides_file_values(self):
        with tempfile.TemporaryDirectory() as root:
            config_dir = Path(root, ".mini_claude_code")
            config_dir.mkdir()
            Path(config_dir, "config.yaml").write_text(
                "trace_enabled: false\ntrace_level: warning\n",
                encoding="utf-8",
            )
            config = load_app_config(cwd=root, environ={
                "DEEPSEEK_API_KEY": "key",
                "MINI_CLAUDE_CODE_TRACE_ENABLED": "true",
                "MINI_CLAUDE_CODE_TRACE_LEVEL": "error",
            })

            self.assertTrue(config.trace_enabled)
            self.assertEqual(config.trace_level, "error")

    def test_load_config_rejects_api_key_in_yaml(self):
        with tempfile.TemporaryDirectory() as root:
            config_dir = Path(root, ".mini_claude_code")
            config_dir.mkdir()
            Path(config_dir, "config.yaml").write_text(
                "api_key: secret-in-file\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "not allowed"):
                load_app_config(
                    cwd=root,
                    environ={"DEEPSEEK_API_KEY": "env-secret"},
                )

    def test_load_config_rejects_unsupported_model(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ConfigError, "unsupported model"):
                load_app_config(
                    cwd=root,
                    environ={
                        "DEEPSEEK_API_KEY": "key",
                        "DEEPSEEK_MODEL": "deepseek-chat",
                    },
                )

    def test_find_project_root_walks_up_to_git_directory(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, ".git").mkdir()
            nested = Path(root, "src", "feature")
            nested.mkdir(parents=True)

            self.assertTrue(os.path.samefile(find_project_root(str(nested)), root))


class FakeRuntime:
    def __init__(self):
        self.session = SessionState(
            session_id="current-session",
            model="deepseek-v4-pro",
            project_root=".",
            cwd=".",
        )
        self.cleared = False
        self.resumed: str | None = None
        self.sessions = [{
            "sessionId": "target-session-123",
            "messageCount": 3,
            "lastMessage": "previous work",
        }]

    def clear_session(self):
        self.cleared = True
        old_id = self.session.session_id
        self.session = SessionState(model=self.session.model)
        return old_id

    def list_sessions(self):
        return self.sessions

    def resolve_session_id(self, prefix):
        matches = [s["sessionId"] for s in self.sessions if s["sessionId"].startswith(prefix)]
        if len(matches) != 1:
            raise AssertionError("test fixture expected one match")
        return matches[0]

    def resume_session(self, session_id):
        self.resumed = session_id
        self.session.session_id = session_id
        return 2

    def set_model(self, model):
        if model not in {"deepseek-v4-flash", "deepseek-v4-pro"}:
            raise AssertionError("test fixture only accepts supported models")
        self.session.model = model

    def flush_current_session(self):
        pass


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_clear_routes_through_runtime(self):
        runtime = FakeRuntime()

        result = await handle_command("/clear", runtime)

        self.assertEqual(result, "clear")
        self.assertTrue(runtime.cleared)
        self.assertNotEqual(runtime.session.session_id, "current-session")

    async def test_resume_switches_session_by_unique_prefix(self):
        runtime = FakeRuntime()

        result = await handle_command("/resume target", runtime)

        self.assertEqual(result, "resume")
        self.assertEqual(runtime.resumed, "target-session-123")

    async def test_model_command_updates_runtime(self):
        runtime = FakeRuntime()

        result = await handle_command("/model deepseek-v4-flash", runtime)

        self.assertEqual(result, "model")
        self.assertEqual(runtime.session.model, "deepseek-v4-flash")


if __name__ == "__main__":
    unittest.main()
