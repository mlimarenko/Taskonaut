"""OCU's pinned Linux runtime must run through the system-Python input adapter."""
import importlib.util
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]


class OcuPythonTests(unittest.TestCase):
    def test_adapter_refusal_is_parsed_without_dispatch_certainty_for_other_errors(self):
        spec = importlib.util.spec_from_file_location("taskonaut_ocu_test", ROOT / "ocu_guest.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        runtime = MagicMock()
        runtime.iter_all.return_value = []
        with self.assertRaises(module.InputNotDispatched) as refusal:
            module.LinuxInput(runtime).focused(object())
        ocu = module.Ocu.__new__(module.Ocu)
        ocu.observation = ("token", "app", "ctx", "state", False, [])
        ocu.observe = MagicMock(return_value={"available": True, "text": "state", "images": []})
        ocu.call = MagicMock(return_value={"isError": True, "content": [{"type": "text", "text": str(refusal.exception)}]})
        command = {"action": "type_text", "app": "app", "context": "ctx", "observation": "token", "text": "hello"}
        result = ocu.perform(command, time.time() + 60)
        self.assertFalse(result["action_executed"])
        self.assertIn("focus one control", result["message"])
        ocu.observation = ("token", "app", "ctx", "state", False, [])
        ocu.call.return_value = {"isError": True, "content": [{"type": "text", "text": "unconfirmed failure"}]}
        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            ocu.perform(command, time.time() + 60)

    def test_ocu_launch_uses_system_python_environment(self):
        spec = importlib.util.spec_from_file_location("taskonaut_ocu_test", ROOT / "ocu_guest.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        tools = {"tools": [{"name": "get_app_state", "inputSchema": {"properties": {}}}]}
        with (patch.object(module.subprocess, "Popen", return_value=MagicMock()) as popen,
              patch.object(module.Ocu, "rpc", side_effect=[{}, tools]) as rpc, patch.object(module.Ocu, "send")):
            module.Ocu()
        self.assertEqual(rpc.call_args_list[0].args[1]["clientInfo"]["name"], "taskonaut")
        args, kwargs = popen.call_args
        self.assertEqual(args[0], ["/usr/local/bin/node", "/usr/local/bin/ocu", "mcp"])
        self.assertEqual(kwargs["env"]["PATH"].split(":")[0], "/usr/bin")
        self.assertEqual(kwargs["env"]["PYTHONPATH"], str(ROOT / "ocu_python"))
        self.assertEqual(kwargs["env"]["PYTHONNOUSERSITE"], "1")

    def test_missing_adapter_refuses_before_ocu_dispatch(self):
        spec = importlib.util.spec_from_file_location("taskonaut_ocu_test", ROOT / "ocu_guest.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(module, "__file__", str(Path(directory) / "ocu_guest.py")), \
             patch.object(module.subprocess, "Popen") as popen:
            with self.assertRaises(RuntimeError):
                module.Ocu()
            popen.assert_not_called()

    def run_runtime(self, source):
        with tempfile.TemporaryDirectory(prefix="open-computer-use-linux-") as directory:
            script = Path(directory) / "runtime.py"
            script.write_text(source)
            env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "PYTHONPATH": str(ROOT / "ocu_python"),
                   "PYTHONNOUSERSITE": "1", "HOME": directory, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent"}
            return subprocess.run(["/usr/bin/python3", str(script), "operation.json"], env=env,
                                  capture_output=True, text=True, timeout=10, check=False)

    def test_runtime_installs_the_fencing_adapter(self):
        # The server test image is not the prepared runner and need not have GI.
        result = self.run_runtime('''def perform_operation(*args): pass
def build_snapshot(*args): pass
def main():
    print("adapter=" + str(perform_operation.__self__.__class__.__name__))
if __name__ == "__main__":
    raise RuntimeError("unadapted runtime")
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "adapter=LinuxInput")

    def test_missing_gi_never_runs_unadapted_runtime(self):
        result = self.run_runtime('''import sys
class DenyGi:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "gi":
            raise ModuleNotFoundError("gi")
sys.meta_path.insert(0, DenyGi())
import gi
if __name__ == "__main__":
    print("unadapted runtime ran")
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("unadapted runtime ran", result.stdout)

    def test_adapter_failure_never_runs_unadapted_runtime(self):
        result = self.run_runtime('''def main(): pass
if __name__ == "__main__":
    print("unadapted runtime ran")
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("unadapted runtime ran", result.stdout)
