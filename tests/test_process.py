"""独立进程的启动, 退出和重启验证. 临时环境中不提供真实宿主或凭证."""

from contextlib import contextmanager
from pathlib import Path
from socket import AF_UNIX, socket as unix_socket
import subprocess
import sys
import tempfile
import time
import unittest

from a2a import Client


class ProcessTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {"HOME": str(self.root), "PATH": str(self.root), "A2A_STATE_DIR": str(self.root / "state"),
                    "A2A_CONFIG": str(self.root / "config.toml")}

    @contextmanager
    def running(self, socket, *args):
        cmd = [sys.executable, "-m", "a2a.daemon", *args]
        with subprocess.Popen(cmd, env=self.env, stderr=subprocess.PIPE) as daemon:
            try:
                deadline = time.monotonic() + 5
                # 路径创建和开始监听之间有一个窗口, 只在连接成功后启动 CLI.
                while daemon.poll() is None and time.monotonic() < deadline:
                    with unix_socket(AF_UNIX) as probe:
                        if probe.connect_ex(str(socket)) == 0:
                            break
                    time.sleep(.01)
                else:
                    self.fail(f"daemon 未能开始监听 {socket}")
                yield Client(socket, endpoint="agy:test", env=self.env)
            finally:
                daemon.terminate()
                _, err = daemon.communicate(timeout=5)
            self.assertEqual(daemon.returncode, 0, err)
            self.assertFalse(socket.exists())

    def test_restart(self):
        socket = self.root / "a2a.sock"
        self.env["A2A_SOCKET"] = str(socket)
        for index in range(2):
            with self.running(socket) as client:
                if index == 0:
                    cmd = [sys.executable, "-m", "a2a.cli", "--as", "agy:test", "name", "set", "gemini"]
                    subprocess.run(cmd, env=self.env, check=True, capture_output=True, timeout=5)
                self.assertEqual(client.my_name(), "gemini")

    def test_state_dir_and_config_override(self):
        state = self.root / "custom"
        config = self.root / "custom.toml"
        config.write_text('[models]\nflash="custom"')
        with self.running(state / "a2a.sock", "--state-dir", state, "--config", config) as client:
            client.set_name("gemini")
            self.assertTrue((state / "state.json").is_file())
            self.assertEqual(client.models(harness="agy")["pairing"]["models"], {"flash": "custom"})
        self.assertFalse((self.root / "state").exists())

    def test_socket_precedence(self):
        state = self.root / "custom"
        env_path = self.root / "env.sock"
        arg_path = self.root / "arg.sock"
        self.env["A2A_SOCKET"] = str(env_path)
        with self.running(env_path, "--state-dir", state) as client:
            client.set_name("gemini")
        with self.running(arg_path, "--state-dir", state, "--socket", arg_path) as client:
            self.assertEqual(client.my_name(), "gemini")
